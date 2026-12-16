
"""
Module 4.9: Violation Management & Conflict Resolution
- Records wrong-slot and unauthorized parking incidents.
- Automatically identifies and re-allocates an affected customer's reservation
  to an equal or better available slot with a refreshed QR pass (at zero extra cost).
- Issues a penalty record linked to the offending vehicle registration.
- Enforces strict multi-facility isolation for Staff and Facility Admins.
"""
from datetime import datetime, timedelta, timezone
from flask import (
    Blueprint,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    abort,
    g,
    current_app,
)
from flask_login import login_required, current_user
from itsdangerous import URLSafeTimedSerializer
from app import db
from app.models.user import Role
from app.models.facility import Facility
from app.models.slot import Slot, SlotStatus
from app.models.booking import Booking, BookingStatus
from app.models.vehicle import normalize_reg_no
from app.models.violation import Violation, Penalty
from app.blueprints.auth import role_required, facility_scoped
from app.services.allocation import AllocationEngine
from app.services.qr import generate_qr_token

violation_bp = Blueprint("violation", __name__, url_prefix="/violations")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _find_affected_booking(facility_id: int, slot_id: int, now: datetime) -> Booking | None:
    """
    Finds any CONFIRMED booking currently scheduled on `slot_id` (or starting within 60 mins)
    whose rightful customer is displaced by an unauthorized vehicle.
    """
    window_end = now + timedelta(minutes=60)
    return (
        Booking.query.filter(
            Booking.facility_id == facility_id,
            Booking.slot_id == slot_id,
            Booking.status == BookingStatus.CONFIRMED,
            Booking.start_time <= window_end,
            Booking.end_time > now,
        )
        .order_by(Booking.start_time.asc())
        .first()
    )

def _reallocate_customer_booking(booking: Booking, blocked_slot_id: int, now: datetime) -> tuple[Slot | None, str]:
    """
    Finds the best alternative slot for a displaced customer, updates their booking + QR pass
    at zero extra cost, and returns (new_slot, status_note).
    """
    blocked_slot = db.session.get(Slot, blocked_slot_id)
    alternative_slot = None

    if hasattr(AllocationEngine, "recommend_alternative_slot"):
        alternative_slot = AllocationEngine.recommend_alternative_slot(
            booking=booking,
            unavailable_slot=blocked_slot,
        )
    else:
        try:
            from app.services.allocation import get_available_slots as alloc_get_slots
        except ImportError:
            from app.services.booking_service import get_available_slots as alloc_get_slots

        vehicle_type = booking.vehicle.vehicle_type if booking.vehicle else None
        candidates = alloc_get_slots(
            facility_id=booking.facility_id,
            vehicle_type=vehicle_type,
            start_time=booking.start_time,
            end_time=booking.end_time,
            gate_id=getattr(booking, "gate_id", None),
        )
        alternative_slot = next((s for s in candidates if s.id != blocked_slot_id), None)

    if not alternative_slot:
        return None, "No equal alternative slot immediately available; flagged for manual staff intervention/refund."

    old_label = blocked_slot.label if blocked_slot else f"#{blocked_slot_id}"
    booking.slot_id = alternative_slot.id

    if hasattr(booking, "qr_token"):
        serializer = URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="spotiq-gate-qr")
        booking.qr_token = serializer.dumps({"booking_id": booking.id, "code": booking.booking_code})

    return alternative_slot, f"Customer {booking.booking_code} auto-reassigned from {old_label} to {alternative_slot.label} (no extra charge)."


@violation_bp.route("/", methods=["GET"])
@login_required
@role_required(Role.STAFF, Role.FACILITY_ADMIN, Role.PLATFORM_ADMIN)
@facility_scoped
def list_violations():
    """Displays violation incidents, penalty totals, and a form to report new incidents."""
    requested_fac_id = request.args.get("facility_id", type=int)
    if (
        requested_fac_id is not None
        and g.scoped_facility_id is not None
        and requested_fac_id != g.scoped_facility_id
    ):
        abort(403)

    target_facility_id = g.scoped_facility_id if g.scoped_facility_id is not None else requested_fac_id

    v_query = Violation.query
    s_query = Slot.query
    if target_facility_id is not None:
        v_query = v_query.filter_by(facility_id=target_facility_id)
        s_query = s_query.filter_by(facility_id=target_facility_id)

    violations = v_query.order_by(Violation.created_at.desc()).all()
    slots = s_query.order_by(Slot.label.asc()).all()
    facilities = Facility.query.order_by(Facility.name.asc()).all() if g.scoped_facility_id is None else []

    # Calculate total penalties issued & collected
    penalties = Penalty.query.filter(
        Penalty.violation_id.in_([v.id for v in violations])
    ).all() if violations else []
    penalty_by_violation = {p.violation_id: p for p in penalties}
    total_penalties = round(sum(float(p.amount or 0.0) for p in penalties), 2)

    return render_template(
        "violations.html",
        violations=violations,
        penalty_by_violation=penalty_by_violation,
        total_penalties=total_penalties,
        slots=slots,
        facilities=facilities,
        selected_facility_id=target_facility_id,
    )


@violation_bp.route("/report", methods=["POST"])
@login_required
@role_required(Role.STAFF, Role.FACILITY_ADMIN, Role.PLATFORM_ADMIN)
@facility_scoped
def report_violation():
    """
    Logs a wrong-slot or unauthorized parking incident, marks the slot OCCUPIED_UNAUTHORIZED,
    auto-reallocates any displaced reservation, and creates a Penalty for the offender.
    """
    slot_id = request.form.get("slot_id", type=int)
    raw_reg = (request.form.get("offender_reg_no") or "").strip()
    violation_type = (request.form.get("violation_type") or "UNAUTHORIZED_PARKING").upper()
    penalty_amount = max(0.0, request.form.get("penalty_amount", type=float) or 500.0)
    notes = (request.form.get("notes") or "").strip()

    if violation_type not in ("WRONG_SLOT", "UNAUTHORIZED_PARKING"):
        violation_type = "UNAUTHORIZED_PARKING"

    if not slot_id or not raw_reg:
        flash("Slot and offending vehicle registration number are required.", "danger")
        return redirect(url_for("violation.list_violations"))

    slot = db.session.get(Slot, slot_id)
    if not slot:
        abort(404)

    # Multi-facility data isolation check
    if g.scoped_facility_id is not None and slot.facility_id != g.scoped_facility_id:
        abort(403)

    offender_reg = normalize_reg_no(raw_reg)
    now = _utcnow()

    # 1. Check if a legitimate customer has a CONFIRMED reservation on this slot
    affected_booking = _find_affected_booking(slot.facility_id, slot.id, now)
    reallocation_msg = "No active customer booking was displaced."

    if affected_booking:
        new_slot, reallocation_msg = _reallocate_customer_booking(affected_booking, slot.id, now)

    # 2. Mark the occupied slot so availability engine excludes it until resolved
    if hasattr(SlotStatus, "OCCUPIED_UNAUTHORIZED"):
        slot.status = SlotStatus.OCCUPIED_UNAUTHORIZED
    else:
        slot.status = SlotStatus.BLOCKED

    # 3. Record the Violation incident
    full_description = f"[{violation_type}] Vehicle {offender_reg} parked illegally in Slot {slot.label}. {reallocation_msg}"
    if notes:
        full_description += f" Notes: {notes}"

    violation = Violation(
        facility_id=slot.facility_id,
        slot_id=slot.id,
        booking_id=affected_booking.id if affected_booking else None,
        offender_reg_no=offender_reg,
        violation_type=violation_type,
        description=full_description,
        fine_amount=penalty_amount,
        status="OPEN",
        reported_by=current_user.id,
    )
    db.session.add(violation)
    db.session.flush()  # Populate violation.id before creating Penalty

    # 4. Create linked Penalty record for the offending vehicle
    penalty = Penalty(
        violation_id=violation.id,
        vehicle_reg_no=offender_reg,
        amount=penalty_amount,
        status="UNPAID",
    )
    db.session.add(penalty)
    db.session.commit()

    flash(
        f"Violation logged for {offender_reg} on Slot {slot.label} (Penalty: ₹{penalty_amount:.2f}). {reallocation_msg}",
        "warning" if affected_booking else "info",
    )
    return redirect(url_for("violation.list_violations"))


@violation_bp.route("/<int:violation_id>/resolve", methods=["POST"])
@login_required
@role_required(Role.STAFF, Role.FACILITY_ADMIN, Role.PLATFORM_ADMIN)
@facility_scoped
def resolve_violation(violation_id: int):
    """Marks a violation resolved (offender removed/cleared) and frees the slot."""
    violation = db.session.get(Violation, violation_id)
    if not violation:
        abort(404)

    if g.scoped_facility_id is not None and violation.facility_id != g.scoped_facility_id:
        abort(403)

    mark_penalty_paid = request.form.get("mark_paid") == "1"

    violation.status = "RESOLVED"
    violation.resolved = True
    if hasattr(violation, "resolved_at"):
        violation.resolved_at = _utcnow()

    # Release the slot back to AVAILABLE
    slot = db.session.get(Slot, violation.slot_id)
    if slot:
        slot.status = SlotStatus.ACTIVE
        if hasattr(slot, "is_occupied"):
            slot.is_occupied = False

    if mark_penalty_paid:
        penalty = Penalty.query.filter_by(violation_id=violation.id).first()
        if penalty:
            penalty.status = "PAID"

    db.session.commit()
    flash(f"Violation #{violation.id} resolved and Slot {slot.label if slot else ''} released.", "success")
    return redirect(url_for("violation.list_violations"))
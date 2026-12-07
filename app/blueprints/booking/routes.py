"""Booking engine: on-time / advance booking, desk booking for customers, history.

Drop-in replacement for app/blueprints/booking/routes.py
"""
import math
from datetime import datetime, timedelta, timezone

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func

from app import db
from app.models.booking import Booking, BookingStatus
from app.models.facility import Facility, FacilityStatus, Gate
from app.models.user import Role, User
from app.models.vehicle import Vehicle, normalize_reg_no
from app.services.access import can_manage_facility, managed_facility_ids
from app.services.booking_service import (
    create_booking_hold,
    expire_stale_holds,
    get_available_slots,
    utc_now,
)

booking_bp = Blueprint("booking", __name__)

STATUSES = ("PENDING_PAYMENT", "CONFIRMED", "ACTIVE", "COMPLETED", "CANCELLED", "EXPIRED")
REVENUE_STATUSES = (BookingStatus.CONFIRMED, BookingStatus.ACTIVE, BookingStatus.COMPLETED)
PER_PAGE = 20
MAX_ADVANCE_DAYS = 30


def _is_ops() -> bool:
    return bool(current_user.is_any_admin or current_user.is_staff_member)


def _can_access(booking: Booking) -> bool:
    return booking.user_id == current_user.id or (_is_ops() and can_manage_facility(current_user, booking.facility))


def _parse_iso_datetime(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _next_quarter_hour(dt: datetime, plus_hours: int = 1) -> datetime:
    dt = dt + timedelta(hours=plus_hours)
    minutes = math.ceil(dt.minute / 15) * 15
    return dt.replace(minute=0, second=0, microsecond=0) + timedelta(minutes=minutes)


# --------------------------------------------------------------------------- #
# Search & book
# --------------------------------------------------------------------------- #
@booking_bp.route("/book", methods=["GET", "POST"])
@login_required
def search_and_book():
    """Gate-aware booking. Customers book for themselves; operators can book on a customer's behalf."""
    ops = _is_ops()
    if not (ops or current_user.is_customer):
        abort(403)

    facility_q = Facility.query.filter_by(status=FacilityStatus.APPROVED)
    if ops:
        ids = managed_facility_ids(current_user)
        if ids is not None:
            facility_q = facility_q.filter(Facility.id.in_(ids))
    facilities = facility_q.order_by(Facility.name.asc()).all()

    customers = (
        User.query.filter_by(role=Role.CUSTOMER, is_active=True).order_by(User.name.asc()).all() if ops else []
    )

    # Who is the booking for?
    if ops:
        wanted = request.values.get("customer_id", type=int)
        valid_ids = {c.id for c in customers}
        target_user_id = wanted if wanted in valid_ids else (customers[0].id if customers else current_user.id)
    else:
        target_user_id = current_user.id

    vehicles = Vehicle.query.filter_by(owner_id=target_user_id).order_by(Vehicle.created_at.desc()).all()

    # Facility / gate / vehicle must come from the allowed lists (never trust raw ids).
    selected_facility = next(
        (f for f in facilities if f.id == request.values.get("facility_id", type=int)),
        facilities[0] if facilities else None,
    )
    entry_gates = (
        Gate.query.filter_by(facility_id=selected_facility.id, gate_type="ENTRY").all() if selected_facility else []
    )
    selected_gate_id = next(
        (g.id for g in entry_gates if g.id == request.values.get("gate_id", type=int)),
        entry_gates[0].id if entry_gates else None,
    )
    selected_vehicle = next(
        (v for v in vehicles if v.id == request.values.get("vehicle_id", type=int)),
        vehicles[0] if vehicles else None,
    )

    booking_mode = (request.values.get("booking_mode") or "ON_TIME").upper()
    if booking_mode not in ("ON_TIME", "ADVANCE"):
        booking_mode = "ON_TIME"
    duration_hours = max(1, min(24, request.values.get("duration_hours", type=int) or 2))

    now = utc_now()
    time_error = None
    if booking_mode == "ADVANCE":
        requested = _parse_iso_datetime(request.values.get("start_time"))
        if requested is None:
            start_dt = _next_quarter_hour(now)
            if request.values.get("start_time"):
                time_error = "That arrival time wasn't understood. Please pick a date and time."
        else:
            start_dt = requested
            if start_dt < now - timedelta(minutes=5):
                time_error = "Arrival time is in the past. Choose a future time."
            elif start_dt > now + timedelta(days=MAX_ADVANCE_DAYS):
                time_error = f"Advance bookings can be made up to {MAX_ADVANCE_DAYS} days ahead."
            if time_error:
                start_dt = _next_quarter_hour(now)
    else:
        start_dt = now
    end_dt = start_dt + timedelta(hours=duration_hours)

    if time_error:
        flash(time_error, "danger")

    if request.method == "POST" and request.form.get("action") == "confirm_slot":
        slot_id = request.form.get("slot_id", type=int)
        back = url_for(
            "booking.search_and_book",
            facility_id=selected_facility.id if selected_facility else None,
            booking_mode=booking_mode,
            customer_id=target_user_id if ops else None,
        )
        if not (slot_id and selected_facility and selected_vehicle):
            flash("Please select a facility, a verified vehicle and a parking slot.", "danger")
            return redirect(back)
        if time_error:
            return redirect(back)

        # On-time bookings and desk bookings confirm immediately; customer advance bookings hold for payment.
        booking, error = create_booking_hold(
            user_id=target_user_id,
            facility_id=selected_facility.id,
            slot_id=slot_id,
            vehicle_id=selected_vehicle.id,
            start_time=start_dt,
            end_time=end_dt,
            gate_id=selected_gate_id,
            auto_confirm=(booking_mode == "ON_TIME") or ops,
        )
        if error:
            flash(error, "danger")
        else:
            flash(f"Booking {booking.booking_code} created for slot {booking.slot.label} ({booking.status}).", "success")
            return redirect(url_for("booking.booking_detail", booking_id=booking.id))

    recommended_slots = []
    if selected_facility and selected_vehicle and not time_error:
        recommended_slots = get_available_slots(
            facility_id=selected_facility.id,
            vehicle_type=selected_vehicle.vehicle_type,
            start_time=start_dt,
            end_time=end_dt,
            gate_id=selected_gate_id,
        )

    return render_template(
        "availability.html",
        facilities=facilities,
        selected_facility=selected_facility,
        entry_gates=entry_gates,
        selected_gate_id=selected_gate_id,
        vehicles=vehicles,
        selected_vehicle_id=selected_vehicle.id if selected_vehicle else None,
        booking_mode=booking_mode,
        duration_hours=duration_hours,
        start_time_str=start_dt.strftime("%Y-%m-%dT%H:%M"),
        recommended_slots=recommended_slots,
        is_admin=ops,
        customers=customers,
        target_user_id=target_user_id,
    )


# --------------------------------------------------------------------------- #
# History
# --------------------------------------------------------------------------- #
@booking_bp.route("/bookings")
@login_required
def bookings_list_or_create():
    """Booking history. Customers: their own. Operators: only their facilities."""
    ops = _is_ops()
    expire_stale_holds()

    status = (request.args.get("status") or "").upper()
    status = status if status in STATUSES else ""
    q = (request.args.get("q") or "").strip()[:40]
    facility_id = request.args.get("facility_id", type=int)
    page = max(1, request.args.get("page", type=int) or 1)

    query = Booking.query
    facility_options: list[Facility] = []
    if ops:
        ids = managed_facility_ids(current_user)
        if ids is not None:
            query = query.filter(Booking.facility_id.in_(ids))
            facility_options = Facility.query.filter(Facility.id.in_(ids)).order_by(Facility.name.asc()).all()
        else:
            facility_options = Facility.query.order_by(Facility.name.asc()).all()
        if facility_id and any(f.id == facility_id for f in facility_options):
            query = query.filter(Booking.facility_id == facility_id)
        else:
            facility_id = None
    else:
        query = query.filter(Booking.user_id == current_user.id)
        facility_id = None

    if status:
        query = query.filter(Booking.status == status)
    if q:
        plate = normalize_reg_no(q)
        query = query.join(Vehicle, Booking.vehicle_id == Vehicle.id)
        cond = Booking.booking_code.ilike(f"%{q}%")
        if plate:
            cond = cond | Vehicle.reg_no.ilike(f"%{plate}%")
        if ops:
            query = query.join(User, Booking.user_id == User.id)
            cond = cond | User.name.ilike(f"%{q}%")
        query = query.filter(cond)

    total = query.count()
    collected = (
        query.filter(Booking.status.in_(REVENUE_STATUSES))
        .with_entities(func.coalesce(func.sum(Booking.estimated_amount), 0.0))
        .scalar()
    )
    pages = max(1, math.ceil(total / PER_PAGE))
    page = min(page, pages)
    bookings = (
        query.order_by(Booking.created_at.desc()).offset((page - 1) * PER_PAGE).limit(PER_PAGE).all()
    )

    return render_template(
        "bookings.html",
        bookings=bookings,
        is_admin=ops,
        statuses=STATUSES,
        status=status,
        q=q,
        facility_id=facility_id,
        facility_options=facility_options,
        page=page,
        pages=pages,
        total=total,
        collected=round(float(collected or 0.0), 2),
    )


# --------------------------------------------------------------------------- #
# Single booking
# --------------------------------------------------------------------------- #
@booking_bp.route("/bookings/<int:booking_id>")
@login_required
def booking_detail(booking_id: int):
    booking = db.session.get(Booking, booking_id)
    if not booking or not _can_access(booking):
        abort(404)  # 404 (not 403) so booking IDs can't be probed
    expire_stale_holds(facility_id=booking.facility_id)
    return render_template("booking_detail.html", booking=booking, is_admin=_is_ops())


@booking_bp.route("/bookings/<int:booking_id>/confirm", methods=["POST"])
@login_required
def confirm_booking(booking_id: int):
    """Confirm a payment hold (payment gateway hook-up point)."""
    booking = db.session.get(Booking, booking_id)
    if not booking or not _can_access(booking):
        abort(404)

    expire_stale_holds(facility_id=booking.facility_id)
    db.session.refresh(booking)

    if booking.status == BookingStatus.PENDING_PAYMENT:
        booking.status = BookingStatus.CONFIRMED
        booking.hold_expires_at = None
        db.session.commit()
        flash(f"Booking {booking.booking_code} is confirmed.", "success")
    elif booking.status == BookingStatus.EXPIRED:
        flash("This hold expired and the slot was released. Please book again.", "danger")
    return redirect(url_for("booking.booking_detail", booking_id=booking.id))


@booking_bp.route("/bookings/<int:booking_id>/cancel", methods=["POST"])
@login_required
def cancel_booking(booking_id: int):
    booking = db.session.get(Booking, booking_id)
    if not booking or not _can_access(booking):
        abort(404)

    if booking.status in (BookingStatus.PENDING_PAYMENT, BookingStatus.CONFIRMED):
        booking.status = BookingStatus.CANCELLED
        db.session.commit()
        flash(f"Booking {booking.booking_code} cancelled and the slot released.", "info")
    else:
        flash("This booking can no longer be cancelled.", "danger")
    return redirect(url_for("booking.booking_detail", booking_id=booking.id))

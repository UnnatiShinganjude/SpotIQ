import io
import math
from datetime import datetime, timedelta, timezone
from flask import (
    Blueprint,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    abort,
    jsonify,
    send_file,
    g,
)
from flask_login import login_required, current_user
from app import db
from app.models.user import Role
from app.models.booking import Booking, BookingStatus
from app.models.session import ParkingSession, SessionStatus
from app.models.slot import Slot, SlotStatus
from app.models.facility import FacilitySetting
from app.blueprints.auth import role_required, facility_scoped
from app.services.qr import generate_qr_token, verify_qr_token

try:
    import qrcode
except ImportError:
    qrcode = None

ops_bp = Blueprint("ops", __name__, url_prefix="/ops")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _ensure_booking_qr(booking: Booking) -> str:
    """Ensures a confirmed/active booking has a valid signed QR token."""
    if not booking.qr_token:
        booking.qr_token = generate_qr_token(
            booking_id=booking.id,
            booking_code=booking.booking_code,
            expires_at=booking.end_time + timedelta(hours=2),
        )
        db.session.commit()
    return booking.qr_token


@ops_bp.route("/qr/<int:booking_id>", methods=["GET"])
@login_required
def booking_qr_image(booking_id: int):
    """Generates and serves a scannable PNG QR code for a confirmed/active booking."""
    booking = db.session.get(Booking, booking_id)
    if not booking:
        abort(404)

    # Authorization: owner of booking, staff/admin of that facility, or platform admin
    is_owner = booking.user_id == current_user.id
    is_facility_staff = (
        current_user.role in (Role.STAFF, Role.FACILITY_ADMIN)
        and current_user.facility_id == booking.facility_id
    )
    is_platform_admin = current_user.role == Role.PLATFORM_ADMIN

    if not (is_owner or is_facility_staff or is_platform_admin):
        abort(403)

    if booking.status not in (BookingStatus.CONFIRMED, BookingStatus.ACTIVE):
        abort(400, description="QR pass is only available for CONFIRMED or ACTIVE bookings.")

    token = _ensure_booking_qr(booking)

    if qrcode is None:
        abort(500, description="qrcode library is not installed. Run: pip install qrcode[pil]")

    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    qr.add_data(token)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return send_file(buf, mimetype="image/png", download_name=f"SpotIQ_{booking.booking_code}.png")


@ops_bp.route("/scanner", methods=["GET"])
@login_required
@role_required(Role.STAFF, Role.FACILITY_ADMIN, Role.PLATFORM_ADMIN)
def gate_scanner():
    """Renders the live camera + manual QR scanner screen for gate staff."""
    active_sessions_query = ParkingSession.query.filter_by(status=SessionStatus.ACTIVE)
    if current_user.role != Role.PLATFORM_ADMIN and current_user.facility_id:
        active_sessions_query = active_sessions_query.join(Booking).filter(
            Booking.facility_id == current_user.facility_id
        )
    active_sessions = active_sessions_query.order_by(ParkingSession.entry_time.desc()).all()

    return render_template("gate_scanner.html", active_sessions=active_sessions)


@ops_bp.route("/scan", methods=["POST"])
@login_required
@role_required(Role.STAFF, Role.FACILITY_ADMIN, Role.PLATFORM_ADMIN)
def scan_qr():
    """
    Verifies a scanned QR token (entry or exit) and returns structured PASS/FAIL details
    so staff can visually confirm the vehicle registration plate before opening the barrier.
    """
    data = request.get_json(silent=True) or request.form
    raw_token = (data.get("qr_token") or "").strip()

    if not raw_token:
        return jsonify({"valid": False, "reason": "Empty QR token scanned."}), 400

    # 1. Verify HMAC signature & decode payload
    payload, err = verify_qr_token(raw_token)
    if err or not payload:
        return jsonify({"valid": False, "reason": err or "Invalid or tampered QR signature."}), 400

    booking_id = payload.get("booking_id")
    booking = db.session.get(Booking, booking_id) if booking_id else None
    if not booking or booking.qr_token != raw_token:
        return jsonify({"valid": False, "reason": "Booking not found or QR pass has been superseded."}), 404

    # 2. Enforce multi-facility isolation
    if current_user.role != Role.PLATFORM_ADMIN and booking.facility_id != current_user.facility_id:
        return jsonify({"valid": False, "reason": "Access Denied: This booking belongs to another facility."}), 403

    now = _utcnow()
    settings = FacilitySetting.query.filter_by(facility_id=booking.facility_id).first()
    grace_minutes = settings.grace_minutes if settings else 15
    overstay_grace = settings.overstay_grace_minutes if settings else 10
    overstay_multiplier = settings.overstay_rate_multiplier if settings else 1.5

    # Case A: Vehicle arriving for CHECK-IN
    if booking.status == BookingStatus.CONFIRMED:
        earliest_entry = booking.start_time - timedelta(minutes=30)
        latest_entry = booking.start_time + timedelta(minutes=grace_minutes)

        if now < earliest_entry:
            return jsonify({
                "valid": False,
                "reason": f"Too early for entry. Allowed from {earliest_entry.strftime('%H:%M')} UTC.",
            }), 400

        if now > latest_entry:
            return jsonify({
                "valid": False,
                "reason": f"Grace period ({grace_minutes} min) expired at {latest_entry.strftime('%H:%M')} UTC.",
            }), 400

        return jsonify({
            "valid": True,
            "action": "CHECKIN",
            "booking_id": booking.id,
            "booking_code": booking.booking_code,
            "vehicle_reg": booking.vehicle.reg_no if booking.vehicle else "N/A",
            "vehicle_type": booking.vehicle.vehicle_type if booking.vehicle else "N/A",
            "slot_label": booking.slot.label if booking.slot else "N/A",
            "start_time": booking.start_time.strftime("%Y-%m-%d %H:%M"),
            "end_time": booking.end_time.strftime("%Y-%m-%d %H:%M"),
            "message": "PASS — Visually verify registration plate and click Confirm Entry.",
        }), 200

    # Case B: Vehicle departing for CHECK-OUT
    if booking.status == BookingStatus.ACTIVE:
        session = ParkingSession.query.filter_by(
            booking_id=booking.id, status=SessionStatus.ACTIVE
        ).first()
        if not session:
            return jsonify({"valid": False, "reason": "No active parking session found for this booking."}), 400

        # Calculate preview of overstay charges
        grace_deadline = booking.end_time + timedelta(minutes=overstay_grace)
        late_minutes = max(0, int((now - grace_deadline).total_seconds() // 60))
        blocks = math.ceil(late_minutes / 30) if late_minutes > 0 else 0
        base_rate = booking.slot.base_rate if booking.slot else 30.0
        block_rate = base_rate / 2.0
        overstay_amount = round(blocks * block_rate * overstay_multiplier, 2)

        return jsonify({
            "valid": True,
            "action": "CHECKOUT",
            "session_id": session.id,
            "booking_id": booking.id,
            "booking_code": booking.booking_code,
            "vehicle_reg": booking.vehicle.reg_no if booking.vehicle else "N/A",
            "slot_label": booking.slot.label if booking.slot else "N/A",
            "entry_time": session.entry_time.strftime("%Y-%m-%d %H:%M"),
            "booked_end": booking.end_time.strftime("%Y-%m-%d %H:%M"),
            "late_minutes": late_minutes,
            "overstay_amount": overstay_amount,
            "message": (
                f"OVERSTAY ALERT: {late_minutes} mins late (Fee: Rs {overstay_amount:.2f})."
                if overstay_amount > 0
                else "PASS — On-time departure. Ready to close session."
            ),
        }), 200

    return jsonify({
        "valid": False,
        "reason": f"Booking cannot be scanned in status '{booking.status.value}'.",
    }), 400


@ops_bp.route("/checkin/<int:booking_id>", methods=["POST"])
@login_required
@role_required(Role.STAFF, Role.FACILITY_ADMIN, Role.PLATFORM_ADMIN)
def confirm_checkin(booking_id: int):
    """Confirms physical entry after staff checks the vehicle number plate."""
    booking = db.session.get(Booking, booking_id)
    if not booking:
        abort(404)
    if current_user.role != Role.PLATFORM_ADMIN and booking.facility_id != current_user.facility_id:
        abort(403)

    if booking.status != BookingStatus.CONFIRMED:
        flash(f"Cannot check in booking in status {booking.status.value}.", "danger")
        return redirect(url_for("ops.gate_scanner"))

    existing = ParkingSession.query.filter_by(booking_id=booking.id, status=SessionStatus.ACTIVE).first()
    if existing:
        flash("Vehicle is already checked in.", "warning")
        return redirect(url_for("ops.gate_scanner"))

    session = ParkingSession(
        booking_id=booking.id,
        facility_id=booking.facility_id,
        slot_id=booking.slot_id,
        entry_time=_utcnow(),
        checked_in_by=current_user.id,
        status=SessionStatus.ACTIVE,
    )
    booking.status = BookingStatus.ACTIVE
    if booking.slot:
        booking.slot.status = SlotStatus.OCCUPIED

    db.session.add(session)
    db.session.commit()

    flash(
        f"Entry confirmed for {booking.vehicle.reg_no if booking.vehicle else booking.booking_code} "
        f"into Slot {booking.slot.label if booking.slot else ''}.",
        "success",
    )
    return redirect(url_for("ops.gate_scanner"))


@ops_bp.route("/checkout/<int:session_id>", methods=["POST"])
@login_required
@role_required(Role.STAFF, Role.FACILITY_ADMIN, Role.PLATFORM_ADMIN)
def confirm_checkout(session_id: int):
    """Closes the active parking session, computes overstay fees, and frees the slot."""
    session = db.session.get(ParkingSession, session_id)
    if not session:
        abort(404)

    booking = session.booking
    if current_user.role != Role.PLATFORM_ADMIN and booking.facility_id != current_user.facility_id:
        abort(403)

    if session.status != SessionStatus.ACTIVE:
        flash("Session is already closed.", "warning")
        return redirect(url_for("ops.gate_scanner"))

    now = _utcnow()
    settings = FacilitySetting.query.filter_by(facility_id=booking.facility_id).first()
    overstay_grace = settings.overstay_grace_minutes if settings else 10
    overstay_multiplier = settings.overstay_rate_multiplier if settings else 1.5

    grace_deadline = booking.end_time + timedelta(minutes=overstay_grace)
    late_minutes = max(0, int((now - grace_deadline).total_seconds() // 60))
    blocks = math.ceil(late_minutes / 30) if late_minutes > 0 else 0
    base_rate = booking.slot.base_rate if booking.slot else 30.0
    overstay_amount = round(blocks * (base_rate / 2.0) * overstay_multiplier, 2)

    session.exit_time = now
    session.overstay_minutes = late_minutes
    session.overstay_amount = overstay_amount
    session.checked_out_by = current_user.id
    session.status = SessionStatus.COMPLETED

    booking.status = BookingStatus.COMPLETED
    if booking.slot and booking.slot.status == SlotStatus.OCCUPIED:
        booking.slot.status = SlotStatus.AVAILABLE

    db.session.commit()

    if overstay_amount > 0:
        flash(
            f"Checkout complete for {booking.booking_code}. Overstay of {late_minutes} mins billed: Rs {overstay_amount:.2f}.",
            "warning",
        )
    else:
        flash(f"Checkout complete for {booking.booking_code}. Slot {booking.slot.label} is now AVAILABLE.", "success")

    return redirect(url_for("ops.gate_scanner"))

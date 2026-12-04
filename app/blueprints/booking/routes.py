from datetime import datetime, timezone
from flask import Blueprint, render_template, request, redirect, url_for, flash, abort
from flask_login import login_required, current_user
from app import db
from app.models.user import Role
from app.models.facility import Facility, Gate, FacilityStatus
from app.models.slot import VehicleType
from app.models.vehicle import Vehicle
from app.models.booking import Booking, BookingStatus
from app.services.booking_service import (
    expire_stale_holds,
    get_available_slots,
    create_booking_hold,
)
from app.services.payment_service import process_cancellation_and_refund

booking_bp = Blueprint("booking", __name__)


def _parse_iso_dt(raw_value: str | None) -> datetime | None:
    if not raw_value:
        return None
    try:
        dt = datetime.fromisoformat(raw_value.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _parse_float(value, default=None):
    if value is None or str(value).strip() == "":
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _parse_int(value, default=None):
    if value is None or str(value).strip() == "":
        return default
    try:
        return int(value)
    except ValueError:
        return default


@booking_bp.route("/facilities/<int:facility_id>/availability", methods=["GET"])
@login_required
def facility_availability(facility_id: int):
    facility = db.session.get(Facility, facility_id)
    if not facility or facility.status != FacilityStatus.APPROVED:
        abort(404)

    expire_stale_holds(facility_id=facility.id)

    now = datetime.now(timezone.utc)
    default_start = now.replace(minute=0, second=0, microsecond=0)
    default_end = default_start.replace(hour=min(23, (default_start.hour + 2) % 24))

    start_dt = _parse_iso_dt(request.args.get("start_time")) or default_start
    end_dt = _parse_iso_dt(request.args.get("end_time")) or default_end

    vehicles = Vehicle.query.filter_by(owner_id=current_user.id).order_by(Vehicle.id.desc()).all()
    selected_vehicle_id = _parse_int(request.args.get("vehicle_id"))
    selected_vehicle = (
        db.session.get(Vehicle, selected_vehicle_id)
        if selected_vehicle_id and any(v.id == selected_vehicle_id for v in vehicles)
        else (vehicles[0] if vehicles else None)
    )

    vehicle_type = (request.args.get("vehicle_type") or "").strip().upper()
    if vehicle_type not in (VehicleType.TWO_WHEELER, VehicleType.FOUR_WHEELER):
        vehicle_type = selected_vehicle.vehicle_type if selected_vehicle else VehicleType.FOUR_WHEELER

    gate_id = _parse_int(request.args.get("gate_id"))
    gates = Gate.query.filter_by(facility_id=facility.id).all()

    weights = {
        "distance": _parse_float(request.args.get("w_distance"), 0.45),
        "floor": _parse_float(request.args.get("w_floor"), 0.25),
        "price": _parse_float(request.args.get("w_price"), 0.30),
    }

    recommendations = []
    if end_dt > start_dt:
        recommendations = get_available_slots(
            facility_id=facility.id,
            vehicle_type=vehicle_type,
            start_time=start_dt,
            end_time=end_dt,
            gate_id=gate_id,
            weights=weights,
        )
    else:
        flash("End time must be later than start time.", "warning")

    return render_template(
        "availability.html",
        facility=facility,
        vehicles=vehicles,
        selected_vehicle=selected_vehicle,
        vehicle_type=vehicle_type,
        gates=gates,
        gate_id=gate_id,
        start_input=start_dt.strftime("%Y-%m-%dT%H:%M"),
        end_input=end_dt.strftime("%Y-%m-%dT%H:%M"),
        weights=weights,
        recommendations=recommendations,
    )


@booking_bp.route("/bookings", methods=["GET", "POST"])
@login_required
def bookings_list_or_create():
    if request.method == "POST":
        facility_id = _parse_int(request.form.get("facility_id"))
        slot_id = _parse_int(request.form.get("slot_id"))
        vehicle_id = _parse_int(request.form.get("vehicle_id"))
        gate_id = _parse_int(request.form.get("gate_id"))
        start_dt = _parse_iso_dt(request.form.get("start_time"))
        end_dt = _parse_iso_dt(request.form.get("end_time"))

        if not facility_id or not slot_id or not vehicle_id or not start_dt or not end_dt:
            flash("Please provide facility, slot, vehicle, and valid start/end times.", "danger")
            return redirect(url_for("facility.list_facilities"))

        booking, error = create_booking_hold(
            user_id=current_user.id,
            facility_id=facility_id,
            slot_id=slot_id,
            vehicle_id=vehicle_id,
            start_time=start_dt,
            end_time=end_dt,
            gate_id=gate_id,
        )
        if error:
            flash(error, "danger")
            return redirect(
                url_for(
                    "booking.facility_availability",
                    facility_id=facility_id,
                    vehicle_id=vehicle_id,
                    start_time=request.form.get("start_time"),
                    end_time=request.form.get("end_time"),
                )
            )

        flash(
            f"Slot {booking.slot.label} held under booking {booking.booking_code} until "
            f"{booking.hold_expires_at.strftime('%H:%M UTC')}.",
            "success",
        )
        return redirect(url_for("booking.booking_detail", booking_id=booking.id))

    expire_stale_holds()
    if current_user.role == Role.PLATFORM_ADMIN:
        user_bookings = Booking.query.order_by(Booking.created_at.desc()).all()
    elif current_user.role in (Role.FACILITY_ADMIN, Role.STAFF) and current_user.facility_id:
        user_bookings = (
            Booking.query.filter_by(facility_id=current_user.facility_id)
            .order_by(Booking.created_at.desc())
            .all()
        )
    else:
        user_bookings = (
            Booking.query.filter_by(user_id=current_user.id)
            .order_by(Booking.created_at.desc())
            .all()
        )

    return render_template("bookings.html", bookings=user_bookings)


@booking_bp.route("/bookings/<int:booking_id>", methods=["GET"])
@login_required
def booking_detail(booking_id: int):
    expire_stale_holds()
    booking = db.session.get(Booking, booking_id)
    if not booking:
        abort(404)

    is_owner = booking.user_id == current_user.id
    is_platform = current_user.role == Role.PLATFORM_ADMIN
    is_scoped_staff = (
        current_user.role in (Role.FACILITY_ADMIN, Role.STAFF)
        and current_user.facility_id == booking.facility_id
    )
    if not (is_owner or is_platform or is_scoped_staff):
        abort(403)

    return render_template("booking_detail.html", booking=booking)


@booking_bp.route("/bookings/<int:booking_id>/cancel", methods=["POST"])
@login_required
def cancel_booking(booking_id: int):
    expire_stale_holds()
    booking = db.session.get(Booking, booking_id)
    if not booking:
        abort(404)

    if booking.user_id != current_user.id and current_user.role != Role.PLATFORM_ADMIN:
        abort(403)

    if booking.status in (BookingStatus.COMPLETED, BookingStatus.CANCELLED, BookingStatus.EXPIRED):
        flash(f"Booking {booking.booking_code} is already {booking.status}.", "warning")
        return redirect(url_for("booking.booking_detail", booking_id=booking.id))

    refund_amount, refund_pct = process_cancellation_and_refund(booking)
    if refund_amount > 0:
        flash(
            f"Booking {booking.booking_code} cancelled. Refund of Rs {refund_amount} ({refund_pct}%) initiated.",
            "info",
        )
    else:
        flash(f"Booking {booking.booking_code} has been cancelled ({refund_pct}% refund).", "info")
    return redirect(url_for("booking.booking_detail", booking_id=booking.id))
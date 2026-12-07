"""Facility management: directory, onboarding, slots/gates/policies, vehicle verification, revenue.

Drop-in replacement for app/blueprints/facility/routes.py
"""
import json
import re
from datetime import datetime, timezone

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from app import db
from app.models.booking import Booking, BookingStatus
from app.models.facility import Facility, FacilitySetting, FacilityStatus, Gate
from app.models.slot import Floor, Slot, SlotGateDistance, SlotStatus, VehicleType, Zone
from app.models.user import Role, User
from app.models.vehicle import Vehicle, is_valid_reg_no, normalize_reg_no
from app.services.access import can_manage_facility, managed_facility_ids
from app.services.booking_service import expire_stale_holds, get_revenue_summary, utc_now
from app.services.reporting import daily_revenue

facility_bp = Blueprint("facility", __name__)

TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
SLOT_LABEL_RE = re.compile(r"^[A-Z0-9][A-Z0-9\-_/ ]{0,24}$")
BOOKING_STATUSES = ("PENDING_PAYMENT", "CONFIRMED", "ACTIVE", "COMPLETED", "CANCELLED", "EXPIRED")


def _can_manage_facility(facility: Facility) -> bool:
    return current_user.is_authenticated and can_manage_facility(current_user, facility)


# --------------------------------------------------------------------------- #
# Directory
# --------------------------------------------------------------------------- #
def _facility_stats(facilities: list[Facility]) -> dict[int, dict]:
    """Live availability + price range per facility for the directory cards."""
    ids = [f.id for f in facilities]
    if not ids:
        return {}
    now = utc_now()

    active = dict(
        db.session.query(Slot.facility_id, func.count(Slot.id))
        .filter(Slot.facility_id.in_(ids), Slot.status == SlotStatus.ACTIVE)
        .group_by(Slot.facility_id)
        .all()
    )
    busy = dict(
        db.session.query(Booking.facility_id, func.count(func.distinct(Booking.slot_id)))
        .filter(
            Booking.facility_id.in_(ids),
            Booking.status.in_(BookingStatus.BLOCKING_STATUSES),
            Booking.start_time <= now,
            Booking.end_time > now,
        )
        .group_by(Booking.facility_id)
        .all()
    )
    rates = {
        fid: (lo, hi)
        for fid, lo, hi in db.session.query(
            Slot.facility_id, func.min(Slot.base_rate_per_hour), func.max(Slot.base_rate_per_hour)
        )
        .filter(Slot.facility_id.in_(ids), Slot.status == SlotStatus.ACTIVE)
        .group_by(Slot.facility_id)
        .all()
    }
    stats = {}
    for fid in ids:
        n = int(active.get(fid, 0))
        lo, hi = rates.get(fid, (None, None))
        stats[fid] = {
            "active_slots": n,
            "free_now": max(0, n - int(busy.get(fid, 0))),
            "min_rate": float(lo) if lo is not None else None,
            "max_rate": float(hi) if hi is not None else None,
        }
    return stats


@facility_bp.route("/facilities")
@login_required
def list_facilities():
    """Directory of approved facilities + management view for operators."""
    q = (request.args.get("q") or "").strip()[:80]
    area = (request.args.get("area") or "").strip()[:80]
    vehicle = (request.args.get("vehicle") or "").strip().upper()

    query = Facility.query.filter_by(status=FacilityStatus.APPROVED)
    if q:
        like_q = f"%{q}%"
        query = query.filter(Facility.name.ilike(like_q) | Facility.address.ilike(like_q))
    if area:
        query = query.filter(Facility.area.ilike(f"%{area}%"))
    if vehicle in (VehicleType.TWO_WHEELER, VehicleType.FOUR_WHEELER):
        query = (
            query.join(Slot)
            .filter(Slot.vehicle_type_allowed.in_((vehicle, VehicleType.ALL)), Slot.status == SlotStatus.ACTIVE)
            .distinct()
        )

    facilities = query.order_by(Facility.name.asc()).all()

    managed_facilities: list[Facility] = []
    ids = managed_facility_ids(current_user)
    if ids is None:
        managed_facilities = Facility.query.order_by(Facility.created_at.desc()).all()
    elif ids:
        managed_facilities = Facility.query.filter(Facility.id.in_(ids)).order_by(Facility.name.asc()).all()

    stats = _facility_stats(facilities)
    return render_template(
        "facilities.html",
        facilities=facilities,
        stats=stats,
        managed_facilities=managed_facilities,
        platform_facilities=managed_facilities if current_user.is_platform_admin else [],
        filters={"q": q, "area": area, "vehicle": vehicle},
    )


# --------------------------------------------------------------------------- #
# Onboarding & approval
# --------------------------------------------------------------------------- #
@facility_bp.route("/facilities/register", methods=["GET", "POST"])
@login_required
def register_facility():
    """Onboard a parking facility (operators: auto-approved; customers: pending review)."""
    if not (current_user.is_platform_admin or current_user.is_facility_admin or current_user.is_customer):
        abort(403)

    if request.method == "GET":
        return render_template("facility_register.html", form={"open_time": "00:00", "close_time": "23:59"}, errors={})

    f = request.form
    form = {
        "name": re.sub(r"\s+", " ", (f.get("name") or "").strip()),
        "area": re.sub(r"\s+", " ", (f.get("area") or "").strip()),
        "address": re.sub(r"\s+", " ", (f.get("address") or "").strip()),
        "open_time": (f.get("open_time") or "00:00").strip(),
        "close_time": (f.get("close_time") or "23:59").strip(),
        "lat": (f.get("lat") or "").strip(),
        "lng": (f.get("lng") or "").strip(),
    }
    errors: dict[str, str] = {}

    if not 3 <= len(form["name"]) <= 120:
        errors["name"] = "Facility name must be 3–120 characters."
    if not 2 <= len(form["area"]) <= 80:
        errors["area"] = "Area / locality must be 2–80 characters."
    if not 5 <= len(form["address"]) <= 255:
        errors["address"] = "Enter the full address (5–255 characters)."
    for key, label in (("open_time", "Opening"), ("close_time", "Closing")):
        if not TIME_RE.match(form[key]):
            errors[key] = f"{label} time must be HH:MM (24-hour)."

    lat = lng = None
    if form["lat"] or form["lng"]:
        try:
            lat, lng = float(form["lat"]), float(form["lng"])
            if not (-90 <= lat <= 90):
                errors["lat"] = "Latitude must be between -90 and 90."
            if not (-180 <= lng <= 180):
                errors["lng"] = "Longitude must be between -180 and 180."
        except ValueError:
            errors["lat"] = "Enter both latitude and longitude as decimal numbers, or leave both blank."

    if not errors and Facility.query.filter(
        func.lower(Facility.name) == form["name"].lower(), func.lower(Facility.area) == form["area"].lower()
    ).first():
        errors["name"] = "A facility with this name already exists in this area."

    if errors:
        return render_template("facility_register.html", form=form, errors=errors), 400

    is_operator = current_user.is_platform_admin or current_user.is_facility_admin
    try:
        fac = Facility(
            name=form["name"],
            area=form["area"],
            address=form["address"],
            open_time=form["open_time"],
            close_time=form["close_time"],
            lat=lat,
            lng=lng,
            status=FacilityStatus.APPROVED if is_operator else FacilityStatus.PENDING,
            owner_id=current_user.id,
        )
        db.session.add(fac)
        db.session.flush()
        db.session.add(FacilitySetting(facility_id=fac.id))

        if current_user.is_customer:
            current_user.role = Role.FACILITY_ADMIN
        if not current_user.is_platform_admin and not current_user.facility_id:
            current_user.facility_id = fac.id
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        errors["name"] = "That facility could not be saved (duplicate entry)."
        return render_template("facility_register.html", form=form, errors=errors), 409

    msg = (
        f"Facility '{fac.name}' is live. Add floors, gates and slots below."
        if fac.status == FacilityStatus.APPROVED
        else f"Facility '{fac.name}' submitted for approval. You can configure it while it is reviewed."
    )
    flash(msg, "success")
    return redirect(url_for("facility.manage_slots", facility_id=fac.id))


@facility_bp.route("/facilities/<int:facility_id>/approve", methods=["POST"])
@login_required
def approve_facility(facility_id: int):
    if not current_user.is_platform_admin:
        abort(403)
    fac = db.session.get(Facility, facility_id)
    if not fac:
        abort(404)

    action = (request.form.get("action") or "").upper()
    admin_email = (request.form.get("admin_email") or "").strip().lower()
    status_map = {
        "APPROVE": FacilityStatus.APPROVED,
        "SUSPEND": FacilityStatus.SUSPENDED,
        "REJECT": FacilityStatus.REJECTED,
    }
    if action not in status_map:
        flash("Unknown action.", "danger")
        return redirect(url_for("facility.list_facilities"))

    if admin_email:
        target = User.query.filter_by(email=admin_email).first()
        if not target:
            flash(f"No user found with email '{admin_email}'. Status was not changed.", "danger")
            return redirect(url_for("facility.list_facilities"))
        if target.is_platform_admin:
            flash("Platform admins cannot be reassigned as facility admins.", "danger")
            return redirect(url_for("facility.list_facilities"))
        target.role = Role.FACILITY_ADMIN
        target.facility_id = fac.id
        fac.owner_id = target.id

    fac.status = status_map[action]
    db.session.commit()
    flash(f"Facility '{fac.name}' is now {fac.status}.", "success")
    return redirect(url_for("facility.list_facilities"))


# --------------------------------------------------------------------------- #
# Facility console: floors, zones, gates, slots, policies, history, revenue
# --------------------------------------------------------------------------- #
def _to_int(raw, default=None):
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


@facility_bp.route("/facilities/<int:facility_id>/manage", methods=["GET", "POST"])
@login_required
def manage_slots(facility_id: int):
    fac = db.session.get(Facility, facility_id)
    if not fac:
        abort(404)
    if not _can_manage_facility(fac):
        flash("You do not have administrative permissions for this facility.", "danger")
        return redirect(url_for("facility.list_facilities"))

    if not fac.settings:
        fac.settings = FacilitySetting(facility_id=fac.id)
        db.session.commit()

    if request.method == "POST":
        try:
            _handle_console_post(fac, request.form)
        except IntegrityError:
            db.session.rollback()
            flash("That entry conflicts with an existing record (duplicate floor, zone, gate or slot label).", "danger")
        except Exception:  # noqa: BLE001
            db.session.rollback()
            current_app.logger.exception("Facility console action failed")
            flash("Something went wrong while saving. Nothing was changed.", "danger")
        return redirect(url_for("facility.manage_slots", facility_id=fac.id, **_keep_filters()))

    expire_stale_holds(facility_id=fac.id)
    status_filter = (request.args.get("status") or "").upper()
    if status_filter not in BOOKING_STATUSES:
        status_filter = ""

    hist_q = Booking.query.filter_by(facility_id=fac.id)
    if status_filter:
        hist_q = hist_q.filter(Booking.status == status_filter)
    facility_bookings = hist_q.order_by(Booking.created_at.desc()).limit(50).all()

    return render_template(
        "admin_slots.html",
        facility=fac,
        floors=Floor.query.filter_by(facility_id=fac.id).order_by(Floor.floor_no.asc()).all(),
        zones=Zone.query.filter_by(facility_id=fac.id).all(),
        gates=Gate.query.filter_by(facility_id=fac.id).all(),
        slots=Slot.query.filter_by(facility_id=fac.id).order_by(Slot.label.asc()).all(),
        vehicle_types=VehicleType.ALL_TYPES,
        slot_statuses=SlotStatus.ALL_STATUSES,
        settings=fac.settings,
        policy=fac.settings.get_refund_policy(),
        revenue=get_revenue_summary(facility_id=fac.id),
        daily_revenue=daily_revenue(fac.id),
        facility_bookings=facility_bookings,
        booking_statuses=BOOKING_STATUSES,
        status_filter=status_filter,
    )


def _keep_filters() -> dict:
    s = (request.args.get("status") or "").upper()
    return {"status": s} if s in BOOKING_STATUSES else {}


def _handle_console_post(fac: Facility, form) -> None:
    form_type = form.get("form_type")

    if form_type == "add_floor":
        floor_no = _to_int(form.get("floor_no"))
        name = (form.get("floor_name") or "").strip()
        if floor_no is None or not -10 <= floor_no <= 100:
            flash("Floor number must be between -10 and 100.", "danger")
        elif not 1 <= len(name) <= 60:
            flash("Floor name is required (max 60 characters).", "danger")
        elif Floor.query.filter_by(facility_id=fac.id, floor_no=floor_no).first():
            flash(f"Floor {floor_no} already exists.", "danger")
        else:
            db.session.add(Floor(facility_id=fac.id, floor_no=floor_no, name=name))
            db.session.commit()
            flash(f"Floor '{name}' added.", "success")

    elif form_type == "add_zone":
        floor = db.session.get(Floor, _to_int(form.get("floor_id"), 0))
        zone_name = (form.get("zone_name") or "").strip()
        if not floor or floor.facility_id != fac.id:
            flash("Select a valid floor.", "danger")
        elif not 1 <= len(zone_name) <= 60:
            flash("Zone name is required (max 60 characters).", "danger")
        elif Zone.query.filter(
            Zone.facility_id == fac.id, Zone.floor_id == floor.id, func.lower(Zone.zone_name) == zone_name.lower()
        ).first():
            flash(f"Zone '{zone_name}' already exists on that floor.", "danger")
        else:
            db.session.add(Zone(facility_id=fac.id, floor_id=floor.id, zone_name=zone_name))
            db.session.commit()
            flash(f"Zone '{zone_name}' created.", "success")

    elif form_type == "add_gate":
        gate_name = (form.get("gate_name") or "").strip()
        gate_type = (form.get("gate_type") or "ENTRY").upper()
        if not 1 <= len(gate_name) <= 60 or gate_type not in ("ENTRY", "EXIT"):
            flash("Enter a gate name (max 60 characters) and a valid type.", "danger")
        elif Gate.query.filter(Gate.facility_id == fac.id, func.lower(Gate.name) == gate_name.lower()).first():
            flash(f"A gate named '{gate_name}' already exists.", "danger")
        else:
            db.session.add(Gate(facility_id=fac.id, name=gate_name, gate_type=gate_type))
            db.session.commit()
            flash(f"{gate_type} gate '{gate_name}' added.", "success")

    elif form_type == "add_slot":
        zone = db.session.get(Zone, _to_int(form.get("zone_id"), 0))
        label = (form.get("label") or "").strip().upper()
        vt = (form.get("vehicle_type_allowed") or VehicleType.FOUR_WHEELER).upper()
        try:
            rate = float(form.get("base_rate_per_hour") or 0)
            distance_m = float(form.get("gate_distance_m") or 20)
        except ValueError:
            flash("Rate and distance must be numbers.", "danger")
            return
        gate_id = _to_int(form.get("nearest_gate_id"))

        if not zone or zone.facility_id != fac.id:
            flash("Please select a valid zone.", "danger")
        elif not SLOT_LABEL_RE.match(label):
            flash("Slot label: 1–25 characters, letters/numbers/-/_ only (e.g. A-01).", "danger")
        elif vt not in VehicleType.ALL_TYPES:
            flash("Invalid vehicle type.", "danger")
        elif not 0 <= rate <= 5000:
            flash("Hourly rate must be between ₹0 and ₹5000.", "danger")
        elif not 0 <= distance_m <= 1000:
            flash("Gate distance must be between 0 and 1000 metres.", "danger")
        elif Slot.query.filter_by(facility_id=fac.id, label=label).first():
            flash(f"Slot '{label}' already exists in this facility.", "danger")
        else:
            slot = Slot(
                facility_id=fac.id,
                zone_id=zone.id,
                label=label,
                vehicle_type_allowed=vt,
                base_rate_per_hour=rate,
                status=SlotStatus.ACTIVE,
            )
            db.session.add(slot)
            db.session.flush()
            if gate_id:
                gate = db.session.get(Gate, gate_id)
                if gate and gate.facility_id == fac.id and gate.gate_type == "ENTRY":
                    db.session.add(SlotGateDistance(slot_id=slot.id, gate_id=gate.id, distance_m=distance_m))
            db.session.commit()
            flash(f"Slot '{label}' created.", "success")

    elif form_type == "update_slot_status":
        slot = db.session.get(Slot, _to_int(form.get("slot_id"), 0))
        new_status = (form.get("status") or "").upper()
        if not slot or slot.facility_id != fac.id or new_status not in SlotStatus.ALL_STATUSES:
            flash("Invalid slot or status.", "danger")
            return
        slot.status = new_status
        db.session.commit()
        flash(f"Slot {slot.label} set to {new_status}.", "success")
        if new_status != SlotStatus.ACTIVE:
            pending = Booking.query.filter(
                Booking.slot_id == slot.id,
                Booking.status.in_(BookingStatus.BLOCKING_STATUSES),
                Booking.end_time > utc_now(),
            ).count()
            if pending:
                flash(
                    f"Note: {pending} existing reservation(s) on {slot.label} are unchanged. "
                    "New bookings are blocked; contact those customers or reassign them.",
                    "info",
                )

    elif form_type == "delete_slot":
        slot = db.session.get(Slot, _to_int(form.get("slot_id"), 0))
        if not slot or slot.facility_id != fac.id:
            flash("Slot not found.", "danger")
            return
        total = Booking.query.filter_by(slot_id=slot.id).count()
        if total:
            flash(
                f"Slot {slot.label} has {total} booking record(s) and is kept for history and revenue reports. "
                "Set it to BLOCKED or INACTIVE instead.",
                "danger",
            )
            return
        label = slot.label
        SlotGateDistance.query.filter_by(slot_id=slot.id).delete()
        db.session.delete(slot)
        db.session.commit()
        flash(f"Slot '{label}' permanently deleted.", "success")

    elif form_type == "update_settings":
        try:
            grace = int(form.get("grace_minutes", 15))
            hold = int(form.get("hold_minutes", 10))
            ov_grace = int(form.get("overstay_grace_minutes", 10))
            mult = float(form.get("overstay_rate_multiplier", 1.5))
            r24 = int(form.get("refund_24h", 100))
            r2 = int(form.get("refund_2_to_24h", form.get("refund_2_to_24", 50)))
            r0 = int(form.get("refund_under_2h", 0))
        except ValueError:
            flash("All policy fields must be numbers.", "danger")
            return
        if not (0 <= grace <= 1440 and 1 <= hold <= 1440 and 0 <= ov_grace <= 1440):
            flash("Grace and hold times must be 0–1440 minutes (hold at least 1).", "danger")
        elif not 1.0 <= mult <= 10.0:
            flash("Overstay multiplier must be between 1.0 and 10.", "danger")
        elif not all(0 <= p <= 100 for p in (r24, r2, r0)):
            flash("Refund percentages must be between 0 and 100.", "danger")
        elif not r24 >= r2 >= r0:
            flash("Refunds should not increase closer to the start time (≥24h ≥ 2–24h ≥ <2h).", "danger")
        else:
            s = fac.settings
            s.grace_minutes, s.hold_minutes, s.overstay_grace_minutes = grace, hold, ov_grace
            s.overstay_rate_multiplier = mult
            s.refund_policy_json = json.dumps(
                {"hours_24_plus": r24, "hours_2_to_24": r2, "under_2_hours": r0, "no_show": 0}
            )
            db.session.commit()
            flash("Facility policy saved.", "success")
    else:
        flash("Unknown action.", "danger")


# --------------------------------------------------------------------------- #
# Vehicles
# --------------------------------------------------------------------------- #
@facility_bp.route("/vehicles", methods=["GET", "POST"])
@login_required
def manage_vehicles():
    """Register / verify number plates. Operators can register on behalf of a customer."""
    is_admin = bool(current_user.is_any_admin or current_user.is_staff_member)

    if request.method == "POST":
        if request.form.get("action", "add") == "delete":
            v = db.session.get(Vehicle, _to_int(request.form.get("vehicle_id"), 0))
            if v and (v.owner_id == current_user.id or is_admin):
                has_active = Booking.query.filter(
                    Booking.vehicle_id == v.id, Booking.status.in_(BookingStatus.BLOCKING_STATUSES)
                ).count()
                if has_active:
                    flash("Cannot remove a vehicle with active or upcoming bookings.", "danger")
                elif Booking.query.filter_by(vehicle_id=v.id).count():
                    flash("This vehicle has booking history and is kept for records.", "danger")
                else:
                    plate = v.reg_no
                    db.session.delete(v)
                    db.session.commit()
                    flash(f"Vehicle {plate} removed.", "info")
            else:
                flash("Vehicle not found.", "danger")
            return redirect(url_for("facility.manage_vehicles"))

        reg_no = normalize_reg_no(request.form.get("reg_no") or "")
        vehicle_type = (request.form.get("vehicle_type") or "").upper()
        model_name = re.sub(r"\s+", " ", (request.form.get("model_name") or "").strip())
        color = re.sub(r"\s+", " ", (request.form.get("color") or "").strip())
        customer_email = (request.form.get("customer_email") or "").strip().lower()

        owner = current_user
        if is_admin and customer_email:
            owner = User.query.filter_by(email=customer_email, role=Role.CUSTOMER, is_active=True).first()
            if not owner:
                flash(f"No active customer account found for '{customer_email}'.", "danger")
                return redirect(url_for("facility.manage_vehicles"))

        if not is_valid_reg_no(reg_no):
            flash("Invalid plate format. Use the RTO format, e.g. MH12AB1234 or DL01C9999.", "danger")
        elif vehicle_type not in (VehicleType.TWO_WHEELER, VehicleType.FOUR_WHEELER):
            flash("Please select Two-Wheeler or Four-Wheeler.", "danger")
        elif len(model_name) > 60 or len(color) > 30:
            flash("Model (max 60) or colour (max 30) is too long.", "danger")
        elif Vehicle.query.filter_by(reg_no=reg_no).first():
            flash(f"Plate {reg_no} is already registered in SpotIQ.", "danger")
        else:
            try:
                vehicle = Vehicle(
                    owner_id=owner.id,
                    reg_no=reg_no,
                    vehicle_type=vehicle_type,
                    model_name=model_name or None,
                    color=color or None,
                    is_verified=True,
                    verified_by_id=current_user.id,
                    verified_at=datetime.now(timezone.utc),
                )
                db.session.add(vehicle)
                db.session.commit()
                flash(f"Plate {vehicle.formatted_reg_no} verified and linked to {owner.name}.", "success")
            except IntegrityError:
                db.session.rollback()
                flash(f"Plate {reg_no} is already registered in SpotIQ.", "danger")
        return redirect(url_for("facility.manage_vehicles"))

    if is_admin:
        vehicles = Vehicle.query.order_by(Vehicle.created_at.desc()).limit(50).all()
        customers = User.query.filter_by(role=Role.CUSTOMER, is_active=True).order_by(User.name.asc()).all()
    else:
        vehicles = Vehicle.query.filter_by(owner_id=current_user.id).order_by(Vehicle.created_at.desc()).all()
        customers = []
    return render_template("vehicles.html", vehicles=vehicles, is_admin=is_admin, customers=customers)

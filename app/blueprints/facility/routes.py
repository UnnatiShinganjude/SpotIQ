
import json
from flask import Blueprint, render_template, request, redirect, url_for, flash, abort, g
from flask_login import login_required, current_user
from sqlalchemy.exc import IntegrityError
from app import db
from app.models.user import User, Role
from app.models.facility import (
    Facility,
    FacilitySetting,
    Gate,
    FacilityStatus,
    DEFAULT_REFUND_POLICY,
)
from app.models.slot import Floor, Zone, Slot, SlotGateDistance, VehicleType, SlotStatus
from app.models.vehicle import Vehicle, normalize_reg_no, is_valid_reg_no
from app.blueprints.auth import role_required, facility_scoped

facility_bp = Blueprint("facility", __name__)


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


@facility_bp.route("/facilities", methods=["GET"])
@login_required
def list_facilities():
    q = (request.args.get("q") or "").strip().lower()
    area = (request.args.get("area") or "").strip().lower()
    vehicle_type = (request.args.get("vehicle") or "").strip().upper()

    query = Facility.query.filter_by(status=FacilityStatus.APPROVED)
    if q:
        query = query.filter(
            db.or_(
                Facility.name.ilike(f"%{q}%"),
                Facility.address.ilike(f"%{q}%"),
                Facility.area.ilike(f"%{q}%"),
            )
        )
    if area:
        query = query.filter(Facility.area.ilike(f"%{area}%"))

    facilities = query.order_by(Facility.name.asc()).all()

    if vehicle_type in (VehicleType.TWO_WHEELER, VehicleType.FOUR_WHEELER):
        filtered = []
        for fac in facilities:
            compatible = any(
                s.status == SlotStatus.ACTIVE
                and s.vehicle_type_allowed in (vehicle_type, VehicleType.ALL)
                for s in fac.slots
            )
            if compatible:
                filtered.append(fac)
        facilities = filtered

    platform_facilities = []
    if current_user.role == Role.PLATFORM_ADMIN:
        platform_facilities = Facility.query.order_by(Facility.created_at.desc()).all()

    return render_template(
        "facilities.html",
        facilities=facilities,
        platform_facilities=platform_facilities,
        filters={"q": q, "area": area, "vehicle": vehicle_type},
    )


@facility_bp.route("/facilities/register", methods=["GET", "POST"])
@login_required
def register_facility():
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        address = (request.form.get("address") or "").strip()
        area = (request.form.get("area") or "").strip()
        open_time = (request.form.get("open_time") or "00:00").strip()
        close_time = (request.form.get("close_time") or "23:59").strip()
        lat = _parse_float(request.form.get("lat"))
        lng = _parse_float(request.form.get("lng"))

        if not name or not address or not area:
            flash("Facility name, address, and area are required.", "danger")
            return render_template("facility_register.html"), 400

        facility = Facility(
            name=name,
            address=address,
            area=area,
            lat=lat,
            lng=lng,
            open_time=open_time,
            close_time=close_time,
            status=FacilityStatus.PENDING,
            owner_id=current_user.id,
        )
        db.session.add(facility)
        db.session.flush()

        settings = FacilitySetting(facility_id=facility.id)
        db.session.add(settings)
        db.session.commit()

        flash("Facility submitted for platform admin approval.", "success")
        return redirect(url_for("facility.list_facilities"))

    return render_template("facility_register.html")


@facility_bp.route("/platform/facilities/<int:facility_id>/approve", methods=["POST"])
@role_required(Role.PLATFORM_ADMIN)
def approve_facility(facility_id: int):
    facility = db.session.get(Facility, facility_id)
    if not facility:
        abort(404)

    action = (request.form.get("action") or "APPROVE").strip().upper()
    admin_email = (request.form.get("admin_email") or "").strip().lower()

    if action == "APPROVE":
        facility.status = FacilityStatus.APPROVED
        if admin_email:
            target_user = User.query.filter_by(email=admin_email).first()
            if not target_user:
                flash(f"No user found with email {admin_email}.", "warning")
            else:
                target_user.role = Role.FACILITY_ADMIN
                target_user.facility_id = facility.id
        flash(f"Facility '{facility.name}' is now APPROVED.", "success")
    elif action == "SUSPEND":
        facility.status = FacilityStatus.SUSPENDED
        flash(f"Facility '{facility.name}' has been SUSPENDED.", "warning")
    elif action == "REJECT":
        facility.status = FacilityStatus.REJECTED
        flash(f"Facility '{facility.name}' has been REJECTED.", "info")
    else:
        abort(400)

    db.session.commit()
    return redirect(url_for("facility.list_facilities"))


@facility_bp.route("/admin/slots", methods=["GET", "POST"])
@facility_scoped
def admin_slots():
    # Reject explicit cross-facility attempts if tampered in form/query
    requested_fac_id = _parse_int(request.form.get("facility_id") or request.args.get("facility_id"))
    if (
        requested_fac_id is not None
        and g.scoped_facility_id is not None
        and requested_fac_id != g.scoped_facility_id
    ):
        abort(403)

    target_facility_id = g.scoped_facility_id
    if target_facility_id is None:
        # Platform admin viewing a facility
        target_facility_id = requested_fac_id
        if not target_facility_id:
            first_fac = Facility.query.first()
            if not first_fac:
                flash("No facilities exist yet.", "info")
                return redirect(url_for("facility.list_facilities"))
            target_facility_id = first_fac.id

    facility = db.session.get(Facility, target_facility_id)
    if not facility:
        abort(404)

    if current_user.role != Role.PLATFORM_ADMIN and facility.id != current_user.facility_id:
        abort(403)

    settings = facility.settings
    if not settings:
        settings = FacilitySetting(facility_id=facility.id)
        db.session.add(settings)
        db.session.commit()

    if request.method == "POST":
        form_type = request.form.get("form_type")

        if form_type == "update_settings":
            settings.grace_minutes = _parse_int(request.form.get("grace_minutes"), settings.grace_minutes)
            settings.hold_minutes = _parse_int(request.form.get("hold_minutes"), settings.hold_minutes)
            settings.overstay_grace_minutes = _parse_int(
                request.form.get("overstay_grace_minutes"), settings.overstay_grace_minutes
            )
            settings.overstay_rate_multiplier = _parse_float(
                request.form.get("overstay_rate_multiplier"), settings.overstay_rate_multiplier
            )
            policy = settings.get_refund_policy()
            policy["hours_24_plus"] = _parse_int(
                request.form.get("refund_24h"), policy["hours_24_plus"]
            )
            policy["hours_2_to_24"] = _parse_int(
                request.form.get("refund_2_to_24h"), policy["hours_2_to_24h"]
            )
            policy["under_2_hours"] = _parse_int(
                request.form.get("refund_under_2h"), policy["under_2_hours"]
            )
            settings.refund_policy_json = json.dumps(policy)
            db.session.commit()
            flash("Facility policy settings updated.", "success")

        elif form_type == "add_floor":
            floor_no = _parse_int(request.form.get("floor_no"))
            name = (request.form.get("floor_name") or "").strip()
            if floor_no is None or not name:
                flash("Valid floor number and name are required.", "danger")
            else:
                floor = Floor(facility_id=facility.id, floor_no=floor_no, name=name)
                db.session.add(floor)
                try:
                    db.session.commit()
                    flash(f"Floor '{name}' added.", "success")
                except IntegrityError:
                    db.session.rollback()
                    flash("A floor with that number already exists in this facility.", "danger")

        elif form_type == "add_zone":
            floor_id = _parse_int(request.form.get("floor_id"))
            zone_name = (request.form.get("zone_name") or "").strip()
            floor = db.session.get(Floor, floor_id) if floor_id else None
            if not floor or floor.facility_id != facility.id:
                abort(403)
            if not zone_name:
                flash("Zone name is required.", "danger")
            else:
                zone = Zone(facility_id=facility.id, floor_id=floor.id, zone_name=zone_name)
                db.session.add(zone)
                try:
                    db.session.commit()
                    flash(f"Zone '{zone_name}' added.", "success")
                except IntegrityError:
                    db.session.rollback()
                    flash("Zone already exists on that floor.", "danger")

        elif form_type == "add_gate":
            name = (request.form.get("gate_name") or "").strip()
            gate_type = (request.form.get("gate_type") or "ENTRY").strip().upper()
            x = _parse_float(request.form.get("gate_x"), 0.0)
            y = _parse_float(request.form.get("gate_y"), 0.0)
            if gate_type not in ("ENTRY", "EXIT"):
                gate_type = "ENTRY"
            if not name:
                flash("Gate name is required.", "danger")
            else:
                db.session.add(
                    Gate(facility_id=facility.id, name=name, gate_type=gate_type, x=x, y=y)
                )
                db.session.commit()
                flash(f"Gate '{name}' ({gate_type}) added.", "success")

        elif form_type == "add_slot":
            zone_id = _parse_int(request.form.get("zone_id"))
            label = (request.form.get("label") or "").strip().upper()
            vehicle_type_allowed = (
                request.form.get("vehicle_type_allowed") or VehicleType.FOUR_WHEELER
            ).strip().upper()
            base_rate = _parse_float(request.form.get("base_rate_per_hour"), 30.0)
            distance_m = _parse_float(request.form.get("default_distance_m"), 25.0)

            zone = db.session.get(Zone, zone_id) if zone_id else None
            if not zone or zone.facility_id != facility.id:
                abort(403)
            if not label:
                flash("Slot label is required.", "danger")
            elif vehicle_type_allowed not in VehicleType.ALL_TYPES:
                flash("Invalid vehicle compatibility type.", "danger")
            else:
                slot = Slot(
                    facility_id=facility.id,
                    zone_id=zone.id,
                    label=label,
                    vehicle_type_allowed=vehicle_type_allowed,
                    status=SlotStatus.ACTIVE,
                    base_rate_per_hour=base_rate,
                )
                db.session.add(slot)
                try:
                    db.session.flush()
                    for gate in facility.gates:
                        db.session.add(
                            SlotGateDistance(
                                slot_id=slot.id, gate_id=gate.id, distance_m=distance_m
                            )
                        )
                    db.session.commit()
                    flash(f"Slot '{label}' created.", "success")
                except IntegrityError:
                    db.session.rollback()
                    flash(f"Slot label '{label}' already exists in this facility.", "danger")

        elif form_type == "update_slot_status":
            slot_id = _parse_int(request.form.get("slot_id"))
            new_status = (request.form.get("status") or "").strip().upper()
            slot = db.session.get(Slot, slot_id) if slot_id else None
            if not slot:
                abort(404)
            if slot.facility_id != facility.id:
                abort(403)
            if new_status not in SlotStatus.ALL_STATUSES:
                flash("Invalid slot status.", "danger")
            else:
                slot.status = new_status
                db.session.commit()
                flash(f"Slot '{slot.label}' status set to {new_status}.", "success")

        return redirect(url_for("facility.admin_slots"))

    floors = Floor.query.filter_by(facility_id=facility.id).order_by(Floor.floor_no.asc()).all()
    zones = Zone.query.filter_by(facility_id=facility.id).order_by(Zone.zone_name.asc()).all()
    gates = Gate.query.filter_by(facility_id=facility.id).order_by(Gate.id.asc()).all()
    slots = Slot.query.filter_by(facility_id=facility.id).order_by(Slot.label.asc()).all()

    return render_template(
        "admin_slots.html",
        facility=facility,
        settings=settings,
        policy=settings.get_refund_policy(),
        floors=floors,
        zones=zones,
        gates=gates,
        slots=slots,
        vehicle_types=VehicleType.ALL_TYPES,
        slot_statuses=SlotStatus.ALL_STATUSES,
    )


@facility_bp.route("/vehicles", methods=["GET", "POST"])
@login_required
def manage_vehicles():
    if request.method == "POST":
        raw_reg = request.form.get("reg_no") or ""
        reg_no = normalize_reg_no(raw_reg)
        vehicle_type = (request.form.get("vehicle_type") or "").strip().upper()
        model_name = (request.form.get("model_name") or "").strip()
        color = (request.form.get("color") or "").strip()

        if vehicle_type not in (VehicleType.TWO_WHEELER, VehicleType.FOUR_WHEELER):
            flash("Please select a valid vehicle type.", "danger")
            return render_template("vehicles.html", vehicles=current_user.vehicles), 400

        if not is_valid_reg_no(reg_no):
            flash(
                "Enter a valid registration number (for example: MH12AB1234).",
                "danger",
            )
            return render_template("vehicles.html", vehicles=current_user.vehicles), 400

        if Vehicle.query.filter_by(reg_no=reg_no).first():
            flash("This vehicle registration number is already registered.", "danger")
            return render_template("vehicles.html", vehicles=current_user.vehicles), 400

        vehicle = Vehicle(
            owner_id=current_user.id,
            reg_no=reg_no,
            vehicle_type=vehicle_type,
            model_name=model_name or None,
            color=color or None,
        )
        db.session.add(vehicle)
        db.session.commit()

        flash(f"Vehicle {reg_no} registered successfully.", "success")
        return redirect(url_for("facility.manage_vehicles"))

    vehicles = Vehicle.query.filter_by(owner_id=current_user.id).order_by(Vehicle.id.desc()).all()
    return render_template("vehicles.html", vehicles=vehicles)
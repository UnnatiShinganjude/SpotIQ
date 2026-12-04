
import math
from datetime import datetime, timedelta, timezone
from app import db
from app.models.facility import Facility, FacilitySetting, Gate, FacilityStatus
from app.models.slot import Floor, Slot, SlotGateDistance, VehicleType, SlotStatus
from app.models.vehicle import Vehicle
from app.models.booking import Booking, BookingStatus


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def ensure_aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def expire_stale_holds(facility_id: int | None = None, now: datetime | None = None) -> int:
    current = ensure_aware(now or utc_now())
    query = Booking.query.filter(
        Booking.status == BookingStatus.PENDING_PAYMENT,
        Booking.hold_expires_at.isnot(None),
        Booking.hold_expires_at <= current,
    )
    if facility_id is not None:
        query = query.filter(Booking.facility_id == facility_id)

    stale_bookings = query.all()
    for b in stale_bookings:
        b.status = BookingStatus.EXPIRED

    if stale_bookings:
        db.session.commit()
    return len(stale_bookings)


def is_slot_available(
    slot_id: int,
    start_time: datetime,
    end_time: datetime,
    exclude_booking_id: int | None = None,
) -> bool:
    start_utc = ensure_aware(start_time)
    end_utc = ensure_aware(end_time)
    if end_utc <= start_utc:
        return False

    slot = db.session.get(Slot, slot_id)
    if not slot or slot.status != SlotStatus.ACTIVE:
        return False

    query = Booking.query.filter(
        Booking.slot_id == slot_id,
        Booking.status.in_(BookingStatus.BLOCKING_STATUSES),
        Booking.start_time < end_utc,
        Booking.end_time > start_utc,
    )
    if exclude_booking_id is not None:
        query = query.filter(Booking.id != exclude_booking_id)

    return db.session.scalar(query.exists()) is False


def _slot_distance_to_gate(slot: Slot, gate_id: int | None) -> float:
    if gate_id is not None:
        sgd = SlotGateDistance.query.filter_by(slot_id=slot.id, gate_id=gate_id).first()
        if sgd is not None:
            return float(sgd.distance_m)
    if slot.gate_distances:
        return min(float(d.distance_m) for d in slot.gate_distances)
    return 50.0


def score_slot(
    slot: Slot,
    gate_id: int | None = None,
    weights: dict[str, float] | None = None,
) -> tuple[float, dict[str, float]]:
    w = {
        "distance": 0.45,
        "floor": 0.25,
        "price": 0.30,
        **(weights or {}),
    }

    dist_m = _slot_distance_to_gate(slot, gate_id)
    floor_no = abs(float(slot.zone.floor.floor_no)) if (slot.zone and slot.zone.floor) else 1.0
    rate = float(slot.base_rate_per_hour)

    # Lower distance, lower floor number, and lower rate produce higher scores (0..100 scale)
    dist_score = max(0.0, 100.0 - min(dist_m, 200.0) * 0.5)
    floor_score = max(0.0, 100.0 - min(floor_no, 10.0) * 10.0)
    price_score = max(0.0, 100.0 - min(rate, 200.0) * 0.5)

    total_score = round(
        w["distance"] * dist_score + w["floor"] * floor_score + w["price"] * price_score,
        2,
    )
    breakdown = {
        "distance_m": dist_m,
        "floor_no": floor_no,
        "base_rate_per_hour": rate,
        "distance_score": round(dist_score, 2),
        "floor_score": round(floor_score, 2),
        "price_score": round(price_score, 2),
    }
    return total_score, breakdown


def get_available_slots(
    facility_id: int,
    vehicle_type: str,
    start_time: datetime,
    end_time: datetime,
    gate_id: int | None = None,
    weights: dict[str, float] | None = None,
) -> list[dict]:
    expire_stale_holds(facility_id=facility_id)

    start_utc = ensure_aware(start_time)
    end_utc = ensure_aware(end_time)
    if end_utc <= start_utc:
        return []

    duration_hours = max(1.0, math.ceil((end_utc - start_utc).total_seconds() / 3600.0))

    candidate_slots = Slot.query.filter(
        Slot.facility_id == facility_id,
        Slot.status == SlotStatus.ACTIVE,
        Slot.vehicle_type_allowed.in_((vehicle_type, VehicleType.ALL)),
    ).all()

    results = []
    for slot in candidate_slots:
        if not is_slot_available(slot.id, start_utc, end_utc):
            continue
        score, breakdown = score_slot(slot, gate_id=gate_id, weights=weights)
        estimated_amount = round(float(slot.base_rate_per_hour) * duration_hours, 2)
        results.append(
            {
                "slot": slot,
                "score": score,
                "estimated_amount": estimated_amount,
                "duration_hours": int(duration_hours),
                "breakdown": breakdown,
            }
        )

    results.sort(key=lambda item: (-item["score"], item["slot"].label))
    return results


def create_booking_hold(
    user_id: int,
    facility_id: int,
    slot_id: int,
    vehicle_id: int,
    start_time: datetime,
    end_time: datetime,
    gate_id: int | None = None,
) -> tuple[Booking | None, str | None]:
    expire_stale_holds(facility_id=facility_id)

    start_utc = ensure_aware(start_time)
    end_utc = ensure_aware(end_time)
    if end_utc <= start_utc:
        return None, "End time must be after start time."

    facility = db.session.get(Facility, facility_id)
    if not facility or facility.status != FacilityStatus.APPROVED:
        return None, "Selected facility is not approved for bookings."

    vehicle = db.session.get(Vehicle, vehicle_id)
    if not vehicle or vehicle.owner_id != user_id:
        return None, "Invalid vehicle selection."

    slot = db.session.get(Slot, slot_id)
    if not slot or slot.facility_id != facility.id:
        return None, "Invalid parking slot for this facility."

    if slot.status != SlotStatus.ACTIVE:
        return None, f"Slot {slot.label} is currently {slot.status}."

    if slot.vehicle_type_allowed not in (vehicle.vehicle_type, VehicleType.ALL):
        return (
            None,
            f"Slot {slot.label} allows {slot.vehicle_type_allowed}, not {vehicle.vehicle_type}.",
        )

    if not is_slot_available(slot.id, start_utc, end_utc):
        return None, f"Slot {slot.label} is already reserved for the selected time window."

    settings = facility.settings or FacilitySetting(facility_id=facility.id)
    hold_minutes = settings.hold_minutes if settings.hold_minutes else 10
    now = utc_now()
    hold_expires_at = now + timedelta(minutes=hold_minutes)

    duration_hours = max(1.0, math.ceil((end_utc - start_utc).total_seconds() / 3600.0))
    estimated_amount = round(float(slot.base_rate_per_hour) * duration_hours, 2)
    score, _ = score_slot(slot, gate_id=gate_id)

    booking = Booking(
        user_id=user_id,
        facility_id=facility.id,
        slot_id=slot.id,
        vehicle_id=vehicle.id,
        gate_id=gate_id,
        start_time=start_utc,
        end_time=end_utc,
        hold_expires_at=hold_expires_at,
        status=BookingStatus.PENDING_PAYMENT,
        estimated_amount=estimated_amount,
        score=score,
    )
    db.session.add(booking)
    db.session.commit()
    return booking, None
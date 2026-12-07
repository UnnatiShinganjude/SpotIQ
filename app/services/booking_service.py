"""Smart slot scoring, gate-proximity recommendation, and booking lifecycle service."""
import math
from datetime import datetime, timedelta, timezone
from sqlalchemy import func, select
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
    """Automatically release PENDING_PAYMENT holds that have exceeded hold_expires_at."""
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
    """Check if a slot is active and has zero overlapping blocking reservations."""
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

    return db.session.scalar(select(query.exists())) is False


def _slot_distance_to_gate(slot: Slot, gate_id: int | None) -> float:
    """Return distance in meters from the chosen ENTRY gate to the slot."""
    if gate_id is not None:
        sgd = SlotGateDistance.query.filter_by(slot_id=slot.id, gate_id=gate_id).first()
        if sgd is not None:
            return float(sgd.distance_m)
    if slot.gate_distances:
        return min(float(d.distance_m) for d in slot.gate_distances)
    # Fallback heuristic based on floor number if explicit distance wasn't entered
    floor_no = abs(float(slot.zone.floor.floor_no)) if (slot.zone and slot.zone.floor) else 0.0
    return 25.0 + (floor_no * 30.0)


def score_slot(
    slot: Slot,
    gate_id: int | None = None,
    weights: dict[str, float] | None = None,
) -> tuple[float, dict[str, float]]:
    """Score a slot (0..100) prioritizing proximity to the selected entry gate."""
    w = {
        "distance": 0.55,  # Primary driver: distance from selected entry gate
        "floor": 0.25,     # Secondary: ease of access (ground/lower floors)
        "price": 0.20,     # Tertiary: hourly cost efficiency
        **(weights or {}),
    }

    dist_m = _slot_distance_to_gate(slot, gate_id)
    floor_no = abs(float(slot.zone.floor.floor_no)) if (slot.zone and slot.zone.floor) else 0.0
    rate = float(slot.base_rate_per_hour)

    dist_score = max(0.0, 100.0 - min(dist_m, 200.0) * 0.5)
    floor_score = max(0.0, 100.0 - min(floor_no, 10.0) * 10.0)
    price_score = max(0.0, 100.0 - min(rate, 200.0) * 0.5)

    total_score = round(
        w["distance"] * dist_score + w["floor"] * floor_score + w["price"] * price_score,
        1,
    )
    breakdown = {
        "distance_m": round(dist_m, 1),
        "floor_no": int(floor_no),
        "base_rate_per_hour": rate,
        "distance_score": round(dist_score, 1),
        "floor_score": round(floor_score, 1),
        "price_score": round(price_score, 1),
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
    """Return all available slots ranked by gate proximity & composite score."""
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
                "is_recommended": False,
            }
        )

    results.sort(key=lambda item: (-item["score"], item["breakdown"]["distance_m"], item["slot"].label))

    # Flag top 3 slots as "Recommended for your Gate"
    for idx, item in enumerate(results[:3]):
        item["is_recommended"] = True
        item["rank"] = idx + 1

    return results


def create_booking_hold(
    user_id: int,
    facility_id: int,
    slot_id: int,
    vehicle_id: int,
    start_time: datetime,
    end_time: datetime,
    gate_id: int | None = None,
    auto_confirm: bool = False,
) -> tuple[Booking | None, str | None]:
    """Create a booking (either PENDING_PAYMENT hold or instant CONFIRMED for on-time/admin desk)."""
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
        return None, "Selected vehicle does not belong to this customer."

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
    hold_expires_at = None if auto_confirm else (now + timedelta(minutes=hold_minutes))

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
        status=BookingStatus.CONFIRMED if auto_confirm else BookingStatus.PENDING_PAYMENT,
        estimated_amount=estimated_amount,
        score=score,
    )
    db.session.add(booking)
    db.session.commit()
    return booking, None


def get_revenue_summary(facility_id: int | None = None) -> dict:
    """Compute collected revenue for Today and the Last 7 Days (Week)."""
    now = utc_now()
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start_of_week = start_of_day - timedelta(days=6)

    revenue_statuses = (BookingStatus.CONFIRMED, BookingStatus.ACTIVE, BookingStatus.COMPLETED)

    base_q = Booking.query.filter(Booking.status.in_(revenue_statuses))
    if facility_id is not None:
        base_q = base_q.filter(Booking.facility_id == facility_id)

    today_rev = (
        base_q.filter(Booking.created_at >= start_of_day)
        .with_entities(func.coalesce(func.sum(Booking.estimated_amount), 0.0))
        .scalar()
    )
    week_rev = (
        base_q.filter(Booking.created_at >= start_of_week)
        .with_entities(func.coalesce(func.sum(Booking.estimated_amount), 0.0))
        .scalar()
    )
    today_count = base_q.filter(Booking.created_at >= start_of_day).count()
    week_count = base_q.filter(Booking.created_at >= start_of_week).count()

    return {
        "today_revenue": round(float(today_rev or 0.0), 2),
        "week_revenue": round(float(week_rev or 0.0), 2),
        "today_bookings": today_count,
        "week_bookings": week_count,
    }
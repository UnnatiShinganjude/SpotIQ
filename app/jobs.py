from datetime import datetime, timezone

try:
    from app.models import db
except ImportError:
    from app import db

from app.models.booking import Booking
from app.models.session import ParkingSession
from app.models.slot import Slot
from app.models.violation import Violation
from app.services.allocation import AllocationEngine
from app.services.policy import ParkingPolicyConfig, PolicyEngine


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def check_in_vehicle(
    booking_id: int,
    now: datetime | None = None,
    policy_config: ParkingPolicyConfig | None = None,
) -> dict:
    """
    Handles vehicle arrival & check-in:
    1. Verifies the booking hasn't already expired as a No-Show.
    2. Checks for Walk-in Conflict on the reserved slot and auto-reassigns if needed.
    3. Creates an active ParkingSession and marks the assigned Slot as OCCUPIED.
    """
    current_time = now or _utcnow()
    booking = db.session.get(Booking, booking_id)
    if not booking:
        raise ValueError(f"Booking #{booking_id} not found.")

    existing_session = ParkingSession.query.filter_by(booking_id=booking.id).first()
    if existing_session:
        return {
            "status": "ALREADY_CHECKED_IN",
            "session": existing_session.to_dict(),
            "slot_id": existing_session.slot_id,
        }

    booking_status = (getattr(booking, "status", "CONFIRMED") or "CONFIRMED").upper()
    if booking_status in {"EXPIRED", "CANCELLED", "NO_SHOW"}:
        raise ValueError(f"Cannot check in: booking #{booking.id} is {booking_status}.")

    # Resolve any walk-in conflict on the reserved slot
    allocation_result = AllocationEngine.resolve_walkin_conflict(booking, commit=False)
    assigned_slot = db.session.get(Slot, booking.slot_id)

    # Mark slot as occupied
    if assigned_slot is not None:
        assigned_slot.status = "OCCUPIED"
        if hasattr(assigned_slot, "is_occupied"):
            assigned_slot.is_occupied = True

    booking.status = "ACTIVE"

    session = ParkingSession(
        booking_id=booking.id,
        slot_id=booking.slot_id,
        vehicle_id=getattr(booking, "vehicle_id", None),
        check_in_time=current_time,
        expected_end_time=booking.end_time,
        status="ACTIVE",
    )
    db.session.add(session)
    db.session.commit()

    return {
        "status": "CHECKED_IN",
        "conflict_resolved": allocation_result["conflict_detected"],
        "previous_slot_id": allocation_result["previous_slot_id"],
        "assigned_slot_id": booking.slot_id,
        "session": session.to_dict(),
    }


def process_no_show_bookings(
    now: datetime | None = None,
    policy_config: ParkingPolicyConfig | None = None,
) -> list[dict]:
    """
    Background Job (Case 3: No-Show Expiration):
    - Scans all CONFIRMED/PENDING bookings.
    - Checks if a ParkingSession (check-in) exists.
    - If current_time > (start_time + no_show_grace_minutes) and not checked in:
      - Marks booking status as 'EXPIRED'
      - Logs a 'NO_SHOW' violation
      - Releases the slot ('AVAILABLE') so another customer can book it
    """
    current_time = now or _utcnow()
    engine = PolicyEngine(policy_config)

    candidate_bookings = Booking.query.filter(
        Booking.status.in_(["CONFIRMED", "PENDING", "confirmed", "pending"])
    ).all()

    expired_results = []
    for booking in candidate_bookings:
        session = ParkingSession.query.filter_by(booking_id=booking.id).first()
        has_checked_in = session is not None

        if engine.is_no_show(
            start_time=booking.start_time,
            has_checked_in=has_checked_in,
            current_time=current_time,
        ):
            booking.status = "EXPIRED"

            # Release the reserved slot back to AVAILABLE
            slot = db.session.get(Slot, booking.slot_id)
            if slot is not None:
                slot.status = "AVAILABLE"
                if hasattr(slot, "is_occupied"):
                    slot.is_occupied = False

            # Record No-Show violation
            violation = Violation(
                booking_id=booking.id,
                slot_id=booking.slot_id,
                violation_type="NO_SHOW",
                description=(
                    f"Customer did not check in within {engine.config.no_show_grace_minutes} min "
                    f"grace period after {booking.start_time.isoformat()}."
                ),
                fine_amount=engine.config.no_show_penalty_fee,
                resolved=False,
            )
            db.session.add(violation)

            expired_results.append(
                {
                    "booking_id": booking.id,
                    "released_slot_id": booking.slot_id,
                    "status": "EXPIRED",
                }
            )

    if expired_results:
        db.session.commit()

    return expired_results


def monitor_overstays(
    now: datetime | None = None,
    policy_config: ParkingPolicyConfig | None = None,
) -> list[dict]:
    """
    Background Job (Case 4: Live Overstay Detection):
    - Scans all ACTIVE / OVERSTAYED parking sessions.
    - Evaluates if current_time > (expected_end_time + overstay_grace_minutes).
    - Updates session overstay_minutes & overstay_charge and logs/updates Violation.
    """
    current_time = now or _utcnow()
    engine = PolicyEngine(policy_config)

    active_sessions = ParkingSession.query.filter(
        ParkingSession.status.in_(["ACTIVE", "OVERSTAYED"]),
        ParkingSession.check_out_time.is_(None),
    ).all()

    flagged_sessions = []
    for session in active_sessions:
        slot = db.session.get(Slot, session.slot_id)
        hourly_rate = getattr(slot, "hourly_rate", None) or getattr(slot, "price_per_hour", None)

        eval_result = engine.calculate_overstay(
            expected_end_time=session.expected_end_time,
            current_or_checkout_time=current_time,
            hourly_rate=hourly_rate,
        )

        if eval_result["is_overstay"]:
            session.status = "OVERSTAYED"
            session.overstay_minutes = eval_result["raw_overstay_minutes"]
            session.overstay_charge = eval_result["overstay_charge"]

            violation = Violation.query.filter_by(
                session_id=session.id,
                violation_type="OVERSTAY",
            ).first()

            if violation is None:
                violation = Violation(
                    booking_id=session.booking_id,
                    session_id=session.id,
                    slot_id=session.slot_id,
                    violation_type="OVERSTAY",
                    description=(
                        f"Vehicle stayed {eval_result['raw_overstay_minutes']} mins past "
                        f"booked end time {session.expected_end_time.isoformat()}."
                    ),
                    extra_minutes=eval_result["raw_overstay_minutes"],
                    fine_amount=eval_result["overstay_charge"],
                    resolved=False,
                )
                db.session.add(violation)
            else:
                violation.extra_minutes = eval_result["raw_overstay_minutes"]
                violation.fine_amount = eval_result["overstay_charge"]

            flagged_sessions.append(
                {
                    "session_id": session.id,
                    "booking_id": session.booking_id,
                    "slot_id": session.slot_id,
                    "overstay_minutes": session.overstay_minutes,
                    "overstay_charge": session.overstay_charge,
                }
            )

    if flagged_sessions:
        db.session.commit()

    return flagged_sessions


def check_out_vehicle(
    booking_id: int,
    now: datetime | None = None,
    policy_config: ParkingPolicyConfig | None = None,
) -> dict:
    """
    Handles vehicle exit & check-out:
    1. Computes final overstay minutes & charges (if past expected_end_time + grace).
    2. Closes the ParkingSession and marks the Booking as COMPLETED.
    3. Releases the Slot back to AVAILABLE.
    """
    current_time = now or _utcnow()
    engine = PolicyEngine(policy_config)

    booking = db.session.get(Booking, booking_id)
    if not booking:
        raise ValueError(f"Booking #{booking_id} not found.")

    session = ParkingSession.query.filter_by(booking_id=booking.id).first()
    if not session:
        raise ValueError(f"No active parking session found for booking #{booking.id}.")

    if session.check_out_time is not None:
        return {
            "status": "ALREADY_CHECKED_OUT",
            "session": session.to_dict(),
        }

    slot = db.session.get(Slot, session.slot_id)
    hourly_rate = getattr(slot, "hourly_rate", None) or getattr(slot, "price_per_hour", None)

    eval_result = engine.calculate_overstay(
        expected_end_time=session.expected_end_time,
        current_or_checkout_time=current_time,
        hourly_rate=hourly_rate,
    )

    session.check_out_time = current_time
    session.overstay_minutes = eval_result["raw_overstay_minutes"]
    session.overstay_charge = eval_result["overstay_charge"]
    session.status = "OVERSTAYED" if eval_result["is_overstay"] else "COMPLETED"

    if eval_result["is_overstay"]:
        violation = Violation.query.filter_by(
            session_id=session.id,
            violation_type="OVERSTAY",
        ).first()
        if violation is None:
            violation = Violation(
                booking_id=booking.id,
                session_id=session.id,
                slot_id=session.slot_id,
                violation_type="OVERSTAY",
                description=(
                    f"Overstay checkout: {eval_result['raw_overstay_minutes']} mins past "
                    f"booked end time."
                ),
                extra_minutes=eval_result["raw_overstay_minutes"],
                fine_amount=eval_result["overstay_charge"],
                resolved=False,
            )
            db.session.add(violation)
        else:
            violation.extra_minutes = eval_result["raw_overstay_minutes"]
            violation.fine_amount = eval_result["overstay_charge"]

    # Release the slot back to AVAILABLE
    if slot is not None:
        slot.status = "AVAILABLE"
        if hasattr(slot, "is_occupied"):
            slot.is_occupied = False

    booking.status = "COMPLETED"
    db.session.commit()

    return {
        "status": "CHECKED_OUT",
        "is_overstay": eval_result["is_overstay"],
        "overstay_minutes": eval_result["raw_overstay_minutes"],
        "overstay_charge": eval_result["overstay_charge"],
        "session": session.to_dict(),
    }
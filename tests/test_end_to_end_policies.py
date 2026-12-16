
from datetime import datetime, timedelta, timezone
import pytest
from flask import Flask

from app.models import db
from app.models.slot import Floor, Zone, Slot
from app.models.booking import Booking
from app.models.session import ParkingSession
from app.models.violation import Violation
from app.jobs import (
    check_in_vehicle,
    check_out_vehicle,
    monitor_overstays,
    process_no_show_bookings,
)
from app.services.allocation import AllocationEngine, NoAvailableSlotError
from app.services.policy import ParkingPolicyConfig


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.fixture
def app_ctx():
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test-secret-key"
    app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    db.init_app(app)

    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


def _seed_two_slots():
    floor = Floor(facility_id=1, floor_no=1, name="Ground Floor")
    db.session.add(floor)
    db.session.flush()

    zone = Zone(facility_id=1, floor_id=floor.id, zone_name="Zone A")
    db.session.add(zone)
    db.session.flush()

    slot_1 = Slot(
        facility_id=1,
        zone_id=zone.id,
        label="A-01",
        vehicle_type_allowed="FOUR_WHEELER",
        status="AVAILABLE",
        base_rate_per_hour=40.0,
    )
    slot_2 = Slot(
        facility_id=1,
        zone_id=zone.id,
        label="A-02",
        vehicle_type_allowed="FOUR_WHEELER",
        status="AVAILABLE",
        base_rate_per_hour=40.0,
    )
    db.session.add_all([slot_1, slot_2])
    db.session.commit()
    return slot_1, slot_2


def test_no_show_expiration_releases_slot_and_logs_violation(app_ctx):
    """
    TC-OPS-08: A CONFIRMED booking that does not check in within the grace window
    automatically expires as NO_SHOW, records a violation, and frees the slot.
    """
    slot_1, _ = _seed_two_slots()
    now = _utcnow()

    # Booking started 30 minutes ago (past default 15-min grace period)
    stale_booking = Booking(
        user_id=10,
        vehicle_id=101,
        facility_id=1,
        slot_id=slot_1.id,
        start_time=now - timedelta(minutes=30),
        end_time=now + timedelta(hours=1),
        status="CONFIRMED",
        estimated_amount=80.0,
    )
    slot_1.status = "RESERVED"
    db.session.add(stale_booking)
    db.session.commit()

    expired = process_no_show_bookings(now=now)
    assert len(expired) == 1
    assert expired[0]["booking_id"] == stale_booking.id

    db.session.refresh(stale_booking)
    db.session.refresh(slot_1)
    assert stale_booking.status == "EXPIRED"
    assert slot_1.status == "AVAILABLE"

    violation = Violation.query.filter_by(booking_id=stale_booking.id, violation_type="NO_SHOW").first()
    assert violation is not None


def test_overstay_monitoring_and_checkout_penalty_billing(app_ctx):
    """
    TC-OPS-11: Staying past expected_end_time + overstay_grace_minutes flags
    the session as OVERSTAYED, calculates extra charges, and frees the slot on exit.
    """
    slot_1, _ = _seed_two_slots()
    now = _utcnow()

    booking = Booking(
        user_id=11,
        vehicle_id=102,
        facility_id=1,
        slot_id=slot_1.id,
        start_time=now - timedelta(hours=2),
        end_time=now - timedelta(minutes=45),  # Ended 45 mins ago
        status="CONFIRMED",
        estimated_amount=80.0,
    )
    db.session.add(booking)
    db.session.commit()

    # Check in 2 hours ago
    check_in_vehicle(booking.id, now=now - timedelta(hours=2))

    # Run live overstay monitor at current time (45 mins past end_time)
    cfg = ParkingPolicyConfig(overstay_grace_minutes=10, overstay_multiplier=1.5)
    flagged = monitor_overstays(now=now, policy_config=cfg)
    assert len(flagged) == 1
    assert flagged[0]["overstay_minutes"] == 45
    assert flagged[0]["overstay_charge"] > 0

    # Check out vehicle and verify slot returns to AVAILABLE
    checkout_res = check_out_vehicle(booking.id, now=now, policy_config=cfg)
    assert checkout_res["is_overstay"] is True
    assert checkout_res["overstay_charge"] == flagged[0]["overstay_charge"]

    db.session.refresh(booking)
    db.session.refresh(slot_1)
    assert booking.status == "COMPLETED"
    assert slot_1.status == "AVAILABLE"


def test_walkin_conflict_auto_reassigns_to_alternative_slot(app_ctx):
    """
    TC-ALLOC-03 / Module 4.9: When a customer's reserved slot (A-01) is blocked
    by an unauthorized walk-in vehicle at arrival, AllocationEngine automatically
    reassigns the customer to the best available slot (A-02) without extra cost.
    """
    slot_1, slot_2 = _seed_two_slots()
    now = _utcnow()

    booking = Booking(
        user_id=12,
        vehicle_id=103,
        facility_id=1,
        slot_id=slot_1.id,
        start_time=now - timedelta(minutes=2),
        end_time=now + timedelta(hours=2),
        status="CONFIRMED",
        estimated_amount=80.0,
    )
    db.session.add(booking)

    # Simulate an unauthorized vehicle blocking slot_1
    slot_1.status = "OCCUPIED"
    db.session.commit()

    checkin_res = check_in_vehicle(booking.id, now=now)
    assert checkin_res["conflict_resolved"] is True
    assert checkin_res["previous_slot_id"] == slot_1.id
    assert checkin_res["assigned_slot_id"] == slot_2.id

    db.session.refresh(booking)
    db.session.refresh(slot_2)
    assert booking.slot_id == slot_2.id
    assert booking.status == "ACTIVE"
    assert slot_2.status == "OCCUPIED"


def test_double_booking_conflict_raises_when_no_slot_available(app_ctx):
    """
    TC-BOOK-04: If all compatible slots are occupied/blocked, attempting to
    allocate another arrival into a blocked slot cleanly raises NoAvailableSlotError.
    """
    slot_1, slot_2 = _seed_two_slots()
    now = _utcnow()

    # Block both slots
    slot_1.status = "OCCUPIED"
    slot_2.status = "MAINTENANCE"
    booking = Booking(
        user_id=13,
        vehicle_id=104,
        facility_id=1,
        slot_id=slot_1.id,
        start_time=now,
        end_time=now + timedelta(hours=1),
        status="CONFIRMED",
        estimated_amount=40.0,
    )
    db.session.add(booking)
    db.session.commit()

    with pytest.raises(NoAvailableSlotError):
        AllocationEngine.resolve_walkin_conflict(booking, commit=False)
from datetime import datetime, timedelta, timezone
import pytest
from flask import Flask

from app.models import db
from app.models.slot import Floor, Zone, Slot
from app.models.booking import Booking
from app.services.razorpay import RazorpayConfig, RazorpayGateway
from app.services.qr import generate_qr_token, process_gate_qr_scan, verify_qr_token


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


def _make_slot_and_booking(status="CONFIRMED"):
    floor = Floor(facility_id=1, floor_no=1, name="Floor 1")
    db.session.add(floor)
    db.session.flush()

    zone = Zone(facility_id=1, floor_id=floor.id, zone_name="Zone A")
    db.session.add(zone)
    db.session.flush()

    slot = Slot(
        facility_id=1,
        zone_id=zone.id,
        label="P-01",
        vehicle_type_allowed="FOUR_WHEELER",
        status="AVAILABLE",
        base_rate_per_hour=30.0,
    )
    db.session.add(slot)
    db.session.flush()

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    booking = Booking(
        user_id=1,
        vehicle_id=1,
        facility_id=1,
        slot_id=slot.id,
        start_time=now - timedelta(minutes=5),
        end_time=now + timedelta(hours=2),
        status=status,
        estimated_amount=60.0,
    )
    db.session.add(booking)
    db.session.commit()
    return slot, booking


def test_razorpay_sandbox_order_and_signature_verification():
    gateway = RazorpayGateway(RazorpayConfig(key_id="", key_secret=""))
    order = gateway.create_order(amount_inr=120.0, receipt="BK-TEST-01")

    assert order["mode"] == "SANDBOX_MOCK"
    assert order["amount_paise"] == 12000

    valid_sig = gateway.generate_mock_signature(order["order_id"], "pay_test_123")
    assert gateway.verify_payment_signature(order["order_id"], "pay_test_123", valid_sig) is True
    assert gateway.verify_payment_signature(order["order_id"], "pay_test_123", "tampered_sig") is False


def test_qr_token_generation_tamper_detection_and_entry_exit_flow(app_ctx):
    slot, booking = _make_slot_and_booking(status="CONFIRMED")
    token = generate_qr_token(booking)
    db.session.commit()

    # Valid payload check
    payload = verify_qr_token(token)
    assert payload["bid"] == booking.id

    # Tampered token must fail
    with pytest.raises(ValueError):
        verify_qr_token(token[:-3] + "xyz")

    # 1. Scan at Entry Gate -> Checks vehicle in
    entry_res = process_gate_qr_scan(token, gate_direction="ENTRY")
    assert entry_res["gate_action"] == "ENTRY_GRANTED"
    db.session.refresh(booking)
    assert booking.status == "ACTIVE"

    # 2. Scan same QR again at Entry Gate -> Denied (already checked in)
    with pytest.raises(ValueError):
        process_gate_qr_scan(token, gate_direction="ENTRY")

    # 3. Scan at Exit Gate -> Checks vehicle out & releases slot
    exit_res = process_gate_qr_scan(token, gate_direction="EXIT")
    assert exit_res["gate_action"] == "EXIT_GRANTED"
    db.session.refresh(booking)
    db.session.refresh(slot)
    assert booking.status == "COMPLETED"
    assert slot.status in ("AVAILABLE", "ACTIVE")
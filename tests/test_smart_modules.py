import pytest
from app import create_app, db
from app.models.slot import Floor, Zone, Slot, SlotStatus, VehicleType


@pytest.fixture
def app_ctx(monkeypatch):
    monkeypatch.setenv("SQLALCHEMY_DATABASE_URI", "sqlite:///:memory:")
    app = create_app()
    app.config["TESTING"] = True
    app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
    with app.app_context():
        db.drop_all()
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


def _create_slot(
    facility_id: int = 1,
    slot_number: str | None = None,
    status: str | None = None,
    hourly_rate: float = 30.0,
    vehicle_type: str | None = None,
    zone_id: int | None = None,
):
    resolved_status = status if status is not None else SlotStatus.ACTIVE
    resolved_vehicle_type = (
        vehicle_type if vehicle_type is not None else VehicleType.FOUR_WHEELER
    )

    if zone_id is None:
        zone = Zone.query.filter_by(facility_id=facility_id).first()
        if zone is None:
            floor = Floor.query.filter_by(facility_id=facility_id).first()
            if floor is None:
                floor = Floor(facility_id=facility_id, floor_no=1, name="Floor 1")
                db.session.add(floor)
                db.session.flush()
            zone = Zone(
                facility_id=facility_id,
                floor_id=floor.id,
                zone_name="General Zone",
            )
            db.session.add(zone)
            db.session.flush()
        zone_id = zone.id

    label = slot_number or f"S-{Slot.query.count() + 1:02d}"
    slot = Slot(
        facility_id=facility_id,
        zone_id=zone_id,
        label=label,
        vehicle_type_allowed=resolved_vehicle_type,
        status=resolved_status,
        base_rate_per_hour=hourly_rate,
    )
    db.session.add(slot)
    db.session.commit()
    return slot


def test_create_slot_helper(app_ctx):
    slot = _create_slot(slot_number="A-01", hourly_rate=45.0)
    assert slot.id is not None
    assert slot.label == "A-01"
    assert slot.base_rate_per_hour == 45.0
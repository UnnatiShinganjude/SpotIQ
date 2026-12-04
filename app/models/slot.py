
from app import db


class VehicleType:
    TWO_WHEELER = "TWO_WHEELER"
    FOUR_WHEELER = "FOUR_WHEELER"
    ALL = "ALL"

    ALL_TYPES = (TWO_WHEELER, FOUR_WHEELER, ALL)


class SlotStatus:
    ACTIVE = "ACTIVE"
    MAINTENANCE = "MAINTENANCE"
    BLOCKED = "BLOCKED"

    ALL_STATUSES = (ACTIVE, MAINTENANCE, BLOCKED)


class Floor(db.Model):
    __tablename__ = "floors"
    __table_args__ = (
        db.UniqueConstraint("facility_id", "floor_no", name="uq_floor_facility_number"),
    )

    id = db.Column(db.Integer, primary_key=True)
    facility_id = db.Column(
        db.Integer, db.ForeignKey("facilities.id"), nullable=False, index=True
    )
    floor_no = db.Column(db.Integer, nullable=False)
    name = db.Column(db.String(80), nullable=False)

    facility = db.relationship("Facility", back_populates="floors")
    zones = db.relationship("Zone", back_populates="floor", cascade="all, delete-orphan")


class Zone(db.Model):
    __tablename__ = "zones"
    __table_args__ = (
        db.UniqueConstraint("facility_id", "floor_id", "zone_name", name="uq_zone_floor_name"),
    )

    id = db.Column(db.Integer, primary_key=True)
    facility_id = db.Column(
        db.Integer, db.ForeignKey("facilities.id"), nullable=False, index=True
    )
    floor_id = db.Column(db.Integer, db.ForeignKey("floors.id"), nullable=False, index=True)
    zone_name = db.Column(db.String(80), nullable=False)

    facility = db.relationship("Facility", back_populates="zones")
    floor = db.relationship("Floor", back_populates="zones")
    slots = db.relationship("Slot", back_populates="zone", cascade="all, delete-orphan")


class Slot(db.Model):
    __tablename__ = "slots"
    __table_args__ = (
        db.UniqueConstraint("facility_id", "label", name="uq_slot_facility_label"),
    )

    id = db.Column(db.Integer, primary_key=True)
    facility_id = db.Column(
        db.Integer, db.ForeignKey("facilities.id"), nullable=False, index=True
    )
    zone_id = db.Column(db.Integer, db.ForeignKey("zones.id"), nullable=False, index=True)
    label = db.Column(db.String(30), nullable=False)
    vehicle_type_allowed = db.Column(
        db.String(20), nullable=False, default=VehicleType.FOUR_WHEELER
    )
    status = db.Column(db.String(20), nullable=False, default=SlotStatus.ACTIVE, index=True)
    base_rate_per_hour = db.Column(db.Float, nullable=False, default=30.0)

    facility = db.relationship("Facility", back_populates="slots")
    zone = db.relationship("Zone", back_populates="slots")
    gate_distances = db.relationship(
        "SlotGateDistance", back_populates="slot", cascade="all, delete-orphan"
    )


class SlotGateDistance(db.Model):
    __tablename__ = "slot_gate_distances"
    __table_args__ = (
        db.UniqueConstraint("slot_id", "gate_id", name="uq_slot_gate"),
    )

    id = db.Column(db.Integer, primary_key=True)
    slot_id = db.Column(db.Integer, db.ForeignKey("slots.id"), nullable=False, index=True)
    gate_id = db.Column(db.Integer, db.ForeignKey("gates.id"), nullable=False, index=True)
    distance_m = db.Column(db.Float, nullable=False, default=0.0)

    slot = db.relationship("Slot", back_populates="gate_distances")
    gate = db.relationship("Gate")
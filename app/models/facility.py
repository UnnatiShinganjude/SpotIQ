
import json
from datetime import datetime, timezone
from app import db


DEFAULT_REFUND_POLICY = {
    "hours_24_plus": 100,
    "hours_2_to_24": 50,
    "under_2_hours": 0,
    "no_show": 0,
}


class FacilityStatus:
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    SUSPENDED = "SUSPENDED"
    REJECTED = "REJECTED"


class Facility(db.Model):
    __tablename__ = "facilities"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False, index=True)
    address = db.Column(db.String(255), nullable=False)
    area = db.Column(db.String(100), nullable=False, index=True)
    lat = db.Column(db.Float, nullable=True)
    lng = db.Column(db.Float, nullable=True)
    status = db.Column(db.String(25), nullable=False, default=FacilityStatus.PENDING, index=True)
    open_time = db.Column(db.String(10), nullable=False, default="00:00")
    close_time = db.Column(db.String(10), nullable=False, default="23:59")
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    owner = db.relationship("User", foreign_keys=[owner_id], backref="owned_facilities")
    settings = db.relationship(
        "FacilitySetting", back_populates="facility", uselist=False, cascade="all, delete-orphan"
    )
    gates = db.relationship("Gate", back_populates="facility", cascade="all, delete-orphan")
    floors = db.relationship("Floor", back_populates="facility", cascade="all, delete-orphan")
    zones = db.relationship("Zone", back_populates="facility", cascade="all, delete-orphan")
    slots = db.relationship("Slot", back_populates="facility", cascade="all, delete-orphan")


class FacilitySetting(db.Model):
    __tablename__ = "facility_settings"

    id = db.Column(db.Integer, primary_key=True)
    facility_id = db.Column(
        db.Integer, db.ForeignKey("facilities.id"), unique=True, nullable=False
    )
    grace_minutes = db.Column(db.Integer, nullable=False, default=15)
    hold_minutes = db.Column(db.Integer, nullable=False, default=10)
    overstay_grace_minutes = db.Column(db.Integer, nullable=False, default=10)
    overstay_block_minutes = db.Column(db.Integer, nullable=False, default=30)
    overstay_rate_multiplier = db.Column(db.Float, nullable=False, default=1.5)
    refund_policy_json = db.Column(
        db.Text, nullable=False, default=lambda: json.dumps(DEFAULT_REFUND_POLICY)
    )

    facility = db.relationship("Facility", back_populates="settings")

    def get_refund_policy(self) -> dict:
        try:
            data = json.loads(self.refund_policy_json or "{}")
            return {**DEFAULT_REFUND_POLICY, **data}
        except (ValueError, TypeError):
            return dict(DEFAULT_REFUND_POLICY)


class Gate(db.Model):
    __tablename__ = "gates"

    id = db.Column(db.Integer, primary_key=True)
    facility_id = db.Column(
        db.Integer, db.ForeignKey("facilities.id"), nullable=False, index=True
    )
    name = db.Column(db.String(80), nullable=False)
    gate_type = db.Column(db.String(10), nullable=False, default="ENTRY")  # ENTRY or EXIT
    x = db.Column(db.Float, nullable=True, default=0.0)
    y = db.Column(db.Float, nullable=True, default=0.0)

    facility = db.relationship("Facility", back_populates="gates")
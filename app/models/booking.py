
import uuid
from datetime import datetime, timezone
from app import db


class BookingStatus:
    PENDING_PAYMENT = "PENDING_PAYMENT"
    CONFIRMED = "CONFIRMED"
    ACTIVE = "ACTIVE"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"
    NO_SHOW = "NO_SHOW"

    BLOCKING_STATUSES = (
        PENDING_PAYMENT,
        CONFIRMED,
        ACTIVE,
    )


class Booking(db.Model):
    __tablename__ = "bookings"

    id = db.Column(db.Integer, primary_key=True)
    booking_code = db.Column(
        db.String(32), unique=True, nullable=False, index=True,
        default=lambda: f"SPQ-{uuid.uuid4().hex[:8].upper()}"
    )
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    facility_id = db.Column(db.Integer, db.ForeignKey("facilities.id"), nullable=False, index=True)
    slot_id = db.Column(db.Integer, db.ForeignKey("slots.id"), nullable=False, index=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey("vehicles.id"), nullable=False, index=True)
    gate_id = db.Column(db.Integer, db.ForeignKey("gates.id"), nullable=True)

    start_time = db.Column(db.DateTime, nullable=False, index=True)
    end_time = db.Column(db.DateTime, nullable=False, index=True)
    hold_expires_at = db.Column(db.DateTime, nullable=True, index=True)

    status = db.Column(
        db.String(25), nullable=False, default=BookingStatus.PENDING_PAYMENT, index=True
    )
    estimated_amount = db.Column(db.Float, nullable=False, default=0.0)
    score = db.Column(db.Float, nullable=True)
    qr_token = db.Column(
        db.String(64), unique=True, nullable=False, default=lambda: uuid.uuid4().hex
    )
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    user = db.relationship("User", backref="bookings")
    facility = db.relationship("Facility", backref="bookings")
    slot = db.relationship("Slot", backref="bookings")
    vehicle = db.relationship("Vehicle", backref="bookings")
    gate = db.relationship("Gate")
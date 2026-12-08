from datetime import datetime, timezone

from app import db


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class ParkingSession(db.Model):
    """
    Tracks the actual physical occupancy of a parking slot for a booking.
    Used to detect whether a customer actually checked in (preventing No-Show)
    and to measure exact stay duration (calculating Overstay charges).
    """

    __tablename__ = "parking_sessions"

    id = db.Column(db.Integer, primary_key=True)
    booking_id = db.Column(db.Integer, db.ForeignKey("bookings.id"), nullable=False, unique=True, index=True)
    slot_id = db.Column(db.Integer, db.ForeignKey("slots.id"), nullable=False, index=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey("vehicles.id"), nullable=True)

    check_in_time = db.Column(db.DateTime, nullable=False, default=_utcnow)
    expected_end_time = db.Column(db.DateTime, nullable=False)
    check_out_time = db.Column(db.DateTime, nullable=True)

    # Status values: ACTIVE, COMPLETED, OVERSTAYED
    status = db.Column(db.String(32), nullable=False, default="ACTIVE", index=True)
    overstay_minutes = db.Column(db.Integer, nullable=False, default=0)
    overstay_charge = db.Column(db.Float, nullable=False, default=0.0)

    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    def to_dict(self):
        return {
            "id": self.id,
            "booking_id": self.booking_id,
            "slot_id": self.slot_id,
            "vehicle_id": self.vehicle_id,
            "check_in_time": self.check_in_time.isoformat() if self.check_in_time else None,
            "expected_end_time": self.expected_end_time.isoformat() if self.expected_end_time else None,
            "check_out_time": self.check_out_time.isoformat() if self.check_out_time else None,
            "status": self.status,
            "overstay_minutes": self.overstay_minutes,
            "overstay_charge": round(self.overstay_charge, 2),
        }

    def __repr__(self):
        return f"<ParkingSession id={self.id} booking_id={self.booking_id} status={self.status}>"
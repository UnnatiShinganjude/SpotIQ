from datetime import datetime, timezone

from app import db


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Violation(db.Model):
    """
    Audit log for parking policy violations and operational exceptions:
      - NO_SHOW: Customer failed to arrive within the allowed grace period.
      - OVERSTAY: Customer stayed past booked end_time + grace period.
      - WALKIN_CONFLICT: Reserved slot was occupied by an unscheduled walk-in vehicle.
    """

    __tablename__ = "violations"

    id = db.Column(db.Integer, primary_key=True)
    booking_id = db.Column(db.Integer, db.ForeignKey("bookings.id"), nullable=False, index=True)
    session_id = db.Column(db.Integer, db.ForeignKey("parking_sessions.id"), nullable=True, index=True)
    slot_id = db.Column(db.Integer, db.ForeignKey("slots.id"), nullable=True)

    # Violation types: NO_SHOW, OVERSTAY, WALKIN_CONFLICT
    violation_type = db.Column(db.String(32), nullable=False, index=True)
    description = db.Column(db.String(255), nullable=True)

    extra_minutes = db.Column(db.Integer, nullable=False, default=0)
    fine_amount = db.Column(db.Float, nullable=False, default=0.0)
    resolved = db.Column(db.Boolean, nullable=False, default=False)

    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    def to_dict(self):
        return {
            "id": self.id,
            "booking_id": self.booking_id,
            "session_id": self.session_id,
            "slot_id": self.slot_id,
            "violation_type": self.violation_type,
            "description": self.description,
            "extra_minutes": self.extra_minutes,
            "fine_amount": round(self.fine_amount, 2),
            "resolved": self.resolved,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }

    def __repr__(self):
        return f"<Violation id={self.id} type={self.violation_type} booking_id={self.booking_id}>"
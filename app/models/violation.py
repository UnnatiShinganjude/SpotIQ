from datetime import datetime, timezone
from app import db


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Violation(db.Model):
    __tablename__ = "violations"

    id = db.Column(db.Integer, primary_key=True)
    facility_id = db.Column(db.Integer, db.ForeignKey("facilities.id"), nullable=True, index=True)
    booking_id = db.Column(db.Integer, db.ForeignKey("bookings.id"), nullable=True, index=True)
    session_id = db.Column(db.Integer, db.ForeignKey("parking_sessions.id"), nullable=True, index=True)
    slot_id = db.Column(db.Integer, db.ForeignKey("slots.id"), nullable=True)

    offender_reg_no = db.Column(db.String(32), nullable=True, index=True)
    violation_type = db.Column(db.String(32), nullable=False, index=True)
    description = db.Column(db.String(255), nullable=True)

    extra_minutes = db.Column(db.Integer, nullable=False, default=0)
    fine_amount = db.Column(db.Float, nullable=False, default=0.0)
    status = db.Column(db.String(20), nullable=False, default="OPEN")
    resolved = db.Column(db.Boolean, nullable=False, default=False)
    reported_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    resolved_at = db.Column(db.DateTime, nullable=True)

    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    penalties = db.relationship("Penalty", backref="violation", lazy=True, cascade="all, delete-orphan")

    def to_dict(self):
        return {
            "id": self.id,
            "facility_id": self.facility_id,
            "booking_id": self.booking_id,
            "session_id": self.session_id,
            "slot_id": self.slot_id,
            "offender_reg_no": self.offender_reg_no,
            "violation_type": self.violation_type,
            "description": self.description,
            "extra_minutes": self.extra_minutes,
            "fine_amount": round(self.fine_amount, 2),
            "status": self.status,
            "resolved": self.resolved,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }

    def __repr__(self):
        return f"<Violation id={self.id} type={self.violation_type} reg={self.offender_reg_no}>"


class Penalty(db.Model):
    __tablename__ = "penalties"

    id = db.Column(db.Integer, primary_key=True)
    violation_id = db.Column(db.Integer, db.ForeignKey("violations.id"), nullable=False, index=True)
    vehicle_reg_no = db.Column(db.String(32), nullable=False, index=True)
    amount = db.Column(db.Float, nullable=False, default=0.0)
    status = db.Column(db.String(20), nullable=False, default="UNPAID")  # UNPAID / PAID
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    def __repr__(self):
        return f"<Penalty id={self.id} violation_id={self.violation_id} amount={self.amount} status={self.status}>"
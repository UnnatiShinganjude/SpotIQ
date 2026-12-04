
import uuid
from datetime import datetime, timezone
from app import db


class PaymentStatus:
    CREATED = "CREATED"
    PAID = "PAID"
    FAILED = "FAILED"
    REFUNDED = "REFUNDED"
    PARTIALLY_REFUNDED = "PARTIALLY_REFUNDED"


class LedgerEntryType:
    BOOKING_PAYMENT = "BOOKING_PAYMENT"
    REFUND = "REFUND"
    OVERSTAY_CHARGE = "OVERSTAY_CHARGE"
    PLATFORM_COMMISSION = "PLATFORM_COMMISSION"


class Payment(db.Model):
    __tablename__ = "payments"

    id = db.Column(db.Integer, primary_key=True)
    payment_ref = db.Column(
        db.String(36), unique=True, nullable=False, index=True,
        default=lambda: f"PAY-{uuid.uuid4().hex[:10].upper()}"
    )
    booking_id = db.Column(db.Integer, db.ForeignKey("bookings.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    facility_id = db.Column(db.Integer, db.ForeignKey("facilities.id"), nullable=False, index=True)

    amount = db.Column(db.Float, nullable=False)
    refunded_amount = db.Column(db.Float, nullable=False, default=0.0)
    currency = db.Column(db.String(10), nullable=False, default="INR")
    status = db.Column(db.String(25), nullable=False, default=PaymentStatus.CREATED, index=True)

    razorpay_order_id = db.Column(db.String(100), unique=True, nullable=True, index=True)
    razorpay_payment_id = db.Column(db.String(100), unique=True, nullable=True, index=True)
    razorpay_refund_id = db.Column(db.String(100), nullable=True)

    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    paid_at = db.Column(db.DateTime, nullable=True)

    booking = db.relationship("Booking", backref="payments")
    user = db.relationship("User", backref="payments")
    facility = db.relationship("Facility", backref="payments")
    ledger_entries = db.relationship("LedgerEntry", back_populates="payment")


class LedgerEntry(db.Model):
    __tablename__ = "ledger_entries"

    id = db.Column(db.Integer, primary_key=True)
    entry_ref = db.Column(
        db.String(36), unique=True, nullable=False, index=True,
        default=lambda: f"LDG-{uuid.uuid4().hex[:10].upper()}"
    )
    facility_id = db.Column(db.Integer, db.ForeignKey("facilities.id"), nullable=False, index=True)
    booking_id = db.Column(db.Integer, db.ForeignKey("bookings.id"), nullable=True, index=True)
    payment_id = db.Column(db.Integer, db.ForeignKey("payments.id"), nullable=True, index=True)

    entry_type = db.Column(db.String(30), nullable=False, index=True)
    direction = db.Column(db.String(10), nullable=False)  # CREDIT or DEBIT
    amount = db.Column(db.Float, nullable=False)
    description = db.Column(db.String(255), nullable=False)
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    facility = db.relationship("Facility", backref="ledger_entries")
    booking = db.relationship("Booking", backref="ledger_entries")
    payment = db.relationship("Payment", back_populates="ledger_entries")
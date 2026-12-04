
import hashlib
import hmac
import uuid
from datetime import datetime, timezone
from flask import current_app
import razorpay
from app import db
from app.models.facility import FacilitySetting
from app.models.booking import Booking, BookingStatus
from app.models.payment import Payment, PaymentStatus, LedgerEntry, LedgerEntryType
from app.services.booking_service import utc_now, ensure_aware, expire_stale_holds


def _get_razorpay_client():
    key_id = current_app.config.get("RAZORPAY_KEY_ID", "").strip()
    key_secret = current_app.config.get("RAZORPAY_KEY_SECRET", "").strip()
    if key_id and key_secret:
        return razorpay.Client(auth=(key_id, key_secret))
    return None


def verify_checkout_signature(order_id: str, payment_id: str, signature: str) -> bool:
    secret = current_app.config.get("RAZORPAY_KEY_SECRET", "").strip()
    if not secret or not order_id or not payment_id or not signature:
        return False
    payload = f"{order_id}|{payment_id}".encode("utf-8")
    expected = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def verify_webhook_signature(raw_body: bytes, signature: str) -> bool:
    secret = current_app.config.get("RAZORPAY_WEBHOOK_SECRET", "").strip()
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def record_ledger_entry(
    facility_id: int,
    entry_type: str,
    direction: str,
    amount: float,
    description: str,
    booking_id: int | None = None,
    payment_id: int | None = None,
) -> LedgerEntry:
    entry = LedgerEntry(
        facility_id=facility_id,
        booking_id=booking_id,
        payment_id=payment_id,
        entry_type=entry_type,
        direction=direction,
        amount=round(float(amount), 2),
        description=description,
    )
    db.session.add(entry)
    return entry


def initiate_booking_payment(booking: Booking) -> tuple[Payment | None, str | None]:
    expire_stale_holds(facility_id=booking.facility_id)
    now = utc_now()

    if booking.status == BookingStatus.EXPIRED:
        return None, "This booking hold has expired. Please select an available slot again."

    if booking.status != BookingStatus.PENDING_PAYMENT:
        return None, f"Booking is already {booking.status}."

    if booking.hold_expires_at and ensure_aware(booking.hold_expires_at) <= now:
        booking.status = BookingStatus.EXPIRED
        db.session.commit()
        return None, "This booking hold has expired."

    existing_created = Payment.query.filter_by(
        booking_id=booking.id, status=PaymentStatus.CREATED
    ).first()
    if existing_created and existing_created.razorpay_order_id:
        return existing_created, None

    amount_paise = max(100, int(round(float(booking.estimated_amount) * 100)))
    client = _get_razorpay_client()

    if client is not None:
        order = client.order.create(
            {
                "amount": amount_paise,
                "currency": "INR",
                "receipt": booking.booking_code,
                "notes": {"booking_id": str(booking.id), "facility_id": str(booking.facility_id)},
            }
        )
        order_id = order["id"]
    else:
        order_id = f"order_local_{uuid.uuid4().hex[:14]}"

    payment = Payment(
        booking_id=booking.id,
        user_id=booking.user_id,
        facility_id=booking.facility_id,
        amount=round(float(booking.estimated_amount), 2),
        currency="INR",
        status=PaymentStatus.CREATED,
        razorpay_order_id=order_id,
    )
    db.session.add(payment)
    db.session.commit()
    return payment, None


def mark_payment_paid(
    payment: Payment,
    razorpay_payment_id: str | None = None,
    now: datetime | None = None,
) -> tuple[bool, str | None]:
    current = ensure_aware(now or utc_now())
    booking = payment.booking

    # Idempotency guard: if already paid, do not duplicate ledger entries
    if payment.status in (PaymentStatus.PAID, PaymentStatus.REFUNDED, PaymentStatus.PARTIALLY_REFUNDED):
        return True, None

    if (
        booking.status == BookingStatus.PENDING_PAYMENT
        and booking.hold_expires_at
        and ensure_aware(booking.hold_expires_at) <= current
    ):
        booking.status = BookingStatus.EXPIRED
        payment.status = PaymentStatus.FAILED
        db.session.commit()
        return False, "Booking hold expired before payment completed."

    if razorpay_payment_id:
        payment.razorpay_payment_id = razorpay_payment_id
    elif not payment.razorpay_payment_id:
        payment.razorpay_payment_id = f"pay_local_{uuid.uuid4().hex[:12]}"

    payment.status = PaymentStatus.PAID
    payment.paid_at = current

    if booking.status == BookingStatus.PENDING_PAYMENT:
        booking.status = BookingStatus.CONFIRMED

    record_ledger_entry(
        facility_id=payment.facility_id,
        entry_type=LedgerEntryType.BOOKING_PAYMENT,
        direction="CREDIT",
        amount=payment.amount,
        description=f"Payment {payment.payment_ref} for booking {booking.booking_code}",
        booking_id=booking.id,
        payment_id=payment.id,
    )
    db.session.commit()
    return True, None


def calculate_refund_percentage(booking: Booking, cancelled_at: datetime | None = None) -> int:
    now = ensure_aware(cancelled_at or utc_now())
    start = ensure_aware(booking.start_time)
    hours_until_start = (start - now).total_seconds() / 3600.0

    settings = booking.facility.settings or FacilitySetting(facility_id=booking.facility_id)
    policy = settings.get_refund_policy()

    if hours_until_start >= 24.0:
        return int(policy.get("hours_24_plus", 100))
    if hours_until_start >= 2.0:
        return int(policy.get("hours_2_to_24", 50))
    return int(policy.get("under_2_hours", 0))


def process_cancellation_and_refund(
    booking: Booking,
    cancelled_at: datetime | None = None,
) -> tuple[float, int]:
    now = ensure_aware(cancelled_at or utc_now())
    refund_pct = calculate_refund_percentage(booking, cancelled_at=now)
    refund_amount = 0.0

    paid_payment = (
        Payment.query.filter_by(booking_id=booking.id, status=PaymentStatus.PAID)
        .order_by(Payment.id.desc())
        .first()
    )

    if paid_payment and refund_pct > 0:
        refundable_cap = max(0.0, round(paid_payment.amount - paid_payment.refunded_amount, 2))
        refund_amount = min(refundable_cap, round(paid_payment.amount * (refund_pct / 100.0), 2))

        if refund_amount > 0:
            client = _get_razorpay_client()
            if client is not None and paid_payment.razorpay_payment_id and not paid_payment.razorpay_payment_id.startswith("pay_local_"):
                refund_resp = client.payment.refund(
                    paid_payment.razorpay_payment_id,
                    {"amount": int(round(refund_amount * 100))},
                )
                paid_payment.razorpay_refund_id = refund_resp.get("id")
            else:
                paid_payment.razorpay_refund_id = f"rfnd_local_{uuid.uuid4().hex[:12]}"

            paid_payment.refunded_amount = round(paid_payment.refunded_amount + refund_amount, 2)
            if paid_payment.refunded_amount >= paid_payment.amount:
                paid_payment.status = PaymentStatus.REFUNDED
            else:
                paid_payment.status = PaymentStatus.PARTIALLY_REFUNDED

            record_ledger_entry(
                facility_id=booking.facility_id,
                entry_type=LedgerEntryType.REFUND,
                direction="DEBIT",
                amount=refund_amount,
                description=f"Refund ({refund_pct}%) for cancelled booking {booking.booking_code}",
                booking_id=booking.id,
                payment_id=paid_payment.id,
            )

    if booking.status not in (BookingStatus.COMPLETED, BookingStatus.CANCELLED, BookingStatus.EXPIRED):
        booking.status = BookingStatus.CANCELLED

    db.session.commit()
    return refund_amount, refund_pct
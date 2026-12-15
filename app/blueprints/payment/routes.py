# File: app/blueprints/payment/routes.py
from flask import (
    Blueprint,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    abort,
    jsonify,
    current_app,
    g,
)
from flask_login import login_required, current_user
from app import db, csrf
from app.models.user import Role
from app.models.facility import Facility
from app.models.booking import Booking
from app.models.payment import Payment, PaymentStatus, LedgerEntry
from app.blueprints.auth import facility_scoped

from app.services.payment_service import (
    initiate_booking_payment,
    verify_checkout_signature,
    verify_webhook_signature,
    mark_payment_paid,
)
from app.services.razorpay import RazorpayConfig

payment_bp = Blueprint("payment", __name__)

@payment_bp.route("/bookings/<int:booking_id>/pay", methods=["GET", "POST"])
@login_required
def start_booking_payment(booking_id: int):
    booking = db.session.get(Booking, booking_id)
    if not booking:
        abort(404)
    if booking.user_id != current_user.id and current_user.role != Role.PLATFORM_ADMIN:
        abort(403)

    payment, error = initiate_booking_payment(booking)
    if error:
        flash(error, "danger")
        return redirect(url_for("booking.booking_detail", booking_id=booking.id))

    # Dynamically check if valid Razorpay keys AND SDK are active
    rzp_cfg = RazorpayConfig()
    is_mock_order = bool(payment.razorpay_order_id and payment.razorpay_order_id.startswith("order_test_"))
    local_mode = (not rzp_cfg.is_live_test_mode) or is_mock_order

    return render_template(
        "payment_checkout.html",
        booking=booking,
        payment=payment,
        razorpay_key_id=rzp_cfg.key_id if rzp_cfg.is_live_test_mode else "",
        local_mode=local_mode,
    )


@payment_bp.route("/payments/verify", methods=["POST"])
@login_required
def verify_payment():
    payment_id_arg = request.form.get("payment_id", type=int)
    order_id = (request.form.get("razorpay_order_id") or "").strip()
    rzp_payment_id = (request.form.get("razorpay_payment_id") or "").strip()
    signature = (request.form.get("razorpay_signature") or "").strip()
    simulate_local = request.form.get("simulate_local") == "1"

    payment = None
    if payment_id_arg:
        payment = db.session.get(Payment, payment_id_arg)
    elif order_id:
        payment = Payment.query.filter_by(razorpay_order_id=order_id).first()

    if not payment:
        abort(404)
    if payment.user_id != current_user.id and current_user.role != Role.PLATFORM_ADMIN:
        abort(403)

    rzp_cfg = RazorpayConfig()
    effective_order_id = order_id or payment.razorpay_order_id or ""
    is_mock_order = effective_order_id.startswith("order_test_")

    if rzp_cfg.is_live_test_mode and not is_mock_order:
        # Real Razorpay Test Mode: require valid HMAC-SHA256 signature
        if not verify_checkout_signature(effective_order_id, rzp_payment_id, signature):
            payment.status = PaymentStatus.FAILED
            db.session.commit()
            flash("Payment signature verification failed. Please retry payment.", "danger")
            return redirect(url_for("booking.booking_detail", booking_id=payment.booking_id))
    elif not simulate_local:
        flash("Missing payment verification parameters.", "danger")
        return redirect(url_for("booking.booking_detail", booking_id=payment.booking_id))

    ok, err = mark_payment_paid(payment, razorpay_payment_id=rzp_payment_id or None)
    if not ok:
        flash(err or "Could not confirm payment.", "danger")
        return redirect(url_for("booking.booking_detail", booking_id=payment.booking_id))

    flash(f"Payment {payment.payment_ref} succeeded! Booking {payment.booking.booking_code} is CONFIRMED.", "success")
    return redirect(url_for("booking.booking_detail", booking_id=payment.booking_id))



# ... existing code ...

@payment_bp.route("/payments/webhook", methods=["POST"])
@csrf.exempt
def razorpay_webhook():
    raw_body = request.get_data()
    sig_header = request.headers.get("X-Razorpay-Signature", "")

    if not verify_webhook_signature(raw_body, sig_header):
        return jsonify({"status": "invalid_signature"}), 400

    payload = request.get_json(silent=True) or {}
    event = payload.get("event", "")

    if event in ("payment.captured", "order.paid"):
        payment_entity = (
            payload.get("payload", {})
            .get("payment", {})
            .get("entity", {})
        )
        order_entity = (
            payload.get("payload", {})
            .get("order", {})
            .get("entity", {})
        )
        order_id = payment_entity.get("order_id") or order_entity.get("id")
        rzp_payment_id = payment_entity.get("id")

        if order_id:
            payment = Payment.query.filter_by(razorpay_order_id=order_id).first()
            if payment:
                mark_payment_paid(payment, razorpay_payment_id=rzp_payment_id)

    return jsonify({"status": "ok"}), 200


@payment_bp.route("/ledger", methods=["GET"])
@facility_scoped
def view_ledger():
    requested_fac_id = request.args.get("facility_id", type=int)
    if (
        requested_fac_id is not None
        and g.scoped_facility_id is not None
        and requested_fac_id != g.scoped_facility_id
    ):
        abort(403)

    target_facility_id = g.scoped_facility_id if g.scoped_facility_id is not None else requested_fac_id

    query = LedgerEntry.query
    if target_facility_id is not None:
        query = query.filter_by(facility_id=target_facility_id)

    entries = query.order_by(LedgerEntry.created_at.desc()).all()
    facilities = Facility.query.order_by(Facility.name.asc()).all() if g.scoped_facility_id is None else []

    credits = sum(e.amount for e in entries if e.direction == "CREDIT")
    debits = sum(e.amount for e in entries if e.direction == "DEBIT")

    return render_template(
        "ledger.html",
        entries=entries,
        facilities=facilities,
        selected_facility_id=target_facility_id,
        total_credits=round(credits, 2),
        total_debits=round(debits, 2),
        net_balance=round(credits - debits, 2),
    )
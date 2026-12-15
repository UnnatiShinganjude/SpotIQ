import hashlib
import hmac
import os
import secrets
from dataclasses import dataclass, field
from flask import current_app, has_app_context

try:
    import razorpay
except ImportError:
    razorpay = None


def _resolve_setting(key: str, default: str = "") -> str:
    """
    Reads settings dynamically from Flask's current_app.config first,
    then falls back to os.getenv() so keys are never missed due to import order.
    """
    if has_app_context():
        val = current_app.config.get(key)
        if val:
            return str(val).strip()
    return os.getenv(key, default).strip()


@dataclass
class RazorpayConfig:
    """
    Loads Razorpay Test API credentials dynamically at instantiation time
    (rather than import time) so .env variables are always picked up.
    """
    key_id: str = field(default_factory=lambda: _resolve_setting("RAZORPAY_KEY_ID", ""))
    key_secret: str = field(default_factory=lambda: _resolve_setting("RAZORPAY_KEY_SECRET", ""))
    webhook_secret: str = field(default_factory=lambda: _resolve_setting("RAZORPAY_WEBHOOK_SECRET", ""))
    currency: str = "INR"

    @property
    def is_live_test_mode(self) -> bool:
        return bool(
            self.key_id
            and self.key_secret
            and not self.key_id.startswith("rzp_test_YOUR_")
            and razorpay is not None
        )


class RazorpayGateway:
    """
    Handles Razorpay Test Mode order creation, HMAC-SHA256 signature verification,
    webhook verification, and refunds—with automatic fallback to Sandbox mode if keys aren't set.
    """

    def __init__(self, config: RazorpayConfig | None = None):
        self.config = config or RazorpayConfig()
        self.client = None
        if self.config.is_live_test_mode:
            self.client = razorpay.Client(auth=(self.config.key_id, self.config.key_secret))

    def create_order(self, amount_inr: float, receipt: str, notes: dict | None = None) -> dict:
        """
        Creates a real payment order in paise (1 INR = 100 paise) on Razorpay servers.
        """
        amount_paise = max(100, int(round(float(amount_inr) * 100)))

        if self.client is not None:
            order = self.client.order.create(
                {
                    "amount": amount_paise,
                    "currency": self.config.currency,
                    "receipt": str(receipt),
                    "payment_capture": 1,
                    "notes": notes or {},
                }
            )
            return {
                "mode": "RAZORPAY_TEST",
                "key_id": self.config.key_id,
                "order_id": order["id"],
                "amount": order["amount"],          # Kept for frontend compatibility
                "amount_paise": order["amount"],
                "amount_inr": round(order["amount"] / 100.0, 2),
                "currency": order["currency"],
                "receipt": str(receipt),
            }

        # Free Built-in Sandbox Mode (only runs if keys are missing from .env)
        mock_order_id = f"order_test_{secrets.token_hex(8)}"
        return {
            "mode": "SANDBOX_MOCK",
            "key_id": "rzp_test_sandbox_free",
            "order_id": mock_order_id,
            "amount": amount_paise,
            "amount_paise": amount_paise,
            "amount_inr": round(amount_paise / 100.0, 2),
            "currency": self.config.currency,
            "receipt": str(receipt),
        }

    def generate_mock_signature(self, order_id: str, payment_id: str) -> str:
        """Generates a valid HMAC-SHA256 signature for Sandbox/Test verification."""
        secret = (self.config.key_secret or "spotiq_free_test_secret").encode("utf-8")
        payload = f"{order_id}|{payment_id}".encode("utf-8")
        return hmac.new(secret, payload, hashlib.sha256).hexdigest()

    def verify_payment_signature(
        self,
        order_id: str,
        payment_id: str,
        signature: str,
    ) -> bool:
        """
        Cryptographically verifies the Razorpay checkout signature server-side.
        """
        if not (order_id and payment_id and signature):
            return False

        if self.client is not None and not order_id.startswith("order_test_"):
            try:
                self.client.utility.verify_payment_signature(
                    {
                        "razorpay_order_id": order_id,
                        "razorpay_payment_id": payment_id,
                        "razorpay_signature": signature,
                    }
                )
                return True
            except Exception:
                return False

        expected = self.generate_mock_signature(order_id, payment_id)
        return hmac.compare_digest(expected, signature)

    def verify_webhook_signature(self, raw_body: bytes, received_signature: str) -> bool:
        """Verifies Razorpay webhook X-Razorpay-Signature header."""
        if not self.config.webhook_secret or not received_signature:
            return False

        expected = hmac.new(
            self.config.webhook_secret.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected, received_signature)

    def refund_payment(self, payment_id: str, amount_inr: float, notes: dict | None = None) -> dict:
        """Issues a full or partial refund via Razorpay Test API (or Sandbox)."""
        amount_paise = max(100, int(round(float(amount_inr) * 100)))

        if self.client is not None and not payment_id.startswith("pay_test_"):
            return self.client.payment.refund(
                payment_id,
                {
                    "amount": amount_paise,
                    "speed": "normal",
                    "notes": notes or {},
                },
            )

        return {
            "id": f"rfnd_test_{secrets.token_hex(8)}",
            "payment_id": payment_id,
            "amount": amount_paise,
            "status": "processed",
        }
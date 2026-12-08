

import hashlib
import hmac
import os
import secrets
from dataclasses import dataclass

try:
    import razorpay
except ImportError:
    razorpay = None


@dataclass
class RazorpayConfig:
    """
    Loads Razorpay Test API credentials from environment variables.
    If no keys are configured (or razorpay SDK is not installed),
    automatically runs in local Sandbox/Mock mode so checkout works out-of-the-box.
    """
    key_id: str = os.getenv("RAZORPAY_KEY_ID", "")
    key_secret: str = os.getenv("RAZORPAY_KEY_SECRET", "")
    currency: str = "INR"

    @property
    def is_live_test_mode(self) -> bool:
        return bool(self.key_id and self.key_secret and razorpay is not None)


class RazorpayGateway:
    """
    Handles Razorpay Test Mode order creation and HMAC-SHA256 payment signature verification,
    with seamless fallback to a built-in free Sandbox simulator when API keys aren't set.
    """

    def __init__(self, config: RazorpayConfig | None = None):
        self.config = config or RazorpayConfig()
        self.client = None
        if self.config.is_live_test_mode:
            self.client = razorpay.Client(auth=(self.config.key_id, self.config.key_secret))

    def create_order(self, amount_inr: float, receipt: str, notes: dict | None = None) -> dict:
        """
        Creates a payment order in paise (1 INR = 100 paise).
        Returns order details compatible with Razorpay Checkout JS or Sandbox UI.
        """
        amount_paise = max(100, int(round(float(amount_inr) * 100)))

        if self.client is not None:
            order = self.client.order.create(
                {
                    "amount": amount_paise,
                    "currency": self.config.currency,
                    "receipt": receipt,
                    "payment_capture": 1,
                    "notes": notes or {},
                }
            )
            return {
                "mode": "RAZORPAY_TEST",
                "key_id": self.config.key_id,
                "order_id": order["id"],
                "amount_paise": order["amount"],
                "amount_inr": round(order["amount"] / 100.0, 2),
                "currency": order["currency"],
                "receipt": receipt,
            }

        # Free Built-in Sandbox Mode (no external keys required)
        mock_order_id = f"order_test_{secrets.token_hex(8)}"
        return {
            "mode": "SANDBOX_MOCK",
            "key_id": "rzp_test_sandbox_free",
            "order_id": mock_order_id,
            "amount_paise": amount_paise,
            "amount_inr": round(amount_paise / 100.0, 2),
            "currency": self.config.currency,
            "receipt": receipt,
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
        Verifies the payment signature returned after checkout to prevent tampering.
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
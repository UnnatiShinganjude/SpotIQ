

import base64
import hashlib
import hmac
import io
import json
import os
from datetime import datetime, timezone

try:
    import qrcode
    import qrcode.image.svg
except ImportError:
    qrcode = None

try:
    from app.models import db
except ImportError:
    from app import db

from app.models.booking import Booking
from app.jobs import check_in_vehicle, check_out_vehicle


def _get_signing_secret() -> bytes:
    secret = os.getenv("SECRET_KEY", "spotiq-qr-gate-signing-secret-key")
    return secret.encode("utf-8")


def generate_qr_token(booking: Booking) -> str:
    """
    Generates a tamper-proof, signed QR gate token for a paid/confirmed booking.
    Format: base64url(json_payload).hmac_sha256_signature
    """
    payload = {
        "bid": booking.id,
        "code": getattr(booking, "booking_code", f"BK-{booking.id}"),
        "fid": booking.facility_id,
        "sid": booking.slot_id,
        "iat": int(datetime.now(timezone.utc).timestamp()),
    }
    raw_json = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    encoded_payload = base64.urlsafe_b64encode(raw_json).decode("ascii").rstrip("=")

    signature = hmac.new(_get_signing_secret(), encoded_payload.encode("ascii"), hashlib.sha256).hexdigest()[:24]
    token = f"{encoded_payload}.{signature}"

    # Persist on booking if column exists
    if hasattr(booking, "qr_token"):
        booking.qr_token = token
    return token


def verify_qr_token(token: str) -> dict:
    """
    Validates a scanned QR token's cryptographic signature and returns its payload.
    Raises ValueError if tampered or malformed.
    """
    if not token or "." not in token:
        raise ValueError("Invalid QR code format.")

    encoded_payload, provided_sig = token.strip().rsplit(".", 1)
    expected_sig = hmac.new(_get_signing_secret(), encoded_payload.encode("ascii"), hashlib.sha256).hexdigest()[:24]

    if not hmac.compare_digest(expected_sig, provided_sig):
        raise ValueError("QR signature verification failed: tampered or counterfeit pass.")

    # Restore base64 padding
    padding = "=" * ((4 - len(encoded_payload) % 4) % 4)
    try:
        decoded = base64.urlsafe_b64decode(encoded_payload + padding).decode("utf-8")
        data = json.loads(decoded)
    except Exception as exc:
        raise ValueError("Corrupted QR payload.") from exc

    if "bid" not in data:
        raise ValueError("Missing booking identifier in QR pass.")
    return data


def render_qr_data_uri(token: str) -> str | None:
    """
    Renders the QR token into a self-contained SVG data URI (or PNG if Pillow is installed)
    so templates can display the QR code directly in an <img> tag without saving temp files.
    """
    if qrcode is None:
        return None

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    qr.add_data(token)
    qr.make(fit=True)

    img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    svg_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/svg+xml;base64,{svg_b64}"


def process_gate_qr_scan(token: str, gate_direction: str = "AUTO") -> dict:
    """
    Processes a QR scan at an ENTRY or EXIT gate:
      - ENTRY: Verifies booking is CONFIRMED, resolves any walk-in conflict,
               starts ParkingSession, and opens entry boom barrier.
      - EXIT:  Computes any overstay penalty charges, closes ParkingSession,
               releases the slot, and opens exit boom barrier.
      - AUTO:  Automatically chooses ENTRY if booking is CONFIRMED, or EXIT if ACTIVE.
    """
    payload = verify_qr_token(token)
    booking = db.session.get(Booking, payload["bid"])
    if not booking:
        raise ValueError("No reservation found matching this QR pass.")

    # Ensure token matches stored booking token if present
    stored_token = getattr(booking, "qr_token", None)
    if stored_token and stored_token != token.strip():
        raise ValueError("This QR pass has been revoked or superseded.")

    direction = (gate_direction or "AUTO").upper()
    status = (getattr(booking, "status", "") or "").upper()

    if direction == "AUTO":
        if status == "CONFIRMED":
            direction = "ENTRY"
        elif status == "ACTIVE":
            direction = "EXIT"
        else:
            raise ValueError(f"QR pass cannot be used because booking status is {status}.")

    if direction == "ENTRY":
        if status != "CONFIRMED":
            raise ValueError(f"Entry denied: booking status is {status} (expected CONFIRMED).")
        res = check_in_vehicle(booking.id)
        return {
            "gate_action": "ENTRY_GRANTED",
            "booking_id": booking.id,
            "booking_code": getattr(booking, "booking_code", f"BK-{booking.id}"),
            "slot_id": res["assigned_slot_id"],
            "conflict_resolved": res.get("conflict_resolved", False),
            "previous_slot_id": res.get("previous_slot_id"),
            "message": (
                f"Entry Gate Opened! Walk-in conflict resolved: reassigned from Slot #{res['previous_slot_id']} "
                f"to Slot #{res['assigned_slot_id']}."
                if res.get("conflict_resolved")
                else f"Entry Gate Opened! Proceed to Slot #{res['assigned_slot_id']}."
            ),
        }

    if direction == "EXIT":
        if status != "ACTIVE":
            raise ValueError(f"Exit denied: vehicle has not checked in (status is {status}).")
        res = check_out_vehicle(booking.id)
        charge = res.get("overstay_charge", 0.0)
        return {
            "gate_action": "EXIT_GRANTED",
            "booking_id": booking.id,
            "booking_code": getattr(booking, "booking_code", f"BK-{booking.id}"),
            "slot_id": booking.slot_id,
            "is_overstay": res.get("is_overstay", False),
            "overstay_minutes": res.get("overstay_minutes", 0),
            "overstay_charge": charge,
            "message": (
                f"Exit Gate Opened! Overstay detected ({res['overstay_minutes']} mins). "
                f"Overstay fee of ₹{charge:.2f} applied."
                if res.get("is_overstay")
                else "Exit Gate Opened! Thank you for parking with SpotIQ."
            ),
        }

    raise ValueError(f"Unsupported gate direction: {gate_direction}")
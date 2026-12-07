"""Vehicle model with Indian RTO license plate validation and verification support."""
import re
from datetime import datetime, timezone
from app import db

# Standard Indian RTO Registration Pattern (e.g., MH12AB1234, DL01CAB9999)
REG_NO_PATTERN = re.compile(r"^[A-Z]{2}[0-9]{1,2}[A-Z]{1,3}[0-9]{1,4}$")


def normalize_reg_no(raw_reg: str) -> str:
    """Strip spaces/hyphens and uppercase the registration number."""
    return re.sub(r"[^A-Za-z0-9]", "", (raw_reg or "")).upper()


def is_valid_reg_no(normalized_reg: str) -> bool:
    """Verify the normalized plate matches standard RTO format."""
    return bool(REG_NO_PATTERN.match(normalized_reg))


def format_reg_no_display(normalized_reg: str) -> str:
    """Format MH12AB1234 -> MH 12 AB 1234 for cleaner UI display."""
    m = re.match(r"^([A-Z]{2})([0-9]{1,2})([A-Z]{1,3})([0-9]{1,4})$", normalized_reg or "")
    if not m:
        return normalized_reg or ""
    return f"{m.group(1)} {m.group(2)} {m.group(3)} {m.group(4)}"


class Vehicle(db.Model):
    __tablename__ = "vehicles"

    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    reg_no = db.Column(db.String(25), unique=True, nullable=False, index=True)
    vehicle_type = db.Column(db.String(20), nullable=False)  # TWO_WHEELER or FOUR_WHEELER
    model_name = db.Column(db.String(80), nullable=True)
    color = db.Column(db.String(40), nullable=True)

    # Verification metadata
    is_verified = db.Column(db.Boolean, nullable=False, default=True, server_default="1")
    verified_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    verified_at = db.Column(db.DateTime, nullable=True, default=lambda: datetime.now(timezone.utc))

    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    owner = db.relationship("User", foreign_keys=[owner_id], backref="vehicles")
    verified_by = db.relationship("User", foreign_keys=[verified_by_id])

    @property
    def formatted_reg_no(self) -> str:
        return format_reg_no_display(self.reg_no)
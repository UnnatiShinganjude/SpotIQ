
import re
from datetime import datetime, timezone
from app import db


REG_NO_PATTERN = re.compile(r"^[A-Z]{2}[0-9]{1,2}[A-Z]{1,3}[0-9]{1,4}$")


def normalize_reg_no(raw_reg: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", (raw_reg or "")).upper()


def is_valid_reg_no(normalized_reg: str) -> bool:
    return bool(REG_NO_PATTERN.match(normalized_reg))


class Vehicle(db.Model):
    __tablename__ = "vehicles"

    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    reg_no = db.Column(db.String(25), unique=True, nullable=False, index=True)
    vehicle_type = db.Column(db.String(20), nullable=False)  # TWO_WHEELER or FOUR_WHEELER
    model_name = db.Column(db.String(80), nullable=True)
    color = db.Column(db.String(40), nullable=True)
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    owner = db.relationship("User", backref="vehicles")
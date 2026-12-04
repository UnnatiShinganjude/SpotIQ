"""User model and role definitions for SpotIQ.

Professional upgrade notes
--------------------------
* Role helpers (is_customer, is_staff_member, ...) so views never compare raw strings.
* Account lockout fields (failed_login_attempts, locked_until) to slow brute-force attacks.
* last_login_at / updated_at audit columns.
* Email / name / phone are normalised automatically on assignment.
* Deactivated users are logged out automatically (user_loader returns None).

NOTE: this file adds 4 new columns. If your SQLite database already exists, run
the ALTER TABLE statements from the upgrade notes (or recreate the DB in dev).
"""
from datetime import datetime, timedelta, timezone
from typing import Optional

from flask_login import UserMixin
from sqlalchemy.orm import validates
from werkzeug.security import generate_password_hash, check_password_hash

from app import db, login_manager


class Role:
    CUSTOMER = "CUSTOMER"
    STAFF = "STAFF"
    FACILITY_ADMIN = "FACILITY_ADMIN"
    PLATFORM_ADMIN = "PLATFORM_ADMIN"

    ALL = (CUSTOMER, STAFF, FACILITY_ADMIN, PLATFORM_ADMIN)
    STAFF_ROLES = (STAFF, FACILITY_ADMIN, PLATFORM_ADMIN)   # anyone who works on a facility
    ADMIN_ROLES = (FACILITY_ADMIN, PLATFORM_ADMIN)

    @classmethod
    def is_valid(cls, role: str) -> bool:
        return role in cls.ALL


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    """SQLite returns naive datetimes; treat them as UTC."""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class User(UserMixin, db.Model):
    __tablename__ = "users"
    __table_args__ = (
        db.CheckConstraint(
            "role IN ('CUSTOMER','STAFF','FACILITY_ADMIN','PLATFORM_ADMIN')",
            name="ck_users_role",
        ),
    )

    MAX_FAILED_ATTEMPTS = 5
    LOCK_MINUTES = 15

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(150), unique=True, nullable=False, index=True)
    phone = db.Column(db.String(25), nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(30), nullable=False, default=Role.CUSTOMER, index=True)
    facility_id = db.Column(db.Integer, nullable=True, index=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    # --- security / audit (new) ---
    failed_login_attempts = db.Column(
        db.Integer, nullable=False, default=0, server_default="0"
    )
    locked_until = db.Column(db.DateTime, nullable=True)
    last_login_at = db.Column(db.DateTime, nullable=True)

    created_at = db.Column(
        db.DateTime, nullable=False, default=_utcnow
    )
    updated_at = db.Column(
        db.DateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )

    # ------------------------------------------------------------------ #
    # Normalisation
    # ------------------------------------------------------------------ #
    @validates("email")
    def _normalise_email(self, _key, value):
        return (value or "").strip().lower()

    @validates("name", "phone")
    def _strip_text(self, _key, value):
        return (value or "").strip()

    # ------------------------------------------------------------------ #
    # Passwords
    # ------------------------------------------------------------------ #
    def set_password(self, password: str) -> None:
        self.password_hash = generate_password_hash(password)

    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)

    # ------------------------------------------------------------------ #
    # Roles
    # ------------------------------------------------------------------ #
    def has_role(self, *roles: str) -> bool:
        return self.role in roles

    @property
    def is_customer(self) -> bool:
        return self.role == Role.CUSTOMER

    @property
    def is_staff_member(self) -> bool:
        return self.role == Role.STAFF

    @property
    def is_facility_admin(self) -> bool:
        return self.role == Role.FACILITY_ADMIN

    @property
    def is_platform_admin(self) -> bool:
        return self.role == Role.PLATFORM_ADMIN

    @property
    def is_any_admin(self) -> bool:
        return self.role in Role.ADMIN_ROLES

    # ------------------------------------------------------------------ #
    # Lockout / login bookkeeping
    # ------------------------------------------------------------------ #
    @property
    def is_locked(self) -> bool:
        locked_until = _as_utc(self.locked_until)
        return locked_until is not None and locked_until > _utcnow()

    @property
    def lock_remaining_minutes(self) -> int:
        locked_until = _as_utc(self.locked_until)
        if locked_until is None:
            return 0
        seconds = (locked_until - _utcnow()).total_seconds()
        return max(1, int(seconds // 60) + 1) if seconds > 0 else 0

    def record_failed_login(self) -> None:
        self.failed_login_attempts = (self.failed_login_attempts or 0) + 1
        if self.failed_login_attempts >= self.MAX_FAILED_ATTEMPTS:
            self.locked_until = _utcnow() + timedelta(minutes=self.LOCK_MINUTES)
            self.failed_login_attempts = 0

    def record_successful_login(self) -> None:
        self.failed_login_attempts = 0
        self.locked_until = None
        self.last_login_at = _utcnow()

    # ------------------------------------------------------------------ #
    # Misc
    # ------------------------------------------------------------------ #
    def to_public_dict(self) -> dict:
        """Safe representation for JSON / logs (never includes the hash)."""
        return {
            "id": self.id,
            "name": self.name,
            "email": self.email,
            "role": self.role,
            "facility_id": self.facility_id,
            "is_active": self.is_active,
        }

    def __repr__(self) -> str:
        return f"<User {self.id} {self.email} {self.role}>"


@login_manager.user_loader
def load_user(user_id: str):
    try:
        user = db.session.get(User, int(user_id))
    except (TypeError, ValueError):
        return None
    # A deactivated account is logged out on its next request.
    if user is not None and not user.is_active:
        return None
    return user
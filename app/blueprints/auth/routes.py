"""Authentication, registration and role-based dashboards for SpotIQ.

Drop-in replacement for app/blueprints/auth/routes.py
"""
import re
from collections import defaultdict
from datetime import timedelta
from functools import wraps
from urllib.parse import urljoin, urlparse

from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required, login_user, logout_user
from sqlalchemy import case, func, or_
from sqlalchemy.exc import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash

from app import db
from app.models.booking import Booking, BookingStatus
from app.models.facility import Facility, FacilityStatus
from app.models.slot import Slot, SlotStatus
from app.models.user import Role, User
from app.models.vehicle import Vehicle
from app.services.booking_service import expire_stale_holds, get_revenue_summary, utc_now

auth_bp = Blueprint("auth", __name__)

# --------------------------------------------------------------------------- #
# Validation rules
# --------------------------------------------------------------------------- #
EMAIL_REGEX = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9\-]+(?:\.[a-z0-9\-]+)*\.[a-z]{2,}$")
SELF_SIGNUP_ROLES = (Role.CUSTOMER, Role.FACILITY_ADMIN)
PORTALS = ("customer", "admin")

COMMON_PASSWORDS = {
    "password", "password1", "password123", "password@123", "passw0rd",
    "12345678", "123456789", "1234567890", "qwerty123", "qwertyuiop",
    "iloveyou", "admin123", "welcome123", "letmein123", "abc12345",
    "spotiq123", "spotiq@123",
}

# Used to keep response time similar whether or not the e-mail exists.
_DUMMY_HASH = generate_password_hash("spotiq-timing-equaliser")


def validate_name(raw: str) -> tuple[str, str | None]:
    name = re.sub(r"\s+", " ", (raw or "").strip())
    if len(name) < 2 or len(name) > 120:
        return name, "Full name must be 2–120 characters."
    if not all(ch.isalpha() or ch in " .'-" for ch in name):
        return name, "Name can contain only letters, spaces, apostrophes, dots and hyphens."
    if sum(ch.isalpha() for ch in name) < 2:
        return name, "Please enter your real name."
    return name, None


def validate_email(raw: str) -> tuple[str, str | None]:
    email = (raw or "").strip().lower()
    if not email or len(email) > 254 or ".." in email or not EMAIL_REGEX.match(email):
        return email, "Enter a valid email address."
    return email, None


def normalize_phone(raw: str) -> str | None:
    """Return +91XXXXXXXXXX for Indian mobiles, E.164 for international, else None."""
    cleaned = re.sub(r"[\s\-().]", "", raw or "")
    m = re.fullmatch(r"(?:\+91|91|0)?([6-9]\d{9})", cleaned)
    if m:
        return "+91" + m.group(1)
    if re.fullmatch(r"\+[1-9]\d{9,14}", cleaned):
        return cleaned
    return None


def validate_password(password: str, name: str, email: str) -> str | None:
    if len(password) < 8:
        return "Password must be at least 8 characters."
    if len(password) > 128:
        return "Password must be at most 128 characters."
    if any(ch.isspace() for ch in password):
        return "Password cannot contain spaces."
    if not re.search(r"[a-z]", password) or not re.search(r"[A-Z]", password):
        return "Password needs both uppercase and lowercase letters."
    if not re.search(r"\d", password):
        return "Password needs at least one number."
    if password.lower() in COMMON_PASSWORDS:
        return "That password is too common. Choose something harder to guess."
    local = email.split("@")[0]
    if len(local) >= 4 and local in password.lower():
        return "Password must not contain your email name."
    first = name.split(" ")[0].lower() if name else ""
    if len(first) >= 4 and first in password.lower():
        return "Password must not contain your name."
    return None


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def is_safe_url(target: str) -> bool:
    """Only allow redirects to the same host (prevents open-redirect attacks)."""
    if not target:
        return False
    ref = urlparse(request.host_url)
    test = urlparse(urljoin(request.host_url, target))
    return test.scheme in ("http", "https") and ref.netloc == test.netloc


def role_required(*roles: str):
    """Restrict a route to specific SpotIQ roles."""
    def decorator(f):
        @wraps(f)
        @login_required
        def wrapper(*args, **kwargs):
            if not current_user.has_role(*roles):
                flash("You do not have permission to open that workspace.", "danger")
                return redirect(url_for("auth.dashboard"))
            return f(*args, **kwargs)
        return wrapper
    return decorator


def _is_ops_user(user: User) -> bool:
    return bool(user.is_any_admin or user.is_staff_member)


def _get_role_redirect(user: User) -> str:
    return url_for("auth.admin_dashboard" if _is_ops_user(user) else "auth.customer_dashboard")


def _render_login(**ctx):
    ctx.setdefault("errors", {})
    ctx.setdefault("email", "")
    ctx.setdefault("portal", "customer")
    ctx.setdefault("next_page", "")
    return render_template("login.html", **ctx)


def _render_signup(**ctx):
    ctx.setdefault("errors", {})
    ctx.setdefault("form", {})
    return render_template("signup.html", **ctx)


# --------------------------------------------------------------------------- #
# Authentication
# --------------------------------------------------------------------------- #
@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(_get_role_redirect(current_user))

    if request.method == "GET":
        portal = (request.args.get("portal") or "customer").lower()
        return _render_login(
            portal=portal if portal in PORTALS else "customer",
            next_page=request.args.get("next", ""),
        )

    email = (request.form.get("email") or "").strip().lower()
    password = request.form.get("password") or ""
    remember = bool(request.form.get("remember"))
    portal = (request.form.get("portal") or "customer").lower()
    portal = portal if portal in PORTALS else "customer"
    next_page = request.form.get("next") or ""
    ctx = {"email": email, "portal": portal, "next_page": next_page}

    errors = {}
    if not email:
        errors["email"] = "Enter your email address."
    elif not EMAIL_REGEX.match(email) or len(email) > 254:
        errors["email"] = "Enter a valid email address."
    if not password:
        errors["password"] = "Enter your password."
    if errors:
        return _render_login(errors=errors, **ctx), 400

    user = User.query.filter_by(email=email).first()

    if user and user.is_locked:
        flash(
            f"Account temporarily locked after repeated failed attempts. "
            f"Try again in {user.lock_remaining_minutes} minute(s).",
            "danger",
        )
        return _render_login(**ctx), 429

    if user is None:
        check_password_hash(_DUMMY_HASH, password)  # equalise timing
        flash("Invalid email or password.", "danger")
        return _render_login(**ctx), 401

    if not user.check_password(password):
        user.record_failed_login()
        db.session.commit()
        if user.is_locked:
            flash(
                f"Too many failed attempts. Your account is locked for {User.LOCK_MINUTES} minutes.",
                "danger",
            )
            return _render_login(**ctx), 429
        flash("Invalid email or password.", "danger")
        return _render_login(**ctx), 401

    if not user.is_active:
        flash("Your account has been deactivated. Please contact SpotIQ support.", "danger")
        return _render_login(**ctx), 403

    # Credentials are valid - make sure they used the right portal.
    if portal == "admin" and not _is_ops_user(user):
        flash("This is a driver account. Please use the Driver sign-in tab.", "danger")
        return _render_login(**{**ctx, "portal": "customer"}), 403
    if portal == "customer" and _is_ops_user(user):
        flash("This is an operator account. Please use the Operator sign-in tab.", "danger")
        return _render_login(**{**ctx, "portal": "admin"}), 403

    user.record_successful_login()
    db.session.commit()
    login_user(user, remember=remember, duration=timedelta(days=14))
    flash(f"Welcome back, {user.name.split(' ')[0]}!", "success")

    if next_page and is_safe_url(next_page):
        return redirect(next_page)
    return redirect(_get_role_redirect(user))


@auth_bp.route("/register", methods=["GET", "POST"])
def register():
    if current_user.is_authenticated:
        return redirect(_get_role_redirect(current_user))

    if request.method == "GET":
        preset = (request.args.get("type") or "").upper()
        return _render_signup(form={"account_type": preset if preset in SELF_SIGNUP_ROLES else Role.CUSTOMER})

    name, name_err = validate_name(request.form.get("name"))
    email, email_err = validate_email(request.form.get("email"))
    raw_phone = request.form.get("phone") or ""
    phone = normalize_phone(raw_phone)
    password = request.form.get("password") or ""
    confirm = request.form.get("confirm_password") or ""
    account_type = (request.form.get("account_type") or Role.CUSTOMER).strip().upper()
    accepted_terms = bool(request.form.get("terms"))

    form = {"name": name, "email": email, "phone": raw_phone.strip(), "account_type": account_type}
    errors: dict[str, str] = {}

    if name_err:
        errors["name"] = name_err
    if email_err:
        errors["email"] = email_err
    if phone is None:
        errors["phone"] = "Enter a valid mobile number (e.g. 98765 43210 or +91 98765 43210)."
    if account_type not in SELF_SIGNUP_ROLES:
        errors["account_type"] = "Choose a valid account type."
        form["account_type"] = Role.CUSTOMER

    pw_err = validate_password(password, name, email)
    if pw_err:
        errors["password"] = pw_err
    elif password != confirm:
        errors["confirm_password"] = "Passwords do not match."

    if not accepted_terms:
        errors["terms"] = "You must accept the Terms of Service and Privacy Policy."

    if not errors:
        if User.query.filter_by(email=email).first():
            errors["email"] = "An account with this email already exists. Try signing in."
        elif User.query.filter_by(phone=phone).first():
            errors["phone"] = "This phone number is already linked to another account."

    if errors:
        return _render_signup(errors=errors, form=form), 400

    try:
        user = User(name=name, email=email, phone=phone, role=account_type, is_active=True)
        user.set_password(password)
        user.record_successful_login()
        db.session.add(user)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        errors["email"] = "An account with this email or phone already exists."
        return _render_signup(errors=errors, form=form), 409
    except Exception:  # noqa: BLE001 - never leak internals to the browser
        db.session.rollback()
        current_app.logger.exception("Registration failed")
        flash("We couldn't create your account right now. Please try again.", "danger")
        return _render_signup(form=form), 500

    login_user(user)
    if account_type == Role.FACILITY_ADMIN:
        flash("Account created! Register your parking facility to get started.", "success")
    else:
        flash("Account created! Add your vehicle to start booking.", "success")
    return redirect(_get_role_redirect(user))


@auth_bp.route("/logout", methods=["POST"])
@login_required
def logout():
    """Log out via POST only (CSRF protected)."""
    logout_user()
    flash("You have been signed out.", "info")
    return redirect(url_for("auth.login"))


@auth_bp.route("/dashboard")
@login_required
def dashboard():
    """Traffic controller: sends each user to their own workspace."""
    return redirect(_get_role_redirect(current_user))


# --------------------------------------------------------------------------- #
# Customer dashboard
# --------------------------------------------------------------------------- #
@auth_bp.route("/customer/dashboard")
@role_required(Role.CUSTOMER)
def customer_dashboard():
    expire_stale_holds()
    now = utc_now()
    uid = current_user.id

    live_statuses = (BookingStatus.ACTIVE, BookingStatus.CONFIRMED, BookingStatus.PENDING_PAYMENT)
    active_booking = (
        Booking.query.filter(
            Booking.user_id == uid,
            Booking.status.in_(live_statuses),
            Booking.end_time >= now,
        )
        .order_by(case((Booking.status == BookingStatus.ACTIVE, 0), else_=1), Booking.start_time.asc())
        .first()
    )

    paid_statuses = (BookingStatus.CONFIRMED, BookingStatus.ACTIVE, BookingStatus.COMPLETED)
    total_spent = (
        db.session.query(func.coalesce(func.sum(Booking.estimated_amount), 0.0))
        .filter(Booking.user_id == uid, Booking.status.in_(paid_statuses))
        .scalar()
    )
    vehicles = Vehicle.query.filter_by(owner_id=uid).order_by(Vehicle.created_at.desc()).all()

    stats = {
        "total_bookings": Booking.query.filter_by(user_id=uid).count(),
        "completed": Booking.query.filter_by(user_id=uid, status=BookingStatus.COMPLETED).count(),
        "upcoming": Booking.query.filter(
            Booking.user_id == uid,
            Booking.status == BookingStatus.CONFIRMED,
            Booking.start_time > now,
        ).count(),
        "total_spent": round(float(total_spent or 0.0), 2),
        "verified_vehicles": sum(1 for v in vehicles if v.is_verified),
    }
    recent_bookings = (
        Booking.query.filter_by(user_id=uid).order_by(Booking.created_at.desc()).limit(8).all()
    )
    return render_template(
        "customer_dashboard.html",
        active_booking=active_booking,
        recent_bookings=recent_bookings,
        vehicles=vehicles,
        stats=stats,
        now=now,
    )


# --------------------------------------------------------------------------- #
# Admin / operations dashboard
# --------------------------------------------------------------------------- #
def _managed_facilities(user: User) -> list[Facility]:
    """Facilities this operator may see. Platform admin = all; others = own/assigned only."""
    if user.is_platform_admin:
        return Facility.query.order_by(Facility.name.asc()).all()
    conditions = []
    if user.facility_id:
        conditions.append(Facility.id == user.facility_id)
    if user.is_facility_admin:
        conditions.append(Facility.owner_id == user.id)
    if not conditions:
        return []
    return Facility.query.filter(or_(*conditions)).order_by(Facility.name.asc()).all()


def _ops_metrics(scope_id: int | None, now) -> dict:
    """Live utilisation numbers. scope_id=None means platform-wide (platform admin only)."""
    def slots(q):
        return q.filter(Slot.facility_id == scope_id) if scope_id is not None else q

    def bookings(q):
        return q.filter(Booking.facility_id == scope_id) if scope_id is not None else q

    total_slots = slots(Slot.query).count()
    active_slots = slots(Slot.query.filter(Slot.status == SlotStatus.ACTIVE)).count()

    # Vehicles physically inside (checked in), including those past their end time.
    occupied = bookings(Booking.query.filter(Booking.status == BookingStatus.ACTIVE)).count()
    overstaying = bookings(
        Booking.query.filter(Booking.status == BookingStatus.ACTIVE, Booking.end_time < now)
    ).count()
    # Slots held right now for someone who hasn't arrived yet.
    reserved_now = bookings(
        Booking.query.filter(
            Booking.status.in_((BookingStatus.CONFIRMED, BookingStatus.PENDING_PAYMENT)),
            Booking.start_time <= now,
            Booking.end_time > now,
        )
    ).count()
    upcoming = bookings(
        Booking.query.filter(Booking.status == BookingStatus.CONFIRMED, Booking.start_time > now)
    ).count()
    pending_holds = bookings(
        Booking.query.filter(Booking.status == BookingStatus.PENDING_PAYMENT)
    ).count()

    in_use = occupied + reserved_now
    return {
        "total_slots": total_slots,
        "active_slots": active_slots,
        "occupied": occupied,
        "reserved_now": reserved_now,
        "available": max(0, active_slots - in_use),
        "utilization": min(100, round(in_use / active_slots * 100)) if active_slots else 0,
        "overstaying": overstaying,
        "upcoming": upcoming,
        "pending_holds": pending_holds,
    }


def _daily_revenue(scope_id: int | None, now) -> list[dict]:
    start = (now - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
    q = Booking.query.filter(
        Booking.status.in_((BookingStatus.CONFIRMED, BookingStatus.ACTIVE, BookingStatus.COMPLETED)),
        Booking.created_at >= start,
    )
    if scope_id is not None:
        q = q.filter(Booking.facility_id == scope_id)

    totals: dict = defaultdict(float)
    for b in q.all():
        totals[b.created_at.date()] += float(b.estimated_amount or 0.0)

    peak = max(totals.values(), default=0.0)
    days = []
    for i in range(7):
        d = (start + timedelta(days=i)).date()
        amount = round(totals.get(d, 0.0), 2)
        pct = max(4, round(amount / peak * 100)) if peak and amount else 0
        days.append({"label": d.strftime("%a"), "date": d.strftime("%d %b"), "amount": amount, "pct": pct})
    return days


_ZERO_METRICS = {
    "total_slots": 0, "active_slots": 0, "occupied": 0, "reserved_now": 0, "available": 0,
    "utilization": 0, "overstaying": 0, "upcoming": 0, "pending_holds": 0,
}
_ZERO_REVENUE = {"today_revenue": 0.0, "week_revenue": 0.0, "today_bookings": 0, "week_bookings": 0}


@auth_bp.route("/admin/dashboard")
@role_required(Role.STAFF, Role.FACILITY_ADMIN, Role.PLATFORM_ADMIN)
def admin_dashboard():
    expire_stale_holds()
    now = utc_now()
    is_platform = current_user.is_platform_admin

    facilities = _managed_facilities(current_user)

    # Facility switcher. Non-platform operators are always pinned to one of THEIR facilities.
    requested_id = request.args.get("facility_id", type=int)
    selected = next((f for f in facilities if f.id == requested_id), None)
    if selected is None and not is_platform and facilities:
        selected = facilities[0]

    has_scope = is_platform or selected is not None
    scope_id = selected.id if selected else None

    if has_scope:
        metrics = _ops_metrics(scope_id, now)
        revenue = get_revenue_summary(facility_id=scope_id)
        daily_revenue = _daily_revenue(scope_id, now)
        recent_q = Booking.query
        if scope_id is not None:
            recent_q = recent_q.filter(Booking.facility_id == scope_id)
        recent_bookings = recent_q.order_by(Booking.created_at.desc()).limit(8).all()
    else:  # operator with no facility yet - never fall back to platform-wide data
        metrics, revenue, daily_revenue, recent_bookings = dict(_ZERO_METRICS), dict(_ZERO_REVENUE), [], []

    pending_facilities = []
    customer_count = 0
    if is_platform:
        pending_facilities = (
            Facility.query.filter_by(status=FacilityStatus.PENDING)
            .order_by(Facility.created_at.desc())
            .limit(5)
            .all()
        )
        customer_count = User.query.filter_by(role=Role.CUSTOMER).count()

    return render_template(
        "admin_dashboard.html",
        facilities=facilities,
        selected=selected,
        has_scope=has_scope,
        metrics=metrics,
        revenue=revenue,
        daily_revenue=daily_revenue,
        recent_bookings=recent_bookings,
        pending_facilities=pending_facilities,
        customer_count=customer_count,
        is_platform=is_platform,
        now=now,
    )

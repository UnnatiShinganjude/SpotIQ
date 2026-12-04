"""Authentication, Registration, and Role-Based Dashboard Routes for SpotIQ."""
import re
from urllib.parse import urlparse, urljoin
from functools import wraps

from flask import (
    Blueprint,
    render_template,
    redirect,
    url_for,
    flash,
    request,
    abort,
)
from flask_login import (
    login_user,
    logout_user,
    login_required,
    current_user,
)
from sqlalchemy.exc import IntegrityError

from app import db
from app.models.user import User, Role

auth_bp = Blueprint("auth", __name__)

# Validation Regex Patterns
EMAIL_REGEX = re.compile(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$")
PHONE_REGEX = re.compile(r"^\+?[0-9]{10,15}$")
PASSWORD_STRENGTH_REGEX = re.compile(r"^(?=.*[A-Za-z])(?=.*\d).{8,}$")


def is_safe_url(target: str) -> bool:
    """Ensure the redirect target belongs to the same host to prevent Open Redirect attacks."""
    if not target:
        return False
    ref_url = urlparse(request.host_url)
    test_url = urlparse(urljoin(request.host_url, target))
    return test_url.scheme in ("http", "https") and ref_url.netloc == test_url.netloc


def role_required(*roles: str):
    """Decorator to restrict route access to specific SpotIQ roles."""
    def decorator(f):
        @wraps(f)
        @login_required
        def decorated_function(*args, **kwargs):
            if not current_user.has_role(*roles):
                flash("You do not have permission to access that workspace.", "danger")
                return redirect(url_for("auth.dashboard"))
            return f(*args, **kwargs)
        return decorated_function
    return decorator


def _get_role_redirect(user: User) -> str:
    """Determine the appropriate landing dashboard based on user role."""
    if user.is_any_admin or user.is_staff_member:
        return url_for("auth.admin_dashboard")
    return url_for("auth.customer_dashboard")


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    """Unified login endpoint that routes Customers and Admins to their respective UIs."""
    if current_user.is_authenticated:
        return redirect(_get_role_redirect(current_user))

    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        remember = bool(request.form.get("remember"))
        next_page = request.form.get("next") or request.args.get("next")

        if not email or not password:
            flash("Please provide both your email address and password.", "danger")
            return render_template(["login.html", "auth/login.html"], email=email)

        user = User.query.filter_by(email=email).first()

        # Check if account exists and is currently locked
        if user and user.is_locked:
            mins = user.lock_remaining_minutes
            flash(
                f"Account temporarily locked due to multiple failed attempts. Try again in {mins} minute(s).",
                "danger",
            )
            return render_template(["login.html", "auth/login.html"], email=email)

        # Verify credentials
        if user is None or not user.check_password(password):
            if user is not None:
                user.record_failed_login()
                db.session.commit()
                if user.is_locked:
                    flash(
                        f"Too many failed attempts. Your account is locked for {User.LOCK_MINUTES} minutes.",
                        "danger",
                    )
                    return render_template(["login.html", "auth/login.html"], email=email)

            # Generic error message to prevent user enumeration
            flash("Invalid email address or password.", "danger")
            return render_template(["login.html", "auth/login.html"], email=email)

        # Check account status
        if not user.is_active:
            flash("Your account has been deactivated. Please contact SpotIQ support.", "danger")
            return render_template(["login.html", "auth/login.html"], email=email)

        # Record successful login & reset lockout counters
        user.record_successful_login()
        db.session.commit()
        login_user(user, remember=remember)

        flash(f"Welcome back, {user.name}!", "success")

        if next_page and is_safe_url(next_page):
            return redirect(next_page)

        return redirect(_get_role_redirect(user))

    return render_template(["login.html", "auth/login.html"])


@auth_bp.route("/register", methods=["GET", "POST"])
def register():
    """Registration endpoint with strict field validation and role assignment."""
    if current_user.is_authenticated:
        return redirect(_get_role_redirect(current_user))

    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        email = (request.form.get("email") or "").strip().lower()
        phone = re.sub(r"[\s\-()]", "", request.form.get("phone") or "")
        password = request.form.get("password") or ""
        confirm_password = request.form.get("confirm_password") or ""
        account_type = (request.form.get("account_type") or Role.CUSTOMER).strip().upper()

        form_data = {"name": name, "email": email, "phone": phone, "account_type": account_type}
        errors = []

        # 1. Name Validation
        if len(name) < 2 or len(name) > 120:
            errors.append("Full name must be between 2 and 120 characters.")

        # 2. Email Validation
        if not EMAIL_REGEX.match(email):
            errors.append("Please enter a valid email address.")

        # 3. Phone Validation
        if not PHONE_REGEX.match(phone):
            errors.append("Phone number must contain 10 to 15 digits (optional '+' prefix).")

        # 4. Password Validation
        if not PASSWORD_STRENGTH_REGEX.match(password):
            errors.append("Password must be at least 8 characters long and include both letters and numbers.")
        elif password != confirm_password:
            errors.append("Passwords do not match.")

        # 5. Role Validation (Only allow CUSTOMER or FACILITY_ADMIN self-signup; PLATFORM_ADMIN is restricted)
        allowed_signup_roles = (Role.CUSTOMER, Role.FACILITY_ADMIN)
        if account_type not in allowed_signup_roles:
            account_type = Role.CUSTOMER

        # 6. Check Uniqueness
        if not errors and User.query.filter_by(email=email).first():
            errors.append("An account with this email address already exists.")

        if errors:
            for err in errors:
                flash(err, "danger")
            return render_template(["signup.html", "auth/signup.html"], form=form_data)

        try:
            new_user = User(
                name=name,
                email=email,
                phone=phone,
                role=account_type,
                is_active=True,
            )
            new_user.set_password(password)
            new_user.record_successful_login()

            db.session.add(new_user)
            db.session.commit()

            login_user(new_user)
            flash("Account created successfully! Welcome to SpotIQ.", "success")
            return redirect(_get_role_redirect(new_user))

        except IntegrityError:
            db.session.rollback()
            flash("An account with this email already exists.", "danger")
            return render_template(["signup.html", "auth/signup.html"], form=form_data)
        except Exception:
            db.session.rollback()
            flash("An unexpected error occurred while creating your account. Please try again.", "danger")
            return render_template(["signup.html", "auth/signup.html"], form=form_data)

    return render_template(["signup.html", "auth/signup.html"], form={})


@auth_bp.route("/logout", methods=["POST"])
@login_required
def logout():
    """Securely log out the user via POST (CSRF protected)."""
    logout_user()
    flash("You have been logged out safely.", "info")
    return redirect(url_for("auth.login"))


@auth_bp.route("/dashboard")
@login_required
def dashboard():
    """Central traffic controller routing users to their role-specific workspace."""
    return redirect(_get_role_redirect(current_user))


@auth_bp.route("/customer/dashboard")
@role_required(Role.CUSTOMER)
def customer_dashboard():
    """Dedicated Customer Workspace UI."""
    # Placeholder context metrics; replace with live queries from Booking/Facility models
    context = {
        "active_booking": None,
        "recent_bookings": [],
        "nearby_facilities": [],
        "wallet_balance": 0.00,
    }
    return render_template("customer_dashboard.html", **context)


@auth_bp.route("/admin/dashboard")
@role_required(Role.STAFF, Role.FACILITY_ADMIN, Role.PLATFORM_ADMIN)
def admin_dashboard():
    """Dedicated Admin & Operations Workspace UI."""
    # Placeholder operational metrics; replace with live Facility/Slot/Revenue queries
    metrics = {
        "total_facilities": 0,
        "total_slots": 0,
        "occupied_slots": 0,
        "available_slots": 0,
        "today_revenue": 0.00,
        "active_sessions": 0,
    }
    return render_template("admin_dashboard.html", metrics=metrics)
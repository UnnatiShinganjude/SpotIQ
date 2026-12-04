
from urllib.parse import urlparse
from flask import Blueprint, render_template, redirect, url_for, flash, request
from flask_login import login_user, logout_user, login_required, current_user
from app import db
from app.models.user import User, Role

auth_bp = Blueprint("auth", __name__)


def _role_home_endpoint(role: str) -> str:
    if role == Role.PLATFORM_ADMIN:
        return "auth.dashboard"
    if role == Role.FACILITY_ADMIN:
        return "auth.dashboard"
    if role == Role.STAFF:
        return "auth.dashboard"
    return "auth.dashboard"


def _is_safe_next_url(target: str) -> bool:
    if not target:
        return False
    parsed = urlparse(target)
    return not parsed.netloc and not parsed.scheme and target.startswith("/")


@auth_bp.route("/register", methods=["GET", "POST"])
def register():
    if current_user.is_authenticated:
        return redirect(url_for(_role_home_endpoint(current_user.role)))

    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        email = (request.form.get("email") or "").strip().lower()
        phone = (request.form.get("phone") or "").strip()
        password = request.form.get("password") or ""

        if not name or not email or not phone or not password:
            flash("All fields are required.", "danger")
            return render_template("signup.html"), 400

        if len(password) < 8:
            flash("Password must be at least 8 characters long.", "danger")
            return render_template("signup.html"), 400

        existing_user = User.query.filter_by(email=email).first()
        if existing_user:
            flash("An account with this email already exists.", "danger")
            return render_template("signup.html"), 400

        user = User(
            name=name,
            email=email,
            phone=phone,
            role=Role.CUSTOMER,
            is_active=True,
        )
        user.set_password(password)

        db.session.add(user)
        db.session.commit()

        flash("Registration successful. Please log in.", "success")
        return redirect(url_for("auth.login"))

    return render_template("signup.html")


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for(_role_home_endpoint(current_user.role)))

    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""

        user = User.query.filter_by(email=email).first()
        if not user or not user.check_password(password):
            flash("Invalid email or password.", "danger")
            return render_template("login.html"), 401

        if not user.is_active:
            flash("This account is inactive. Contact support.", "danger")
            return render_template("login.html"), 403

        login_user(user)
        flash(f"Welcome back, {user.name}!", "success")

        next_url = request.form.get("next") or request.args.get("next")
        if _is_safe_next_url(next_url):
            return redirect(next_url)

        return redirect(url_for(_role_home_endpoint(user.role)))

    return render_template("login.html")


@auth_bp.route("/logout", methods=["GET", "POST"])
@login_required
def logout():
    logout_user()
    flash("You have been logged out.", "info")
    return redirect(url_for("auth.login"))


@auth_bp.route("/dashboard")
@login_required
def dashboard():
    return render_template("dashboard.html", user=current_user)
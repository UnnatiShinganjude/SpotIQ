from flask import Flask, redirect, url_for
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, current_user
from flask_wtf.csrf import CSRFProtect
from sqlalchemy import inspect, text
from config import Config

db = SQLAlchemy()
login_manager = LoginManager()
csrf = CSRFProtect()

login_manager.login_view = "auth.login"
login_manager.login_message = "Please log in to access this page."
login_manager.login_message_category = "warning"


def _sync_sqlite_schema() -> None:
    """Safely add any newly introduced model columns to an existing SQLite DB."""
    if db.engine.dialect.name != "sqlite":
        return

    inspector = inspect(db.engine)
    existing_tables = inspector.get_table_names()

    migrations = {
        "vehicles": {
            "is_verified": "BOOLEAN NOT NULL DEFAULT 1",
            "verified_by_id": "INTEGER",
            "verified_at": "DATETIME",
        },
        "users": {
            "failed_login_attempts": "INTEGER NOT NULL DEFAULT 0",
            "locked_until": "DATETIME",
            "last_login_at": "DATETIME",
            "updated_at": "DATETIME",
        },
        "violations": {
            "facility_id": "INTEGER",
            "offender_reg_no": "VARCHAR(32)",
            "status": "VARCHAR(20) NOT NULL DEFAULT 'OPEN'",
            "reported_by": "INTEGER",
            "resolved_at": "DATETIME",
        },
    }

    with db.engine.begin() as conn:
        for table_name, columns in migrations.items():
            if table_name not in existing_tables:
                continue
            existing_cols = {col["name"] for col in inspector.get_columns(table_name)}
            for col_name, col_def in columns.items():
                if col_name not in existing_cols:
                    conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}"))


def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)

    db.init_app(app)
    login_manager.init_app(app)
    csrf.init_app(app)

    from app import models  # noqa: F401
    from app.blueprints.auth.routes import auth_bp
    from app.blueprints.facility.routes import facility_bp
    from app.blueprints.booking.routes import booking_bp
    from app.blueprints.payment.routes import payment_bp
    from app.blueprints.payment import payment_bp
    

    from app.blueprints.violation import violation_bp
    app.register_blueprint(violation_bp)

    

    app.register_blueprint(auth_bp, url_prefix="/auth")
    app.register_blueprint(facility_bp)
    app.register_blueprint(booking_bp)
    app.register_blueprint(payment_bp)
    @app.route("/")
    def index():
        if current_user.is_authenticated:
            return redirect(url_for("auth.dashboard"))
        return redirect(url_for("auth.login"))

    with app.app_context():
        db.create_all()
        _sync_sqlite_schema()

    return app
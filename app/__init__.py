from flask import Flask, redirect, url_for
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, current_user
from flask_wtf.csrf import CSRFProtect
from config import Config

db = SQLAlchemy()
login_manager = LoginManager()
csrf = CSRFProtect()

login_manager.login_view = "auth.login"
login_manager.login_message = "Please log in to access this page."
login_manager.login_message_category = "warning"


def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)

    db.init_app(app)
    login_manager.init_app(app)
    csrf.init_app(app)

    from app import models  # noqa: F401
    from app.blueprints.auth.routes import auth_bp
    from app.blueprints.facility.routes import facility_bp

    app.register_blueprint(auth_bp, url_prefix="/auth")
    app.register_blueprint(facility_bp)

    @app.route("/")
    def index():
        if current_user.is_authenticated:
            return redirect(url_for("facility.list_facilities"))
        return redirect(url_for("auth.login"))

    with app.app_context():
        db.create_all()

    return app
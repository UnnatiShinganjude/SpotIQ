
from functools import wraps
from flask import abort, g
from flask_login import current_user, login_required
from app.models.user import Role


def role_required(*allowed_roles: str):
    def decorator(view_func):
        @wraps(view_func)
        @login_required
        def wrapped_view(*args, **kwargs):
            if not current_user.is_active:
                abort(403)
            if allowed_roles and current_user.role not in allowed_roles:
                abort(403)
            return view_func(*args, **kwargs)

        return wrapped_view

    return decorator


def facility_scoped(view_func):
    @wraps(view_func)
    @login_required
    def wrapped_view(*args, **kwargs):
        if current_user.role == Role.PLATFORM_ADMIN:
            g.scoped_facility_id = None
        elif current_user.role in (Role.FACILITY_ADMIN, Role.STAFF):
            if not current_user.facility_id:
                abort(403)
            g.scoped_facility_id = current_user.facility_id
        else:
            abort(403)
        return view_func(*args, **kwargs)

    return wrapped_view
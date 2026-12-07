
"""Facility-scope access helpers (multi-facility data isolation).

Place at app/services/access.py
"""
from app import db
from app.models.facility import Facility


def managed_facility_ids(user) -> list[int] | None:
    """Facility IDs a user may operate.

    * None  -> unrestricted (platform admin)
    * []    -> no facility access (customers, operators without a facility)
    * [..]  -> exactly these facilities
    """
    if not getattr(user, "is_authenticated", False):
        return []
    if user.is_platform_admin:
        return None
    ids: set[int] = set()
    if user.facility_id:
        ids.add(user.facility_id)
    if user.is_facility_admin:
        ids.update(fid for (fid,) in db.session.query(Facility.id).filter(Facility.owner_id == user.id))
    return sorted(ids)


def can_manage_facility(user, facility: Facility | None) -> bool:
    if facility is None:
        return False
    if not (user.is_platform_admin or user.is_facility_admin or user.is_staff_member):
        return False
    ids = managed_facility_ids(user)
    return ids is None or facility.id in ids

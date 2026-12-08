
from datetime import datetime

try:
    from app.models import db
except ImportError:
    from app import db

from app.models.booking import Booking
from app.models.slot import Slot
from app.models.violation import Violation


class NoAvailableSlotError(Exception):
    """Raised when a walk-in conflict occurs and no alternative slots are free."""
    pass


class AllocationEngine:
    """
    Handles dynamic slot allocation and Walk-in Conflict resolution.

    Scenario:
      A customer arrives for their reservation, but their pre-assigned slot is
      unexpectedly occupied (e.g., by an unscheduled walk-in vehicle or maintenance).
      The engine searches the same facility for conflict-free slots, ranks them
      by compatibility, and seamlessly reassigns the booking.
    """

    ACTIVE_BOOKING_STATUSES = {"CONFIRMED", "ACTIVE", "CHECKED_IN", "PENDING"}
    AVAILABLE_SLOT_STATUSES = {"AVAILABLE", "FREE", "OPEN"}

    @classmethod
    def is_slot_available_for_window(
        cls,
        slot: Slot,
        start_time: datetime,
        end_time: datetime,
        exclude_booking_id: int | None = None,
    ) -> bool:
        """
        Verifies both physical availability (slot.status) and schedule availability
        (no overlapping active bookings for the requested time window).
        """
        slot_status = (getattr(slot, "status", "AVAILABLE") or "AVAILABLE").upper()
        if slot_status not in cls.AVAILABLE_SLOT_STATUSES:
            return False

        if getattr(slot, "is_occupied", False):
            return False

        # Check for overlapping reservations on this candidate slot
        query = Booking.query.filter(
            Booking.slot_id == slot.id,
            Booking.start_time < end_time,
            Booking.end_time > start_time,
        )
        if exclude_booking_id is not None:
            query = query.filter(Booking.id != exclude_booking_id)

        overlapping_bookings = query.all()
        for existing in overlapping_bookings:
            status = (getattr(existing, "status", "") or "").upper()
            if status in cls.ACTIVE_BOOKING_STATUSES:
                return False

        return True

    @staticmethod
    def _score_candidate_slot(candidate: Slot, original_slot: Slot | None) -> tuple:
        """
        Ranks candidate slots (lower tuple = better match):
          1. Exact slot_type / vehicle_type match (0 = exact match, 1 = mismatch)
          2. EV charger match if original had EV (0 = match, 1 = mismatch)
          3. Slot number / ID proximity to the original slot
        """
        if original_slot is None:
            return (0, 0, candidate.id)

        orig_type = (getattr(original_slot, "slot_type", None) or getattr(original_slot, "vehicle_type", "") or "").upper()
        cand_type = (getattr(candidate, "slot_type", None) or getattr(candidate, "vehicle_type", "") or "").upper()
        type_penalty = 0 if orig_type == cand_type else 1

        orig_ev = bool(getattr(original_slot, "is_ev", False))
        cand_ev = bool(getattr(candidate, "is_ev", False))
        ev_penalty = 0 if (not orig_ev or cand_ev) else 1

        distance_penalty = abs((candidate.id or 0) - (original_slot.id or 0))
        return (type_penalty, ev_penalty, distance_penalty)

    @classmethod
    def recommend_alternative_slot(
        cls,
        booking: Booking,
        unavailable_slot: Slot | None = None,
    ) -> Slot | None:
        """
        Finds the best available alternative slot in the same facility for a booking.
        """
        original_slot = unavailable_slot or db.session.get(Slot, booking.slot_id)
        facility_id = getattr(booking, "facility_id", None) or (
            getattr(original_slot, "facility_id", None) if original_slot else None
        )

        query = Slot.query
        if facility_id is not None:
            query = query.filter(Slot.facility_id == facility_id)
        if original_slot is not None:
            query = query.filter(Slot.id != original_slot.id)

        candidates = query.all()
        valid_candidates = [
            slot
            for slot in candidates
            if cls.is_slot_available_for_window(
                slot=slot,
                start_time=booking.start_time,
                end_time=booking.end_time,
                exclude_booking_id=booking.id,
            )
        ]

        if not valid_candidates:
            return None

        valid_candidates.sort(key=lambda s: cls._score_candidate_slot(s, original_slot))
        return valid_candidates[0]

    @classmethod
    def resolve_walkin_conflict(
        cls,
        booking: Booking,
        commit: bool = True,
    ) -> dict:
        """
        Checks if the booking's assigned slot is usable. If a walk-in conflict
        exists (slot is OCCUPIED/UNAVAILABLE), automatically recommends and
        reassigns an alternative slot, logging a WALKIN_CONFLICT record.
        """
        current_slot = db.session.get(Slot, booking.slot_id)
        current_status = (getattr(current_slot, "status", "AVAILABLE") or "AVAILABLE").upper() if current_slot else "UNAVAILABLE"
        is_blocked = (
            current_slot is None
            or current_status not in cls.AVAILABLE_SLOT_STATUSES
            or bool(getattr(current_slot, "is_occupied", False))
        )

        if not is_blocked:
            return {
                "conflict_detected": False,
                "previous_slot_id": current_slot.id,
                "assigned_slot_id": current_slot.id,
                "message": "Original reserved slot is available.",
            }

        # Conflict detected -> find best replacement slot
        recommended_slot = cls.recommend_alternative_slot(booking, unavailable_slot=current_slot)
        if recommended_slot is None:
            raise NoAvailableSlotError(
                f"Walk-in conflict on slot #{booking.slot_id}, and no alternative slots are available in this facility."
            )

        old_slot_id = booking.slot_id
        booking.slot_id = recommended_slot.id

        # Log the walk-in conflict for facility analytics
        violation = Violation(
            booking_id=booking.id,
            slot_id=old_slot_id,
            violation_type="WALKIN_CONFLICT",
            description=f"Reserved slot #{old_slot_id} occupied by walk-in; reassigned to slot #{recommended_slot.id}.",
            resolved=True,
        )
        db.session.add(violation)

        if commit:
            db.session.commit()

        return {
            "conflict_detected": True,
            "previous_slot_id": old_slot_id,
            "assigned_slot_id": recommended_slot.id,
            "recommended_slot": recommended_slot,
            "message": f"Slot #{old_slot_id} was occupied. Reassigned to slot #{recommended_slot.id}.",
        }
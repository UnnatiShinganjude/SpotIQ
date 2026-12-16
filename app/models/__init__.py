from app.models.user import User, Role
from app.models.facility import Facility, FacilitySetting, Gate, FacilityStatus
from app.models.slot import Floor, Zone, Slot, SlotGateDistance, VehicleType, SlotStatus
from app.models.vehicle import Vehicle, normalize_reg_no, is_valid_reg_no
from app.models.booking import Booking, BookingStatus
from app.models.payment import Payment, PaymentStatus, LedgerEntry, LedgerEntryType
from app.models.session import ParkingSession
from app.models.violation import Violation
#from app import db

__all__ = [
    "User",
    "Role",
    "Facility",
    "FacilitySetting",
    "Gate",
    "FacilityStatus",
    "Floor",
    "Zone",
    "Slot",
    "SlotGateDistance",
    "VehicleType",
    "SlotStatus",
    "Vehicle",
    "normalize_reg_no",
    "is_valid_reg_no",
    "Booking",
    "BookingStatus",
    "Payment",
    "PaymentStatus",
    "LedgerEntry",
    "LedgerEntryType",
    "ParkingSession",
    "Violation",
]

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


def _normalize_dt(dt: datetime) -> datetime:
    """Ensure datetimes are naive UTC for consistent comparison."""
    if dt is None:
        return datetime.now(timezone.utc).replace(tzinfo=None)
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


@dataclass
class ParkingPolicyConfig:
    """
    Configurable policy thresholds for SpotIQ facilities.
    Can be overridden per facility or loaded from app config.
    """
    no_show_grace_minutes: int = 15          # Minutes after start_time before booking expires
    overstay_grace_minutes: int = 10         # Buffer minutes after end_time before fines apply
    base_hourly_rate: float = 50.0           # Fallback hourly rate if slot/facility rate is unset
    overstay_penalty_multiplier: float = 1.5 # 1.5x normal rate during overstay
    billing_increment_minutes: int = 30      # Bill overstay in 30-minute blocks (rounded up)
    no_show_penalty_fee: float = 0.0         # Optional flat fee for no-shows


class PolicyEngine:
    """
    Evaluates No-Show expiration rules and Overstay penalty calculations.
    """

    def __init__(self, config: ParkingPolicyConfig | None = None):
        self.config = config or ParkingPolicyConfig()

    def get_no_show_deadline(self, start_time: datetime) -> datetime:
        """Returns the exact timestamp after which an un-checked-in booking is a No-Show."""
        start = _normalize_dt(start_time)
        return start + timedelta(minutes=self.config.no_show_grace_minutes)

    def is_no_show(
        self,
        start_time: datetime,
        has_checked_in: bool,
        current_time: datetime | None = None,
    ) -> bool:
        """
        Checks whether a reservation qualifies as a No-Show:
          1. Customer has NOT checked in.
          2. Current time is strictly past (start_time + no_show_grace_minutes).
        """
        if has_checked_in:
            return False
        now = _normalize_dt(current_time)
        deadline = self.get_no_show_deadline(start_time)
        return now > deadline

    def calculate_overstay(
        self,
        expected_end_time: datetime,
        current_or_checkout_time: datetime | None = None,
        hourly_rate: float | None = None,
    ) -> dict:
        """
        Evaluates if a vehicle stayed beyond (expected_end_time + overstay_grace_minutes).

        Returns:
            dict with keys:
              - is_overstay (bool)
              - raw_overstay_minutes (int): total minutes past expected_end_time
              - chargeable_minutes (int): minutes past grace period
              - billed_blocks (int): number of billing increments charged
              - overstay_charge (float): calculated penalty fee
        """
        end_dt = _normalize_dt(expected_end_time)
        check_dt = _normalize_dt(current_or_checkout_time)

        if check_dt <= end_dt:
            return {
                "is_overstay": False,
                "raw_overstay_minutes": 0,
                "chargeable_minutes": 0,
                "billed_blocks": 0,
                "overstay_charge": 0.0,
            }

        raw_minutes = int(math.ceil((check_dt - end_dt).total_seconds() / 60.0))

        # Within grace period -> no overstay penalty yet
        if raw_minutes <= self.config.overstay_grace_minutes:
            return {
                "is_overstay": False,
                "raw_overstay_minutes": raw_minutes,
                "chargeable_minutes": 0,
                "billed_blocks": 0,
                "overstay_charge": 0.0,
            }

        chargeable_minutes = raw_minutes - self.config.overstay_grace_minutes
        increment = max(1, self.config.billing_increment_minutes)
        billed_blocks = math.ceil(chargeable_minutes / increment)

        effective_hourly = hourly_rate if (hourly_rate is not None and hourly_rate > 0) else self.config.base_hourly_rate
        rate_per_block = (effective_hourly * self.config.overstay_penalty_multiplier) * (increment / 60.0)
        charge = round(billed_blocks * rate_per_block, 2)

        return {
            "is_overstay": True,
            "raw_overstay_minutes": raw_minutes,
            "chargeable_minutes": chargeable_minutes,
            "billed_blocks": billed_blocks,
            "overstay_charge": charge,
        }
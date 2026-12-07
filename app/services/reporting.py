
"""Revenue reporting helpers.

Place at app/services/reporting.py
"""
from collections import defaultdict
from datetime import timedelta

from app.models.booking import Booking, BookingStatus
from app.services.booking_service import utc_now

REVENUE_STATUSES = (BookingStatus.CONFIRMED, BookingStatus.ACTIVE, BookingStatus.COMPLETED)


def daily_revenue(facility_id: int | None = None, days: int = 7) -> list[dict]:
    """Per-day collected revenue for the last `days` days (by booking creation date, UTC).

    Matches get_revenue_summary(): a booking counts once it is CONFIRMED/ACTIVE/COMPLETED.
    """
    now = utc_now()
    start = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    q = Booking.query.filter(Booking.status.in_(REVENUE_STATUSES), Booking.created_at >= start)
    if facility_id is not None:
        q = q.filter(Booking.facility_id == facility_id)

    totals: dict = defaultdict(float)
    counts: dict = defaultdict(int)
    for b in q.all():
        d = b.created_at.date()
        totals[d] += float(b.estimated_amount or 0.0)
        counts[d] += 1

    peak = max(totals.values(), default=0.0)
    out = []
    for i in range(days):
        d = (start + timedelta(days=i)).date()
        amount = round(totals.get(d, 0.0), 2)
        out.append(
            {
                "label": d.strftime("%a"),
                "date": d.strftime("%d %b"),
                "amount": amount,
                "bookings": counts.get(d, 0),
                "pct": max(4, round(amount / peak * 100)) if peak and amount else 0,
                "is_today": d == now.date(),
            }
        )
    return out

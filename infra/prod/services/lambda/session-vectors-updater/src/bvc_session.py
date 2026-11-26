"""BVC trading session hours (Bogota time).

The Colombian exchange moves its hours with New York's daylight-saving switch:
- summer schedule, from the 2nd Sunday of March to the 1st Sunday of November: 08:30-15:00
- winter schedule, the rest of the year: 09:30-16:00

This file is duplicated verbatim in every lambda that needs it (each lambda packages only its own
``src`` folder); infra/tests/test_bvc_session.py checks the copies stay identical. The capture
extension and the web app use the same rule.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

BOGOTA_TIMEZONE = ZoneInfo("America/Bogota")

SUMMER_SESSION = (time(hour=8, minute=30), time(hour=15, minute=0))
WINTER_SESSION = (time(hour=9, minute=30), time(hour=16, minute=0))


def _nth_sunday(year: int, month: int, nth: int) -> date:
    first = date(year, month, 1)
    first_sunday = first + timedelta(days=(6 - first.weekday()) % 7)
    return first_sunday + timedelta(weeks=nth - 1)


def is_summer_schedule(trading_date: date) -> bool:
    summer_start = _nth_sunday(trading_date.year, 3, 2)
    winter_start = _nth_sunday(trading_date.year, 11, 1)
    return summer_start <= trading_date < winter_start


def session_times(trading_date: date) -> tuple[time, time]:
    """(open, close) wall-clock times in Bogota for ``trading_date``."""
    return SUMMER_SESSION if is_summer_schedule(trading_date) else WINTER_SESSION


def session_bounds(trading_date: date) -> tuple[datetime, datetime]:
    """(open, close) as timezone-aware Bogota datetimes for ``trading_date``."""
    open_time, close_time = session_times(trading_date)
    return (
        datetime.combine(trading_date, open_time, tzinfo=BOGOTA_TIMEZONE),
        datetime.combine(trading_date, close_time, tzinfo=BOGOTA_TIMEZONE),
    )

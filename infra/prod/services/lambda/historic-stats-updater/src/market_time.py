from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from bvc_session import session_bounds


BOGOTA_TIMEZONE = ZoneInfo("America/Bogota")


def parse_captured_at(raw_value: str) -> datetime:
    timestamp = datetime.fromisoformat(raw_value)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=BOGOTA_TIMEZONE)
    return timestamp.astimezone(BOGOTA_TIMEZONE)


def market_session_bounds(trading_date: date) -> tuple[datetime, datetime]:
    # BVC hours follow New York's daylight-saving switch (see bvc_session.py):
    # summer 08:30-15:00, winter 09:30-16:00.
    return session_bounds(trading_date)

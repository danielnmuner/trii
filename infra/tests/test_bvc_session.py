from __future__ import annotations

import hashlib
import importlib.util
import os
import sys
from datetime import date, datetime, time
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parents[2]
LAMBDA_DIR = ROOT_DIR / "infra" / "prod" / "services" / "lambda"
SESSION_COPIES = [
    LAMBDA_DIR / "historic-stats-updater" / "src" / "bvc_session.py",
    LAMBDA_DIR / "session-vectors-updater" / "src" / "bvc_session.py",
    LAMBDA_DIR / "daily-closing-snapshots-updater" / "src" / "bvc_session.py",
]

os.environ.setdefault("SESSION_VECTORS_TABLE", "test-session-vectors")
os.environ.setdefault("CURRENT_SNAPSHOTS_TABLE", "test-current-snapshots")
os.environ.setdefault("DAILY_CLOSING_SNAPSHOTS_TABLE", "test-daily-closing-snapshots")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")


def _load(name: str, path: Path):
    if str(path.parent) not in sys.path:
        sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bvc_session = _load("bvc_session_under_test", SESSION_COPIES[0])
session_vectors_handler = _load(
    "session_vectors_handler_bvc", LAMBDA_DIR / "session-vectors-updater" / "src" / "handler.py"
)
daily_handler = _load("daily_closing_handler_bvc", LAMBDA_DIR / "daily-closing-snapshots-updater" / "src" / "handler.py")


def test_every_lambda_ships_the_same_session_rule() -> None:
    digests = {hashlib.sha256(path.read_bytes()).hexdigest() for path in SESSION_COPIES}
    assert len(digests) == 1, "bvc_session.py copies diverged; keep them identical"


@pytest.mark.parametrize(
    ("trading_date", "expected_open", "expected_close"),
    [
        (date(2026, 3, 6), time(9, 30), time(16, 0)),
        (date(2026, 3, 9), time(8, 30), time(15, 0)),
        (date(2026, 8, 21), time(8, 30), time(15, 0)),
        (date(2026, 10, 30), time(8, 30), time(15, 0)),
        (date(2026, 11, 2), time(9, 30), time(16, 0)),
        (date(2026, 11, 26), time(9, 30), time(16, 0)),
        (date(2027, 1, 15), time(9, 30), time(16, 0)),
    ],
)
def test_session_times_follow_us_daylight_saving(trading_date: date, expected_open: time, expected_close: time) -> None:
    assert bvc_session.session_times(trading_date) == (expected_open, expected_close)


def test_schedule_switches_on_the_daylight_saving_sundays() -> None:
    # 2026: summer from Sunday March 8 to Saturday October 31; winter from Sunday November 1.
    assert not bvc_session.is_summer_schedule(date(2026, 3, 7))
    assert bvc_session.is_summer_schedule(date(2026, 3, 8))
    assert bvc_session.is_summer_schedule(date(2026, 10, 31))
    assert not bvc_session.is_summer_schedule(date(2026, 11, 1))


def test_session_vectors_index_winter_samples_from_the_0930_open() -> None:
    at = lambda iso: session_vectors_handler._sample_index(datetime.fromisoformat(iso))  # noqa: E731
    assert at("2026-11-26T09:29:59-05:00") is None
    assert at("2026-11-26T09:30:00-05:00") == 0
    # The last half hour before the 16:00 close is kept (it used to fall outside the vector).
    assert at("2026-11-26T15:59:30-05:00") == 779
    assert at("2026-11-26T16:00:00-05:00") is None


def test_session_vectors_index_summer_samples_from_the_0830_open() -> None:
    at = lambda iso: session_vectors_handler._sample_index(datetime.fromisoformat(iso))  # noqa: E731
    assert at("2026-08-21T08:30:00-05:00") == 0
    assert at("2026-08-21T14:59:30-05:00") == 779


def test_daily_closing_waits_for_that_days_close() -> None:
    end_date = lambda iso: daily_handler._default_end_date(datetime.fromisoformat(iso))  # noqa: E731
    # Winter: closes at 16:00, so 15:30 still belongs to the previous complete day.
    assert end_date("2026-11-26T15:30:00-05:00") == date(2026, 11, 25)
    assert end_date("2026-11-26T16:20:00-05:00") == date(2026, 11, 26)
    # Summer: closes at 15:00.
    assert end_date("2026-08-21T14:59:00-05:00") == date(2026, 8, 20)
    assert end_date("2026-08-21T15:05:00-05:00") == date(2026, 8, 21)

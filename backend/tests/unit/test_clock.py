"""The naive-UTC convention lives in `app.core.clock`; these tests pin what it promises.

Everything in this codebase stores naive UTC (SQLite has no timezone type) and compares those
values with each other, so `utcnow()` has to be *both* UTC and naive. Returning an aware datetime
would not raise on write — SQLAlchemy would store it with an offset and every later comparison
against existing rows would be wrong. Cheap to assert, expensive to discover.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.core.clock import utcfromtimestamp, utcnow


def test_utcnow_is_naive_utc() -> None:
    now = utcnow()

    assert now.tzinfo is None, "naive UTC is the storage convention; aware values break comparisons"
    expected = datetime.now(timezone.utc).replace(tzinfo=None)
    assert abs(now - expected) < timedelta(seconds=5)

    # On a machine that is not at UTC+0, local time must NOT be what comes back.
    if datetime.now().astimezone().utcoffset():
        assert abs(now - datetime.now()) > timedelta(seconds=1)


def test_utcfromtimestamp_is_naive_utc() -> None:
    epoch = utcfromtimestamp(0)
    assert epoch == datetime(1970, 1, 1)
    assert epoch.tzinfo is None

    # 2025-01-01T00:00:00Z must not come back shifted by the local offset.
    assert utcfromtimestamp(1735689600) == datetime(2025, 1, 1)

"""Naive-UTC clock helpers — the one place the timestamp convention is defined.

Every `DateTime` column in `app/models.py` is a **naive** UTC timestamp: SQLite has no timezone
type, and the whole codebase compares these values with each other. So the convention is
"naive UTC, always", and it has to live somewhere explicit.

`datetime.utcnow()` used to be that somewhere. It returns naive UTC without saying so and was
deprecated in Python 3.12 for exactly that reason — the name reads like "now", and the fact that
it is UTC is invisible at the call site. These helpers keep the *storage* convention (naive UTC)
while going through a timezone-aware API, so:

* nothing changes on disk (same naive values, same comparisons),
* the "this is UTC, not local time" intent is visible in the code,
* Python 3.12+ stops warning, and `-W error::DeprecationWarning` stays usable in CI.

If you ever need an aware datetime, do not use these — build it with
`datetime.now(timezone.utc)` and convert at the boundary.

Twin of the other backend's `app/core/clock.py`: the two backends are separate packages (`app`) in
separate venvs and cannot import each other (CLAUDE.md §6), so this file is duplicated. Keep the
two identical; drift here is loud (a `TypeError` on naive/aware mixing), not silent.
"""

from __future__ import annotations

from datetime import datetime, timezone


def utcnow() -> datetime:
    """Current time as naive UTC."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utcfromtimestamp(ts: float) -> datetime:
    """Epoch seconds as naive UTC."""
    return datetime.fromtimestamp(ts, timezone.utc).replace(tzinfo=None)

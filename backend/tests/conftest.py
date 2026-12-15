"""Shared pytest fixtures.

`bus` (app.core.shared_bus) is a module-level mutable singleton and 15 service objects
(gate_client / risk_guard / reconciler / ...) are module-level too. State written by one
test therefore leaks into the next one, and pytest gives no warning about it.

The concrete symptom this fixture fixes: `test_tier1_safety` pushes a NewsIntel window
with `block_new_entries=True` into `bus.news_intel["constraints"]` and never clears it,
so `test_idempotency::test_duplicate_intent_rejected` later fails with NEWS_WINDOW_BLOCK
instead of DUPLICATE_INTENT — but only when the two run in the same session.

Resetting around every test keeps results independent of file order.

`notifier.emit` is also stubbed out here: it opens the production `SessionLocal`, so an
unpatched `emit` writes P0 alerts straight into `data/gate_ai_trader.db`. On 2026-12-15 a
pytest run left fake alerts there ("参考价 100 → 成交价 47800", "BTC LONG cross 5150").
Tests that assert on alerts patch `notifier.emit` themselves; the stub only silences the rest.
"""

from __future__ import annotations

import pytest

from app.core.notifier import notifier
from app.core.shared_bus import bus


@pytest.fixture(autouse=True)
def reset_shared_bus(monkeypatch):
    """Give every test a clean `bus` and keep tests from writing alerts to the real DB."""

    async def _noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(notifier, "emit", _noop)
    bus.reset()
    yield
    bus.reset()

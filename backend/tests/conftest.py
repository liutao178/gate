"""Shared pytest fixtures.

`bus` (app.core.shared_bus) is a module-level mutable singleton and 15 service objects
(gate_client / risk_guard / reconciler / …) are module-level too. State written by one
test therefore leaks into the next one, and pytest gives no warning about it.

The concrete symptom this fixture fixes: `test_tier1_safety` pushes a NewsIntel window
with `block_new_entries=True` into `bus.news_intel["constraints"]` and never clears it,
so `test_idempotency::test_duplicate_intent_rejected` later fails with NEWS_WINDOW_BLOCK
instead of DUPLICATE_INTENT — but only when the two run in the same session.

Resetting around every test keeps results independent of file order.
"""

from __future__ import annotations

import pytest

from app.core.shared_bus import bus


@pytest.fixture(autouse=True)
def reset_shared_bus():
    """Give every test a clean `bus` before and after it runs."""
    bus.reset()
    yield
    bus.reset()

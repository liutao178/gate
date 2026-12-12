from datetime import datetime, timedelta

from app.core.clock import utcnow
from app.core.news_intel.constraint_merge import ConstraintSlice, merge_constraints


def test_b_window_plus_a_cooldown_blocks_and_cancels():
    now = utcnow()
    lease = now + timedelta(minutes=30)
    merged = merge_constraints(
        [
            ConstraintSlice(
                window_id="cal-b",
                kind="IN_WINDOW",
                severity="B",
                block_new_entries=False,
                cancel_open_orders=False,
                max_leverage=3.0,
                position_action="none",
                lease_expires_at=lease,
            ),
            ConstraintSlice(
                window_id="cd-a",
                kind="COOLDOWN",
                severity="A",
                block_new_entries=True,
                cancel_open_orders=True,
                position_action="none",
                lease_expires_at=lease,
            ),
        ]
    )
    assert merged.block_new_entries is True
    assert merged.cancel_open_orders is True
    assert merged.max_leverage == 3.0
    assert merged.position_action == "none"
    assert merged.display_phase == "IN_WINDOW"


def test_leverage_takes_min():
    merged = merge_constraints(
        [
            ConstraintSlice("w1", "IN_WINDOW", "B", max_leverage=5.0),
            ConstraintSlice("w2", "IN_WINDOW", "B", max_leverage=3.0),
        ]
    )
    assert merged.max_leverage == 3.0


def test_action_strictness():
    merged = merge_constraints(
        [
            ConstraintSlice("w1", "IN_WINDOW", "A", position_action="tighten", block_new_entries=True),
            ConstraintSlice("w2", "IN_WINDOW", "A", position_action="reduce", block_new_entries=True),
        ]
    )
    assert merged.position_action == "reduce"

from types import SimpleNamespace

import pandas as pd
import pytest

from scripts import optimize_year as yearly
from scripts import public_timing


def test_screen_has_distinct_parameters_and_penalizes_drawdown():
    for kind in ("EMA_PULLBACK", "RSI_REVERSAL"):
        assert len({tuple(sorted(params.items())) for params in yearly.grid(kind)}) == 9
    assert yearly.score(dict(net_pct=2, closed_dd_pct=2)) > yearly.score(dict(net_pct=2, closed_dd_pct=3))


def test_screen_does_not_use_later_window_or_cross_gap():
    def bar(ts, high):
        return SimpleNamespace(ts=ts, open=50000, close=50000, low=50000, high=high)

    def run(bars, right):
        return yearly.screen(bars, [(1, 1, 500)], dict(sl_atr_mult=1.5, tp_atr_mult=2),
                             dict(symbol="BTC_USDT", risk_per_trade_pct=.01),
                             dict(cooldown_seconds=900, min_stop_distance_pct=.003,
                                  max_stop_distance_pct=.05, max_position_notional_pct=.25,
                                  min_notional_usdt=5), 0, right)

    bars = [bar(0, 50000), bar(60, 50000), bar(120, 52000)]
    assert run(bars, 3)["net_pct"] > 0
    before = run(bars, 2)
    assert before["net_pct"] < 0
    bars[-1].ts += 3600
    assert run(bars, 3) == before


def test_partial_hours_are_not_filled_or_silently_accepted(tmp_path, monkeypatch):
    monkeypatch.setattr(public_timing, "CACHE", tmp_path)
    end = pd.Timestamp("2026-01-04", tz="UTC")
    timestamps = list(range(int(end.timestamp())-86400-150*300, int(end.timestamp()), 60))
    missing = timestamps.pop(-25)
    frame = pd.DataFrame(dict(ts=timestamps, volume=2, close=10, high=11, low=9, open=10))
    frame.to_csv(tmp_path / "BTC_USDT-202601.csv.gz", header=False, index=False)
    with pytest.raises(ValueError, match="Missing"):
        public_timing.load("BTC_USDT", end, 5, days=1)
    clean = public_timing.load("BTC_USDT", end, 5, days=1, exclude_partial_hours=True)
    assert len(clean) == len(timestamps) - 59
    assert not (clean.ts // 3600 == missing // 3600).any()

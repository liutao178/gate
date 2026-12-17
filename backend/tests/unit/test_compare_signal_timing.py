import numpy as np
import pandas as pd
import pytest

from scripts import compare_signal_timing as timing
from scripts.public_timing import signals_for


def bar(price):
    return dict(open=price, close=price, high=price, low=price, volume=1)


def test_partial_candles_never_see_later_prices(monkeypatch):
    seen = []

    def evaluate(kind, params, candles):
        seen.append(candles[-1].copy())
        return {"signal": "LONG", "indicators": {"atr": 1}}

    monkeypatch.setattr(timing, "evaluate_strategy", evaluate)
    minutes = [bar(price) for price in (100, 105, 98, 120)]
    signals = list(timing.snapshots("EMA_PULLBACK", {}, [bar(90)], minutes, 3))
    assert [candidate for _, _, candidate in signals] == [False, False, True, False]
    assert seen[1] == bar(100)
    assert seen[3] == dict(open=100, close=98, high=105, low=98, volume=3)
    assert seen[4] == bar(120)
    assert minutes[0] == bar(100)


def test_grid_requires_a_new_crossing(monkeypatch):
    def evaluate(kind, params, candles):
        price = candles[-1]["close"]
        return {"signal": "SHORT" if price >= 110 else "NONE", "grid_bounds": [90, 110],
                "indicators": {"close": price, "atr": 1}}

    monkeypatch.setattr(timing, "evaluate_strategy", evaluate)
    minutes = [bar(price) for price in (111, 112, 100, 110)]
    signals = timing.snapshots("GRID_DYNAMIC", {}, [bar(100)], minutes, 5)
    assert [candidate for _, _, candidate in signals] == [True, False, False, True]


def test_next_open_and_conservative_intraminute_exit():
    minutes = [bar(75), {**bar(100), "high": 110, "low": 90}]
    params = {"sl_atr_mult": 1.5, "tp_atr_mult": 2.5}
    result = timing.replay(minutes, [("LONG", 2, True)], 5, params, 0.01, None)
    assert result["trades"] == result["ambiguous"] == 1
    assert result["win_pct"] == 0
    assert -1.1 < result["return_pct"] < -1


@pytest.mark.parametrize("kind,period", [("EMA_PULLBACK", 15), ("GRID_DYNAMIC", 5), ("RSI_REVERSAL", 60)])
def test_public_replay_matches_strategy_engine(kind, period):
    params = dict(ema_fast=20, ema_slow=50, atr_period=14, boll_period=20, rsi_period=14)
    price = 1000 + np.random.default_rng(42).normal(size=period * 152).cumsum()
    frame = pd.DataFrame(dict(ts=np.arange(len(price)) * 60, open=price, high=price+1, low=price-1,
                              close=price, volume=1))
    warmup = frame.iloc[:150*period].groupby(frame.index[:150*period] // period).agg(
        dict(ts="first", open="first", high="max", low="min", close="last", volume="sum"))
    reference = timing.snapshots(kind, params, warmup.to_dict("records"),
                                 frame.iloc[150*period:].to_dict("records"), period)
    actual = signals_for(frame, period, kind, params)
    for accelerated, expected in zip(actual, reference, strict=True):
        assert accelerated[0] == expected[0]
        assert accelerated[1] == pytest.approx(expected[1])
        assert accelerated[2] == expected[2]

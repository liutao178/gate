import numpy as np
import pandas as pd

from app.backtest.ema_filters import closed_bars, cost_passes, features
from scripts.compare_ema_filters import FILTERS, GROUPS


def minutes(count):
    index = np.arange(count)
    close = 10000 + index
    return pd.DataFrame(dict(ts=index * 60, high=close+5, low=close-5, close=close))


def test_completed_candles_use_end_time_and_exclude_incomplete_groups():
    data = minutes(34).drop(index=22)
    closed = closed_bars(data, 15)
    assert list(closed.index) == [900]
    assert closed.iloc[0].close == 10014


def test_trend_and_regime_do_not_read_later_bars():
    cutoff = 240 * 60
    data = minutes(cutoff + 480)
    data["high"] += 5
    data["low"] -= 5
    times = np.array([240*49*60, cutoff*60, (cutoff+14)*60])
    local, higher = features(data, times)
    assert list(higher) == [0, 1, 1]
    assert local[-1] == 1
    data.loc[cutoff:, ["high", "low", "close"]] = 100
    changed = features(data, times)
    np.testing.assert_array_equal(changed[0], local)
    np.testing.assert_array_equal(changed[1], higher)


def test_cost_gate_accounts_for_loss_probability_and_adverse_funding():
    params = dict(tp_atr_mult=3, sl_atr_mult=2)
    assert not cost_passes(1000, 1, 10, params, .4, 0, 0, 0)
    assert cost_passes(1000, 1, 10, params, .43, .0005, .0002, 0)
    assert not cost_passes(1000, 1, 10, params, .43, .0005, .0002, .0005)
    assert cost_passes(1000, -1, 10, params, .43, .0005, .0002, .0005)
    assert not cost_passes(1000, -1, 10, params, .43, .0005, .0002, -.0005)


def test_all_filter_combinations_are_distinct():
    assert len(set(GROUPS)) == 8
    assert () in GROUPS and FILTERS in GROUPS

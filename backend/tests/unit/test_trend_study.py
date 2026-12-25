import pandas as pd
import pytest

from scripts.trend_study import BAR, SPLIT, replay, signals


def candles(count):
    index = range(int(SPLIT.timestamp()), int(SPLIT.timestamp()) + count * BAR, BAR)
    return pd.DataFrame(dict(open=100., high=101., low=99., close=100., rate=0.,
                             distance=2., change=0., entry=0, exit=0), index=index)


def test_breakout_uses_prior_channel_and_next_open():
    bars = candles(60)
    bars.loc[bars.index[55], ["high", "close"]] = [110., 105.]
    output = signals(bars, "G", 55, 20)
    assert output.entry.iloc[55] == 0 and output.entry.iloc[56] == 1
    bars.loc[bars.index[56], "high"] = 200.
    assert signals(bars, "G", 55, 20).distance.iloc[56] == output.distance.iloc[56]


def test_daily_momentum_only_at_midnight():
    bars = candles(14)
    bars.loc[bars.index[11]:, "close"] = 99.
    output = signals(bars, "H", 1, 0)
    assert list(output.entry.iloc[11:]) == [0, -1, 0]


@pytest.mark.parametrize("sign", [1, -1])
def test_funding_precedes_exit_but_not_new_entry(sign):
    bars = candles(3)
    bars.loc[bars.index[0], "entry"] = sign
    bars.loc[bars.index[2], "exit"] = -sign
    bars["rate"] = [.01, 0., .001]
    stats, trades = replay({"BTC_USDT": bars}, SPLIT, SPLIT + pd.Timedelta(hours=12))
    assert stats["funding"] == pytest.approx(.25 * sign)
    assert stats["fees"] == pytest.approx(.25)
    assert trades[0]["reason"] == "signal"
    assert stats["net_pct"] == pytest.approx((-.35 - .25 * sign) / 20)


def test_gap_stop_and_missing_rate():
    bars = candles(2)
    bars.loc[bars.index[0], "entry"] = 1
    bars.loc[bars.index[1], ["open", "low"]] = [90., 89.]
    end = SPLIT + pd.Timedelta(hours=8)
    stats, trades = replay({"BTC_USDT": bars, "ETH_USDT": bars}, SPLIT, end)
    assert sum(trade["risk"] for trade in trades) <= 10
    assert stats["count"] == 2 and all(trade["exit"] < 90 for trade in trades)
    bars.loc[bars.index[1], "rate"] = float("nan")
    with pytest.raises(ValueError, match="Missing input"):
        replay({"BTC_USDT": bars}, SPLIT, end)

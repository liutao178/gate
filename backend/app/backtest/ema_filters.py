"""Historical-only EMA entry filters. Feature timestamps are bar close times in UTC seconds."""

import numpy as np


def closed_bars(minutes, period):
    seconds = 60 * period
    grouped = minutes.groupby(minutes.ts // seconds)
    candles = grouped.agg(high=("high", "max"), low=("low", "min"), close=("close", "last"))
    candles = candles[grouped.size() == period]
    candles.index = (candles.index + 1) * seconds
    return candles


def regime(candles, min_adx=20):
    def smooth(series):
        return series.ewm(alpha=1/14, adjust=False, min_periods=14).mean()

    high, low, close = candles.high, candles.low, candles.close
    up, down = high.diff(), -low.diff()
    plus = smooth(up.where((up > down) & (up > 0), 0))
    minus = smooth(down.where((down > up) & (down > 0), 0))
    adx = smooth(100 * (plus - minus).abs() / (plus + minus).replace(0, np.nan))
    true_range = np.maximum(high, close.shift()) - np.minimum(low, close.shift())
    volatility = smooth(true_range) / close
    slope = close.ewm(span=20, adjust=False).mean().diff(3)
    return np.sign(slope).where((adx >= min_adx) & volatility.between(.001, .015), 0)


def trend(candles):
    close = candles.close
    fast = close.ewm(span=20, adjust=False, min_periods=20).mean()
    slow = close.ewm(span=50, adjust=False, min_periods=50).mean()
    return np.sign(fast - slow).fillna(0)


def features(minutes, times):
    def aligned(period, indicator):
        values = indicator(closed_bars(minutes, period))
        return values.reindex(times, method="ffill", tolerance=period*60-1).fillna(0).to_numpy()

    local = aligned(15, regime)
    hourly = aligned(60, trend)
    direction = aligned(240, trend)
    return local, np.where(hourly == direction, hourly, 0)


def cost_passes(price, sign, atr, params, win_rate, fee, slip, funding):
    target = params["tp_atr_mult"] * atr
    stop = params["sl_atr_mult"] * atr
    cost = price * (2 * fee + slip + max(0, sign * funding))
    return win_rate * (target - cost) > (1 - win_rate) * (stop + cost)

"""Run from backend: python -m scripts.public_timing 2026-12-01 (exclusive UTC end)."""

import json
import sqlite3
import sys
from pathlib import Path
from statistics import median

import httpx
import numpy as np
import pandas as pd

from app.core.strategy_engine import _ema_pullback, _grid_dynamic, _rsi_reversal, evaluate_strategy
from scripts.compare_signal_timing import MINUTES, replay

CACHE = Path("data/gate_public")
RULES = {"EMA_PULLBACK": _ema_pullback, "GRID_DYNAMIC": _grid_dynamic, "RSI_REVERSAL": _rsi_reversal}


def load(symbol, end, period, *, days=90, exclude_partial_hours=False, max_missing_hours=10):
    start = end - pd.Timedelta(days=days)
    first = start - pd.Timedelta(minutes=150 * period)
    parts = []
    for month in pd.date_range(first.normalize().replace(day=1), end, freq="MS", inclusive="left"):
        stamp = month.strftime("%Y%m")
        name = f"{symbol}-{stamp}.csv.gz"
        path = CACHE / name
        if not path.exists():
            response = httpx.get(f"https://download.gatedata.org/futures_usdt/candlesticks_1m/{stamp}/{name}", timeout=45)
            response.raise_for_status()
            path.write_bytes(response.content)
        parts.append(pd.read_csv(path, names=["ts", "volume", "close", "high", "low", "open"]))
    raw = pd.concat(parts, ignore_index=True)
    raw = raw[(raw.ts >= first.timestamp()) & (raw.ts < end.timestamp())].reset_index(drop=True)
    expected = np.arange(first.timestamp(), end.timestamp(), 60)
    if exclude_partial_hours:
        missing = np.setdiff1d(expected, raw.ts)
        bad_hours = np.unique(missing // 3600)
        if len(bad_hours) > max_missing_hours or raw.ts.duplicated().any():
            raise ValueError("Unexpected archive gaps or duplicates")
        raw = raw[~raw.ts.floordiv(3600).isin(bad_hours)].reset_index(drop=True)
        expected = expected[~np.isin(expected // 3600, bad_hours)]
    if not np.array_equal(raw.ts, expected):
        raise ValueError(f"Missing or duplicate {symbol} bars")
    if (not np.isfinite(raw.values).all() or (raw.low <= 0).any() or (raw.volume < 0).any()
            or not all(raw[col].between(raw.low, raw.high).all() for col in ("open", "close"))):
        raise ValueError(f"Invalid {symbol} bars")
    return raw


def signals_for(raw, period, kind, params):
    group = raw.index // period
    closed = raw.groupby(group).agg(dict(ts="first", open="first", high="max", low="min", close="last", volume="sum"))
    warm = closed.iloc[:150].to_dict("records")
    previous = evaluate_strategy(kind, params, warm)
    close = raw.close.to_numpy()[150 * period:]
    prior = closed.close.to_numpy()[:-1]
    atr_period = params["atr_period"]
    tr = np.maximum(closed.high, closed.close.shift()) - np.minimum(closed.low, closed.close.shift())
    past = tr.rolling(atr_period - 1).sum().to_numpy()[149:-1].repeat(period)
    high = raw.high.groupby(group).cummax().to_numpy()[150 * period:]
    low = raw.low.groupby(group).cummin().to_numpy()[150 * period:]
    last = prior[149:].repeat(period)
    atr = (past + np.maximum(high, last) - np.minimum(low, last)) / atr_period
    fields = {"close": close, "atr": atr}
    windows = np.lib.stride_tricks.sliding_window_view(prior, 150)
    if kind == "EMA_PULLBACK":
        for key in ("ema_fast", "ema_slow"):
            weight = 2 / (params[key] + 1)
            average = windows[:, 0]
            for column in windows[:, 1:].T:
                average = average * (1 - weight) + column * weight
            fields[key] = average.repeat(period) * (1 - weight) + close * weight
    else:
        length = params["boll_period"]
        matrix = np.column_stack((windows[:, 1-length:].repeat(period, axis=0), close))
        middle = matrix.mean(axis=1)
        width = 2 * matrix.std(axis=1, ddof=1)
        fields.update(boll_lower=middle-width, boll_upper=middle+width)
        if kind == "RSI_REVERSAL":
            changes = np.diff(windows[:, -params["rsi_period"]:], axis=1)
            gains = changes.clip(min=0).sum(axis=1).repeat(period) + (close-last).clip(min=0)
            losses = (-changes).clip(min=0).sum(axis=1).repeat(period) + (last-close).clip(min=0)
            fields["rsi"] = 100 - 100 / (1 + gains / np.where(losses > 0, losses, np.nan))
    rule = RULES[kind]
    previous_close = prior[149]
    for index, values in enumerate(zip(*fields.values(), strict=True)):
        current = rule(dict(zip(fields, values, strict=True)), params)
        direction = current["signal"]
        candidate = (index + 1) % period == 0
        if kind == "GRID_DYNAMIC":
            lower, upper = previous["grid_bounds"]
            threshold = max(lower, (lower + upper) * 0.5 * 0.995)
            candidate = (direction == "LONG" and previous_close > threshold >= close[index]) or (
                direction == "SHORT" and previous_close < upper <= close[index])
        yield direction, float(atr[index]), bool(candidate)
        previous, previous_close = current, close[index]


def compare(raw, period, kind, params, risk):
    signals = list(signals_for(raw, period, kind, params))
    minutes = raw.iloc[150 * period:].to_dict("records")
    change = raw.close.pct_change(1440).shift().iloc[150 * period:]
    regimes = np.select([change.isna(), change >= .02, change <= -.02], ["unknown", "up", "down"], "flat").tolist()
    report = {}
    for days in (90, 60, 30):
        offset = -days * 1440
        args = minutes[offset:], signals[offset:], period, params, risk
        old = [replay(*args, seed) for seed in range(21)]
        new = replay(*args, None, regimes=regimes[offset:])
        summary = {key: median(row[key] for row in old) for key in new
                   if key != "regimes" and all(row[key] is not None for row in old)}
        report[days] = dict(old=summary, candidate=new,
                            old_range=[op(row["return_pct"] for row in old) for op in (min, max)],
                            zero_cost=replay(*args, None, fee=0, slip=0)["return_pct"],
                            no_fee=replay(*args, None, fee=0)["return_pct"])
        print(kind, days, json.dumps(report[days]), flush=True)
    return report


def main():
    end = pd.Timestamp(sys.argv[1], tz="UTC")
    CACHE.mkdir(exist_ok=True)
    database = sqlite3.connect("file:data/gate_ai_trader.db?mode=ro", uri=True)
    rows = database.execute("SELECT strategy_type,symbol,timeframe,params_json,risk_per_trade_pct "
                            "FROM strategies WHERE id IN (2,4,9) ORDER BY id").fetchall()
    database.close()
    output = {}
    for kind, symbol, interval, raw, risk in rows:
        params = json.loads(raw)
        if params.get("exit_on_reverse_signal"):
            raise ValueError("Reverse exits not modeled")
        period = MINUTES[interval]
        frame = load(symbol, end, period)
        output[kind] = dict(symbol=symbol, interval=interval, risk=risk, params=params,
                            results=compare(frame, period, kind, params, risk))
        (CACHE / f"timing-{end.date()}.json").write_text(json.dumps(output, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()

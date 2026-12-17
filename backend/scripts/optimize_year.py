"""Offline parameter screening and frozen portfolio check: python -m scripts.optimize_year."""

import asyncio
import json
import random
from concurrent.futures import ProcessPoolExecutor
from decimal import Decimal
from itertools import product
from unittest.mock import patch

import numpy as np
import pandas as pd

from app.core.pnl import compute_pnl
from scripts import portfolio_replay
from scripts.portfolio_replay import CACHE, CONTRACTS, INITIAL, MINUTES, SLIP, TAKER, config, prepare, run_scenario
from scripts.public_timing import load, signals_for

TEST = pd.Timestamp("2026-09-01", tz="UTC")
VALID = pd.Timestamp("2026-06-01", tz="UTC")
TRAIN = pd.Timestamp("2025-12-01", tz="UTC")
REPORT = CACHE / "year-screen-20261201.json"


def grid(kind):
    if kind == "RSI_REVERSAL":
        for period, low in product((10, 14, 21), (25, 30, 35)):
            yield dict(rsi_period=period, rsi_oversold=low, rsi_overbought=100-low)
    elif kind == "EMA_PULLBACK":
        for fast, slow in product((12, 20, 30), (50, 80, 110)):
            yield dict(ema_fast=fast, ema_slow=slow)
    else:
        raise ValueError(kind)


def screen(bars, entries, params, row, settings, left, right):
    mult, tick = map(float, CONTRACTS[row["symbol"]])
    equity = peak = float(INITIAL)
    trades = 0
    wins = 0
    drawdown = 0.0
    ready = 0
    for index, sign, atr in entries:
        if index < left or index >= right or bars[index].ts < ready:
            continue
        bar = bars[index]
        last = bars[index-1].close
        distance = params["sl_atr_mult"] * atr
        if not float(settings["min_stop_distance_pct"]) <= distance / last <= float(settings["max_stop_distance_pct"]):
            continue
        quantity = int(min(equity * row["risk_per_trade_pct"] / distance,
                           equity * float(settings["max_position_notional_pct"]) / last) / mult)
        if quantity < 1 or quantity * last * mult < float(settings["min_notional_usdt"]):
            continue
        if sign * (bar.open - last) > 0:
            ready = bar.ts + settings["cooldown_seconds"]
            continue
        stop = last - sign * np.ceil(distance / tick) * tick
        target = last + sign * np.ceil(params["tp_atr_mult"] * atr / tick) * tick
        for cursor in range(index, right):
            current = bars[cursor]
            if current.low <= stop if sign > 0 else current.high >= stop:
                price = min(stop, current.open) if sign > 0 else max(stop, current.open)
                break
            if current.high >= target if sign > 0 else current.low <= target:
                price = target
                break
            if cursor == right-1 or bars[cursor+1].ts != current.ts + 60:
                price = current.close
                break
        price *= 1 - sign * float(SLIP)
        fees = (price + last) * quantity * mult * float(TAKER)
        net = float(compute_pnl("LONG" if sign > 0 else "SHORT", last, price, quantity, mult, fees))
        wins += int(net > 0)
        equity += net
        ready = current.ts + 59 + settings["cooldown_seconds"]
        trades += 1
        peak = max(equity, peak)
        drawdown = max(drawdown, 100 * (1 - equity / peak))
    return dict(trades=trades, wins=wins, net_pct=100 * (equity / float(INITIAL) - 1), closed_dd_pct=drawdown)


def score(metrics):
    return metrics["net_pct"] - 0.5 * metrics["closed_dd_pct"]


def optimize(row, settings):
    kind = row["strategy_type"]
    period = MINUTES[row["timeframe"]]
    raw = load(row["symbol"], TEST, period, days=(TEST-TRAIN).days, exclude_partial_hours=True)
    frame = raw.iloc[150 * period:]
    bars = list(frame.itertuples(index=False))
    if bars[0].ts != TRAIN.timestamp() or bars[-1].ts != TEST.timestamp()-60:
        raise ValueError("Incomplete window")
    base = json.loads(row["params_json"])
    split = int(frame.ts.searchsorted(VALID.timestamp()))
    windows = [(int(frame.ts.searchsorted((TRAIN+pd.DateOffset(months=month)).timestamp())),
                int(frame.ts.searchsorted((TRAIN+pd.DateOffset(months=month+3)).timestamp()))) for month in range(4)]
    ranking = []
    for overrides in grid(kind):
        params = {**base, **overrides}
        rng = random.Random(42+row["id"])
        entries = []
        for index, (side, atr, _) in enumerate(signals_for(raw, period, kind, params)):
            sampled = index % period == 0 or rng.random() < 1 - .98**120
            if sampled and side != "NONE" and index+1 < len(bars) and bars[index+1].ts == bars[index].ts+60:
                entries.append((index+1, 1 if side == "LONG" else -1, atr))
        for stop, target in product((1.2, 1.5, 2.0), (2.0, 2.5, 3.0)):
            trial = dict(params, sl_atr_mult=stop, tp_atr_mult=target)
            train = screen(bars, entries, trial, row, settings, 0, split)
            rolling = [screen(bars, entries, trial, row, settings, left, right) for left, right in windows]
            rank = score(train) + min(map(score, rolling))
            ranking.append(dict(params=trial, train=train, rolling=rolling, rank=rank, entries=entries))
    ranking.sort(key=lambda item: item["rank"], reverse=True)
    shortlist = [item for item in ranking if item["train"]["trades"] >= 30][:5]
    for item in ranking:
        entries = item.pop("entries")
        if any(item is candidate for candidate in shortlist) or item["params"] == base:
            item["validation"] = screen(bars, entries, item["params"], row, settings, split, len(bars))
    eligible = [item for item in shortlist if item["validation"]["trades"] >= 10]
    if not eligible:
        raise ValueError(f"Insufficient validation trades for {kind}")
    winner = max(eligible, key=lambda item: score(item["validation"]))
    print(kind, winner["params"], winner["train"], winner["validation"], flush=True)
    return dict(selected=winner["params"], ranking=ranking, excluded_hours=((TEST-TRAIN).days*1440-len(bars))//60)


def check_portfolio(rows, settings, stress=False):
    data, rates, _, events = prepare(rows, days=91)
    results = {}
    factor = Decimal("1.5") if stress else Decimal(1)
    with patch.multiple(portfolio_replay, MAKER=portfolio_replay.MAKER * factor, TAKER=TAKER * factor, SLIP=SLIP * factor):
        for mode, touch in (("open", False), ("touch", True)):
            results[mode] = asyncio.run(run_scenario(settings, data, rates, events, touch))
            print([row["id"] for row in rows], mode, factor, results[mode]["return_pct"], flush=True)
    return results


def main():
    settings, strategies = config()
    rows = [dict(row) for row in strategies if row["id"] in (2, 4)]
    with ProcessPoolExecutor(max_workers=2) as pool:
        jobs = {row["id"]: pool.submit(optimize, row, settings) for row in rows}
        screen_results = {sid: job.result() for sid, job in jobs.items()}
    report = dict(settings=settings, original=rows, screen=screen_results, test={},
                  boundaries_utc=[str(date.date()) for date in (TRAIN, VALID, TEST, portfolio_replay.END)],
                  stress_multiplier=1.5, screening_funding=False)
    REPORT.write_text(json.dumps(report, default=str, indent=2), encoding="utf8")
    selected = [dict(row, params_json=json.dumps(screen_results[row["id"]]["selected"])) for row in rows]
    with ProcessPoolExecutor(max_workers=3) as pool:
        jobs = {name: pool.submit(check_portfolio, subset, settings, name.endswith("stress")) for name, subset in (
            ("original", rows), ("selected", selected), ("selected_stress", selected),
            ("rsi", selected[:1]), ("ema", selected[1:]), ("original_stress", rows))}
        for name, job in jobs.items():
            report["test"][name] = job.result()
            REPORT.write_text(json.dumps(report, default=str, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()

"""Run from backend: python -m scripts.compare_ema_filters."""

import asyncio
import json
import random
from concurrent.futures import ProcessPoolExecutor, as_completed
from decimal import Decimal
from itertools import combinations
from unittest.mock import patch

import numpy as np

from app.backtest.ema_filters import cost_passes, features
from scripts import portfolio_replay
from scripts.optimize_year import REPORT, TEST, TRAIN, VALID, screen
from scripts.portfolio_replay import CACHE, END, SLIP, TAKER, config, prepare, run_scenario
from scripts.public_timing import load, signals_for

SYMBOL = "BTC_USDT"
FILTERS = ("regime", "cost", "trend")
GROUPS = [group for size in range(4) for group in combinations(FILTERS, size)]
OUTPUT = CACHE / "ema-filters-20261201.json"


def training_rate(row, params, settings):
    raw = load(SYMBOL, VALID, 15, days=(VALID-TRAIN).days, exclude_partial_hours=True)
    bars = list(raw.iloc[150*15:].itertuples(index=False))
    entries = []
    rng = random.Random(42 + row["id"])
    for index, (side, atr, _) in enumerate(signals_for(raw, 15, row["strategy_type"], params)):
        sampled = index % 15 == 0 or rng.random() < 1 - .98**120
        if sampled and side != "NONE" and index+1 < len(bars) and bars[index+1].ts == bars[index].ts+60:
            entries.append((index+1, 1 if side == "LONG" else -1, atr))
    metrics = screen(bars, entries, params, row, settings, 0, len(bars))
    if metrics["trades"] < 30:
        raise ValueError("Insufficient training sample")
    return metrics


def masks(events, data, rates, params, win_rate):
    raw = load(SYMBOL, END, 240, days=(END-TEST).days)
    first = int(TEST.timestamp())
    times = first + np.arange(len(data[SYMBOL])) * 60
    local, higher = features(raw, times)
    passed = {key: set() for key in FILTERS}
    for index, signals in events.items():
        (_, side, atr), = signals
        sign = 1 if side == "LONG" else -1
        if local[index] == sign:
            passed["regime"].add(index)
        if higher[index] == sign:
            passed["trend"].add(index)
        timestamp = int(times[index])
        settlement = ((timestamp - 1) // 28800) * 28800
        rate = float(rates[SYMBOL][settlement])
        price = float(data[SYMBOL][index-1].close)
        if cost_passes(price, sign, atr, params, win_rate, float(TAKER), float(SLIP), rate):
            passed["cost"].add(index)
    return passed


def replay(row, settings, win_rate, groups):
    data, rates, _, events = prepare([row], days=91)
    passed = masks(events, data, rates, json.loads(row["params_json"]), win_rate)
    output = {}
    for group in groups:
        selected = {index: signals for index, signals in events.items() if all(index in passed[key] for key in group)}
        name = "+".join(group) or "baseline"
        cases = {"signals": len(selected)}
        for mode, touch in (("open", False), ("touch", True)):
            cases[mode] = asyncio.run(run_scenario(settings, data, rates, selected, touch))
        print(name, len(selected), cases["open"]["return_pct"], cases["touch"]["return_pct"], flush=True)
        output[name] = cases
        if group == ("regime", "trend"):
            factor = Decimal("1.5")
            stress = {"signals": len(selected)}
            with patch.multiple(portfolio_replay, MAKER=portfolio_replay.MAKER * factor, TAKER=TAKER * factor,
                                SLIP=SLIP * factor):
                for mode, touch in (("open", False), ("touch", True)):
                    stress[mode] = asyncio.run(run_scenario(settings, data, rates, selected, touch))
            output[name+"_stress"] = stress
    return output


def main():
    settings, strategies = config()
    history = json.loads(REPORT.read_text(encoding="utf8"))
    row = dict(next(item for item in strategies if item["id"] == 4))
    if row not in history["original"] or json.loads(json.dumps(settings, default=str)) != history["settings"]:
        raise ValueError("Strategy or risk settings differ from the reference run")
    params = history["screen"]["4"]["selected"]
    row["params_json"] = json.dumps(params)
    train = training_rate(row, params, settings)
    win_rate = train["wins"] / train["trades"]
    print("training", train, flush=True)
    report = dict(params=params, training=train, win_rate=win_rate, start=str(TEST), end=str(END), results={})
    with ProcessPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(replay, row, settings, win_rate, [GROUPS[index], GROUPS[-1-index]]) for index in range(4)]
        for job in as_completed(jobs):
            report["results"].update(job.result())
    for mode in ("open", "touch"):
        if json.loads(json.dumps(report["results"]["baseline"][mode])) != history["test"]["ema"][mode]:
            raise ValueError("Baseline failed to reproduce")
    OUTPUT.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()

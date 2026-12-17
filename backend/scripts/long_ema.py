"""Frozen BTC EMA study. Run from backend with python -m scripts.long_ema."""

import json
import random
from concurrent.futures import ProcessPoolExecutor

import pandas as pd

from app.backtest.ema_filters import features
from app.backtest.paper_ema import BASE, FILTERED, PaperAccount
from app.core.clock import utcfromtimestamp
from scripts.public_timing import CACHE, load, signals_for


def stats(account, first, end):
    monthly = {}
    balance = peak = 2000
    longest = streak = recovery = 0
    peak_time = first
    profits = []
    for trade in account.trades:
        net = trade["net"]
        balance += net
        profits.append(net)
        streak = streak + 1 if net < 0 else 0
        longest = max(longest, streak)
        if balance >= peak:
            if balance-net < peak:
                recovery = max(recovery, trade["closed"]-peak_time)
            peak, peak_time = balance, trade["closed"]
        month = utcfromtimestamp(trade["closed"]).strftime("%Y-%m")
        monthly[month] = monthly.get(month, 0) + net
    if balance < peak:
        recovery = max(recovery, end - peak_time)
    if abs(balance-account.cash) > 1e-6 or account.position:
        raise ValueError("Unbalanced paper ledger")
    without_best = sum(profits) - sum(sorted((value for value in profits if value > 0), reverse=True)[:5])
    return dict(trades=len(profits), net_pct=(balance/2000-1)*100, max_dd_pct=100*account.max_drawdown,
                max_losses=longest, underwater_days=recovery/86400, unrecovered=balance<peak,
                without_top5_pct=without_best/20, monthly_net=monthly,
                gap_exits=sum(trade["reason"] == "GAP" for trade in account.trades))


def year(end_year):
    start = pd.Timestamp(f"{end_year-1}-12-01", tz="UTC")
    end = pd.Timestamp(f"{end_year}-12-01", tz="UTC")
    raw = load("BTC_USDT", end, 240, days=(end-start).days, exclude_partial_hours=True, max_missing_hours=240)
    offset = int(raw.ts.searchsorted(start.timestamp()))
    frame = raw.iloc[offset:]
    bars = list(frame.itertuples(index=False))
    local, higher = features(raw, frame.ts.to_numpy())
    history = raw.iloc[offset-150*15:].reset_index(drop=True)
    result = dict(excluded_hours=((end-start).days*1440-len(bars))//60, cases={})
    for name, params in (("original", BASE), ("candidate", FILTERED)):
        entries = {}
        for index, (side, atr, _) in enumerate(signals_for(history, 15, "EMA_PULLBACK", params), 1):
            if side == "NONE" or index >= len(bars) or bars[index].ts != bars[index-1].ts+60:
                continue
            sign = 1 if side == "LONG" else -1
            entries[index] = ((side, bars[index-1].close, atr, params), local[index] == higher[index] == sign)
        accounts = {}
        for seed in range(46, 51):
            rng = random.Random(seed)
            cases = {name: PaperAccount()}
            if name == "candidate":
                cases.update(filtered=PaperAccount(), stress=PaperAccount(cost_scale=1.5), touch=PaperAccount(touch=True))
            for index, bar in enumerate(bars):
                sampled = index > 0 and ((index-1) % 15 == 0 or rng.random() < 1-.98**120)
                signal, aligned = entries.get(index, (None, False)) if sampled else (None, False)
                final = "END" if index == len(bars)-1 else "GAP" if bars[index+1].ts != bar.ts+60 else None
                for key, account in cases.items():
                    if account.position or signal:
                        account.step(bar, signal if key == name or aligned else None, final)
            for key, account in cases.items():
                accounts.setdefault(key, {})[seed] = stats(account, int(start.timestamp()), int(end.timestamp()))
        result["cases"].update(accounts)
    print(end_year, result["excluded_hours"], {key: round(values[46]["net_pct"], 3)
                                             for key, values in result["cases"].items()}, flush=True)
    return result


def main():
    years = (2024, 2025, 2026)
    with ProcessPoolExecutor(max_workers=3) as pool:
        results = dict(zip(years, pool.map(year, years), strict=True))
    (CACHE / "long-ema.json").write_text(json.dumps(results, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()

"""Offline TESTNET signal timing experiment. Run from backend with python -m scripts.compare_signal_timing."""

import json
import random
import sqlite3
from datetime import datetime, timedelta, timezone
from statistics import median

import httpx

from app.core.pnl import compute_pnl
from app.core.strategy_engine import evaluate_strategy, suggest_stops

URL = "https://api-testnet.gateapi.io/api/v4/futures/usdt/candlesticks"
MINUTES = {"5m": 5, "15m": 15, "1h": 60}
FEE = 0.0004
SLIP = 0.0002


def history(client, symbol, interval, start, end):
    step = 60 * MINUTES.get(interval, 1)
    bars = []
    for cursor in range(start, end, step * 1800):
        params = {"contract": symbol, "interval": interval, "from": cursor, "to": min(cursor + 1800 * step, end) - 1}
        response = client.get(URL, params=params)
        response.raise_for_status()
        for row in response.json():
            bar = {"ts": int(row["t"]), "open": float(row["o"]), "high": float(row["h"]),
                   "low": float(row["l"]), "close": float(row["c"]), "volume": float(row["v"])}
            if not 0 < bar["low"] <= min(bar["open"], bar["close"]) <= max(bar["open"], bar["close"]) <= bar["high"]:
                raise ValueError(f"Invalid OHLC: {bar}")
            bars.append(bar)
    bars.sort(key=lambda bar: bar["ts"])
    if [bar["ts"] for bar in bars] != list(range(start, end, step)):
        raise ValueError(f"Incomplete {symbol} {interval}: {len(bars)} vs {(end-start)//step}")
    return bars


def snapshots(kind, params, warmup, minutes, period):
    closed = list(warmup)
    previous = evaluate_strategy(kind, params, closed)
    for index, minute in enumerate(minutes):
        if index % period == 0:
            partial = minute.copy()
        else:
            partial["high"] = max(partial["high"], minute["high"])
            partial["low"] = min(partial["low"], minute["low"])
            partial["close"] = minute["close"]
            partial["volume"] += minute["volume"]
        current = evaluate_strategy(kind, params, [*closed[-150:], partial])
        direction = current["signal"]
        complete = (index + 1) % period == 0
        if kind == "GRID_DYNAMIC":
            lower, upper = previous["grid_bounds"]
            threshold = max(lower, (lower + upper) * 0.5 * 0.995)
            prior = previous["indicators"]["close"]
            candidate = (direction == "LONG" and prior > threshold >= minute["close"]) or (
                direction == "SHORT" and prior < upper <= minute["close"]
            )
        else:
            candidate = complete
        yield direction, current["indicators"]["atr"], candidate
        if complete:
            closed.append(partial)
        previous = current


def replay(minutes, signals, period, params, risk, seed, *, fee=FEE, slip=SLIP, regimes=None):
    rng = random.Random(seed)
    equity = peak = 2000.0
    drawdown = 0.0
    trades = wins = triggers = ambiguous = 0
    side = None
    profits = []
    by_regime = {}
    for index in range(1, len(minutes)):
        bar = minutes[index]
        direction, atr, candidate = signals[index - 1]
        sampled = (index - 1) % period == 0 or rng.random() < 1 - 0.98**120
        if direction != "NONE" and (candidate if seed is None else sampled):
            triggers += 1
            if side is None and atr > 0 and equity > 0:
                side = direction
                sign = 1 if side == "LONG" else -1
                entry = bar["open"] * (1 + sign * slip)
                entry_index = index
                stop, target = suggest_stops(side, entry, atr, params["sl_atr_mult"], params["tp_atr_mult"])
                quantity = equity * risk / abs(entry - stop)
        marked = equity
        if side:
            stopped = bar["low"] <= stop if side == "LONG" else bar["high"] >= stop
            won = bar["high"] >= target if side == "LONG" else bar["low"] <= target
            ambiguous += int(stopped and won)
            price = bar["close"]
            if stopped:
                price = min(stop, bar["open"]) if side == "LONG" else max(stop, bar["open"])
            elif won:
                price = target
            exit_price = price * (1 - sign * slip)
            fees = (entry + exit_price) * quantity * fee
            marked += float(compute_pnl(side, entry, exit_price, quantity, fee=fees))
            if stopped or won or index == len(minutes) - 1:
                trades += 1
                wins += int(marked > equity)
                profits.append(marked - equity)
                if regimes is not None:
                    bucket = by_regime.setdefault(regimes[entry_index], [0, 0.0])
                    bucket[0] += 1
                    bucket[1] += profits[-1]
                equity = marked
                side = None
        peak = max(peak, marked)
        drawdown = max(drawdown, 100 * (peak - marked) / peak)
    gains = sum(value for value in profits if value > 0)
    losses = -sum(value for value in profits if value < 0)
    losing = sum(value < 0 for value in profits)
    return dict(signals=triggers, trades=trades, win_pct=100 * wins / trades if trades else None,
                profit_factor=gains / losses if losses else None,
                payoff=gains / wins / (losses / losing) if wins and losses else None, regimes=by_regime,
                return_pct=100 * (equity / 2000 - 1), drawdown_pct=drawdown, ambiguous=ambiguous)


def main():
    end = datetime.now(timezone(timedelta(hours=8))).replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=5)
    print(start, end, flush=True)
    database = sqlite3.connect("file:data/gate_ai_trader.db?mode=ro", uri=True)
    strategies = database.execute("SELECT strategy_type,symbol,timeframe,params_json,risk_per_trade_pct "
                                  "FROM strategies WHERE id IN (2,4,9) ORDER BY id").fetchall()
    database.close()
    data = {}
    with httpx.Client(timeout=25, transport=httpx.HTTPTransport(retries=2)) as client:
        for kind, symbol, interval, raw, risk in strategies:
            period = MINUTES[interval]
            params = json.loads(raw)
            if params.get("exit_on_reverse_signal"):
                raise ValueError("Reverse exits not modeled")
            first = int(start.timestamp())
            if symbol not in data:
                data[symbol] = history(client, symbol, "1m", first, int(end.timestamp()))
            warmup = history(client, symbol, interval, first - period * 60 * 150, first)
            minutes = data[symbol]
            print(symbol, kind, len(minutes), flush=True)
            signals = list(snapshots(kind, params, warmup, minutes, period))
            old = [replay(minutes, signals, period, params, risk, seed) for seed in range(21)]
            new = replay(minutes, signals, period, params, risk, None)
            for key in new:
                if key == "regimes":
                    continue
                values = [row[key] for row in old if row[key] is not None]
                print(key, (min(values), median(values), max(values)) if values else None, new[key], flush=True)


if __name__ == "__main__":
    main()

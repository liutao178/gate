"""Read-only Gate TESTNET forward comparison. Run via python -m scripts.shadow_ema."""

import json
import os
import random
import socket
import sys
import time
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import httpx
import pandas as pd

from app.backtest.ema_filters import regime, trend
from app.backtest.paper_ema import BASE, FILTERED, PaperAccount
from app.core.strategy_engine import evaluate_strategy

ROOT = Path(__file__).resolve().parents[1] / "data" / "shadow_ema"
STATE = ROOT / "state.json"
STOP = ROOT / "stop"
URL = "https://api-testnet.gateapi.io/api/v4/futures/usdt/candlesticks"
LEGACY = {"original": BASE, "filtered": FILTERED}
TRAILING = dict(activate=.008, gap=.004)
PARAMS = {**LEGACY, "relaxed": dict(FILTERED, min_votes=2), "trailing": dict(BASE, trailing=TRAILING)}


def upgrade(state):
    if state["params"] == PARAMS:
        return
    if state["params"] != LEGACY or set(state["accounts"]) != set(LEGACY):
        raise ValueError("Parameters changed; archive this run before restarting")
    state["starts"] = dict.fromkeys(LEGACY, state["start"])
    for name in PARAMS.keys() - LEGACY.keys():
        account = PaperAccount()
        state["accounts"][name] = asdict(account)
        state["signals"][name] = 0
        state["equity"][name] = account.cash
        state["starts"][name] = state["cursor"] + 60
    state["params"] = PARAMS


def candles(client, interval, limit):
    response = client.get(URL, params={"contract": "BTC_USDT", "interval": interval, "limit": limit})
    response.raise_for_status()
    bars = []
    for item in response.json():
        bar = dict(ts=int(item["t"]), open=float(item["o"]), high=float(item["h"]), low=float(item["l"]),
                   close=float(item["c"]), volume=float(item["v"]))
        if not 0 < bar["low"] <= min(bar["open"], bar["close"]) <= max(bar["open"], bar["close"]) <= bar["high"]:
            raise ValueError("Invalid candle")
        bars.append(bar)
    return sorted(bars, key=lambda bar: bar["ts"])


def closed(bars, cutoff, seconds, count=150):
    end = cutoff // seconds * seconds
    values = [bar for bar in bars if bar["ts"] < end][-count:]
    if [bar["ts"] for bar in values] != list(range(end - count*seconds, end, seconds)):
        raise ValueError("Incomplete higher timeframe history")
    return values


def decide(histories, minute_history, cutoff):
    completed = closed(histories["15m"], cutoff, 900, 151 if cutoff % 900 == 0 else 150)
    local = regime(pd.DataFrame(completed)).iloc[-1]
    hourly = trend(pd.DataFrame(closed(histories["1h"], cutoff, 3600))).iloc[-1]
    higher = trend(pd.DataFrame(closed(histories["4h"], cutoff, 14400))).iloc[-1]
    start = cutoff // 900 * 900
    if cutoff > start:
        partial = [bar for bar in minute_history if start <= bar["ts"] < cutoff]
        if [bar["ts"] for bar in partial] != list(range(start, cutoff, 60)):
            raise ValueError("Incomplete 15m bar")
        completed.append(dict(ts=start, open=partial[0]["open"], high=max(bar["high"] for bar in partial),
                              low=min(bar["low"] for bar in partial), close=partial[-1]["close"],
                              volume=sum(bar["volume"] for bar in partial)))
    sampled = cutoff % 900 == 60 or random.Random(cutoff+46).random() < 1-.98**120
    result = {}
    decisions = {}
    signals = {name: evaluate_strategy("EMA_PULLBACK", params, completed) for name, params in LEGACY.items()}
    for name, params in PARAMS.items():
        signal = signals["filtered" if name in ("filtered", "relaxed") else "original"]
        direction = signal["signal"]
        sign = 1 if direction == "LONG" else -1
        reason = "pending"
        if not sampled:
            reason = "not_sampled"
        elif direction == "NONE":
            reason = "no_signal"
        elif name == "filtered" and local != sign:
            reason = "regime"
        elif name == "filtered" and hourly != sign:
            reason = "hourly"
        elif name == "filtered" and higher != sign:
            reason = "four_hour"
        elif name == "relaxed" and (local, hourly, higher).count(sign) < params["min_votes"]:
            reason = "votes"
        else:
            result[name] = [direction, completed[-1]["close"], signal["indicators"]["atr"], params]
        decisions[name] = dict(direction=direction, reason=reason)
    return result, dict(regime=int(local), hourly=int(hourly), four_hour=int(higher), sampled=sampled,
                        decisions=decisions)


def advance(state, minutes, histories, cutoff):
    cursor = state["cursor"]
    fresh = [bar for bar in minutes if cursor <= bar["ts"] < cutoff]
    if [bar["ts"] for bar in fresh] != list(range(cursor, cutoff, 60)):
        raise ValueError("Missing minute bars; observation paused")
    for bar in fresh:
        history = state.setdefault("history", [])
        if not history and all(name in state["equity"] for name in PARAMS):
            history.append(dict(ts=bar["ts"], **state["equity"]))
        decisions = state.setdefault("decisions", [])
        for name in PARAMS:
            account = PaperAccount(**state["accounts"][name])
            pending = state["pending"].get(name)
            outcome = account.step(SimpleNamespace(**bar), pending, trailing=PARAMS[name].get("trailing"))
            if outcome:
                previous = next((item for item in decisions[-len(PARAMS):] if item["name"] == name
                                 and item["ts"] == bar["ts"]), None)
                if previous:
                    previous["reason"] = outcome
                else:
                    decisions.append(dict(ts=bar["ts"], name=name, direction=pending[0], reason=outcome))
            state["accounts"][name] = asdict(account)
            state["equity"][name] = account.equity(bar["close"])
        state["cursor"] = bar["ts"] + 60
        state["pending"], state["filters"] = decide(histories, minutes, state["cursor"])
        state["price"] = bar["close"]
        history.append(dict(ts=state["cursor"], **state["equity"]))
        del history[:-1441]
        for name, decision in state["filters"].get("decisions", {}).items():
            decisions.append(dict(ts=state["cursor"], name=name, **decision))
        del decisions[:-120 * len(PARAMS)]
        state["observed_minutes"] += 1
        for name in state["pending"]:
            state["signals"][name] += 1
    return state


def observe(client, cutoff):
    if STATE.exists():
        state = json.loads(STATE.read_text(encoding="utf8"))
        upgrade(state)
    else:
        state = dict(start=cutoff, starts=dict.fromkeys(PARAMS, cutoff), cursor=cutoff-60, params=PARAMS,
                     observed_minutes=0, pending={},
                     accounts={key: asdict(PaperAccount()) for key in PARAMS},
                     signals=dict.fromkeys(PARAMS, 0), equity={})
    if state["cursor"] < cutoff:
        until = min(cutoff, state["cursor"] + 1440*60)
        minutes = candles(client, "1m", min(2000, 20 + (cutoff-state["cursor"])//60))
        histories = {period: candles(client, period, 300) for period in ("15m", "1h", "4h")}
        advance(state, minutes, histories, until)
        state["pid"] = os.getpid()
        temp = STATE.with_suffix(".tmp")
        temp.write_text(json.dumps(state, indent=2, allow_nan=False), encoding="utf8")
        temp.replace(STATE)
        print(state["cursor"], state["observed_minutes"], state["signals"], state["equity"], flush=True)


def main():
    ROOT.mkdir(exist_ok=True)
    with socket.socket() as lock, httpx.Client(timeout=12, trust_env=False) as client:
        lock.bind(("127.0.0.1", 18746))
        while not STOP.exists():
            cutoff = (int(time.time())-5)//60*60
            try:
                observe(client, cutoff)
            except (httpx.HTTPError, ValueError) as error:
                print(int(time.time()), str(error), file=sys.stderr, flush=True)
                if "--once" in sys.argv:
                    raise
            if "--once" in sys.argv:
                return
            time.sleep(max(2, min(60, cutoff+65-time.time())))


if __name__ == "__main__":
    main()

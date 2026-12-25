"""Local H60 forward simulation using only public Gate production market data."""

import json
import os
import socket
import sys
import time
from pathlib import Path

import httpx
import numpy as np
import pandas as pd

from scripts.trend_study import BAR, MULT, replay, signals

ROOT = Path(__file__).resolve().parents[1] / "data" / "shadow_momentum"
STATE = ROOT / "state.json"
API = "https://api.gateio.ws/api/v4/futures/usdt"
WARM = 541 * BAR
MODEL = "H60-4h-v1"


def fetch(client, symbol, first, end, start):
    params = {"contract": symbol, "from": first, "to": end - 1, "interval": "4h"}
    rows = client.get(f"{API}/candlesticks", params=params).raise_for_status().json()
    bars = sorted([[int(row["t"]), *[float(row[key]) for key in "ohlc"]] for row in rows])
    if [row[0] for row in bars] != list(range(first, end, BAR)):
        raise ValueError(f"Incomplete candles: {symbol}")
    rates = {}
    expected = [ts for ts in range(max(first, start), end, BAR) if ts % (2 * BAR) == 0]
    if expected:
        params = {"contract": symbol, "from": expected[0], "to": end - 1, "limit": 100}
        records = client.get(f"{API}/funding_rate", params=params).raise_for_status().json()
        for record in records:
            stamp = int(record["t"])
            if stamp % (2 * BAR) > 60 or stamp // BAR * BAR in rates:
                raise ValueError(f"Invalid settlement time: {symbol}")
            rates[stamp // BAR * BAR] = float(record["r"])
        if sorted(rates) != expected:
            raise ValueError(f"Missing funding: {symbol}")
    for row in bars:
        row.append(rates.get(row[0], 0.))
    return bars


def report(state):
    start, end = state["start"], state["cursor"]
    frames, prices, changes = {}, {}, {}
    for symbol in MULT:
        frame = pd.DataFrame(state["bars"][symbol], columns=["ts", "open", "high", "low", "close", "rate"]).set_index("ts")
        if (not np.array_equal(frame.index, np.arange(start - WARM, end, BAR))
                or not np.isfinite(frame.values).all() or (frame.low <= 0).any()
                or not all(frame[key].between(frame.low, frame.high).all() for key in ("open", "close"))):
            raise ValueError(f"Invalid H60 history: {symbol}")
        frames[symbol] = signals(frame, "H", 60, 0)
        prices[symbol] = frame.close.iloc[-1]
        changes[symbol] = 100 * (prices[symbol] / frame.close.iloc[-361] - 1)
    result = replay(frames, pd.Timestamp(start, unit="s"), pd.Timestamp(end, unit="s"), forward=True)
    result.update(start=start, cursor=end, prices=prices, change_pct=changes, model=MODEL)
    return result


def save(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, allow_nan=False), encoding="utf8")
    temp.replace(path)


def observe(client, cutoff):
    if STATE.exists():
        state = json.loads(STATE.read_text(encoding="utf8"))
        if state["model"] != MODEL or state["cursor"] > cutoff:
            raise ValueError("Unexpected H60 model or cursor")
        first = state["cursor"]
        end = min(cutoff, first + 180 * BAR)
    else:
        start = (int(time.time()) // BAR + 1) * BAR
        state = dict(model=MODEL, start=start, bars={symbol: [] for symbol in MULT})
        first = start - WARM
        end = cutoff
    if first < end:
        for symbol in MULT:
            state["bars"][symbol].extend(fetch(client, symbol, first, end, state["start"]))
        state["cursor"] = end
        state["report"] = report(state)
        save(ROOT / f"report-{end}.json", state["report"])
        save(STATE, state)
    save(ROOT / "latest.json", dict(**state["report"], heartbeat=int(time.time()), pid=os.getpid()))
    return end


def main():
    ROOT.mkdir(parents=True, exist_ok=True)
    with socket.socket() as lock, httpx.Client(timeout=15, trust_env=False) as client:
        lock.bind(("127.0.0.1", 18747))
        while not (ROOT / "stop").exists():
            cutoff = (int(time.time()) - 30) // BAR * BAR
            try:
                if observe(client, cutoff) < cutoff:
                    continue
            except (httpx.HTTPError, ValueError, KeyError, TypeError, OSError) as error:
                print(int(time.time()), str(error), file=sys.stderr, flush=True)
                if "--once" in sys.argv:
                    raise
            if "--once" in sys.argv:
                return
            time.sleep(60)


if __name__ == "__main__":
    main()

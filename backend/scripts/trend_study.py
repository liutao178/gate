"""Offline, unlevered Gate USDT perpetual study. No order or account access."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import numpy as np
import pandas as pd

from app.core.indicators import atr
from app.core.pnl import compute_pnl

CACHE = Path(__file__).resolve().parents[1] / "data" / "gate_public" / "trend"
MULT = {"BTC_USDT": .0001, "ETH_USDT": .01}
BAR = 14400
START = pd.Timestamp("2020-01-01", tz="UTC")
SPLIT = pd.Timestamp("2025-01-01", tz="UTC")
END = pd.Timestamp("2026-12-23", tz="UTC")
GAP = pd.Timestamp("2020-12-01", tz="UTC")
RESUME = pd.Timestamp("2021-01-01", tz="UTC")
FIELDS = {"candlesticks_4h": ["ts", "volume", "close", "high", "low", "open"],
          "funding_applies": ["ts", "rate"]}


def source(kind, month):
    if kind == "candlesticks_4h" and month.strftime("%Y%m") < "202212":
        return "candlesticks_1h"
    return kind


def fetch(client, symbol, kind, month):
    kind = source(kind, month)
    stamp = month.strftime("%Y%m")
    path = CACHE / f"{symbol}-{kind}-{stamp}.csv.gz"
    if path.exists():
        return path
    if month == END.replace(day=1):
        endpoint = "funding_rate" if kind == "funding_applies" else "candlesticks"
        params = {"contract": symbol, "from": int(month.timestamp()), "to": int(END.timestamp()) - 1}
        params.update({"limit": 100} if endpoint == "funding_rate" else {"interval": "4h"})
        rows = client.get(f"https://api.gateio.ws/api/v4/futures/usdt/{endpoint}", params=params).raise_for_status().json()
        keys = "tr" if endpoint == "funding_rate" else "tvchlo"
        pd.DataFrame([[row[key] for key in keys] for row in rows]).to_csv(path, header=False, index=False)
    else:
        url = f"https://download.gatedata.org/futures_usdt/{kind}/{stamp}/{symbol}-{stamp}.csv.gz"
        response = client.get(url).raise_for_status()
        path.write_bytes(response.content)
    return path


def download():
    CACHE.mkdir(exist_ok=True, parents=True)
    months = pd.date_range(START, END, freq="MS")
    with httpx.Client(timeout=20, trust_env=False, transport=httpx.HTTPTransport(retries=2)) as client, \
            ThreadPoolExecutor(max_workers=6) as pool:
        tasks = [pool.submit(fetch, client, symbol, kind, month)
                 for month in months for symbol in MULT for kind in FIELDS
                 if not (kind == "funding_applies" and month == GAP)]
        for task in tasks:
            task.result()


def read(symbol, kind):
    parts = []
    for month in pd.date_range(START, END, freq="MS"):
        if kind == "funding_applies" and month == GAP:
            continue
        archive = source(kind, month)
        part = pd.read_csv(CACHE / f"{symbol}-{archive}-{month:%Y%m}.csv.gz", names=FIELDS[kind])
        if archive == "candlesticks_1h":
            if part.ts.duplicated().any() or (part.ts % 3600 != 0).any():
                raise ValueError(f"Bad hourly timestamps {symbol} {month}")
            groups = part.sort_values("ts").groupby(part.ts // BAR * BAR)
            part = groups.agg(dict(open="first", high="max", low="min", close="last", volume="sum"))
            part = part[groups.size() == 4].reset_index()
        parts.append(part)
    return pd.concat(parts).sort_values("ts").set_index("ts")


def market(symbol):
    bars = read(symbol, "candlesticks_4h")
    rates = read(symbol, "funding_applies").rate
    times = np.arange(int(START.timestamp()), int(END.timestamp()), BAR)
    if (not np.array_equal(bars.index, times) or not np.isfinite(bars.values).all()
            or (bars.low <= 0).any() or (bars.volume < 0).any()
            or not all(bars[key].between(bars.low, bars.high).all() for key in ("close", "open"))):
        raise ValueError(f"Invalid candles for {symbol}")
    scheduled = times[::2]
    expected = scheduled[(scheduled < GAP.timestamp()) | (scheduled >= RESUME.timestamp())]
    if (not np.isfinite(rates.values).all() or (rates.index % (2 * BAR) > 60).any()
            or not np.array_equal(rates.index // BAR * BAR, expected)):
        raise ValueError(f"Invalid funding for {symbol}")
    rates.index = expected
    bars["rate"] = rates.reindex(times, fill_value=0)
    bars.loc[(times >= GAP.timestamp()) & (times < RESUME.timestamp()), "rate"] = np.nan
    return bars


def signals(bars, method, lookback, exit_window):
    close = bars.close
    output = bars.copy()
    output["distance"] = 2 * atr(bars, 20).shift(1)
    output["change"] = close.pct_change(90 * 6).shift(1)
    if method == "G":
        def breakout(length):
            up = close > bars.high.rolling(length).max().shift(1)
            down = close < bars.low.rolling(length).min().shift(1)
            return (up.astype(int) - down.astype(int)).shift(1, fill_value=0)

        output["entry"] = breakout(lookback)
        output["exit"] = breakout(exit_window)
    elif method == "H":
        momentum = np.sign(close.pct_change(lookback * 6).shift(1))
        output["entry"] = momentum.where(bars.index % 86400 == 0, 0)
        output["exit"] = output.entry
    else:
        raise ValueError(method)
    return output


def pnl(position, price, fee=0):
    return float(compute_pnl("LONG" if position["sign"] > 0 else "SHORT", position["entry"],
                             price, position["qty"], position["mult"], fee))


def replay(inputs, start, end, scale=1, *, forward=False):
    fee_rate, slip = .0005 * scale, .0002 * scale
    equity = cash = peak = 2000.0
    worst = underwater = 0
    book, trades, annual = {}, [], {}
    first, stop = int(start.timestamp()), int(end.timestamp())
    peak_time = first
    streams = [frame.loc[first:stop-1].itertuples() for frame in inputs.values()]

    def settle(symbol, price, reason):
        nonlocal cash
        pos = book.pop(symbol)
        fill = price * (1 - pos["sign"] * slip)
        fee = fill * pos["units"] * fee_rate
        realized = pnl(pos, fill, fee)
        cash += realized
        trades.append(dict(**pos, symbol=symbol, closed=ts, reason=reason, exit=fill,
                           fees=pos["fee"] + fee, net=realized - pos["fee"] - pos["funding"]))

    for ts, rows in zip(range(first, stop, BAR), zip(*streams, strict=True), strict=True):
        candles = dict(zip(inputs, rows, strict=True))
        for symbol, bar in candles.items():
            if bar.Index != ts or not np.isfinite([bar.rate, bar.entry, bar.distance, bar.change]).all():
                raise ValueError(f"Missing input {ts} {symbol}")
            if symbol in book:
                pos = book[symbol]
                charge = pos["sign"] * pos["units"] * bar.open * bar.rate
                cash -= charge
                pos["funding"] += charge
                if pos["sign"] * (bar.open - pos["stop"]) <= 0:
                    settle(symbol, bar.open, "gap")
                elif bar.exit == -pos["sign"]:
                    settle(symbol, bar.open, "signal")
        equity = cash + sum(pnl(pos, candles[key].open) for key, pos in book.items())
        risk = sum(pos["risk"] for pos in book.values())
        used = sum(pos["units"] * candles[key].open for key, pos in book.items())
        for symbol, bar in candles.items():
            if symbol in book or not bar.entry or bar.distance <= 0:
                continue
            sign = int(bar.entry)
            fill = bar.open * (1 + sign * slip)
            mult = MULT[symbol]
            budget = min(.0025 * equity, .005 * equity - risk)
            qty = int(min(budget / bar.distance, (.5 * equity) / fill, (equity - used) / fill) / mult)
            if qty < 1:
                continue
            units = qty * mult
            fee = units * fill * fee_rate
            cash -= fee
            risk += units * bar.distance
            used += units * fill
            regime = "bull" if bar.change > .15 else "bear" if bar.change < -.15 else "range"
            book[symbol] = dict(sign=sign, qty=qty, mult=mult, units=units, entry=fill, opened=ts,
                                fee=fee, funding=0., stop=fill - sign * bar.distance,
                                risk=units * bar.distance, regime=regime)
        for symbol in list(book):
            bar, pos = candles[symbol], book[symbol]
            if (bar.low <= pos["stop"] if pos["sign"] > 0 else bar.high >= pos["stop"]):
                settle(symbol, pos["stop"], "stop")
            elif not forward and ts + BAR == stop:
                settle(symbol, bar.close, "end")
        equity = cash + sum(pnl(pos, candles[key].close) for key, pos in book.items())
        if equity < peak or ts > peak_time:
            underwater = max(underwater, ts + BAR - peak_time)
        if equity >= peak:
            peak, peak_time = equity, ts + BAR
        worst = max(worst, 1 - equity / peak)
        year = str(pd.Timestamp(ts, unit="s").year)
        annual[year] = equity
    open_cost = sum(pos["fee"] + pos["funding"] for pos in book.values())
    if abs(cash + open_cost - 2000 - sum(trade["net"] for trade in trades)) > 1e-6 or (book and not forward):
        raise ValueError("Unbalanced ledger")
    streak = losses = 0
    for trade in trades:
        streak = streak + 1 if trade["net"] < 0 else 0
        losses = max(streak, losses)
    if forward:
        return dict(equity=equity, cash=cash, positions=book, trades=trades,
                    net=equity - 2000, dd_pct=100 * worst, current_dd_pct=100 * (1 - equity / peak),
                    fees=sum(row["fees"] for row in trades) + sum(pos["fee"] for pos in book.values()),
                    funding=sum(row["funding"] for row in [*trades, *book.values()]),
                    max_losses=losses, wins=sum(row["net"] > 0 for row in trades),
                    risk=sum(pos["risk"] for pos in book.values()), underwater_days=underwater / 86400)
    yearly = {}
    previous = 2000
    for year, value in annual.items():
        yearly[year] = (value / previous - 1) * 100
        previous = value
    best = sorted((row["net"] for row in trades if row["net"] > 0), reverse=True)[:3]
    return dict(net_pct=(cash / 2000 - 1) * 100, dd_pct=100 * worst, count=len(trades),
                without_top3_pct=(cash - 2000 - sum(best)) / 20,
                max_losses=losses, underwater_days=underwater / 86400, unrecovered=cash < peak,
                fees=sum(row["fees"] for row in trades), funding=sum(row["funding"] for row in trades),
                wins=sum(row["net"] > 0 for row in trades), yearly=yearly,
                by_market={key: sum(row["net"] for row in trades if key in (row["regime"], row["symbol"]))
                           for key in [*inputs, "bull", "bear", "range"]}), trades


def main():
    download()
    raw = {symbol: market(symbol) for symbol in MULT}
    periods = {"early": (START + pd.Timedelta(days=121), GAP),
               "train": (RESUME, SPLIT), "test": (SPLIT, END)}
    report = {}
    ranking = []
    variants = {"G": [(55, 20), (45, 15), (65, 25)],
                "H": [(90, 0), (60, 0), (120, 0), (55, 0), (65, 0)]}
    for method, lengths in variants.items():
        for length, exit_window in lengths:
            frames = {symbol: signals(frame, method, length, exit_window) for symbol, frame in raw.items()}
            for period, (start, end) in periods.items():
                for scale in (1, 2):
                    name = f"{method}-{length}-{exit_window}-{period}-{scale}x"
                    stats, trades = replay(frames, start, end, scale)
                    report[name] = stats
                    print(name, round(stats["net_pct"], 2), round(stats["dd_pct"], 2), stats["count"], flush=True)
                    pd.DataFrame(trades).to_csv(CACHE / f"{name}.csv", index=False)
            key = f"{method}-{length}-{exit_window}"
            normal = report[f"{key}-test-1x"]
            ranking.append(dict(strategy=key, post_hoc=method == "H" and length in (55, 65),
                                train_pct=report[f"{key}-train-1x"]["net_pct"],
                                stress_pct=report[f"{key}-test-2x"]["net_pct"],
                                **{field: value for field, value in normal.items() if not isinstance(value, dict)}))
    pd.DataFrame(ranking).sort_values("net_pct", ascending=False).to_csv(CACHE / "ranking.csv", index=False)
    (CACHE / "results.json").write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf8")


if __name__ == "__main__":
    main()

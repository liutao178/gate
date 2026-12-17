"""Standalone historical Gate replay. Run only as python -m scripts.portfolio_replay from backend."""

import asyncio
import json
import random
import sqlite3
from collections import Counter, defaultdict
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core import risk_guard as guard
from app.core.clock import utcfromtimestamp
from app.core.gate_client import align_trigger_price
from app.core.pnl import compute_pnl, drawdown_pct, evaluate_margin, settings_day_start, update_equity_peak
from app.core.shared_bus import SharedStateBus
from app.core.strategy_engine import suggest_stops
from app.models import Base, OrderIntent, Position, TradeOrder
from scripts.public_timing import CACHE, MINUTES, load, signals_for

END = pd.Timestamp("2026-12-01", tz="UTC")
START = int(END.timestamp()) - 90 * 86400
MAKER = Decimal("0.0002")
TAKER = Decimal("0.0005")
SLIP = Decimal("0.0002")
INITIAL = Decimal(2000)
CONTRACTS = {"BTC_USDT": (Decimal("0.0001"), Decimal("0.1")), "ETH_USDT": (Decimal("0.01"), Decimal("0.05"))}
FIELDS = """max_open_positions max_position_notional_pct max_total_notional_pct max_exposure_multiple
max_leverage min_margin_ratio max_unrealized_loss_usdt max_drawdown_pct max_consecutive_losses
max_open_orders max_orders_per_day min_notional_usdt min_stop_distance_pct max_stop_distance_pct
daily_loss_limit_pct strategy_daily_loss_pct consecutive_loss_pause_count consecutive_loss_pause_hours
daily_max_loss_usdt cooldown_seconds trading_day_timezone max_price_deviation_pct funding_rate_max
margin_ratio_warn margin_ratio_reduce min_liq_distance_pct stop_to_liq_ratio_max liq_maintenance_rate_assumed
liq_auto_lower_leverage funding_adverse_window_minutes max_expected_funding_cost_pct_of_risk_budget
allowed_symbols_json open_limit_timeout_seconds""".split()


def config():
    database = sqlite3.connect("file:data/gate_ai_trader.db?mode=ro", uri=True)
    database.row_factory = sqlite3.Row
    try:
        values = dict(database.execute(f"SELECT {','.join(FIELDS)} FROM system_settings").fetchone())
        rows = database.execute("SELECT id,symbol,timeframe,strategy_type,params_json,risk_per_trade_pct,target_leverage "
                                "FROM strategies WHERE id IN (2,4,9) ORDER BY id").fetchall()
    finally:
        database.close()
    values["allowed_symbols_json"] = json.loads(values["allowed_symbols_json"])
    if len(rows) != 3 or values["open_limit_timeout_seconds"] != 15:
        raise ValueError("Expected the three original strategies and 15s limit timeout")
    return {key: Decimal(str(value)) if isinstance(value, float) else value for key, value in values.items()}, rows


def funding(symbol):
    path = CACHE / f"{symbol}-funding-20261201.json"
    if not path.exists():
        items = []
        with httpx.Client(timeout=20) as client:
            for start in range(START - 86400, int(END.timestamp()), 28 * 86400):
                params = {"contract": symbol, "from": start, "limit": 100,
                          "to": min(start + 28 * 86400, int(END.timestamp())) - 1}
                response = client.get("https://api.gateio.ws/api/v4/futures/usdt/funding_rate", params=params)
                response.raise_for_status()
                items.extend(response.json())
        path.write_text(json.dumps(items), encoding="utf8")
    items = json.loads(path.read_text(encoding="utf8"))
    rates = {item["t"] // 60 * 60: Decimal(item["r"]) for item in items}
    if len(items) != len(rates) or sorted(rates) != list(range(START - 86400, int(END.timestamp()), 28800)):
        raise ValueError("Incomplete funding series")
    return rates


class Ledger:
    def __init__(self, session):
        self.session = session

    async def scalar(self, statement):
        return self.session.scalar(statement)

    async def scalars(self, statement):
        return self.session.scalars(statement)


def limit_fill(side, limit, bar, touch):
    if (bar.open <= limit if side == "LONG" else bar.open >= limit):
        return TAKER
    if touch and (bar.low < limit if side == "LONG" else bar.high > limit):
        return MAKER
    return None


class Replay:
    def __init__(self, values, session, touch):
        self.settings = SimpleNamespace(**values, execution_mode="TESTNET", kill_switch=False,
                                        account_equity_usdt=INITIAL, equity_peak_usdt=INITIAL)
        self.bus = SharedStateBus()
        self.bus.reconcile_ok = True
        self.ledger = Ledger(session)
        self.touch = touch
        self.cash = INITIAL
        self.held = {}
        self.counts = defaultdict(Counter)
        self.trades = []
        self.max_dd = Decimal(0)
        self.sequence = 0

    def mark(self):
        equity = self.cash
        margin = maintenance = Decimal(0)
        for symbol, position in self.held.items():
            price = self.bus.latest_marks[symbol]
            equity += compute_pnl(position.side, position.entry_price, price, position.quantity,
                                  position.contract_multiplier)
            margin += position.entry_price * position.quantity * position.contract_multiplier / position.leverage
            maintenance += price * position.quantity * position.contract_multiplier * Decimal("0.004")
        self.available = equity - margin
        self.settings.account_equity_usdt = equity
        update_equity_peak(self.settings, equity)
        self.max_dd = max(self.max_dd, drawdown_pct(self.settings))
        self.bus.margin_state, _ = evaluate_margin(self.settings, dict(equity=equity, available=self.available,
                                                    maintenance_margin=maintenance, position_margin=margin))

    def settle_funding(self, symbol, price, rate):
        position = self.held[symbol]
        payment = price * position.quantity * position.contract_multiplier
        payment *= rate * (-1 if position.side == "LONG" else 1)
        position.funding += payment
        self.cash += payment

    def historical_clock(self):
        return patch.multiple(guard, bus=self.bus, utcnow=lambda: self.now,
                              time=SimpleNamespace(time=lambda: self.ts),
                              settings_day_start=lambda settings: settings_day_start(settings, self.now))

    def order(self, position, price, status, pnl=Decimal(0), closing=False):
        self.ledger.session.add(TradeOrder(client_order_id=str(self.sequence), strategy_id=position.strategy_id,
            symbol=position.symbol, side=position.side, quantity=position.quantity, price=price, status=status,
            created_at=self.now, finished_at=self.now, realized_pnl=pnl, order_type="MARKET" if closing else "LIMIT"))

    async def enter(self, strategy, direction, atr, last, bar, rate):
        symbol = strategy.symbol
        counts = self.counts[strategy.id]
        counts["signals"] += 1
        if symbol in self.held:
            counts["SYMBOL_OCCUPIED"] += 1
            if self.held[symbol].strategy_id != strategy.id:
                counts["occupied_by_other"] += 1
            return
        self.sequence += 1
        mult, tick = CONTRACTS[symbol]
        long = direction == "LONG"
        entry = align_trigger_price(last, tick, up=not long)
        params = strategy.params
        stop, target = suggest_stops(direction, float(last), atr, params["sl_atr_mult"], params["tp_atr_mult"])
        stop = align_trigger_price(Decimal(str(round(stop, 4))), tick, up=not long)
        target = align_trigger_price(Decimal(str(round(target, 4))), tick, up=long)
        decision = await guard.risk_guard.evaluate_open(self.ledger, self.settings, symbol=symbol, side=direction,
            entry_price=entry, stop_loss=stop, client_order_id=str(self.sequence), market_type="futures",
            position_mode="single", target_leverage=strategy.leverage, risk_per_trade_pct=strategy.risk,
            contract_multiplier=mult, qty_step=Decimal(1), min_qty=Decimal(1), mark_price=last,
            funding_rate=rate, funding_next_apply=(self.ts // 28800 + 1) * 28800, strategy_id=strategy.id)
        if not decision.approved:
            counts[decision.reason] += 1
            return
        leverage = decision.leverage or strategy.leverage
        notional = entry * decision.quantity * mult
        if notional * (1 / leverage + TAKER) > self.available or decision.quantity > 1000000:
            counts["MARGIN_OR_SIZE"] += 1
            return
        position = Position(symbol=symbol, strategy_id=strategy.id, side=direction, quantity=decision.quantity,
                            entry_price=entry, contract_multiplier=mult, leverage=leverage, status="OPEN",
                            stop_loss_price=stop, take_profit_price=target, opened_at=self.now)
        fee = limit_fill(direction, entry, bar, self.touch)
        if fee is None:
            self.order(position, entry, "CANCELED")
            counts["timeout"] += 1
            return
        counts["maker" if fee == MAKER else "taker"] += 1
        self.order(position, entry, "FILLED")
        position.open_fee = notional * fee
        position.funding = Decimal(0)
        self.cash -= position.open_fee
        self.held[symbol] = position
        self.ledger.session.add(position)
        self.mark()

    def exit(self, symbol, bar, final):
        position = self.held[symbol]
        long = position.side == "LONG"
        stop, target = position.stop_loss_price, position.take_profit_price
        stopped = bar.low <= stop if long else bar.high >= stop
        won = bar.high >= target if long else bar.low <= target
        if not (stopped or won or final):
            return
        counts = self.counts[position.strategy_id]
        counts["ambiguous"] += int(stopped and won)
        price = bar.close
        if stopped:
            price = min(stop, bar.open) if long else max(stop, bar.open)
        elif won:
            price = target
        counts["SL" if stopped else "TP" if won else "end"] += 1
        price *= 1 - SLIP if long else 1 + SLIP
        fee = price * position.quantity * position.contract_multiplier * TAKER
        gross = compute_pnl(position.side, position.entry_price, price, position.quantity, position.contract_multiplier)
        self.cash += gross - fee
        fees = position.open_fee + fee
        net = gross - fees + position.funding
        self.trades.append((position.strategy_id, net, fees, position.funding))
        position.status = "CLOSED"
        self.sequence += 1
        self.order(position, price, "FILLED", net, closing=True)
        del self.held[symbol]

    async def run(self, data, rates, events):
        length, = {len(bars) for bars in data.values()}
        first = int(END.timestamp()) - length * 60
        last_rate = {symbol: series[first - 28800] for symbol, series in rates.items()}
        for index in range(length):
            self.ts = first + index * 60
            self.now = utcfromtimestamp(self.ts)
            if self.ts % 28800 == 0:
                for symbol in rates:
                    last_rate[symbol] = rates[symbol][self.ts]
                    if symbol in self.held:
                        self.settle_funding(symbol, data[symbol][index].open, last_rate[symbol])
                self.mark()
            for strategy, direction, atr in events.get(index, ()):
                symbol = strategy.symbol
                await self.enter(strategy, direction, atr, data[symbol][index-1].close,
                                 data[symbol][index], last_rate[symbol])
            self.now += timedelta(seconds=59)
            for symbol in list(self.held):
                self.exit(symbol, data[symbol][index], index == length - 1)
            for symbol in data:
                self.bus.latest_marks[symbol] = data[symbol][index].close
            if self.held or self.settings.account_equity_usdt != self.cash:
                self.mark()
        assert abs(sum(row[1] for row in self.trades) - (self.cash - INITIAL)) < Decimal("1e-12")
        result = dict(equity=float(self.cash), return_pct=float(100 * (self.cash / INITIAL - 1)),
                      max_dd_pct=float(100 * self.max_dd), strategies={})
        for sid in [None, *self.counts]:
            rows = [row for row in self.trades if sid is None or row[0] == sid]
            profits = [row[1] for row in rows]
            losses = -sum(value for value in profits if value < 0)
            result["strategies"][sid or "all"] = dict(trades=len(rows), net=float(sum(profits)),
                win_pct=100 * sum(value > 0 for value in profits) / len(rows) if rows else None,
                profit_factor=float(sum(value for value in profits if value > 0) / losses) if losses else None,
                fees=float(sum(row[2] for row in rows)), funding=float(sum(row[3] for row in rows)),
                counts=self.counts.get(sid, {}))
        return result


def prepare(rows, *, days=90):
    data, rates = {}, {}
    candidate, baseline = defaultdict(list), defaultdict(list)
    for row in rows:
        strategy = SimpleNamespace(**dict(row), params=json.loads(row["params_json"]),
                                   risk=Decimal(str(row["risk_per_trade_pct"])), leverage=Decimal(str(row["target_leverage"])))
        if strategy.params.get("exit_on_reverse_signal"):
            raise ValueError("Reverse exits not supported")
        symbol = strategy.symbol
        period = MINUTES[strategy.timeframe]
        frame = load(symbol, END, period, days=days)
        if symbol not in data:
            bars = frame.iloc[150 * period:][["open", "high", "low", "close"]].map(lambda price: Decimal(str(price)))
            data[symbol] = list(bars.itertuples(index=False))
            rates[symbol] = funding(symbol)
            if days == 91:
                path = CACHE / f"{symbol}-funding-20260901.json"
                if not path.exists():
                    response = httpx.get("https://api.gateio.ws/api/v4/futures/usdt/funding_rate",
                        params={"contract": symbol, "from": START - 172800, "to": START - 86401}, timeout=20)
                    response.raise_for_status()
                    path.write_text(response.text, encoding="utf8")
                rates[symbol].update({item["t"] // 60 * 60: Decimal(item["r"]) for item in json.loads(path.read_text())})
            elif days != 90:
                raise ValueError("Funding archive supports 90 or 91 days")
        rng = random.Random(42 + strategy.id)
        for index, (direction, atr, trigger) in enumerate(signals_for(frame, period, strategy.strategy_type, strategy.params)):
            sampled = index % period == 0 or rng.random() < 1 - .98**120
            if direction != "NONE" and index + 1 < len(data[symbol]):
                if trigger:
                    candidate[index+1].append((strategy, direction, atr))
                if sampled:
                    baseline[index+1].append((strategy, direction, atr))
    return data, rates, candidate, baseline


async def run_scenario(values, data, rates, events, touch):
    engine = create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine, tables=[Position.__table__, TradeOrder.__table__, OrderIntent.__table__])
        with Session(engine) as session:
            replay = Replay(values, session, touch)
            with replay.historical_clock():
                return await replay.run(data, rates, events)
    finally:
        engine.dispose()


async def main():
    values, rows = config()
    data, rates, candidate, baseline = prepare(rows)
    report = dict(settings=values, strategies=[dict(row) for row in rows], scenarios={})
    for name, events, touch in [("candidate_open", candidate, False), ("candidate_touch", candidate, True),
                                ("baseline_open", baseline, False), ("baseline_touch", baseline, True)]:
        result = await run_scenario(values, data, rates, events, touch)
        report["scenarios"][name] = result
        print(name, result["equity"], result["max_dd_pct"], result["strategies"]["all"], flush=True)
        (CACHE / "portfolio-20261201.json").write_text(json.dumps(report, default=str, indent=2), encoding="utf8")


if __name__ == "__main__":
    asyncio.run(main())

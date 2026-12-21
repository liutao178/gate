"""BTC paper-only matching for historical and forward observation. No broker or database access."""

from dataclasses import dataclass, field
from math import ceil, floor

from app.core.pnl import compute_pnl

BASE = dict(ema_fast=20, ema_slow=50, pullback_atr_tol=.5, atr_period=14, sl_atr_mult=1.5, tp_atr_mult=2.5)
FILTERED = dict(BASE, ema_fast=30, ema_slow=80, sl_atr_mult=2.0, tp_atr_mult=3.0)
MULT = .0001


@dataclass
class PaperAccount:
    cash: float = 2000
    peak: float = 2000
    max_drawdown: float = 0
    ready: int = 0
    position: dict | None = None
    trades: list = field(default_factory=list)
    cost_scale: float = 1
    touch: bool = False

    def equity(self, price):
        pos = self.position
        if not pos:
            return self.cash
        return self.cash + float(compute_pnl(pos["side"], pos["entry"], price, pos["qty"], MULT))

    def step(self, bar, signal=None, final=None, *, trailing=None):
        outcome = None
        if signal:
            outcome = ("occupied" if self.position else "cooldown" if bar.ts < self.ready
                       else "drawdown" if self.cash <= .85 * self.peak else "stop_distance")
        if not self.position and signal and bar.ts >= self.ready and self.cash > .85 * self.peak:
            side, entry, atr, params = signal
            sign = 1 if side == "LONG" else -1
            distance = ceil(atr * params["sl_atr_mult"] * 10) / 10
            if .003 <= distance / entry <= .05:
                outcome = "size"
                qty = int(min(self.cash * .01 / distance, self.cash * .25 / entry) / MULT)
                if qty >= 1 and qty * entry * MULT >= 5:
                    self.ready = bar.ts + 900
                    outcome = "unfilled"
                    marketable = sign * (bar.open - entry) <= 0
                    crossed = bar.low < entry if sign > 0 else bar.high > entry
                    if marketable or (self.touch and crossed):
                        outcome = "filled"
                        fee = entry * qty * MULT * (.0005 if marketable else .0002) * self.cost_scale
                        self.cash -= fee
                        self.position = dict(side=side, entry=entry, qty=qty, fee=fee, opened=bar.ts,
                                             stop=entry-sign*distance,
                                             target=entry+sign*ceil(atr*params["tp_atr_mult"]*10)/10)
        pos = self.position
        if pos:
            long = pos["side"] == "LONG"
            stopped = bar.low <= pos["stop"] if long else bar.high >= pos["stop"]
            won = bar.high >= pos["target"] if long else bar.low <= pos["target"]
            if stopped or won or final:
                price = pos["target"] if won else bar.close
                if stopped:
                    price = min(pos["stop"], bar.open) if long else max(pos["stop"], bar.open)
                reference = price
                price *= 1 + (-1 if long else 1) * .0002 * self.cost_scale
                fee = price * pos["qty"] * MULT * .0005 * self.cost_scale
                pnl = float(compute_pnl(pos["side"], pos["entry"], price, pos["qty"], MULT, fee))
                self.cash += pnl
                stop_reason = "TRAIL" if pos.get("trailing_active") else "SL"
                self.trades.append(dict(**pos, closed=bar.ts+59, exit_price=price, net=pnl-pos["fee"],
                                        exit_fee=fee, slippage=abs(price-reference)*pos["qty"]*MULT,
                                        reason=stop_reason if stopped else "TP" if won else final))
                self.position = None
                self.ready = bar.ts + 959
            elif trailing:
                sign = 1 if long else -1
                if sign * (bar.close - pos["entry"]) >= pos["entry"] * trailing["activate"]:
                    candidate = bar.close * (1 - sign * trailing["gap"])
                    stop = (floor if long else ceil)(candidate * 10) / 10
                    if sign * (stop - pos["stop"]) > 0:
                        pos.update(stop=stop, trailing_active=True)
        if pos:
            equity = self.equity(bar.close)
            self.peak = max(self.peak, equity)
            self.max_drawdown = max(self.max_drawdown, 1 - equity / self.peak)
        return outcome

"""Liquidation-distance guard (docs/Gate-v1.0.9-防爆仓专项.md §23.3, §23.6).

Primary metric: room = |mark - liq| / mark per exchange position (`liq_price` from Gate, which was verified
against the closed-form formulas on Testnet). The account margin ratio is NOT used to drive actions.

Levels (smallest room across positions):  NORMAL > WATCH(<=10%) > WARN(<=5%) > CRITICAL(<=3%) > FLATTEN(<=1.5%)
    WARN      : RiskGuard refuses new opens (bus.liq_level)
    CRITICAL  : cross  -> reduce to Q_max(target room) (<= margin_reduce_ratio of the position per step)
                isolated -> full close  (reducing an isolated position does not move its liq price)
    FLATTEN   : full close
Actions only run when `margin_auto_reduce` is on; otherwise a P0 alert carries the planned action.

Closed forms (verified on Testnet, see doc §23.2 / §23.6.2), r = maintenance_margin / (Q * mark):
    long  liq = (mark*Q - equity) / (Q*(1-r))      short liq = (mark*Q + equity) / (Q*(1+r))
    equity_X  = total + sum_all_cross upl - sum_{cross Y != X} maintenance_margin_Y
    Q_max     = equity_X / (mark - P_t*(1-r))  (long) | equity_X / (P_t*(1+r) - mark)  (short),  P_t = mark*(1 -/+ d)
Isolated positions are independent: their room is the exchange liq_price as is.
Mixed accounts (verified on Testnet, testnet_mixed_margin_probe.py): the margin of isolated positions is locked inside
`total`, so   equity_X = total + sum_cross upl - sum_{cross Y != X} mm_Y - sum_isolated margin.
"""
from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import select

from app.core.gate_client import gate_client
from app.core.notifier import notifier
from app.core.position_closer import close_position_market, reduce_position_market
from app.core.shared_bus import bus
from app.models import Position

log = logging.getLogger(__name__)
ZERO = Decimal("0")
ONE = Decimal("1")

LEVEL_ORDER = {"NORMAL": 0, "WATCH": 1, "WARN": 2, "CRITICAL": 3, "FLATTEN": 4}
# Alert only when the exchange's effective maintenance rate exceeds the configured assumption by this
# factor: 0.475% observed vs 0.5% assumed is normal (fees are already inside `maintenance_margin`),
# while a tier crossing (BTC tier 3 = 0.575%) clears 1.1x.
RATE_ASSUMED_TOLERANCE = Decimal("1.1")
FAR = "FAR"  # liq_price == 0: no liquidation price within reach (Gate semantics for cross)
UNKNOWN = "UNKNOWN"  # liq_price missing / unparsable
OK = "OK"

_last_action_ts: float = 0.0
# One-shot: the "auto-reduce is off" notice should fire once per process, not every 5 seconds.
_auto_reduce_off_alerted: bool = False


def _d(v: Any) -> Optional[Decimal]:
    try:
        if v in (None, ""):
            return None
        return Decimal(str(v))
    except Exception:  # noqa: BLE001
        return None


@dataclass
class LiqPos:
    symbol: str
    side: str  # LONG | SHORT
    mode: str  # cross | isolated
    contracts: Decimal  # absolute size in contracts
    mult: Decimal  # base units per contract
    entry: Decimal
    mark: Optional[Decimal]
    liq: Optional[Decimal]  # None = missing, 0 = far
    mm: Decimal  # maintenance margin of this position
    upl: Decimal  # unrealised pnl
    margin: Decimal = ZERO  # isolated position margin (locked inside `total`, NOT available to cross legs)

    @property
    def qty(self) -> Decimal:
        return self.contracts * self.mult

    @property
    def notional(self) -> Decimal:
        return self.qty * (self.mark or self.entry)

    @property
    def rate(self) -> Optional[Decimal]:
        """Effective maintenance rate r = mm / (Q * mark)."""
        if not self.mark or self.mark <= 0 or self.qty <= 0 or self.mm <= 0:
            return None
        return self.mm / (self.qty * self.mark)


def from_exchange(row: dict[str, Any], mult: Decimal) -> LiqPos:
    """Build from one `gate_client.get_positions()` row (uses `raw` for liq/mark/margin fields)."""
    raw = row.get("raw") or {}
    return LiqPos(
        symbol=str(row.get("symbol")),
        side=str(row.get("side")),
        mode="isolated" if str(row.get("pos_margin_mode")) == "isolated" else "cross",
        contracts=abs(Decimal(str(row.get("quantity") or 0))),
        mult=mult if mult > 0 else ONE,
        entry=_d(row.get("entry_price")) or ZERO,
        mark=_d(raw.get("mark_price")),
        liq=_d(raw.get("liq_price")),
        mm=_d(raw.get("maintenance_margin")) or ZERO,
        upl=_d(raw.get("unrealised_pnl")) or ZERO,
        margin=(_d(raw.get("margin")) or ZERO) if str(row.get("pos_margin_mode")) == "isolated" else ZERO,
    )


def _room(side: str, mark: Decimal, liq: Decimal) -> Decimal:
    room = (mark - liq) / mark if side == "LONG" else (liq - mark) / mark
    return max(ZERO, room)


def room_status(p: LiqPos) -> tuple[str, Optional[Decimal]]:
    """(status, room). `liq_price == 0` is FAR (not unknown); a missing/invalid value is UNKNOWN."""
    if p.mark is None or p.mark <= 0 or p.liq is None:
        return UNKNOWN, None
    if p.liq <= 0:
        return FAR, None
    return OK, _room(p.side, p.mark, p.liq)


def thresholds(settings: Any) -> dict[str, Decimal]:
    def g(name: str, default: str) -> Decimal:
        v = getattr(settings, name, None)
        return Decimal(str(v)) if v not in (None, "") else Decimal(default)

    return {
        "watch": g("liq_watch_distance_pct", "0.10"),
        "warn": g("liq_warn_distance_pct", "0.05"),
        "critical": g("liq_critical_distance_pct", "0.03"),
        "flatten": g("liq_flatten_distance_pct", "0.015"),
        "target": g("liq_target_distance_pct", "0.06"),
    }


def observed_rate(positions: list[LiqPos]) -> Optional[Decimal]:
    """Highest effective maintenance rate across positions (tier-weighted: mm / (qty * mark))."""
    rates = [r for r in (p.rate for p in positions) if r is not None]
    return max(rates) if rates else None


def rate_assumption_low(
    positions: list[LiqPos], assumed: Optional[Decimal]
) -> Optional[tuple[LiqPos, Decimal]]:
    """The position whose real maintenance rate makes the OPEN-side assumption optimistic.

    `liq_maintenance_rate_assumed` defaults to 0.5% and is a static number, so it does not follow
    Gate's risk-limit tiers (docs §23.5: BTC tier 1 to 100万 USDT, tier 3 = 0.5%, tier 7 = 1.0%).
    Below the real rate, `RiskGuard`'s `projected_room` over-states the distance to liquidation and
    lets an open through closer to liquidation than configured.

    The monitoring path does not depend on this number (it reads the exchange's `liq_price` and
    `maintenance_margin`) and `plan_cut` recomputes `r` every round — so this is a config heads-up.
    """
    if assumed is None or assumed <= 0:
        return None
    limit = assumed * RATE_ASSUMED_TOLERANCE
    worst: Optional[tuple[LiqPos, Decimal]] = None
    for p in positions:
        r = p.rate
        if r is None or r <= limit:
            continue
        if worst is None or r > worst[1]:
            worst = (p, r)
    return worst


def level_for_room(room: Optional[Decimal], th: dict[str, Decimal]) -> str:
    if room is None:
        return "NORMAL"
    if room <= th["flatten"]:
        return "FLATTEN"
    if room <= th["critical"]:
        return "CRITICAL"
    if room <= th["warn"]:
        return "WARN"
    if room <= th["watch"]:
        return "WATCH"
    return "NORMAL"


def cross_equity(total: Decimal, cross: list[LiqPos], x: LiqPos, isolated: Optional[list[LiqPos]] = None) -> Decimal:
    """equity_X = total + sum(upl of all cross positions) - sum(mm of the OTHER cross positions)
                  - sum(margin of the isolated positions).

    The isolated margin is locked inside `total` and is not available to cross legs (Testnet mixed account:
    BTC cross long + ETH isolated 10x, cross liq matches to 0.0000% only after subtracting it; without it the
    estimate was 1.17% off, i.e. far too optimistic).  An isolated position's own upl is NOT counted.
    """
    iso = sum((p.margin for p in (isolated or [])), ZERO)
    return total + sum((p.upl for p in cross), ZERO) - sum((p.mm for p in cross if p is not x), ZERO) - iso


def cross_liq(p: LiqPos, equity: Decimal) -> Optional[Decimal]:
    r = p.rate
    if r is None or p.mark is None or p.qty <= 0:
        return None
    if p.side == "LONG":
        return (p.mark * p.qty - equity) / (p.qty * (1 - r))
    return (p.mark * p.qty + equity) / (p.qty * (1 + r))


def q_max(side: str, mark: Decimal, equity: Decimal, r: Decimal, d: Decimal) -> Optional[Decimal]:
    """Largest base-unit quantity with room >= d at `mark` (single cross position X with equity_X)."""
    if side == "LONG":
        den = mark - mark * (1 - d) * (1 - r)
    else:
        den = mark * (1 + d) * (1 + r) - mark
    if den <= 0 or equity <= 0:
        return None
    return equity / den


def projected_isolated_liq(side: str, entry: Decimal, leverage: Decimal, r: Decimal) -> Optional[Decimal]:
    """Pre-open liquidation price of a fresh ISOLATED position (docs §23.5 rule 19).

    Margin M = E*Q/L, so  long: liq = (E*Q - M)/(Q*(1-r)) = E*(1 - 1/L)/(1 - r);  short: E*(1 + 1/L)/(1 + r).
    It does not depend on the quantity. `r` is the maintenance rate, taken conservatively high.
    (Fees and the funding accrued before liquidation are ignored.)  Returns None for unusable inputs.
    """
    if entry <= 0 or leverage <= 0 or r < 0 or r >= 1:
        return None
    inv = ONE / leverage
    if side == "LONG":
        liq = entry * (1 - inv) / (1 - r)
    else:
        liq = entry * (1 + inv) / (1 + r)
    return liq if liq > 0 else ZERO


def max_leverage_for_room(side: str, need: Decimal, r: Decimal) -> Optional[Decimal]:
    """Largest leverage whose fresh isolated position still has room >= `need` (inverse of projected_room).

    long :  1 - (1 - 1/L)/(1 - r) >= need   <=>   1/L >= 1 - (1 - need)(1 - r)
    short:  (1 + 1/L)/(1 + r) - 1 >= need   <=>   1/L >= (1 + need)(1 + r) - 1
    Returns None when no leverage (not even 1x) can satisfy `need`.
    """
    if need < 0 or r < 0 or r >= 1:
        return None
    inv = (1 - (1 - need) * (1 - r)) if side == "LONG" else ((1 + need) * (1 + r) - 1)
    if inv <= 0:
        return Decimal("Infinity")  # no leverage limit from this rule
    lev = ONE / inv
    return lev if lev >= 1 else None


def projected_room(side: str, entry: Decimal, leverage: Decimal, r: Decimal) -> Optional[Decimal]:
    """room = |entry - liq| / entry for a fresh isolated position (0 when it would liquidate immediately)."""
    liq = projected_isolated_liq(side, entry, leverage, r)
    if liq is None:
        return None
    return _room(side, entry, liq)


def simulate_remove(positions: list[LiqPos], total: Decimal, idx: int) -> Decimal:
    """Smallest room among the remaining positions if position `idx` were fully closed (1.0 = nothing at risk).

    Closing X realises its upl into `total` and (cross) releases its maintenance margin / (isolated) its margin to the
    other cross legs, so removing a cross leg never shrinks the remaining rooms (Testnet, docs §23.2.4 / §23.6.1).
    (Removing an ISOLATED leg: its upl -> `total` and its margin stops being deducted; only the second part is
    verified in the mixed-account probe, the first follows from `total` being the realised balance.)
    """
    gone = positions[idx]
    rest = [p for i, p in enumerate(positions) if i != idx]
    total2 = total + gone.upl
    cross = [p for p in rest if p.mode == "cross"]
    isolated = [p for p in rest if p.mode == "isolated"]
    rooms: list[Decimal] = []
    for p in rest:
        if p.mark is None or p.mark <= 0:
            continue
        if p.mode == "cross":
            liq = cross_liq(p, cross_equity(total2, cross, p, isolated))
            if liq is None:
                continue
            if p.side == "LONG" and liq <= 0:
                rooms.append(ONE)
                continue
            rooms.append(min(ONE, _room(p.side, p.mark, liq)))
        else:
            st, room = room_status(p)
            rooms.append(ONE if st == FAR else (room if room is not None else ONE))
    return min(rooms) if rooms else ONE


def choose_target(positions: list[LiqPos], total: Decimal, candidates: list[int]) -> int:
    """Index of the candidate whose removal leaves the largest minimum room (ties: larger notional)."""
    return max(candidates, key=lambda i: (simulate_remove(positions, total, i), positions[i].notional))


def plan_cut(
    p: LiqPos,
    equity: Optional[Decimal],
    target: Decimal,
    step: Decimal,
    min_qty: Decimal,
    max_step_ratio: Decimal,
) -> tuple[Decimal, bool]:
    """(contracts to cut, full_close) for a CRITICAL position.

    Isolated -> full close. Cross -> reduce to floor(Q_max(target)) contracts, at most `max_step_ratio` of the position
    per step; falls back to `max_step_ratio` when Q_max cannot be computed; full close when what remains would be dust.
    """
    size = p.contracts
    if p.mode != "cross":
        return size, True
    step = step if step > 0 else ONE
    cap = (size * max_step_ratio / step).to_integral_value(rounding="ROUND_DOWN") * step
    r = p.rate
    qm = q_max(p.side, p.mark, equity, r, target) if (r is not None and p.mark and equity is not None) else None
    if qm is None:
        # equity <= 0 or unknown: nothing safe to compute -> use the per-step cap (full if even that is dust)
        cut = cap
    else:
        keep = (qm / p.mult / step).to_integral_value(rounding="ROUND_DOWN") * step
        cut = min(size - keep, cap) if keep < size else ZERO
        if cut <= 0:
            cut = cap
    if cut < min_qty:
        return size, True
    if size - cut < min_qty:
        return size, True
    return cut, False


def auto_reduce_enabled(settings: Any) -> bool:
    """Opt-out switch for automatic liquidation-distance reduction.

    Ships ON (docs/Gate-v1.0.10-行情可靠性.md §2.5): seeing a CRITICAL/FLATTEN alert and taking no
    action is the worse failure mode. Off = `LIQ_ACTION_PENDING` P0 only, no orders.
    The getattr fallback mirrors the product default for settings objects that predate the column.
    """
    return bool(getattr(settings, "margin_auto_reduce", True))


async def _load(settings: Any) -> tuple[list[LiqPos], dict[str, dict[str, Any]]]:
    rows = await gate_client.get_positions(settings)
    mults: dict[str, Decimal] = {}
    out: list[LiqPos] = []
    for r in rows:
        sym = str(r.get("symbol"))
        if sym not in mults:
            meta = await gate_client.get_market_meta(sym, settings=settings)
            mults[sym] = Decimal(str(meta.get("contract_multiplier") or "1"))
        out.append(from_exchange(r, mults[sym]))
    return out, {str(r.get("symbol")): r for r in rows}


async def evaluate(session: Any, settings: Any, acct: Optional[dict] = None) -> dict[str, Any]:
    """One monitoring pass: compute the level, publish it on the bus, alert, and (unless opted out) act.

    Caller commits.
    """
    global _last_action_ts, _auto_reduce_off_alerted
    auto_reduce = auto_reduce_enabled(settings)
    bus.margin_auto_reduce = auto_reduce
    if settings.execution_mode == "DRY_RUN":
        bus.liq_level, bus.liq_min_room, bus.liq_positions = "NORMAL", None, {}
        return {"level": "NORMAL", "min_room": None, "action": None}

    if not auto_reduce and not _auto_reduce_off_alerted:
        # Default is ON, so reaching here means someone turned protection off on purpose.
        # Say it once, out loud: otherwise the only symptom is "a P0 told me to reduce and nothing happened".
        _auto_reduce_off_alerted = True
        await notifier.emit(
            event_key="LIQ_AUTO_REDUCE_OFF",
            level="P1",
            title="强平自动处置已关闭",
            message=(
                "距强平进入 CRITICAL/FLATTEN 时只会发 P0 告警 LIQ_ACTION_PENDING，不会减仓或平仓。"
                "如需自动保护，请在“系统设置 → 强平距离防护”里打开“强平风险自动处置”"
            ),
            dedupe_key="liq-auto-reduce-off",
        )

    acct = acct or await gate_client.get_account(settings)
    total = acct.get("total")
    positions, _ = await _load(settings)
    th = thresholds(settings)

    # Config sanity: the pre-open `projected_room` assumes a static maintenance rate, the exchange
    # charges a tiered one. Say so once when the real rate has climbed above the assumption.
    assumed = _d(getattr(settings, "liq_maintenance_rate_assumed", None)) or Decimal("0.005")
    observed = observed_rate(positions)
    bus.liq_rate_assumed = float(assumed)
    bus.liq_rate_observed = float(observed) if observed is not None else None
    low = rate_assumption_low(positions, assumed)
    if low is not None:
        worst_pos, worst_rate = low
        log.warning(
            "liq maintenance rate assumption low: %s r_eff=%s > assumed=%s",
            worst_pos.symbol,
            worst_rate,
            assumed,
        )
        await notifier.emit(
            event_key="LIQ_RATE_ASSUMED_LOW",
            level="P2",
            title="维持保证金率假设偏低",
            message=(
                f"{worst_pos.symbol} 交易所实际 r_eff {float(worst_rate) * 100:.3f}% 已高于假设 "
                f"{float(assumed) * 100:.3f}%（名义价值 {float(worst_pos.notional):,.0f} USDT，可能已跳档）。"
                f"开仓前的强平距离估算会偏乐观，请把 liq_maintenance_rate_assumed 调到 "
                f"≥{float(worst_rate) * 100:.3f}%"
            ),
            dedupe_key="liq-rate-assumed",
            payload={
                "symbol": worst_pos.symbol,
                "observed_rate": str(worst_rate),
                "assumed_rate": str(assumed),
                "notional": str(worst_pos.notional),
            },
        )

    statuses = [room_status(p) for p in positions]
    rooms = [r for st, r in statuses if st == OK and r is not None]
    min_room = min(rooms) if rooms else None
    level = level_for_room(min_room, th)
    unknown = [p for p, (st, _r) in zip(positions, statuses, strict=True) if st == UNKNOWN]
    if unknown and LEVEL_ORDER[level] < LEVEL_ORDER["WARN"]:
        # docs §23.2.1: a missing liq_price is "unknown" (not "far"): block new opens and alert, never act blindly.
        level = "WARN"
        await notifier.emit(
            event_key="LIQ_PRICE_UNKNOWN",
            level="P1",
            title="强平价缺失",
            message="、".join(f"{p.symbol} {p.side}" for p in unknown) + " 的 liq_price 缺失，已禁止新开仓",
            dedupe_key="liq-unknown",
        )

    bus.liq_positions = {
        f"{p.symbol}:{p.side}": {
            "mode": p.mode,
            "liq_price": str(p.liq) if p.liq is not None else None,
            "mark_price": str(p.mark) if p.mark is not None else None,
            "room_pct": float(r * 100) if (st == OK and r is not None) else None,
            "status": st,
            "level": level_for_room(r, th) if st == OK else ("NORMAL" if st == FAR else "WARN"),
        }
        for p, (st, r) in zip(positions, statuses, strict=True)
    }
    prev = bus.liq_level
    bus.liq_level = level
    bus.liq_min_room = float(min_room) if min_room is not None else None
    if LEVEL_ORDER[level] >= LEVEL_ORDER["WARN"] and level != prev:
        await notifier.emit(
            event_key=f"LIQ_{level}",
            level="P1" if level == "WARN" else "P0",
            title=f"距强平 {level}",
            message=f"最小强平距离 {float(min_room) * 100:.2f}%（阈值 WARN {th['warn']:.1%} / CRITICAL "
            f"{th['critical']:.1%} / FLATTEN {th['flatten']:.1%}）" if min_room is not None else "强平价缺失",
            dedupe_key=f"liq:{level}",
        )

    result: dict[str, Any] = {"level": level, "min_room": min_room, "action": None}
    if LEVEL_ORDER[level] < LEVEL_ORDER["CRITICAL"] or total is None:
        return result

    # ---- act on CRITICAL / FLATTEN ----
    candidates = [
        i for i, (st, r) in enumerate(statuses)
        if st == OK and r is not None and r <= th["warn"]
    ]
    if not candidates:
        return result
    idx = choose_target(positions, total, candidates)
    p = positions[idx]
    st_r = statuses[idx][1]
    full_close = LEVEL_ORDER[level] >= LEVEL_ORDER["FLATTEN"] or level_for_room(st_r, th) == "FLATTEN"

    cross = [q for q in positions if q.mode == "cross"]
    isolated = [q for q in positions if q.mode == "isolated"]
    equity = cross_equity(total, cross, p, isolated) if p.mode == "cross" else None
    meta = await gate_client.get_market_meta(p.symbol, settings=settings)
    step = Decimal(str(meta.get("qty_step") or "1"))
    min_qty = Decimal(str(meta.get("min_qty") or step))
    ratio = Decimal(str(getattr(settings, "margin_reduce_ratio", None) or "0.5"))
    if full_close:
        cut, full = p.contracts, True
    else:
        cut, full = plan_cut(p, equity, th["target"], step, min_qty, ratio)
    plan = {
        "symbol": p.symbol, "side": p.side, "mode": p.mode, "cut": str(cut), "of": str(p.contracts),
        "full": full, "room": str(st_r),
    }
    result["plan"] = plan

    if not auto_reduce_enabled(settings):
        await notifier.emit(
            event_key="LIQ_ACTION_PENDING",
            level="P0",
            title=f"距强平 {level}：自动处置已关闭，请人工处理",
            message=f"{p.symbol} {p.side}（{p.mode}）距强平 {float(st_r) * 100:.2f}%，建议"
            f"{'全平' if full else f'减仓 {cut}/{p.contracts}'}",
            dedupe_key=f"liq-pending:{p.symbol}:{p.side}:{level}",
            payload=plan,
        )
        return result

    cooldown = int(getattr(settings, "liq_reduce_cooldown_sec", None) or 30)
    now = time.time()
    if now - _last_action_ts < cooldown:
        result["action"] = "COOLDOWN"
        return result

    want_full, want_cut = full, cut  # what the exchange position needs, before any clamping to the local record
    rows = (
        await session.scalars(
            select(Position).where(
                Position.symbol == p.symbol, Position.side == p.side, Position.status == "OPEN",
            )
        )
    ).all()
    # several local rows for one exchange position (shouldn't happen): act on the largest, alert on the drift
    local = max(rows, key=lambda x: Decimal(str(x.quantity or 0))) if rows else None
    if local is not None:
        local_q = Decimal(str(local.quantity or 0))
        if len(rows) > 1 or local_q != p.contracts:
            await notifier.emit(
                event_key="LIQ_LOCAL_DRIFT",
                level="P1",
                title="强平处置：本地与交易所仓位数量不一致",
                message=f"{p.symbol} {p.side} 交易所 {p.contracts} 张，本地 OPEN {len(rows)} 条合计 "
                f"{sum((Decimal(str(x.quantity or 0)) for x in rows), ZERO)} 张；只处置本地记录最大的一条（{local_q} 张），"
                "残余由对账处理，请人工核对",
                dedupe_key=f"liq-drift:{p.symbol}:{p.side}",
                payload={**plan, "local_quantity": str(local_q), "local_rows": len(rows)},
            )
        if not full and cut >= local_q:
            # cannot reduce more than the local record holds: close it entirely (the part the local record does
            # not cover is cut straight on the exchange below, so the protection is not weakened by the drift)
            full, cut = True, local_q
            plan.update({"cut": str(cut), "full": True})
    # what the exchange must lose in total (contracts); the local record only covers part of it when drifted
    want_total = p.contracts if want_full else want_cut
    if local is None:
        # Nothing on the books for a position that is close to liquidation: protecting the account beats a clean
        # ledger, so act on the exchange position directly (reduce-only) and let the reconciler sync the books.
        _last_action_ts = now
        ok, done = await _direct_reduce(settings, p, want_total, plan)
        result["action"], result["ok"] = "EXCHANGE_DIRECT", ok
        await _emit_action(p, level, st_r, want_full, done, want_total, plan, f"x:{p.symbol}:{p.side}", now,
                           direct=True)
        return result

    _last_action_ts = now
    async with bus.close_intent_locks[local.id]:
        await session.refresh(local)
        if local.status != "OPEN":
            result["action"] = "SKIPPED_NOT_OPEN"
            return result
        local_q = Decimal(str(local.quantity or 0))
        reason = "LIQ_FLATTEN" if full else "LIQ_CRITICAL"
        if full:
            res = await close_position_market(
                session, settings, local, reason=reason, channel="MARGIN_REDUCE", id_prefix="t-lq"
            )
            ok, done = bool(res.get("ok")), local_q if res.get("ok") else ZERO
        else:
            res = await reduce_position_market(
                session, settings, local, cut, reason=reason, channel="MARGIN_REDUCE", id_prefix="t-lq"
            )
            ok, done = bool(res.get("ok")), Decimal(str(res.get("filled", ZERO)))
    extra = want_total - done
    if ok and extra > 0:
        # local bookkeeping smaller than the exchange position: cut the uncovered rest on the exchange as well
        ok2, done2 = await _direct_reduce(settings, p, extra, plan)
        ok, done = ok and ok2, done + done2
    result["action"] = reason
    result["ok"] = ok
    await _emit_action(p, level, st_r, want_full, done, want_total, plan, str(local.id), now)
    return result


async def _direct_reduce(settings: Any, p: LiqPos, qty: Decimal, plan: dict[str, Any]) -> tuple[bool, Decimal]:
    """reduce-only market close of `qty` contracts straight on the exchange (no local bookkeeping)."""
    qty = min(qty, p.contracts)
    if qty <= 0:
        return True, ZERO
    try:
        res = await gate_client.close_position(
            settings, symbol=p.symbol, side=p.side, quantity=qty,
            client_order_id=f"t-lqx-{uuid.uuid4().hex[:16]}", protective=True,
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("liq_guard direct reduce failed")
        plan["direct_error"] = str(exc)
        return False, ZERO
    filled = Decimal(str(res.get("filled_quantity") or (qty if res.get("ok") else 0)))
    plan["direct_filled"] = str(filled)
    return bool(res.get("ok")), filled


async def _emit_action(p: LiqPos, level: str, st_r: Any, full: bool, done: Decimal, want: Decimal,
                       plan: dict[str, Any], key: str, now: float, *, direct: bool = False) -> None:
    ok = done >= want
    await notifier.emit(
        event_key="MARGIN_AUTO_REDUCE",
        level="P0",
        title=("距强平过近：已自动处置" if ok else "距强平过近：自动处置未完全成交")
        + ("（本地无对应仓位，已直接在交易所减仓，请核对账目）" if direct else ""),
        message=f"{p.symbol} {p.side}（{p.mode}）距强平 {float(st_r) * 100:.2f}%，{'全平' if full else '减仓'} "
        f"成交 {done}/{want}",
        dedupe_key=f"liq-act:{key}:{int(now // 30)}",
        payload=plan,
    )

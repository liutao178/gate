from decimal import Decimal

from sqlalchemy import select

from app.core.pnl import compute_pnl
from app.models import OrderIntent, Position, TradeOrder


def preset(single: str, total: str, daily: str, leverage: int):
    return dict(single=Decimal(single), total=Decimal(total), daily_loss_limit_pct=Decimal(daily),
                max_leverage=Decimal(leverage))


PRESETS = {
    "CONSERVATIVE": preset("0.001", "0.003", "0.01", 2),
    "BALANCED": preset("0.0025", "0.005", "0.02", 3),
    "GROWTH": preset("0.005", "0.01", "0.03", 5),
}


def available_budget(profile, equity, requested, positions):
    remaining = equity * profile["total"]
    for position in positions:
        if (position.status != "OPEN" or position.side not in ("LONG", "SHORT")
                or any(value is None or value <= 0 for value in (
                    position.stop_loss_price, position.entry_price, position.quantity, position.contract_multiplier))):
            return Decimal(0)
        at_stop = compute_pnl(position.side, position.entry_price, position.stop_loss_price,
                              position.quantity, position.contract_multiplier)
        remaining -= max(-at_stop, Decimal(0))
    return min(requested, equity * profile["single"], remaining)


async def entry_budget(session, settings, requested, own_id=""):
    name = getattr(settings, "risk_profile", "CUSTOM")
    if name == "CUSTOM":
        return requested
    if name not in PRESETS:
        return Decimal(0)
    pending = select(OrderIntent.id).where(
        OrderIntent.client_order_id != own_id,
        OrderIntent.status.notin_(["FILLED", "FAILED", "CANCELED"]),
    ).union_all(select(TradeOrder.id).where(
        TradeOrder.client_order_id != own_id,
        TradeOrder.status.notin_(["FILLED", "CANCELED", "REJECTED", "FAILED", "EXPIRED"]),
    ))
    if await session.scalar(pending.limit(1)) is not None:
        return Decimal(0)
    positions = (await session.scalars(select(Position).where(Position.status != "CLOSED"))).all()
    return available_budget(PRESETS[name], Decimal(settings.account_equity_usdt), requested, positions)

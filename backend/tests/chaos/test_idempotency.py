"""Chaos-ish unit: duplicate client_order_id / intent must be rejected."""

import asyncio
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.risk_guard import risk_guard
from app.models import Base, OrderIntent, SystemSetting


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with Session() as s:
        s.add(SystemSetting(allowed_symbols_json=["BTC_USDT"], reconcile_ok=True))
        await s.commit()
        yield s
    await engine.dispose()


@pytest.mark.asyncio
async def test_duplicate_intent_rejected(session):
    from app.core.shared_bus import bus

    bus.reconcile_ok = True
    bus.open_blocked_stale_market = False
    bus.ai_circuit_open = False
    bus.ai_budget_exhausted = False

    settings = (await session.execute(__import__("sqlalchemy").select(SystemSetting))).scalar_one()
    session.add(
        OrderIntent(
            client_order_id="t-dup-001",
            symbol="BTC_USDT",
            side="BUY",
            quantity=Decimal("1"),
            status="PENDING",
        )
    )
    await session.commit()

    decision = await risk_guard.evaluate_open(
        session,
        settings,
        symbol="BTC_USDT",
        side="LONG",
        entry_price=Decimal("100"),
        stop_loss=Decimal("99"),
        client_order_id="t-dup-001",
        market_type="futures",
        position_mode="single",
        target_leverage=Decimal("2"),
        risk_per_trade_pct=Decimal("0.01"),
    )
    assert decision.approved is False
    assert decision.reason == "DUPLICATE_INTENT"

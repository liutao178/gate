from decimal import Decimal
from itertools import combinations
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.core.clock import utcfromtimestamp
from app.models import Base, SystemSetting, TradeOrder
from scripts import compare_portfolios
from scripts.portfolio_replay import FIELDS, INITIAL, MAKER, START, TAKER, Replay, limit_fill


def test_resting_limit_requires_penetration_and_touch_scenario():
    bar = SimpleNamespace(open=101, low=99, high=102)
    assert limit_fill("LONG", 100, bar, False) is None
    assert limit_fill("LONG", 100, bar, True) == MAKER
    assert limit_fill("LONG", 99, bar, True) is None
    assert limit_fill("SHORT", 100, bar, False) == TAKER
    assert limit_fill("SHORT", 101.5, bar, True) == MAKER


def test_portfolios_cover_all_subsets_and_share_same_signals(monkeypatch):
    ids = (2, 4, 9)
    groups = compare_portfolios.GROUPS
    assert list(groups.values()) == [group for size in (1, 2, 3) for group in combinations(ids, size)]
    rows = [{"id": sid} for sid in ids]
    marker = object()

    def prepare(selected):
        return None, None, None, (marker, tuple(row["id"] for row in selected))

    async def run(settings, data, rates, events, touch):
        return events, touch

    monkeypatch.setattr(compare_portfolios, "prepare", prepare)
    monkeypatch.setattr(compare_portfolios, "run_scenario", run)
    for group, selected in groups.items():
        result = compare_portfolios.compare(group, {}, rows)
        assert result == {"open": ((marker, selected), False), "touch": ((marker, selected), True)}


@pytest.mark.asyncio
@pytest.mark.parametrize("direction,sign", [("LONG", -1), ("SHORT", 1)])
async def test_portfolio_shares_symbol_enforces_risk_and_balances_costs(direction, sign):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        settings = SystemSetting(allowed_symbols_json=["BTC_USDT"])
        session.add(settings)
        session.flush()
        replay = Replay({key: getattr(settings, key) for key in FIELDS}, session, False)
        replay.ts = START
        replay.now = utcfromtimestamp(START)
        symbol = "BTC_USDT"
        price = Decimal(50000)
        replay.bus.latest_marks[symbol] = price
        replay.mark()
        strategy = SimpleNamespace(symbol=symbol, id=4, risk=Decimal("0.01"), leverage=Decimal(2),
                                   params=dict(sl_atr_mult=1.5, tp_atr_mult=2.5))
        bar = SimpleNamespace(open=price, high=price+2000, low=price-2000, close=price)
        with replay.historical_clock():
            await replay.enter(strategy, direction, 500, price, bar, Decimal(0))
            assert replay.held[symbol].quantity == 100
            await replay.enter(strategy, direction, 500, price, bar, Decimal(0))
            assert replay.counts[4]["occupied_by_other"] == 0
            strategy.id = 9
            await replay.enter(strategy, direction, 500, price, bar, Decimal(0))
            assert replay.counts[9]["SYMBOL_OCCUPIED"] == 1
            assert replay.counts[9]["occupied_by_other"] == 1
            replay.settle_funding(symbol, price, Decimal("0.0001"))
            replay.exit(symbol, bar, False)
            assert replay.counts[4]["SL"] == replay.counts[4]["ambiguous"] == 1
            await replay.enter(strategy, direction, 500, price, bar, Decimal(0))
            assert replay.counts[9]["COOLDOWN"] == 1
        owner, net, fees, funding = replay.trades[0]
        assert owner == 4 and funding == sign * Decimal("0.05")
        assert fees > Decimal("0.49")
        assert INITIAL + net == replay.cash
        assert session.scalars(select(TradeOrder.status)).all() == ["FILLED", "FILLED"]
    engine.dispose()

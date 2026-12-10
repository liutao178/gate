from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.backtest.engine import run_backtest
from app.core.shared_bus import bus
from app.core.trading_orchestrator import trading_orchestrator
from app.database import get_db, get_system_settings
from app.models import Strategy, StrategyMetric, StrategyRun
from app.schemas import ApiResponse, RunOnceOut, StrategyCreate, StrategyOut, StrategyRunOut, StrategyUpdate

router = APIRouter(prefix="/api/strategies", tags=["strategies"])


class BacktestRequest(BaseModel):
    candles: Optional[list[dict[str, Any]]] = None  # if omitted, use bus klines
    initial_equity: float = 10000.0
    risk_per_trade_pct: float = 0.01
    fee_bps: float = 4.0
    slip_bps: float = 2.0
    persist: bool = True
    news_window_filter: str = "off"  # off | exclude | only
    news_windows: Optional[list[dict[str, Any]]] = None
    news_compare: bool = False  # run off/exclude/only side by side (Gate-v1.0.8 §8)


def _rid() -> str:
    return uuid.uuid4().hex


@router.get("", response_model=ApiResponse)
async def list_strategies(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    rows = (
        await db.scalars(select(Strategy).where(Strategy.archived.is_(False)).order_by(Strategy.id))
    ).all()
    out = []
    for r in rows:
        item = StrategyOut.model_validate(r).model_dump(mode="json")
        latest = await db.scalar(
            select(StrategyMetric)
            .where(StrategyMetric.strategy_id == r.id)
            .order_by(StrategyMetric.id.desc())
            .limit(1)
        )
        if latest:
            item["latest_metric"] = {
                "source": latest.source,
                "trade_count": latest.trade_count,
                "win_rate": str(latest.win_rate),
                "profit_factor": str(latest.profit_factor),
                "max_drawdown": str(latest.max_drawdown),
                "realized_pnl": str(latest.realized_pnl),
                "created_at": latest.created_at.isoformat() if latest.created_at else None,
            }
        else:
            item["latest_metric"] = None
        out.append(item)
    return ApiResponse(request_id=_rid(), data=out)


@router.post("", response_model=ApiResponse)
async def create_strategy(body: StrategyCreate, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    settings = await get_system_settings(db)
    if body.strategy_type == "GRID_DYNAMIC" and settings.execution_mode == "LIVE":
        raise HTTPException(status_code=400, detail="GRID_DYNAMIC disabled in LIVE")
    row = Strategy(**body.model_dump())
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return ApiResponse(request_id=_rid(), data=StrategyOut.model_validate(row).model_dump(mode="json"))


@router.put("/{strategy_id}", response_model=ApiResponse)
async def update_strategy(
    strategy_id: int, body: StrategyUpdate, db: AsyncSession = Depends(get_db)
) -> ApiResponse:
    row = await db.get(Strategy, strategy_id)
    if not row or row.archived:
        raise HTTPException(status_code=404, detail="strategy not found")
    if row.status == "RUNNING":
        raise HTTPException(status_code=409, detail="pause strategy before editing")
    data = body.model_dump(exclude_unset=True)
    for k, v in data.items():
        setattr(row, k, v)
    row.version = int(row.version or 1) + 1
    row.updated_at = datetime.utcnow()
    await db.commit()
    await db.refresh(row)
    return ApiResponse(request_id=_rid(), data=StrategyOut.model_validate(row).model_dump(mode="json"))


@router.delete("/{strategy_id}", response_model=ApiResponse)
async def delete_strategy(strategy_id: int, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    row = await db.get(Strategy, strategy_id)
    if not row:
        raise HTTPException(status_code=404, detail="strategy not found")
    row.archived = True
    row.status = "PAUSED"
    await db.commit()
    return ApiResponse(request_id=_rid(), message="archived")


@router.post("/{strategy_id}/toggle", response_model=ApiResponse)
async def toggle_strategy(strategy_id: int, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    row = await db.get(Strategy, strategy_id)
    if not row or row.archived:
        raise HTTPException(status_code=404, detail="strategy not found")
    settings = await get_system_settings(db)
    if row.strategy_type == "GRID_DYNAMIC" and settings.execution_mode == "LIVE" and row.status != "RUNNING":
        raise HTTPException(status_code=400, detail="GRID_DYNAMIC cannot start in LIVE")
    row.status = "PAUSED" if row.status == "RUNNING" else "RUNNING"
    await db.commit()
    await db.refresh(row)
    return ApiResponse(request_id=_rid(), data=StrategyOut.model_validate(row).model_dump(mode="json"))


@router.post("/{strategy_id}/run-once", response_model=ApiResponse)
async def run_once(strategy_id: int, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    row = await db.get(Strategy, strategy_id)
    if not row or row.archived:
        raise HTTPException(status_code=404, detail="strategy not found")
    run_id = uuid.uuid4().hex
    run = StrategyRun(
        run_id=run_id,
        strategy_id=row.id,
        strategy_version=row.version,
        trigger_source="MANUAL_TEST",
        status="QUEUED",
    )
    db.add(run)
    await db.commit()
    await trading_orchestrator.enqueue_manual_run(row.id, run_id)
    return ApiResponse(request_id=_rid(), data=RunOnceOut(run_id=run_id, status="QUEUED").model_dump())


@router.get("/runs/{run_id}", response_model=ApiResponse)
async def get_run(run_id: str, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    run = await db.scalar(select(StrategyRun).where(StrategyRun.run_id == run_id))
    if not run:
        raise HTTPException(status_code=404, detail="run not found")
    return ApiResponse(request_id=_rid(), data=StrategyRunOut.model_validate(run).model_dump(mode="json"))


def _jsonable(o: Any) -> Any:
    if isinstance(o, Decimal):
        return float(o)
    if isinstance(o, dict):
        return {k: _jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_jsonable(v) for v in o]
    return o


def _metric_row(strategy_id: int, source: str, test_m: dict[str, Any], meta: dict[str, Any]) -> StrategyMetric:
    return StrategyMetric(
        strategy_id=strategy_id,
        source=source,
        trade_count=int(test_m.get("trade_count") or 0),
        win_rate=Decimal(str(test_m.get("win_rate") or 0)),
        profit_factor=Decimal(str(test_m.get("profit_factor") or 0)),
        expectancy=Decimal(str(test_m.get("expectancy") or 0)),
        max_drawdown=Decimal(str(test_m.get("max_drawdown") or 0)),
        sharpe=Decimal(str(test_m["sharpe"])) if test_m.get("sharpe") is not None else None,
        calmar=Decimal(str(test_m["calmar"])) if test_m.get("calmar") is not None else None,
        realized_pnl=Decimal(str(test_m.get("realized_pnl") or 0)),
        meta_json=_jsonable(meta),
    )


async def _load_news_windows(db: AsyncSession) -> list[dict[str, Any]]:
    """Historical NewsIntel windows: materialized windows + calendar events not yet materialized."""
    from datetime import timedelta

    from app.core.news_intel.defaults import DEFAULTS
    from app.models import NiCalendarEvent, NiWindowState

    out: list[dict[str, Any]] = []
    wins = (await db.scalars(select(NiWindowState))).all()
    for w in wins:
        out.append({"start_at": w.start_at, "end_at": w.end_at, "kind": w.kind, "id": w.window_id})
    before = int(DEFAULTS.get("a_window_before_min", 30))
    after = int(DEFAULTS.get("a_window_after_min", 60))
    events = (
        await db.scalars(
            select(NiCalendarEvent).where(
                NiCalendarEvent.disabled.is_(False), NiCalendarEvent.reference_only.is_(False)
            )
        )
    ).all()
    for ev in events:
        t0 = ev.decision_at or ev.scheduled_at
        s, e = t0 - timedelta(minutes=before), t0 + timedelta(minutes=after)
        if any(x["start_at"] <= t0 < x["end_at"] for x in out):
            continue
        out.append({"start_at": s, "end_at": e, "kind": "CALENDAR", "id": f"ev-{ev.id}"})
    return out


@router.post("/{strategy_id}/backtest", response_model=ApiResponse)
async def backtest_strategy(
    strategy_id: int,
    body: BacktestRequest | None = None,
    db: AsyncSession = Depends(get_db),
) -> ApiResponse:
    body = body or BacktestRequest()
    row = await db.get(Strategy, strategy_id)
    if not row or row.archived:
        raise HTTPException(status_code=404, detail="strategy not found")
    candles = body.candles
    if not candles:
        candles = bus.get_klines(row.symbol, row.timeframe)
    if not candles or len(candles) < 50:
        # Trend + mean-reversion synthetic series so EMA/RSI strategies can fire in Dry-Run
        base = float(bus.latest_prices.get(row.symbol) or 100)
        candles = []
        import math
        import random

        rng = random.Random(strategy_id * 17 + 3)
        px = base
        for i in range(240):
            drift = 0.0015 * math.sin(i / 18.0) + (0.0008 if (i // 40) % 2 == 0 else -0.0006)
            shock = rng.gauss(0, 0.0025)
            o = px
            c = max(px * (1 + drift + shock), 0.01)
            h = max(o, c) * (1 + abs(rng.gauss(0, 0.001)))
            low = min(o, c) * (1 - abs(rng.gauss(0, 0.001)))
            candles.append(
                {"ts": 1_700_000_000 + i * 900, "open": o, "high": h, "low": low, "close": c, "volume": 10 + abs(rng.gauss(2, 1))}
            )
            px = c

    mode = (body.news_window_filter or "off").lower()
    if mode not in {"off", "exclude", "only"}:
        raise HTTPException(status_code=400, detail="news_window_filter must be off|exclude|only")
    windows: list[dict[str, Any]] = list(body.news_windows or [])
    windows_source = "request" if windows else None
    want_news = body.news_compare or mode != "off"
    if want_news and not windows:
        windows = await _load_news_windows(db)
        windows_source = "db" if windows else None

    result = run_backtest(
        strategy_type=row.strategy_type,
        params=row.params_json or {},
        candles=candles,
        market_type=row.market_type,
        initial_equity=body.initial_equity,
        risk_per_trade_pct=float(body.risk_per_trade_pct or row.risk_per_trade_pct or 0.01),
        fee_bps=body.fee_bps,
        slip_bps=body.slip_bps,
        news_windows=windows,
        news_mode=mode,
        news_compare=body.news_compare,
    )
    if result.get("news_window_filter") is not None:
        result["news_window_filter"]["windows_source"] = windows_source

    metric_id = None
    if body.persist and result.get("ok"):
        compare = result.get("news_compare")
        meta_common = {
            "launch_gate": result.get("launch_gate"),
            "walk_forward_count": len(result.get("walk_forward") or []),
            "news_window_filter": result.get("news_window_filter"),
        }
        if compare:
            # §8: write exclude/only rows first so the baseline row stays the "latest" one
            seg = (compare.get("segments") or {}).get("full") or {}
            for mname, src in (("only", "BT_NEWS_ONLY"), ("exclude", "BT_NEWS_EXCL")):
                mrow = (seg.get("modes") or {}).get(mname)
                if mrow:
                    db.add(
                        _metric_row(
                            row.id,
                            src,
                            mrow["metrics"],
                            {"news_mode": mname, "segment": "full", "verdict": compare.get("verdict")},
                        )
                    )
        base_meta = dict(meta_common)
        if compare:
            base_meta["news_compare"] = compare
        m = _metric_row(row.id, "BACKTEST", (result.get("test") or {}).get("metrics") or {}, base_meta)
        db.add(m)
        await db.commit()
        await db.refresh(m)
        metric_id = m.id
    return ApiResponse(
        request_id=_rid(),
        ok=bool(result.get("ok")),
        data={**result, "metric_id": metric_id, "strategy_id": row.id},
        message=result.get("error"),
    )


@router.get("/{strategy_id}/metrics", response_model=ApiResponse)
async def strategy_metrics_list(strategy_id: int, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    rows = (
        await db.scalars(
            select(StrategyMetric)
            .where(StrategyMetric.strategy_id == strategy_id)
            .order_by(StrategyMetric.id.desc())
            .limit(20)
        )
    ).all()
    return ApiResponse(
        request_id=_rid(),
        data=[
            {
                "id": m.id,
                "source": m.source,
                "trade_count": m.trade_count,
                "win_rate": str(m.win_rate),
                "profit_factor": str(m.profit_factor),
                "expectancy": str(m.expectancy),
                "max_drawdown": str(m.max_drawdown),
                "sharpe": str(m.sharpe) if m.sharpe is not None else None,
                "calmar": str(m.calmar) if m.calmar is not None else None,
                "realized_pnl": str(m.realized_pnl),
                "meta_json": m.meta_json,
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in rows
        ],
    )

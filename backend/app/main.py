from __future__ import annotations

import os
import sys
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import metrics as metrics_api
from app.api import news_intel as news_intel_api
from app.api import settings as settings_api
from app.api import strategies as strategies_api
from app.api import trading as trading_api
from app.config import get_settings
from app.core.gate_api_map import self_check
from app.core.gate_client import gate_client
from app.core.market_feed import market_feed
from app.core.news_intel import news_intel_runtime
from app.core.notifier import notifier
from app.core.private_feed import private_feed
from app.core.reconciler import reconciler
from app.core.shared_bus import bus
from app.core.stop_monitor import stop_monitor
from app.core.time_sync import time_sync
from app.core.trading_orchestrator import trading_orchestrator
from app.database import SessionLocal, get_db, get_system_settings, init_db
from app.models import StrategyRun
from app.schemas import ApiResponse, StrategyRunOut

_lock_fh = None


def _acquire_instance_lock() -> None:
    global _lock_fh
    settings = get_settings()
    data_dir = settings.resolve_app_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / "instance.lock"
    _lock_fh = open(lock_path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt

            _lock_fh.seek(0)
            msvcrt.locking(_lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(_lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _lock_fh.seek(0)
        _lock_fh.truncate()
        _lock_fh.write(str(os.getpid()).encode())
        _lock_fh.flush()
    except OSError:
        print("Another gate-ai-trader instance holds the lock; refusing to start.", file=sys.stderr)
        raise SystemExit(1)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    if settings.bind_host not in {"127.0.0.1", "localhost"}:
        print("bind_host must be 127.0.0.1", file=sys.stderr)
        raise SystemExit(1)
    _acquire_instance_lock()
    self_check()
    await init_db()
    bus.boot_stage = "STATE_RESTORED"

    # Recovery order: lock → time sync → exchange state → intents → stops → allow open
    async with SessionLocal() as session:
        row = await get_system_settings(session)
        row.boot_stage = "BOOTING"
        base = (
            row.gate_live_base_url
            if row.execution_mode == "LIVE"
            else row.gate_testnet_base_url
        )
        ts = await time_sync.sync(base if row.execution_mode != "DRY_RUN" else None)
        bus.time_offset_ms = float(ts.get("offset_ms") or 0)
        if ts.get("severity") == "CRITICAL" and row.execution_mode != "DRY_RUN":
            row.boot_stage = "CLOCK_SKEW"
            bus.boot_stage = "CLOCK_SKEW"
            bus.trading_ready = False
            await session.commit()
            print(f"Clock skew critical: {ts.get('error')}", file=sys.stderr)
            raise SystemExit(1)

        hc = await gate_client.health_check(row)
        bus.gate_status = gate_client.status
        row.gate_status = gate_client.status
        row.boot_stage = "MARKET_DATA_WARM"
        await session.commit()
        signed_ok = bool(hc.get("ok"))

    await notifier.start()
    await market_feed.start()
    await private_feed.start()
    await stop_monitor.start()
    await trading_orchestrator.start()
    await news_intel_runtime.start()

    # Boot reconcile before READY
    recon = await reconciler.run(trigger="BOOT")
    bus.reconcile_ok = bool(recon.get("ok"))

    async with SessionLocal() as session:
        row = await get_system_settings(session)
        row.reconcile_ok = bus.reconcile_ok
        if row.execution_mode == "DRY_RUN" or (signed_ok and bus.reconcile_ok):
            row.boot_stage = "READY"
            bus.boot_stage = "READY"
            bus.trading_ready = not row.kill_switch
        else:
            row.boot_stage = "GATE_UNVERIFIED" if not signed_ok else "RECONCILE_REQUIRED"
            bus.boot_stage = row.boot_stage
            bus.trading_ready = False
            if not bus.reconcile_ok:
                await notifier.emit(
                    event_key="BOOT_RECONCILE_FAIL",
                    level="P0",
                    title="启动对账未通过",
                    message=recon.get("summary") or "reconcile failed — open blocked",
                    dedupe_key="boot-reconcile",
                )
        await session.commit()
    bus.touch_watchdog()
    yield
    await news_intel_runtime.stop()
    await trading_orchestrator.stop()
    await stop_monitor.stop()
    await private_feed.stop()
    await market_feed.stop()
    await gate_client.stop_worker()
    await notifier.stop()
    global _lock_fh
    if _lock_fh:
        try:
            if os.name == "nt":
                import msvcrt

                _lock_fh.seek(0)
                msvcrt.locking(_lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
            _lock_fh.close()
        except Exception:
            pass


app = FastAPI(title="Gate AI Trader", version="1.0.8", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(strategies_api.router)
app.include_router(trading_api.router)
app.include_router(settings_api.router)
app.include_router(metrics_api.router)
app.include_router(news_intel_api.router)


@app.get("/health/live")
async def health_live() -> dict:
    bus.touch_watchdog()
    return {"status": "alive", "watchdog_ms": bus.watchdog_heartbeat_ms}


@app.get("/health/ready")
async def health_ready(db: AsyncSession = Depends(get_db)) -> dict:
    row = await get_system_settings(db)
    snap = bus.status_snapshot()
    trading_ready = bool(
        snap["trading_ready"]
        and not row.kill_switch
        and row.boot_stage == "READY"
        and bus.reconcile_ok
        and (row.execution_mode == "DRY_RUN" or gate_client.status == "VERIFIED")
    )
    return {
        "trading_ready": trading_ready,
        "boot_stage": row.boot_stage,
        "kill_switch": row.kill_switch,
        "execution_mode": row.execution_mode,
        "mock_market": row.mock_market,
        "gate": {
            "status": gate_client.status,
            "base_url": gate_client.base_url,
            "error": gate_client.last_error,
            "key_permissions": gate_client.key_permissions,
        },
        "time_sync": time_sync.snapshot(),
        "reconcile": {
            "ok": bus.reconcile_ok,
            "last_summary": reconciler.last_summary,
        },
        "rate_limit_hits_minute": bus.rate_limit_hits_minute,
        "watchdog_heartbeat_ms": bus.watchdog_heartbeat_ms,
        "channels": snap,
        "ai_provider": row.ai_provider,
        "ai_budget_exhausted": bus.ai_budget_exhausted,
        "ai_circuit_open": bus.ai_circuit_open,
        "news_intel": {
            "enabled": bus.news_intel.get("enabled"),
            "phase": bus.news_intel.get("phase"),
            "data_trust": bus.news_intel.get("data_trust"),
            "lease_ok": not bool(bus.news_intel.get("lease_expired")),
            "enforce_risk": (bus.news_intel.get("constraints_meta") or {}).get("enforce_risk", True),
            "window_id": bus.news_intel.get("window_id"),
        },
    }


@app.get("/api/runs/{run_id}", response_model=ApiResponse)
async def get_run(run_id: str, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    run = await db.scalar(select(StrategyRun).where(StrategyRun.run_id == run_id))
    if not run:
        return ApiResponse(request_id=run_id, ok=False, error_code="NOT_FOUND", message="run not found")
    return ApiResponse(request_id=run_id, data=StrategyRunOut.model_validate(run).model_dump(mode="json"))


def run() -> None:
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "app.main:app",
        host=settings.bind_host,
        port=settings.bind_port,
        reload=False,
    )


if __name__ == "__main__":
    run()

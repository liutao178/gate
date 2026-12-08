from __future__ import annotations

import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import settings as settings_api
from app.api import strategies as strategies_api
from app.api import trading as trading_api
from app.config import get_settings
from app.database import init_db


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = get_settings()
    if cfg.bind_host not in {"127.0.0.1", "localhost"}:
        print("bind_host must be 127.0.0.1", file=sys.stderr)
        raise SystemExit(1)
    await init_db()
    yield


app = FastAPI(title="Gold DLSM Channel", version="0.1.0", lifespan=lifespan)

_origins = [o.strip() for o in get_settings().cors_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins or ["http://127.0.0.1:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(strategies_api.router)
app.include_router(settings_api.router)
app.include_router(trading_api.router)


@app.get("/health")
async def health():
    return {"ok": True, "venue": "gold"}


@app.get("/health/ready")
async def ready():
    return {
        "ok": True,
        "venue": "gold",
        "boot_stage": "STRATEGY_ONLY",
        "gate": {"status": "n/a"},
        "mt5": {"status": "see /api/settings"},
        "reconcile": {"ok": True},
        "channels": {"private_ws_status": "n/a"},
        "note": "strategy import/toggle ready; execution pipeline pending",
    }

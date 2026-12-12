from __future__ import annotations

import os
import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import settings as settings_api
from app.api import strategies as strategies_api
from app.api import trading as trading_api
from app.config import get_settings
from app.database import init_db

_lock_fh = None


def _acquire_instance_lock() -> None:
    """Refuse to start a second gold backend.

    Two instances would each own an MT5 bridge, and once execution is wired up that means
    duplicate orders on the same account — nothing downstream catches it, because the two
    processes do not share state. Same mechanism as backend/app/main.py; the lock file lives
    in gold-backend/data/ (gitignored) so it never collides with the Gate channel's lock.
    """
    global _lock_fh
    data_dir = get_settings().resolve_data_dir()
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
        print(
            "Another gold-backend instance holds the lock; refusing to start.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = get_settings()
    if cfg.bind_host not in {"127.0.0.1", "localhost"}:
        print("bind_host must be 127.0.0.1", file=sys.stderr)
        raise SystemExit(1)
    _acquire_instance_lock()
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

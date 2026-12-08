from __future__ import annotations

from typing import Any, Optional


def probe_mt5(
    *,
    terminal_path: Optional[str] = None,
    login: Optional[int] = None,
    password: Optional[str] = None,
    server: Optional[str] = None,
) -> dict[str, Any]:
    """Best-effort MT5 connectivity check. Does not place orders."""
    try:
        import MetaTrader5 as mt5
    except ImportError:
        return {
            "ok": False,
            "status": "UNAVAILABLE",
            "message": "MetaTrader5 package not installed",
        }

    kwargs: dict[str, Any] = {}
    if terminal_path:
        kwargs["path"] = terminal_path
    if login is not None:
        kwargs["login"] = int(login)
    if password:
        kwargs["password"] = password
    if server:
        kwargs["server"] = server

    ok = mt5.initialize(**kwargs) if kwargs else mt5.initialize()
    if not ok:
        err = mt5.last_error()
        return {"ok": False, "status": "UNVERIFIED", "message": f"initialize failed: {err}"}

    try:
        info = mt5.account_info()
        if info is None:
            return {"ok": False, "status": "UNVERIFIED", "message": f"account_info failed: {mt5.last_error()}"}
        return {
            "ok": True,
            "status": "VERIFIED",
            "message": "connected",
            "account": {
                "login": info.login,
                "server": info.server,
                "balance": info.balance,
                "equity": info.equity,
                "currency": info.currency,
                "leverage": info.leverage,
            },
        }
    finally:
        mt5.shutdown()

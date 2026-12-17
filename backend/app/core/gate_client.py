from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any, Optional

import httpx

from app.core.gate_api_map import FeatureDisabledError, to_price_type, to_tif
from app.core.gate_auth import build_query, encode_query, gen_sign, split_base_url
from app.core.shared_bus import bus
from app.core.time_sync import time_sync
from app.models import SystemSetting

MIN_TRIGGER_EXPIRATION_S = 86400
logger = logging.getLogger(__name__)


def align_trigger_price(price: Decimal, tick: Decimal, *, up: bool) -> Decimal:
    """Round a conditional trigger onto the contract's price tick.

    Gate answers an off-tick trigger with `AUTO_INVALID_PARAM_TRIGGER_PRICE` ("price is not an
    integer multiple of a price unit"). On 2026-12-14 that rejected the take-profit order of a
    TESTNET entry (ETH_USDT tick 0.05, computed trigger 1471.38). Rounded *away* from the current
    price so the order cannot trigger immediately: rule 1 (>=) rounds up, rule 2 (<=) rounds down.
    """
    if tick <= 0 or price <= 0:
        return price
    rounding = ROUND_CEILING if up else ROUND_FLOOR
    return (price / tick).to_integral_value(rounding=rounding) * tick


def parse_pos_margin_mode(p: dict[str, Any]) -> str:
    """Isolated vs cross for one Gate position.

    Prefer the explicit `pos_margin_mode` field. Fallback: leverage > 0 means isolated, 0 means cross
    (Gate docs). Verified on testnet: an isolated position returns leverage="10" with
    cross_leverage_limit="125", which the old heuristic misread as cross.
    """
    explicit = str(p.get("pos_margin_mode") or "").lower()
    if explicit in ("isolated", "cross"):
        return explicit
    lev = str(p.get("leverage") or "0").strip()
    return "isolated" if lev not in ("", "0", "0.0") else "cross"


@dataclass(order=True)
class WriteRequest:
    priority: int
    created_at: float
    op: str = field(compare=False)
    payload: dict[str, Any] = field(compare=False)
    future: asyncio.Future = field(compare=False)
    settings_ref: Any = field(compare=False, default=None)


class GateClient:
    """Direct Gate REST client: Dry-Run mock + signed API v4 for Testnet/Live."""

    SETTLE = "usdt"

    def __init__(self) -> None:
        self.status = "UNVERIFIED"
        self.last_error: Optional[str] = None
        self.base_url: Optional[str] = None
        self._last_write_ts = 0.0
        self._last_cancel_ts = 0.0
        self._mock_balances = {"USDT": Decimal("10000")}
        self._mock_positions: list[dict[str, Any]] = []
        self._funding_cache: dict[str, dict[str, Any]] = {}
        self._write_queue: asyncio.PriorityQueue[WriteRequest] = asyncio.PriorityQueue()
        self._worker_task: Optional[asyncio.Task] = None
        self._open_orders: dict[str, dict[str, Any]] = {}  # client_order_id -> exchange meta
        self._429_timestamps: list[float] = []
        self.key_permissions: dict[str, Any] = {}
        # Gate account position mode per execution mode ("single" / "dual" / "dual_plus"), as
        # reported by /futures/{settle}/accounts. `get_market_meta` used to hard-code "single", so
        # the orchestrator's dual-mode guard could never fire — a hedge-mode LIVE account would have
        # been traded with one-way assumptions.
        self.position_mode_by_mode: dict[str, str] = {}

    async def ensure_worker(self) -> None:
        """Start the serialized write worker if it is not alive in the current event loop.

        The worker is a long-lived `while True` task that owns every exchange write. It must be
        re-created whenever the task is gone: an asyncio task is bound to the loop that created
        it, so a stale boolean flag would leave callers awaiting a future nobody ever resolves
        (hangs forever) after a loop restart — which is exactly what a second test gets.
        """
        if self._worker_task is not None and not self._worker_task.done():
            return
        self._worker_task = asyncio.create_task(self._write_worker())

    async def stop_worker(self) -> None:
        """Stop the write worker (application shutdown, and between tests)."""
        task, self._worker_task = self._worker_task, None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    def _credentials(self, settings: SystemSetting) -> tuple[Optional[str], Optional[str], str]:
        if settings.execution_mode == "LIVE":
            return (
                settings.gate_live_api_key_enc,
                settings.gate_live_api_secret_enc,
                settings.gate_live_base_url,
            )
        return (
            settings.gate_testnet_api_key_enc,
            settings.gate_testnet_api_secret_enc,
            settings.gate_testnet_base_url,
        )

    def _assert_not_mock_write(self, settings: SystemSetting) -> None:
        if settings.execution_mode in {"TESTNET", "LIVE"} and settings.mock_market:
            raise RuntimeError("TRADE_REJECTED_MOCK_MARKET")

    async def _request(
        self,
        settings: SystemSetting,
        method: str,
        path_suffix: str,
        *,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        auth: bool = True,
        backoff_ms: int | None = None,
    ) -> Any:
        key, secret, base = self._credentials(settings)
        host, prefix = split_base_url(base)
        # path_suffix like /futures/usdt/accounts
        if not path_suffix.startswith("/"):
            path_suffix = "/" + path_suffix
        request_path = f"{prefix}{path_suffix}"
        query_for_sign = build_query(query)
        query_for_url = encode_query(query)
        body_str = json.dumps(body, separators=(",", ":")) if body is not None else ""
        url = f"{host}{request_path}"
        if query_for_url:
            url = f"{url}?{query_for_url}"

        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if auth:
            if not key or not secret:
                raise RuntimeError("Gate API key/secret missing")
            sign_headers = gen_sign(secret, method, request_path, query_for_sign, body_str)
            headers["KEY"] = key
            headers.update(sign_headers)

        backoff = backoff_ms if backoff_ms is not None else int(settings.gate_rate_limit_backoff_ms or 200)
        last_exc: Exception | None = None
        # trust_env=False: a system proxy (or a malformed NO_PROXY like `[::1]`) must never
        # intercept or break the trading path. Same reasoning as gold-backend/gate_import.py.
        async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
            for attempt in range(3):
                try:
                    resp = await client.request(
                        method.upper(),
                        url,
                        headers=headers,
                        content=body_str.encode("utf-8") if body_str else None,
                    )
                    if resp.status_code == 429 and attempt < 2:
                        now = time.time()
                        self._429_timestamps = [t for t in self._429_timestamps if now - t < 60]
                        self._429_timestamps.append(now)
                        bus.rate_limit_hits_minute = len(self._429_timestamps)
                        await asyncio.sleep((backoff / 1000.0) * (2**attempt))
                        continue
                    if resp.status_code >= 400:
                        try:
                            err = resp.json()
                        except Exception:
                            err = {"message": resp.text}
                        # Say *which* request failed and echo the exchange's own words. On
                        # 2026-12-14 a TESTNET entry filled but the client surfaced only
                        # "Gate HTTP 400: INCREASE_POSITION" — no method, no path, no body — and it
                        # was impossible to tell whether the entry or the protection order failed.
                        detail = err.get("label") or err.get("message") or err
                        message = (err.get("message") or "") if isinstance(err, dict) else ""
                        logger.warning(
                            "Gate %s %s -> HTTP %s %s %s",
                            method.upper(),
                            request_path,
                            resp.status_code,
                            detail,
                            (message if message and message != detail else "")[:300],
                        )
                        raise RuntimeError(
                            f"Gate HTTP {resp.status_code} {method.upper()} {request_path}: {detail}"
                        )
                    if resp.status_code == 204 or not resp.content:
                        return None
                    return resp.json()
                except RuntimeError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    if attempt < 2:
                        await asyncio.sleep((backoff / 1000.0) * (2**attempt))
                        continue
                    raise
        if last_exc:
            raise last_exc
        return None

    def _validate_price_qty(
        self,
        settings: SystemSetting,
        *,
        price: Optional[Decimal],
        quantity: Decimal,
        mark: Optional[Decimal] = None,
        reduce_only: bool = False,
    ) -> Optional[str]:
        if quantity is None or quantity <= 0 or not math.isfinite(float(quantity)):
            return "PRICE_INVALID"
        if price is not None:
            if price <= 0 or not math.isfinite(float(price)):
                return "PRICE_INVALID"
            ref = mark if mark is not None else price
            if ref and ref > 0:
                max_dev = Decimal(getattr(settings, "max_price_deviation_pct", None) or "0.01")
                if abs(price - ref) / ref > max_dev:
                    return "PRICE_INVALID"
            notional = quantity * price
            min_n = Decimal(getattr(settings, "min_notional_usdt", None) or "5")
            if not reduce_only and notional < min_n:
                return "PRICE_INVALID"
        return None

    def _transient_mode_settings(self, settings: SystemSetting, mode: str) -> SystemSetting:
        """Non-persisted copy that forces credential selection for a mode (GET probes only)."""
        return SystemSetting(
            execution_mode=mode,
            mock_market=False,
            gate_live_api_key_enc=settings.gate_live_api_key_enc,
            gate_live_api_secret_enc=settings.gate_live_api_secret_enc,
            gate_live_base_url=settings.gate_live_base_url,
            gate_testnet_api_key_enc=settings.gate_testnet_api_key_enc,
            gate_testnet_api_secret_enc=settings.gate_testnet_api_secret_enc,
            gate_testnet_base_url=settings.gate_testnet_base_url,
            gate_rate_limit_backoff_ms=settings.gate_rate_limit_backoff_ms or 200,
        )

    async def probe_mode_credentials(self, settings: SystemSetting, mode: str) -> dict[str, Any]:
        """Read-only auth check for TESTNET or LIVE keys, independent of execution_mode."""
        if mode not in {"TESTNET", "LIVE"}:
            return {"mode": mode, "configured": False, "ok": False, "error": "invalid mode"}
        probe = self._transient_mode_settings(settings, mode)
        key, secret, base = self._credentials(probe)
        if not key or not secret:
            return {"mode": mode, "configured": False, "ok": False, "base_url": base, "error": "key not configured"}
        try:
            ts = await time_sync.sync(base)
            if ts.get("severity") == "CRITICAL":
                return {
                    "mode": mode,
                    "configured": True,
                    "ok": False,
                    "base_url": base,
                    "time_sync": ts,
                    "error": ts.get("error") or "clock skew",
                }
            acct = await self._request(probe, "GET", f"/futures/{self.SETTLE}/accounts", auth=True)
            available = (acct or {}).get("available") if isinstance(acct, dict) else None
            pm = str((acct or {}).get("position_mode") or "").lower() if isinstance(acct, dict) else ""
            if pm:
                self.position_mode_by_mode[mode] = pm
            return {
                "mode": mode,
                "configured": True,
                "ok": True,
                "base_url": base,
                "time_sync": ts,
                "available": available,
                "position_mode": pm or None,
                "error": None,
            }
        except Exception as exc:  # noqa: BLE001
            hint = None
            err = str(exc)
            if "INVALID_KEY" in err and mode == "TESTNET":
                hint = (
                    "Testnet Key 必须是 Gate「模拟交易/模拟合约」专用 Key（实盘 Key 不可用）；"
                    "Base URL 应为 https://api-testnet.gateapi.io/api/v4"
                )
            return {
                "mode": mode,
                "configured": True,
                "ok": False,
                "base_url": base,
                "error": err,
                "hint": hint,
            }

    async def health_check(self, settings: SystemSetting) -> dict[str, Any]:
        # Always probe stored Testnet/Live keys (GET /accounts only) so DRY_RUN does not
        # falsely report "Gate OK" when the saved Testnet key is invalid.
        credential_probes = {
            "TESTNET": await self.probe_mode_credentials(settings, "TESTNET"),
            "LIVE": await self.probe_mode_credentials(settings, "LIVE"),
        }

        if settings.execution_mode == "DRY_RUN":
            self.status = "MOCK"
            self.last_error = None
            self.base_url = "mock://dry-run"
            ts = await time_sync.sync()
            bus.time_offset_ms = float(ts.get("offset_ms") or 0)
            configured = [p for p in credential_probes.values() if p.get("configured")]
            keys_ok = all(p.get("ok") for p in configured) if configured else True
            return {
                "ok": True,  # mock execution itself is always fine; key state is in credentials_ok
                "credentials_ok": keys_ok,
                "status": self.status,
                "base_url": self.base_url,
                "probe": {"ok": True, "mode": "mock"},
                "time_sync": ts,
                "key_permissions": {"futures_read": True, "note": "dry-run mock"},
                "credential_probes": credential_probes,
                "error": None,
                "credential_error": None
                if keys_ok
                else next((p.get("error") for p in configured if not p.get("ok")), "credential probe failed"),
            }

        key, secret, base = self._credentials(settings)
        self.base_url = base
        if not key or not secret:
            self.status = "UNVERIFIED"
            self.last_error = "Gate API key/secret not configured for current mode"
            return {
                "ok": False,
                "status": self.status,
                "error": self.last_error,
                "base_url": base,
                "credential_probes": credential_probes,
            }

        try:
            ts = await time_sync.sync(base)
            bus.time_offset_ms = float(ts.get("offset_ms") or 0)
            if ts.get("severity") == "CRITICAL":
                self.status = "UNVERIFIED"
                self.last_error = ts.get("error")
                return {
                    "ok": False,
                    "status": self.status,
                    "base_url": base,
                    "time_sync": ts,
                    "error": self.last_error,
                    "credential_probes": credential_probes,
                }

            meta = await self._request(
                settings,
                "GET",
                f"/futures/{self.SETTLE}/contracts/BTC_USDT",
                auth=False,
            )
            acct = await self._request(settings, "GET", f"/futures/{self.SETTLE}/accounts", auth=True)
            # Key permission self-check: futures account readable
            self.key_permissions = {
                "futures_read": True,
                "withdraw_disabled_recommended": True,
                "ip_whitelist_recommended": True,
                "available": (acct or {}).get("available") if isinstance(acct, dict) else None,
            }
            self.status = "VERIFIED"
            self.last_error = None
            return {
                "ok": True,
                "status": self.status,
                "base_url": base,
                "probe": {
                    "ok": True,
                    "contract": (meta or {}).get("name") if isinstance(meta, dict) else "ok",
                    "account": {
                        "currency": (acct or {}).get("currency") if isinstance(acct, dict) else None,
                        "available": (acct or {}).get("available") if isinstance(acct, dict) else None,
                    },
                },
                "time_sync": ts,
                "key_permissions": self.key_permissions,
                "credential_probes": credential_probes,
                "error": None,
            }
        except Exception as exc:  # noqa: BLE001
            self.status = "UNVERIFIED"
            self.last_error = str(exc)
            self.key_permissions = {"futures_read": False, "error": str(exc)}
            return {
                "ok": False,
                "status": self.status,
                "base_url": base,
                "key_permissions": self.key_permissions,
                "credential_probes": credential_probes,
                "error": self.last_error,
            }

    async def get_balance(self, settings: SystemSetting) -> dict[str, Any]:
        if settings.execution_mode == "DRY_RUN":
            return {"USDT": str(self._mock_balances.get("USDT", Decimal("0")))}
        acct = await self._request(settings, "GET", f"/futures/{self.SETTLE}/accounts", auth=True)
        available = str((acct or {}).get("available") or (acct or {}).get("total") or "0")
        return {"USDT": available, "raw": acct}

    async def get_positions(self, settings: SystemSetting) -> list[dict[str, Any]]:
        if settings.execution_mode == "DRY_RUN":
            return list(self._mock_positions)
        rows = await self._request(settings, "GET", f"/futures/{self.SETTLE}/positions", auth=True)
        if not isinstance(rows, list):
            raise ValueError("Invalid position snapshot")
        out: list[dict[str, Any]] = []
        for p in rows or []:
            size = Decimal(str(p.get("size") or 0))
            if size == 0:
                continue
            side = "LONG" if size > 0 else "SHORT"
            mode = "dual" if p.get("mode") in {"dual_long", "dual_short", "dual"} else "single"
            if str(p.get("mode") or "").startswith("dual_plus") or p.get("mode") == "dual_plus":
                mode = "dual_plus"
            out.append(
                {
                    "symbol": p.get("contract"),
                    "side": side,
                    "quantity": str(abs(size)),
                    "entry_price": str(p.get("entry_price") or 0),
                    "position_mode": mode,
                    "pos_margin_mode": parse_pos_margin_mode(p),
                    "leverage": str(p.get("leverage") or 1),
                    "raw": p,
                }
            )
        return out

    async def get_account(self, settings: SystemSetting) -> dict[str, Decimal]:
        """Normalised futures account snapshot (Decimal values, missing fields omitted).

        keys: total, available, unrealised_pnl, maintenance_margin, equity (= total + unrealised_pnl)
        NOTE: field names follow Gate v4 `/futures/usdt/accounts`; verify once on Testnet.
        """
        if settings.execution_mode == "DRY_RUN":
            eq = Decimal(str(settings.account_equity_usdt or 0))
            return {"total": eq, "available": eq, "unrealised_pnl": Decimal("0"), "equity": eq}
        raw = await self._request(settings, "GET", f"/futures/{self.SETTLE}/accounts", auth=True) or {}
        pm = str(raw.get("position_mode") or "").lower() if isinstance(raw, dict) else ""
        if pm:
            self.position_mode_by_mode[settings.execution_mode] = pm

        def _d(key: str) -> Optional[Decimal]:
            v = raw.get(key)
            if v in (None, ""):
                return None
            try:
                return Decimal(str(v))
            except Exception:  # noqa: BLE001
                return None

        out: dict[str, Decimal] = {}
        for src, dst in (
            ("total", "total"),
            ("available", "available"),
            ("unrealised_pnl", "unrealised_pnl"),
            ("maintenance_margin", "maintenance_margin"),
            ("position_margin", "position_margin"),
        ):
            val = _d(src)
            if val is not None:
                out[dst] = val
        if "total" in out:
            out["equity"] = out["total"] + out.get("unrealised_pnl", Decimal("0"))
        elif "available" in out:
            out["equity"] = out["available"]
        return out

    async def get_equity(self, settings: SystemSetting) -> Optional[Decimal]:
        acct = await self.get_account(settings)
        eq = acct.get("equity")
        return eq if eq is not None and eq > 0 else None

    async def get_price_order(self, settings: SystemSetting, order_id: str) -> Optional[dict[str, Any]]:
        """Fetch one conditional order. Returns None in DRY_RUN / unknown id.

        Gate: status in open|finished|inactive|invalid ; finish_as in cancelled|succeeded|failed|expired.
        """
        if settings.execution_mode == "DRY_RUN" or not order_id:
            return None
        try:
            res = await self._request(
                settings, "GET", f"/futures/{self.SETTLE}/price_orders/{order_id}", auth=True
            )
        except Exception:  # noqa: BLE001
            return None
        return dict(res) if isinstance(res, dict) else None

    async def get_funding_paid(self, settings: SystemSetting, symbol: str, since_ts: float) -> Decimal:
        """Net funding cash-flow (negative = paid) for `symbol` since `since_ts` (epoch s).

        Gate `/futures/usdt/account_book?type=fund` rows: {time, change, type, contract?}.
        DRY_RUN / any failure => 0 (never blocks a close).
        """
        if settings.execution_mode == "DRY_RUN":
            return Decimal("0")
        try:
            rows = await self._request(
                settings,
                "GET",
                f"/futures/{self.SETTLE}/account_book",
                query={"type": "fund", "contract": symbol, "from": int(since_ts), "limit": 100},
                auth=True,
            )
        except Exception:  # noqa: BLE001
            return Decimal("0")
        total = Decimal("0")
        for r in rows or []:
            if not isinstance(r, dict):
                continue
            if str(r.get("type") or "fund") != "fund":
                continue
            contract = r.get("contract")
            if contract and contract != symbol:
                continue
            try:
                total += Decimal(str(r.get("change") or 0))
            except Exception:  # noqa: BLE001
                continue
        return total

    async def get_position_close(
        self, settings: SystemSetting, symbol: str, limit: int = 20
    ) -> list[dict[str, Any]]:
        """Closed-position history (Gate `/futures/usdt/position_close`), newest first."""
        if settings.execution_mode == "DRY_RUN":
            return []
        try:
            rows = await self._request(
                settings,
                "GET",
                f"/futures/{self.SETTLE}/position_close",
                query={"contract": symbol, "limit": limit},
                auth=True,
            )
        except Exception:  # noqa: BLE001
            return []
        return [r for r in (rows or []) if isinstance(r, dict)]

    async def list_open_orders(self, settings: SystemSetting, symbol: Optional[str] = None) -> list[dict[str, Any]]:
        if settings.execution_mode == "DRY_RUN":
            return []
        query: dict[str, Any] = {"status": "open"}
        if symbol:
            query["contract"] = symbol
        rows = await self._request(
            settings, "GET", f"/futures/{self.SETTLE}/orders", query=query, auth=True
        )
        if not isinstance(rows, list):
            raise ValueError("Invalid order snapshot")
        return list(rows or [])

    async def list_open_conditionals(self, settings: SystemSetting, symbol: str) -> list[dict[str, Any]]:
        rows = await self._request(
            settings, "GET", f"/futures/{self.SETTLE}/price_orders",
            query={"contract": symbol, "status": "open", "limit": 100}, auth=True,
        )
        if not isinstance(rows, list):
            raise ValueError("Invalid conditional order snapshot")
        return rows

    async def list_finished_orders(
        self, settings: SystemSetting, symbol: str, *, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Recently finished (filled/cancelled) orders for one contract, newest first.

        Used by the reconciler to decide whether an `UNKNOWN` intent actually reached Gate (e.g. it
        filled while the process was down) — `list_open_orders` cannot see those. A lookup failure
        must leave the intent blocking, so exceptions propagate to the caller.
        """
        if settings.execution_mode == "DRY_RUN":
            return []
        rows = await self._request(
            settings,
            "GET",
            f"/futures/{self.SETTLE}/orders",
            query={"status": "finished", "contract": symbol, "limit": int(limit)},
            auth=True,
        )
        return [r for r in (rows or []) if isinstance(r, dict)]

    async def get_funding(self, settings: SystemSetting, symbol: str) -> dict[str, Any]:
        now = time.time()
        cached = self._funding_cache.get(symbol)
        max_age = settings.funding_cache_max_seconds
        if cached and now - cached["fetched_at"] < max_age and now < cached["funding_next_apply"]:
            return cached

        if settings.execution_mode == "DRY_RUN":
            data = {
                "symbol": symbol,
                "funding_rate": 0.0001,
                "funding_interval": 14400,
                "funding_next_apply": now + 3600,
                "fetched_at": now,
                "stale": False,
            }
            self._funding_cache[symbol] = data
            return data

        meta = await self.get_market_meta(symbol, settings=settings)
        interval = int(meta.get("funding_interval") or 14400)
        next_apply = float(meta.get("funding_next_apply") or (now + interval))
        data = {
            "symbol": symbol,
            "funding_rate": float(meta.get("funding_rate") or 0),
            "funding_interval": interval,
            "funding_next_apply": next_apply,
            "fetched_at": now,
            "stale": False,
        }
        self._funding_cache[symbol] = data
        return data

    async def get_candlesticks(
        self,
        settings: SystemSetting,
        symbol: str,
        timeframe: str,
        *,
        limit: int = 300,
    ) -> list[dict[str, Any]]:
        """Public REST candles, normalised to bus kline dicts and sorted oldest -> newest.

        Used to seed `bus.klines` at boot: the WS candlestick channel only pushes the bars that
        form while it is connected, so a restart otherwise waits for 40 bars (15m = 10 hours)
        before any strategy fires.

        `mock_market` returns [] on purpose — a simulated market must never be seeded with real
        exchange bars, or the mock price series would jump onto the real one mid-chart.
        """
        if settings.mock_market:
            return []
        rows = await self._request(
            settings,
            "GET",
            f"/futures/{self.SETTLE}/candlesticks",
            query={"contract": symbol, "interval": timeframe, "limit": int(limit)},
            auth=False,
        )
        out: list[dict[str, Any]] = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            try:
                ts = int(row.get("t"))
                open_px, high, low, close = (float(row.get(k)) for k in ("o", "h", "l", "c"))
            except (TypeError, ValueError):
                continue
            # A bar with a non-positive price is not a bar (Gate uses those for empty periods)
            if ts <= 0 or min(open_px, high, low, close) <= 0:
                continue
            out.append(
                {
                    "ts": ts,
                    "open": open_px,
                    "high": high,
                    "low": low,
                    "close": close,
                    "volume": float(row.get("v") or 0),
                }
            )
        out.sort(key=lambda bar: bar["ts"])
        return out

    async def get_market_meta(self, symbol: str, settings: SystemSetting | None = None) -> dict[str, Any]:
        if settings is None or settings.execution_mode == "DRY_RUN":
            return {
                "symbol": symbol,
                "status": "tradable",
                "qty_step": "0.001",
                "min_qty": "0.001",
                "price_precision": 2,
                "price_tick": "0.01",
                "contract_multiplier": "1",
                "position_mode": "single",
                "pos_margin_mode": "cross",
                "leverage": "2",
                "funding_rate": 0.0001,
                "funding_interval": 14400,
                "funding_next_apply": time.time() + 3600,
            }

        c = await self._request(
            settings, "GET", f"/futures/{self.SETTLE}/contracts/{symbol}", auth=False
        )
        c = c or {}
        # order_size_min / quanto_multiplier / funding_rate / funding_next_apply / funding_interval
        status = "tradable" if not c.get("in_delisting") else "delisting"
        return {
            "symbol": c.get("name") or symbol,
            "status": status,
            "qty_step": str(c.get("order_size_min") or c.get("order_size_step") or "1"),
            "min_qty": str(c.get("order_size_min") or "1"),
            "price_precision": int(c.get("order_price_round") and str(c.get("order_price_round")).count("0") or 2),
            # Gate requires conditional trigger prices to be an integer multiple of this tick.
            "price_tick": str(c.get("order_price_round") or "0.01"),
            "contract_multiplier": str(c.get("quanto_multiplier") or "1"),
            "position_mode": self.position_mode_by_mode.get(settings.execution_mode, "unknown"),
            "pos_margin_mode": "cross",
            "leverage": str(c.get("leverage_max") or "2"),
            "funding_rate": float(c.get("funding_rate") or 0),
            "funding_interval": int(c.get("funding_interval") or 28800),
            "funding_next_apply": float(c.get("funding_next_apply") or time.time() + 3600),
            "raw": c,
        }

    async def set_leverage(self, settings: SystemSetting, symbol: str, leverage: Decimal) -> dict[str, Any]:
        if settings.execution_mode == "DRY_RUN":
            return {"ok": True, "symbol": symbol, "leverage": str(leverage)}
        self._assert_not_mock_write(settings)
        try:
            # Sending only `leverage` (no cross_leverage_limit) sets ISOLATED leverage on Gate.
            res = await self._request(
                settings,
                "POST",
                f"/futures/{self.SETTLE}/positions/{symbol}/leverage",
                query={"leverage": str(leverage)},
                auth=True,
            )
            return {"ok": True, "symbol": symbol, "leverage": str(leverage), "raw": res}
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"LEVERAGE_SET_FAILED:{exc}") from exc

    async def place_price_order(
        self,
        settings: SystemSetting,
        *,
        symbol: str,
        side: str,
        quantity: Decimal,
        trigger_price: Decimal,
        price_type: str,
        rule: int,
        expiration: int,
        reduce_only: bool = True,
        text: str | None = None,
        auto_size: bool = True,
    ) -> dict[str, Any]:
        """Create ordinary conditional / plan order (not TrailOrder). Prefer auto_size."""
        pt = to_price_type("CONDITIONAL", price_type)
        # Gate rejects an off-tick trigger (AUTO_INVALID_PARAM_TRIGGER_PRICE). Align here so every
        # caller is covered — the entry path, the reconciler re-arm and NewsIntel tighten alike.
        try:
            meta = await self.get_market_meta(symbol, settings=settings)
            trigger_price = align_trigger_price(
                Decimal(str(trigger_price)),
                Decimal(str(meta.get("price_tick") or "0")),
                up=(int(rule) == 1),
            )
        except Exception as exc:  # noqa: BLE001 - alignment is best-effort; the exchange re-checks
            logger.warning("trigger price alignment skipped for %s: %s", symbol, exc)
        # Protective orders are always reduce-only: `initial` below hardcodes it, ignoring
        # the `reduce_only` argument on purpose (a protective order must never open exposure).
        if settings.execution_mode == "DRY_RUN":
            return {
                "ok": True,
                "id": f"dry-prot-{uuid.uuid4().hex[:10]}",
                "status": "open",
                "auto_size": "close_long" if side == "LONG" else "close_short",
            }
        self._assert_not_mock_write(settings)
        size = abs(quantity)
        signed = -size if side == "LONG" or side == "SELL" else size
        if side in {"BUY", "SELL"}:
            signed = size if side == "BUY" else -size
        initial: dict[str, Any] = {
            "contract": symbol,
            "price": "0",
            "tif": "ioc",
            "reduce_only": True,
            "text": text or f"t-prot-{uuid.uuid4().hex[:8]}",
        }
        if auto_size:
            # Gate dual-mode close helpers; size=0 with auto_size
            initial["size"] = 0
            initial["auto_size"] = "close_long" if side in {"LONG", "SELL"} else "close_short"
            if side == "SHORT" or side == "BUY":
                initial["auto_size"] = "close_short" if side == "SHORT" else "close_long"
            # Normalize: LONG pos → close_long; SHORT pos → close_short
            if side == "LONG":
                initial["auto_size"] = "close_long"
            elif side == "SHORT":
                initial["auto_size"] = "close_short"
        else:
            initial["size"] = int(signed) if signed == int(signed) else float(signed)
        body = {
            "initial": initial,
            "trigger": {
                "strategy_type": 0,
                "price_type": pt,
                "price": str(trigger_price),
                "rule": rule,
                # Gate rejects conditional orders with expiration < 86400s (AUTO_INVALID_PARAM_TRIGGER_EXPIRATION,
                # verified on testnet); a too-small value would make every entry fail protection and get flattened.
                "expiration": max(MIN_TRIGGER_EXPIRATION_S, int(expiration)) if expiration and expiration > 0 else 86400 * 7,
            },
        }
        try:
            res = await self._request(
                settings, "POST", f"/futures/{self.SETTLE}/price_orders", body=body, auth=True
            )
            return {
                "ok": True,
                "id": str((res or {}).get("id") or ""),
                "raw": res,
                "auto_size": initial.get("auto_size"),
            }
        except Exception as exc:  # noqa: BLE001
            # Fallback without auto_size if exchange rejects
            if auto_size:
                return await self.place_price_order(
                    settings,
                    symbol=symbol,
                    side=side,
                    quantity=quantity,
                    trigger_price=trigger_price,
                    price_type=price_type,
                    rule=rule,
                    expiration=expiration,
                    reduce_only=True,
                    text=text,
                    auto_size=False,
                )
            return {"ok": False, "error_code": "PROTECTION_FAILED", "message": str(exc)}

    async def place_order(
        self,
        settings: SystemSetting,
        *,
        symbol: str,
        side: str,
        quantity: Decimal,
        price: Optional[Decimal],
        client_order_id: str,
        order_type: str,
        time_in_force: str,
        stop_loss: Optional[Decimal],
        take_profit: Optional[Decimal],
        stop_price_type: str,
        protection_expiration: int,
        protective: bool = False,
        reduce_only: bool = False,
    ) -> dict[str, Any]:
        await self.ensure_worker()
        # Open path forces reduce_only=false; close/protective forces true
        forced_reduce = True if (protective or reduce_only) else False
        mark = bus.latest_marks.get(symbol) or bus.latest_prices.get(symbol)
        err = self._validate_price_qty(
            settings,
            price=price,
            quantity=quantity,
            mark=mark,
            reduce_only=forced_reduce,
        )
        if err:
            return {"ok": False, "status": "REJECTED", "error_code": err, "message": err}
        if stop_loss is not None:
            to_price_type("CONDITIONAL", stop_price_type)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        priority = 0 if (protective and settings.protective_order_priority) else 10
        await self._write_queue.put(
            WriteRequest(
                priority=priority,
                created_at=time.time(),
                op="place_order",
                payload={
                    "settings_mode": settings.execution_mode,
                    "mock_market": settings.mock_market,
                    "write_min_ms": settings.gate_write_min_interval_ms,
                    "backoff_ms": settings.gate_rate_limit_backoff_ms,
                    "symbol": symbol,
                    "side": side,
                    "quantity": str(quantity),
                    "price": str(price) if price is not None else None,
                    "client_order_id": client_order_id,
                    "order_type": order_type,
                    "time_in_force": time_in_force,
                    "stop_loss": str(stop_loss) if stop_loss is not None else None,
                    "take_profit": str(take_profit) if take_profit is not None else None,
                    "stop_price_type": stop_price_type,
                    "protection_expiration": protection_expiration,
                    "reduce_only": forced_reduce,
                },
                future=fut,
                settings_ref=settings,
            )
        )
        return await fut

    async def close_position(
        self,
        settings: SystemSetting,
        *,
        symbol: str,
        side: str,
        quantity: Decimal,
        client_order_id: str,
        protective: bool = True,
    ) -> dict[str, Any]:
        await self.ensure_worker()
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        priority = 0 if settings.protective_order_priority else 10
        await self._write_queue.put(
            WriteRequest(
                priority=priority,
                created_at=time.time(),
                op="close_position",
                payload={
                    "settings_mode": settings.execution_mode,
                    "mock_market": settings.mock_market,
                    "write_min_ms": settings.gate_write_min_interval_ms,
                    "backoff_ms": settings.gate_rate_limit_backoff_ms,
                    "symbol": symbol,
                    "side": side,
                    "quantity": str(quantity),
                    "client_order_id": client_order_id,
                },
                future=fut,
                settings_ref=settings,
            )
        )
        return await fut

    async def cancel_price_order(
        self,
        settings: SystemSetting,
        order_id: str,
    ) -> dict[str, Any]:
        """Cancel a futures price/conditional order by exchange id."""
        if settings.execution_mode == "DRY_RUN":
            return {"ok": True, "status": "CANCELLED", "id": order_id}
        if not order_id:
            return {"ok": False, "error_code": "ORDER_ID_MISSING", "message": "empty price order id"}
        self._assert_not_mock_write(settings)
        try:
            res = await self._request(
                settings,
                "DELETE",
                f"/futures/{self.SETTLE}/price_orders/{order_id}",
                auth=True,
            )
            return {"ok": True, "status": "CANCELLED", "id": order_id, "raw": res}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error_code": "CANCEL_PRICE_ORDER_FAILED", "message": str(exc)}

    async def cancel_order(
        self,
        settings: SystemSetting,
        client_order_id: str,
        exchange_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        await self.ensure_worker()
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        await self._write_queue.put(
            WriteRequest(
                priority=1,
                created_at=time.time(),
                op="cancel_order",
                payload={
                    "settings_mode": settings.execution_mode,
                    "mock_market": settings.mock_market,
                    "cancel_min_ms": settings.gate_cancel_min_interval_ms,
                    "backoff_ms": settings.gate_rate_limit_backoff_ms,
                    "client_order_id": client_order_id,
                    "exchange_order_id": exchange_order_id,
                },
                future=fut,
                settings_ref=settings,
            )
        )
        return await fut

    def reject_forbidden(self, feature: str) -> None:
        raise FeatureDisabledError(f"Forbidden feature: {feature}")

    async def _write_worker(self) -> None:
        while True:
            req = await self._write_queue.get()
            try:
                result = await self._execute_write(req)
                if not req.future.done():
                    req.future.set_result(result)
            except Exception as exc:  # noqa: BLE001
                if not req.future.done():
                    req.future.set_exception(exc)
            finally:
                self._write_queue.task_done()

    async def _execute_write(self, req: WriteRequest) -> dict[str, Any]:
        payload = req.payload
        settings: SystemSetting = req.settings_ref
        mode = payload.get("settings_mode", "DRY_RUN")
        if req.op == "cancel_order":
            await self._throttle(cancel=True, min_ms=int(payload.get("cancel_min_ms") or 10))
        else:
            await self._throttle(cancel=False, min_ms=int(payload.get("write_min_ms") or 20))

        if req.op == "place_order" and not payload.get("reduce_only") and bus.resume_blocked(req.created_at):
            return {"ok": False, "status": "REJECTED", "error_code": "RESUME_REQUIRED"}

        if mode in {"TESTNET", "LIVE"} and payload.get("mock_market"):
            return {
                "ok": False,
                "status": "REJECTED",
                "error_code": "TRADE_REJECTED_MOCK_MARKET",
                "message": "Testnet/Live trading writes require mock_market=false",
            }

        if mode == "DRY_RUN":
            return await self._execute_dry(req.op, payload)

        # Live / Testnet signed writes
        try:
            if req.op == "place_order":
                return await self._live_place_order(settings, payload)
            if req.op == "close_position":
                return await self._live_close(settings, payload)
            if req.op == "cancel_order":
                return await self._live_cancel(settings, payload)
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "status": "UNKNOWN",
                "error_code": "GATE_WRITE_FAILED",
                "message": str(exc),
            }
        return {"ok": False, "error_code": "UNKNOWN_OP"}

    async def _execute_dry(self, op: str, payload: dict[str, Any]) -> dict[str, Any]:
        if op == "place_order":
            exchange_id = f"dry-{uuid.uuid4().hex[:12]}"
            qty = Decimal(payload["quantity"])
            px = Decimal(payload["price"] or "0")
            side = payload["side"]
            symbol = payload["symbol"]
            if not payload.get("reduce_only"):
                self._mock_positions.append(
                    {
                        "symbol": symbol,
                        "side": "LONG" if side == "BUY" else "SHORT",
                        "quantity": str(qty),
                        "entry_price": str(px),
                        "position_mode": "single",
                        "pos_margin_mode": "cross",
                    }
                )
            return {
                "ok": True,
                "status": "FILLED",
                "exchange_order_id": exchange_id,
                "filled_quantity": str(qty),
                "average_fill_price": str(px),
                "fee_amount": "0",
                "fee_currency": "USDT",
            }
        if op == "close_position":
            symbol = payload["symbol"]
            side = payload["side"]
            self._mock_positions = [
                p for p in self._mock_positions if not (p["symbol"] == symbol and p["side"] == side)
            ]
            return {
                "ok": True,
                "status": "FILLED",
                "exchange_order_id": f"dry-close-{uuid.uuid4().hex[:8]}",
            }
        if op == "cancel_order":
            return {"ok": True, "status": "CANCELED", "client_order_id": payload["client_order_id"]}
        return {"ok": False, "error_code": "UNKNOWN_OP"}

    async def _live_place_order(self, settings: SystemSetting, payload: dict[str, Any]) -> dict[str, Any]:
        self._assert_not_mock_write(settings)
        symbol = payload["symbol"]
        side = payload["side"]
        qty = Decimal(payload["quantity"])
        price = payload.get("price")
        # Never trust upstream for reduce_only on open; close must be True
        reduce_only = bool(payload.get("reduce_only"))
        tif = to_tif(payload.get("time_in_force") or "GTC")
        order_type = (payload.get("order_type") or "LIMIT").upper()
        signed_size = qty if side == "BUY" else -qty
        size_val: Any = int(signed_size) if signed_size == signed_size.to_integral_value() else float(signed_size)
        body: dict[str, Any] = {
            "contract": symbol,
            "size": size_val,
            "tif": "ioc" if order_type == "MARKET" else tif,
            "text": self._gate_text(payload["client_order_id"]),
            "reduce_only": reduce_only,
        }
        if order_type == "MARKET":
            body["price"] = "0"
            body["tif"] = "ioc"
        else:
            body["price"] = str(price or "0")

        res = await self._request(
            settings,
            "POST",
            f"/futures/{self.SETTLE}/orders",
            body=body,
            auth=True,
            backoff_ms=int(payload.get("backoff_ms") or 200),
        )
        oid = str((res or {}).get("id") or "")
        self._open_orders[payload["client_order_id"]] = {"exchange_order_id": oid, "raw": res}
        fill = self.parse_order_fill(res, qty)
        status = "FILLED" if fill["finished"] else "ACKNOWLEDGED"
        if fill["finished"] and fill["filled"] <= 0:
            # IOC/cancelled with nothing executed: there is no position, so no protection to attach.
            return {
                "ok": False,
                "status": "REJECTED",
                "error_code": "NO_FILL",
                "message": f"order finished without fill (finish_as={fill['finish_as'] or 'unknown'})",
                "exchange_order_id": oid,
                "filled_quantity": "0",
                "raw": res,
            }
        # `size` is signed for shorts: report the unsigned executed quantity (partial IOC fills included).
        filled = str(fill["filled"] if fill["finished"] else qty)
        avg = str((res or {}).get("fill_price") or (res or {}).get("price") or price or "0")
        # Attach protection orders after entry
        protection_ids = []
        stop_order_id: Optional[str] = None
        tp_order_id: Optional[str] = None
        tp_error: Optional[str] = None
        stop_loss = payload.get("stop_loss")
        take_profit = payload.get("take_profit")
        pos_side = "LONG" if side == "BUY" else "SHORT"
        if stop_loss and not reduce_only:
            rule = 2 if pos_side == "LONG" else 1  # <= for long stop, >= for short stop
            prot = await self.place_price_order(
                settings,
                symbol=symbol,
                side=pos_side,
                quantity=qty,
                trigger_price=Decimal(stop_loss),
                price_type=payload.get("stop_price_type") or "MARK",
                rule=rule,
                expiration=int(payload.get("protection_expiration") or 604800),
                reduce_only=True,
                auto_size=True,
                text=f"t-sl-{payload['client_order_id'][:12]}",
            )
            if prot.get("ok"):
                protection_ids.append(prot.get("id"))
                stop_order_id = str(prot.get("id") or "") or None
            else:
                # protection failed — attempt reduce-only market close
                flat = await self._live_close(
                    settings,
                    {
                        "symbol": symbol,
                        "side": pos_side,
                        "quantity": str(qty),
                        "client_order_id": f"protfail-{uuid.uuid4().hex[:10]}",
                        "backoff_ms": payload.get("backoff_ms"),
                    },
                )
                flat_ok = bool((flat or {}).get("ok"))
                # Say which of the two things happened: "entry filled, could not protect, flattened"
                # is recoverable; "…and the flatten failed too" is a live unprotected position and
                # must stay UNKNOWN so reconcile blocks new opens.
                return {
                    "ok": False,
                    "status": "REJECTED" if flat_ok else "UNKNOWN",
                    "error_code": "PROTECTION_FAILED" if flat_ok else "PROTECTION_FAILED_FLATTEN_FAILED",
                    "message": (
                        f"stop protection failed, position flattened (entry {oid})"
                        if flat_ok
                        else f"stop protection failed AND flatten failed (entry {oid}) — UNPROTECTED position"
                    ),
                    "exchange_order_id": oid,
                    "raw": flat,
                }
        if take_profit and not reduce_only:
            rule = 1 if pos_side == "LONG" else 2
            prot = await self.place_price_order(
                settings,
                symbol=symbol,
                side=pos_side,
                quantity=qty,
                trigger_price=Decimal(take_profit),
                price_type=payload.get("stop_price_type") or "MARK",
                rule=rule,
                expiration=int(payload.get("protection_expiration") or 604800),
                reduce_only=True,
                auto_size=True,
                text=f"t-tp-{payload['client_order_id'][:12]}",
            )
            if prot.get("ok"):
                protection_ids.append(prot.get("id"))
                tp_order_id = str(prot.get("id") or "") or None
            else:
                # TP is best-effort on the exchange; the local StopMonitor still enforces it.
                tp_error = str(prot.get("message") or prot.get("error_code") or "tp_place_failed")

        return {
            "ok": True,
            "status": status,
            "exchange_order_id": oid,
            "filled_quantity": filled,
            "average_fill_price": avg,
            "fee_amount": "0",
            "fee_currency": "USDT",
            "protection_ids": protection_ids,
            "stop_order_id": stop_order_id,
            "tp_order_id": tp_order_id,
            "tp_error": tp_error,
            "raw": res,
        }

    async def _live_close(self, settings: SystemSetting, payload: dict[str, Any]) -> dict[str, Any]:
        self._assert_not_mock_write(settings)
        symbol = payload["symbol"]
        side = payload["side"]
        qty = Decimal(payload["quantity"])
        # Close LONG => sell (negative size); close SHORT => buy (positive)
        signed = -qty if side == "LONG" else qty
        size_val: Any = int(signed) if signed == signed.to_integral_value() else float(signed)
        # Force reduceOnly on all close paths
        body = {
            "contract": symbol,
            "size": size_val,
            "price": "0",
            "tif": "ioc",
            "reduce_only": True,
            "text": self._gate_text(str(payload.get("client_order_id") or "")),
        }
        res = await self._request(
            settings,
            "POST",
            f"/futures/{self.SETTLE}/orders",
            body=body,
            auth=True,
            backoff_ms=int(payload.get("backoff_ms") or 200),
        )
        fill_price = str((res or {}).get("fill_price") or "0")
        fill = self.parse_order_fill(res, qty)
        base = {
            "exchange_order_id": str((res or {}).get("id") or ""),
            "average_fill_price": fill_price if Decimal(fill_price) > 0 else None,
            "filled_quantity": str(fill["filled"]),
            "left_quantity": str(fill["left"]),
            "raw": res,
        }
        if fill["ioc_short_fill"]:
            # Not enough liquidity: the exchange still holds a residual position. Report failure so the caller
            # does NOT mark the local position closed (it goes to reconciliation / is retried) instead of
            # silently leaving an untracked remainder.
            return {
                **base,
                "ok": False,
                "status": "PARTIAL",
                "error_code": "CLOSE_PARTIAL",
                "message": f"close partially filled: {fill['filled']} of {qty}, left {fill['left']}",
            }
        return {
            **base,
            "ok": True,
            "status": "FILLED" if fill["finished"] else "ACKNOWLEDGED",
        }

    @staticmethod
    def parse_order_fill(res: Optional[dict[str, Any]], requested: Decimal) -> dict[str, Any]:
        """Normalise a Gate futures order response into fill facts.

        Gate reports `size` SIGNED (negative = sell/short) and `left` = unfilled contracts (also signed).
        A market IOC order always ends with `status=finished`, so `status` alone does not say whether it
        filled in full: use `finish_as` and `left`.

        Returns {filled (>=0), left (>=0), finish_as, finished, fully_filled, ioc_short_fill}.
        `ioc_short_fill` is True only for an IOC order that ended with liquidity missing (finish_as == "ioc"
        and left > 0); other finish reasons with left > 0 (e.g. reduce_only / position_closed on a reduce-only
        order larger than the position) are NOT flagged so a legitimate "close everything that exists" keeps working.
        """
        res = res or {}
        try:
            size_abs = abs(Decimal(str(res.get("size")))) if res.get("size") not in (None, "") else requested
        except Exception:  # noqa: BLE001
            size_abs = requested
        try:
            left = abs(Decimal(str(res.get("left") or 0)))
        except Exception:  # noqa: BLE001
            left = Decimal("0")
        left = min(left, size_abs)
        finished = res.get("status") == "finished"
        finish_as = str(res.get("finish_as") or "")
        return {
            "filled": size_abs - left,
            "left": left,
            "finish_as": finish_as,
            "finished": finished,
            "fully_filled": finished and left == 0,
            "ioc_short_fill": finished and finish_as == "ioc" and left > 0,
        }

    @staticmethod
    def _gate_text(client_order_id: str) -> str:
        raw = (client_order_id or "t-x")[:28]
        if not raw.startswith("t-"):
            raw = f"t-{raw}"[:28]
        return raw

    async def _live_cancel(self, settings: SystemSetting, payload: dict[str, Any]) -> dict[str, Any]:
        self._assert_not_mock_write(settings)
        oid = payload.get("exchange_order_id")
        if not oid:
            meta = self._open_orders.get(payload["client_order_id"]) or {}
            oid = meta.get("exchange_order_id")
        if not oid:
            return {
                "ok": False,
                "status": "UNKNOWN",
                "error_code": "ORDER_ID_MISSING",
                "message": "no exchange_order_id to cancel",
            }
        res = await self._request(
            settings,
            "DELETE",
            f"/futures/{self.SETTLE}/orders/{oid}",
            auth=True,
            backoff_ms=int(payload.get("backoff_ms") or 200),
        )
        return {"ok": True, "status": "CANCELED", "client_order_id": payload["client_order_id"], "raw": res}

    async def _throttle(self, *, cancel: bool, min_ms: int) -> None:
        now = time.time()
        last = self._last_cancel_ts if cancel else self._last_write_ts
        wait = (min_ms / 1000.0) - (now - last)
        if wait > 0:
            await asyncio.sleep(wait)
        if cancel:
            self._last_cancel_ts = time.time()
        else:
            self._last_write_ts = time.time()


gate_client = GateClient()

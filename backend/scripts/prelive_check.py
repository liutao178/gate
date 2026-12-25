"""Read-only pre-LIVE readiness checklist for the Gate backend.

    cd backend
    .\\.venv\\Scripts\\python -m scripts.prelive_check
    .\\.venv\\Scripts\\python -m scripts.prelive_check --offline   # skip network / Gate probes

Prints one JSON line: {"status": "PASS|WARN|FAIL", "items": [...], "summary": {...}}.
Exit code is 0 unless an item is FAIL.

Nothing here changes settings, orders or positions. Network calls are read-only GETs plus the
same read-only Gate credential probe the settings page uses (GET /futures/usdt/accounts). Keys are
never printed.

The full checklist and the LIVE switch runbook live in docs/LIVE-Readiness.md.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx

BACKEND_DIR = Path(__file__).resolve().parents[1]
DB_PATH = BACKEND_DIR / "data" / "gate_ai_trader.db"
BACKUP_DIR = BACKEND_DIR / "data" / "backups"
ALEMBIC_INI = BACKEND_DIR / "alembic.ini"
BASE_URL = "http://127.0.0.1:8000"

TERMINAL_INTENTS = {"FILLED", "FAILED", "CANCELED"}
TERMINAL_ORDERS = {"FILLED", "CANCELED", "REJECTED", "FAILED", "EXPIRED"}
TERMINAL_POSITIONS = {"CLOSED"}

# Only these system_settings columns may appear in the output. The table also stores API keys
# (plaintext, see CLAUDE.md §5) and this script's JSON is meant to be pasted into a report.
SAFE_SETTINGS_FIELDS = (
    "execution_mode", "risk_profile", "kill_switch", "mock_market", "account_equity_usdt",
    "daily_loss_limit_pct", "max_leverage", "max_unprotected_ms", "margin_auto_reduce",
    "liq_auto_lower_leverage", "protective_order_priority", "margin_reduce_ratio",
    "stop_to_liq_ratio_max", "min_liq_distance_pct", "liq_watch_distance_pct",
    "liq_warn_distance_pct", "liq_critical_distance_pct", "liq_flatten_distance_pct",
    "liq_target_distance_pct",
)


def _item(item_id: str, status: str, title: str, detail: str) -> dict:
    return {"id": item_id, "status": status, "title": title, "detail": detail}


def _dec(value) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _db_ro() -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


# --------------------------------------------------------------------- checks


def check_database() -> tuple[list[dict], dict]:
    items: list[dict] = []
    facts: dict = {}
    if not DB_PATH.exists():
        items.append(_item("database", "FAIL", "数据库", f"找不到数据库文件 {DB_PATH}"))
        return items, facts
    con = _db_ro()
    try:
        integrity = con.execute("pragma integrity_check").fetchone()[0]
        revision = con.execute("select version_num from alembic_version").fetchone()
        revision = revision[0] if revision else None
        facts["alembic_version"] = revision
        facts["integrity"] = integrity
        try:
            from alembic.config import Config
            from alembic.script import ScriptDirectory

            head = ScriptDirectory.from_config(Config(str(ALEMBIC_INI))).get_current_head()
        except Exception as exc:  # noqa: BLE001
            head = None
            items.append(_item("database", "WARN", "数据库", f"无法读取 Alembic head: {exc}"))
        if integrity != "ok":
            items.append(_item("database", "FAIL", "数据库", f"integrity_check={integrity}"))
        elif head is not None and revision != head:
            items.append(_item("database", "FAIL", "数据库", f"Alembic {revision} != head {head}（需要重启后端跑迁移）"))
        else:
            items.append(_item("database", "PASS", "数据库", f"integrity=ok，Alembic={revision}"))

        settings = con.execute("select * from system_settings limit 1").fetchone()
        facts["settings"] = (
            {key: settings[key] for key in SAFE_SETTINGS_FIELDS if key in settings.keys()} if settings else {}
        )

        strategies = con.execute("select id, symbol, status, archived from strategies order by id").fetchall()
        running = [f"#{r['id']} {r['symbol']}" for r in strategies if r["status"] == "RUNNING" and not r["archived"]]
        facts["running_strategies"] = running
        if running:
            items.append(_item(
                "strategies_paused", "WARN", "切换前暂停策略",
                f"运行中: {', '.join(running)}（切 LIVE 前须全部暂停）",
            ))
        else:
            items.append(_item("strategies_paused", "PASS", "切换前暂停策略", "没有运行中的策略"))

        positions = con.execute(
            "select id, symbol, side, status from positions where status not in ('CLOSED')"
        ).fetchall()
        if positions:
            desc = ", ".join(f"#{r['id']} {r['symbol']} {r['side']} {r['status']}" for r in positions)
            items.append(_item("no_open_exposure", "WARN", "切换前无持仓", f"仍有持仓: {desc}"))
        else:
            items.append(_item("no_open_exposure", "PASS", "切换前无持仓", "无未平仓持仓"))

        stops = con.execute("select id, position_id, symbol from position_stops where status = 'ACTIVE'").fetchall()
        if stops:
            desc = ", ".join(f"#{r['id']}->pos#{r['position_id']}" for r in stops)
            items.append(_item("no_active_stops", "WARN", "切换前无活动条件单", f"仍有活动止损/条件单: {desc}"))

        intents = con.execute(
            "select client_order_id, symbol, status from order_intents where status not in ('FILLED','FAILED','CANCELED')"
        ).fetchall()
        if intents:
            desc = ", ".join(f"{r['client_order_id']} {r['symbol']} {r['status']}" for r in intents)
            items.append(_item("no_pending_intents", "WARN", "切换前无未终态意图", desc))
        else:
            items.append(_item("no_pending_intents", "PASS", "切换前无未终态意图", "无非终态意图"))

        orders = con.execute(
            "select client_order_id, symbol, status from trade_orders "
            "where status not in ('FILLED','CANCELED','REJECTED','FAILED','EXPIRED')"
        ).fetchall()
        if orders:
            desc = ", ".join(f"{r['client_order_id']} {r['symbol']} {r['status']}" for r in orders)
            items.append(_item("no_pending_orders", "WARN", "切换前无未完结订单", desc))
        else:
            items.append(_item("no_pending_orders", "PASS", "切换前无未完结订单", "无未完结订单"))

        live_positions = con.execute("select count(*) from positions where execution_mode='LIVE'").fetchone()[0]
        live_orders = con.execute("select count(*) from trade_orders where execution_mode='LIVE'").fetchone()[0]
        facts["live_history"] = {"positions": live_positions, "orders": live_orders}
    finally:
        con.close()
    return items, facts


def check_risk_settings(settings: dict) -> list[dict]:
    from app.core.risk_profiles import PRESETS

    problems: list[str] = []
    notes: list[str] = []
    if not settings:
        return [_item("risk_settings", "FAIL", "风控与强平防护", "system_settings 为空")]

    for flag in ("margin_auto_reduce", "liq_auto_lower_leverage", "protective_order_priority"):
        if not bool(settings.get(flag)):
            problems.append(f"{flag} 未开启")
    if not (_dec(settings.get("min_liq_distance_pct")) or 0) > 0:
        problems.append("min_liq_distance_pct <= 0")
    ratio = _dec(settings.get("margin_reduce_ratio"))
    if ratio is None or not (Decimal("0") < ratio <= Decimal("1")):
        problems.append(f"margin_reduce_ratio={settings.get('margin_reduce_ratio')}")
    stop_ratio = _dec(settings.get("stop_to_liq_ratio_max"))
    if stop_ratio is None or not (Decimal("0") < stop_ratio < Decimal("1")):
        problems.append(f"stop_to_liq_ratio_max={settings.get('stop_to_liq_ratio_max')}")
    unprotected = _dec(settings.get("max_unprotected_ms"))
    if unprotected is None or not (Decimal("0") < unprotected <= Decimal("3000")):
        problems.append(f"max_unprotected_ms={settings.get('max_unprotected_ms')}")

    distances = {key: _dec(settings.get(key)) for key in (
        "liq_watch_distance_pct", "liq_warn_distance_pct", "liq_critical_distance_pct",
        "liq_flatten_distance_pct", "liq_target_distance_pct")}
    if any(value is None for value in distances.values()):
        problems.append("强平距离字段缺失")
    else:
        if not (distances["liq_watch_distance_pct"] > distances["liq_warn_distance_pct"]
                > distances["liq_critical_distance_pct"] > distances["liq_flatten_distance_pct"] > 0):
            problems.append("强平距离必须满足 watch > warn > critical > flatten > 0")
        if not distances["liq_target_distance_pct"] > distances["liq_warn_distance_pct"]:
            problems.append("liq_target_distance_pct 未高于 liq_warn_distance_pct")

    profile = settings.get("risk_profile") or "CUSTOM"
    if profile != "CUSTOM" and profile not in PRESETS:
        problems.append(f"未知风险模式 {profile}")
    elif profile in PRESETS:
        preset = PRESETS[profile]
        daily = _dec(settings.get("daily_loss_limit_pct"))
        leverage = _dec(settings.get("max_leverage"))
        if daily is not None and daily > preset["daily_loss_limit_pct"]:
            problems.append(f"daily_loss_limit_pct={daily} 超过 {profile} 上限 {preset['daily_loss_limit_pct']}")
        if leverage is not None and leverage > preset["max_leverage"]:
            problems.append(f"max_leverage={leverage} 超过 {profile} 上限 {preset['max_leverage']}")
        notes.append(
            f"风险模式={profile}（单笔 {preset['single']} / 组合 {preset['total']} / "
            f"日亏 {preset['daily_loss_limit_pct']} / 杠杆上限 {preset['max_leverage']}×）"
        )
    else:
        notes.append("风险模式=CUSTOM")

    if problems:
        return [_item("risk_settings", "FAIL", "风控与强平防护", "; ".join(problems))]
    return [_item("risk_settings", "PASS", "风控与强平防护", "；".join(notes) or "强平防护与距离参数合规")]


def check_backup() -> list[dict]:
    if not BACKUP_DIR.exists():
        return [_item("backup", "FAIL", "数据库备份", f"备份目录不存在: {BACKUP_DIR}")]
    files = sorted(BACKUP_DIR.glob("gate_ai_trader*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        return [_item("backup", "FAIL", "数据库备份", "没有任何 gate_ai_trader*.db 备份")]
    latest = files[0]
    age_hours = (time.time() - latest.stat().st_mtime) / 3600
    try:
        con = sqlite3.connect(f"file:{latest.as_posix()}?mode=ro", uri=True)
        try:
            integrity = con.execute("pragma integrity_check").fetchone()[0]
        finally:
            con.close()
    except Exception as exc:  # noqa: BLE001
        return [_item("backup", "FAIL", "数据库备份", f"最新备份无法打开: {exc}")]
    detail = f"{latest.name}（{age_hours:.1f} 小时前，integrity={integrity}）"
    if integrity != "ok":
        return [_item("backup", "FAIL", "数据库备份", detail)]
    if age_hours > 48:
        return [_item("backup", "WARN", "数据库备份", f"最新备份已过期: {detail}")]
    return [_item("backup", "PASS", "数据库备份", detail)]


def check_service(client: httpx.Client) -> tuple[list[dict], dict]:
    try:
        health = client.get("/health/ready", timeout=5).json()
    except Exception as exc:  # noqa: BLE001
        return [_item("service", "FAIL", "服务健康", f"Gate 后端不可达: {exc}")], {}
    ch = health.get("channels") or {}
    facts = {
        "execution_mode": health.get("execution_mode"),
        "boot_stage": health.get("boot_stage"),
        "trading_ready": health.get("trading_ready"),
        "kill_switch": health.get("kill_switch"),
        "reconcile": health.get("reconcile"),
        "gate": (health.get("gate") or {}).get("status"),
        "time_sync": (health.get("time_sync") or {}).get("skew_tier"),
        "channels": {k: ch.get(k) for k in (
            "feed_alive", "orchestrator_alive", "reconcile_alive", "queue_depth", "stale_symbols")},
    }
    problems: list[str] = []
    if health.get("boot_stage") != "READY":
        problems.append(f"boot_stage={health.get('boot_stage')}")
    if health.get("trading_ready") is not True:
        problems.append("trading_ready 不为 true")
    if health.get("kill_switch") is not False:
        problems.append("kill_switch 已开启")
    if (health.get("reconcile") or {}).get("ok") is not True:
        problems.append("reconcile.ok 不为 true")
    if (health.get("gate") or {}).get("status") != "VERIFIED":
        problems.append(f"gate.status={(health.get('gate') or {}).get('status')}")
    if (health.get("time_sync") or {}).get("skew_tier") == "CRITICAL":
        problems.append("时钟偏移 CRITICAL")
    for key in ("feed_alive", "orchestrator_alive", "reconcile_alive"):
        if ch.get(key) is not True:
            problems.append(f"channels.{key} 不为 true")
    if ch.get("queue_depth") not in (0, None):
        problems.append(f"queue_depth={ch.get('queue_depth')}")
    if problems:
        return [_item("service", "FAIL", "服务健康", "; ".join(problems))], facts
    return [_item("service", "PASS", "服务健康",
                  f"{health.get('execution_mode')} · {health.get('boot_stage')} · 对账 ok · Gate VERIFIED")], facts


def check_auto_size_checklist(client: httpx.Client) -> list[dict]:
    try:
        body = client.get("/api/trading/auto-size-checklist", timeout=5).json()
        items = (body.get("data") or {}).get("items") or []
    except Exception as exc:  # noqa: BLE001
        return [_item("auto_size_checklist", "WARN", "条件单 auto_size 核对", f"读取清单失败: {exc}")]
    verified = [item for item in items if item.get("status") == "VERIFIED"]
    pending = [item.get("title") or item.get("id") for item in items if item.get("status") != "VERIFIED"]
    if items and len(verified) == len(items):
        return [_item("auto_size_checklist", "PASS", "条件单 auto_size 核对", f"{len(items)}/{len(items)} 已确认")]
    return [_item(
        "auto_size_checklist", "WARN", "条件单 auto_size 核对",
        f"未确认 {len(pending)}/{len(items)} 项（不持久化，需人工在 Testnet 核对）: " + "; ".join(pending[:6]),
    )]


def check_watchdog_task() -> list[dict]:
    if sys.platform != "win32":
        return [_item("watchdog_task", "WARN", "外部看门狗", "非 Windows，跳过计划任务检查")]
    script = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
        "Get-ScheduledTask | ForEach-Object { $a=($_.Actions | ForEach-Object { $_.Execute + ' ' + $_.Arguments }) -join ';'; "
        "if ($a -match 'watchdog\\.ps1') { $_.TaskName + '|' + $_.State } }"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True, timeout=30,
        )
        lines = [line.strip() for line in proc.stdout.decode("utf-8-sig", errors="replace").splitlines() if line.strip()]
    except Exception as exc:  # noqa: BLE001
        return [_item("watchdog_task", "WARN", "外部看门狗", f"无法查询计划任务: {exc}")]
    if lines:
        return [_item("watchdog_task", "PASS", "外部看门狗", "已注册计划任务: " + ", ".join(lines))]
    return [_item(
        "watchdog_task", "WARN", "外部看门狗",
        "未注册 watchdog.ps1 计划任务（后端崩溃后不会自动重启）；见 docs/LIVE-Readiness.md",
    )]


def _sanitize_error(message: str) -> str:
    """Drop credential-shaped bytes from transport errors before printing them."""
    text = str(message)
    if "Illegal header value" in text:
        return "请求头值非法（Key 可能含首尾空格或非法字符）"
    for marker in ("b'", 'b"'):
        if marker in text:
            text = text.split(marker)[0] + "…"
    return text[:200]


async def _probe_keys() -> dict:
    from app.core.gate_client import gate_client
    from app.database import SessionLocal, get_system_settings

    async with SessionLocal() as session:
        settings = await get_system_settings(session)
    out: dict = {}
    for mode in ("TESTNET", "LIVE"):
        probe = gate_client._transient_mode_settings(settings, mode)
        key, secret, _base = gate_client._credentials(probe)
        whitespace = bool(key and key != key.strip()) or bool(secret and secret != secret.strip())
        if whitespace:
            # Never send a key with stray whitespace: it only produces a transport error whose text
            # echoes the header value. Report it instead, and probe with the trimmed copy.
            if key:
                key = key.strip()
            if secret:
                secret = secret.strip()
            field = "gate_live" if mode == "LIVE" else "gate_testnet"
            setattr(probe, field + "_api_key_enc", key)
            setattr(probe, field + "_api_secret_enc", secret)
        try:
            acct = await gate_client._request(probe, "GET", "/futures/usdt/accounts", auth=True)
            res = {"configured": bool(key and secret), "ok": True, "whitespace": whitespace,
                   "available": (acct or {}).get("available") if isinstance(acct, dict) else None,
                   "position_mode": (str((acct or {}).get("position_mode") or "").lower() or None)
                   if isinstance(acct, dict) else None}
        except Exception as exc:  # noqa: BLE001
            res = {"configured": bool(key and secret), "ok": False, "whitespace": whitespace,
                   "error": _sanitize_error(str(exc))}
        out[mode] = {k: res.get(k) for k in ("configured", "ok", "whitespace", "available", "position_mode", "error")}
    return out


def check_keys(offline: bool) -> list[dict]:
    if offline:
        return [_item("keys", "WARN", "Gate Key", "已跳过（--offline）")]
    try:
        probes = asyncio.run(_probe_keys())
    except Exception as exc:  # noqa: BLE001
        return [_item("keys", "FAIL", "Gate Key", f"Key 探测失败: {exc}")]
    problems: list[str] = []
    notes: list[str] = []
    for mode in ("TESTNET", "LIVE"):
        probe = probes.get(mode) or {}
        if not probe.get("configured"):
            problems.append(f"{mode} Key 未配置")
            continue
        if probe.get("whitespace"):
            problems.append(f"{mode} Key 含首尾空白字符（保存时未去除，需重新粘贴）")
        if not probe.get("ok"):
            problems.append(f"{mode} Key 校验失败: {probe.get('error')}")
        if probe.get("ok") and not probe.get("whitespace"):
            notes.append(f"{mode} ok（available={probe.get('available')}，position_mode={probe.get('position_mode')}）")
    if problems:
        return [_item("keys", "FAIL", "Gate Key", "; ".join(problems))]
    notes.append("提现禁用与 IP 白名单无法通过 API 校验，需在 Gate 网页人工确认")
    return [_item("keys", "PASS", "Gate Key", "；".join(notes))]


# --------------------------------------------------------------------- main


def run(offline: bool = False) -> dict:
    items: list[dict] = []
    facts: dict = {}
    client = httpx.Client(base_url=BASE_URL, timeout=10.0, trust_env=False)

    service_items, service_facts = check_service(client)
    items += service_items
    facts["service"] = service_facts

    db_items, db_facts = check_database()
    items += db_items
    facts.update(db_facts)
    items += check_risk_settings(db_facts.get("settings") or {})
    items += check_backup()
    if not offline:
        items += check_auto_size_checklist(client)
    items += check_watchdog_task()
    items += check_keys(offline)

    summary = {"pass": 0, "warn": 0, "fail": 0}
    for item in items:
        summary[item["status"].lower()] += 1
    if summary["fail"]:
        status = "FAIL"
    elif summary["warn"]:
        status = "WARN"
    else:
        status = "PASS"
    return {
        "status": status,
        "checked_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds"),
        "summary": summary,
        "items": items,
        "facts": facts,
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Read-only pre-LIVE readiness checklist")
    parser.add_argument("--offline", action="store_true", help="skip network and Gate key probes")
    args = parser.parse_args()
    payload = run(offline=args.offline)
    print(json.dumps(payload, ensure_ascii=False, default=str))
    return 1 if payload["status"] == "FAIL" else 0


if __name__ == "__main__":
    raise SystemExit(main())

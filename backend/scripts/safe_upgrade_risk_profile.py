"""One-shot safe upgrade to the risk-profile release (Alembic b41dc7362ce9).

Usage (run from backend/):
    .\\.venv\\Scripts\\python -m scripts.safe_upgrade_risk_profile --check
    .\\.venv\\Scripts\\python -m scripts.safe_upgrade_risk_profile --apply

Only touches the Gate TESTNET backend on 127.0.0.1:8000. Never switches to LIVE, never
closes a position, never touches Gold or the shadow research scripts.

--apply refuses to do anything unless every safety gate passes:
  * execution_mode TESTNET, boot READY, trading_ready, kill_switch off, reconcile ok
  * strategies 2 (ETH_USDT) and 4 (BTC_USDT) PAUSED, no other strategy RUNNING
  * no local or exchange position, open order, conditional order, pending intent, queue
    entry or in-flight order. The five historical UNKNOWN trade_orders are exchange
    rejections (HTTP 400 INCREASE_POSITION, no exchange_order_id, linked intent FAILED),
    so they are verified as not in flight.
Then it: backs up the DB with sqlite3.backup() and verifies the copy, re-checks the
gates, stops only the Gate backend, restarts it (startup runs Alembic to b41dc7362ce9),
enables BALANCED through the local-token API, verifies the limits and resume only
strategies 2 and 4.

The result is printed as one JSON line with status:
    WAITING | READY (check only) | DONE | ALREADY_DONE | ERROR
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import httpx

BASE_URL = "http://127.0.0.1:8000"
BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = BACKEND_DIR.parent
DB_PATH = BACKEND_DIR / "data" / "gate_ai_trader.db"
BACKUP_DIR = BACKEND_DIR / "data" / "backups"
LOG_DIR = REPO_DIR / ".run" / "logs"
VENV_PYTHON = BACKEND_DIR / ".venv" / "Scripts" / "python.exe"
STATE_FILE = BACKUP_DIR / "safe_upgrade_b41dc7362ce9.state.json"

OLD_REVISION = "c7b1e4a20d58"
NEW_REVISION = "b41dc7362ce9"
RESUME_STRATEGIES = {2: "ETH_USDT", 4: "BTC_USDT"}
TERMINAL_INTENTS = {"FILLED", "FAILED", "CANCELED"}
TERMINAL_ORDERS = {"FILLED", "CANCELED", "REJECTED", "FAILED", "EXPIRED"}
CORE_TABLES = ("strategies", "positions", "position_stops", "order_intents", "trade_orders", "system_settings")
EXPECTED_PRESET = {"single": "0.0025", "total": "0.005", "daily_loss_limit_pct": "0.02", "max_leverage": "3"}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _client() -> httpx.Client:
    return httpx.Client(base_url=BASE_URL, timeout=15.0, trust_env=False)


def _local_token() -> str:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return (Path(base) / "gate-ai-trader" / "api.token").read_text(encoding="utf-8").strip()


def _age_seconds(stamp: str | None, now: datetime) -> float:
    if not stamp:
        return -1.0
    try:
        return (now - datetime.fromisoformat(stamp)).total_seconds()
    except ValueError:
        return -1.0


def _db_ro() -> sqlite3.Connection:
    return sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)


def db_revision() -> str | None:
    con = _db_ro()
    try:
        row = con.execute("select version_num from alembic_version").fetchone()
        return row[0] if row else None
    finally:
        con.close()


def _get_settings(client: httpx.Client) -> dict:
    body = client.get("/api/settings").json()
    return body.get("data") or {}


def _get_strategies(client: httpx.Client) -> list[dict]:
    body = client.get("/api/strategies").json()
    return body.get("data") or []


def _api_write(client: httpx.Client, method: str, path: str, payload: dict | None = None) -> dict:
    headers = {"X-Local-Token": _local_token()}
    resp = client.request(method, path, json=payload, headers=headers)
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code != 200 or not body.get("ok"):
        detail = body.get("message") or body.get("detail") or body.get("error_code") or ""
        raise RuntimeError(f"{method} {path} 失败: HTTP {resp.status_code} {detail}".strip())
    return body


def _read_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_state(payload: dict) -> None:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


# --------------------------------------------------------------------------- checks


def inspect_db() -> tuple[list[str], dict]:
    reasons: list[str] = []
    facts: dict = {}
    try:
        con = _db_ro()
    except sqlite3.Error as exc:
        return [f"无法只读打开数据库: {exc}"], facts
    try:
        con.row_factory = sqlite3.Row
        row = con.execute("select version_num from alembic_version").fetchone()
        facts["alembic_version"] = row["version_num"] if row else None
        rev = facts["alembic_version"]
        if rev not in (OLD_REVISION, NEW_REVISION):
            reasons.append(f"未知的 Alembic 版本: {rev}")

        positions = con.execute("select id, symbol, side, status from positions where status != 'CLOSED'").fetchall()
        if positions:
            desc = ", ".join(f"#{r['id']} {r['symbol']} {r['side']} {r['status']}" for r in positions)
            reasons.append(f"本地仍有持仓: {desc}")
        facts["open_positions"] = [dict(r) for r in positions]

        stops = con.execute(
            "select id, position_id, symbol from position_stops where status = 'ACTIVE'"
        ).fetchall()
        if stops:
            desc = ", ".join(f"#{r['id']}->pos#{r['position_id']} {r['symbol']}" for r in stops)
            reasons.append(f"仍有活动止损/条件单: {desc}")

        intents = con.execute(
            "select client_order_id, symbol, status from order_intents "
            "where status not in ('FILLED','FAILED','CANCELED')"
        ).fetchall()
        if intents:
            desc = ", ".join(f"{r['client_order_id']} {r['symbol']} {r['status']}" for r in intents)
            reasons.append(f"仍有未终态意图: {desc}")

        placeholders = ",".join("?" for _ in TERMINAL_ORDERS)
        orders = con.execute(
            "select t.client_order_id, t.symbol, t.status, t.exchange_order_id, t.last_error_code, "
            "t.last_error_message, t.submitted_at, i.status as intent_status "
            "from trade_orders t left join order_intents i on i.client_order_id = t.client_order_id "
            f"where t.status not in ({placeholders})",
            tuple(sorted(TERMINAL_ORDERS)),
        ).fetchall()
        historical: list[str] = []
        unresolved: list[str] = []
        now = _utcnow()
        for r in orders:
            verified_history = (
                r["status"] == "UNKNOWN"
                and not r["exchange_order_id"]
                and r["last_error_code"] == "GATE_WRITE_FAILED"
                and "INCREASE_POSITION" in (r["last_error_message"] or "")
                and r["intent_status"] in TERMINAL_INTENTS
                and _age_seconds(r["submitted_at"], now) > 600
            )
            if verified_history:
                historical.append(r["client_order_id"])
            else:
                unresolved.append(f"{r['client_order_id']} {r['symbol']} {r['status']}")
        facts["historical_unknown_orders"] = historical
        if unresolved:
            reasons.append("存在未核实的在途订单: " + ", ".join(unresolved))

        rec = con.execute(
            "select id, ok, drift_count, summary, created_at from reconciliation_runs order by id desc limit 1"
        ).fetchone()
        if rec is None:
            reasons.append("没有任何对账记录")
        else:
            facts["last_reconcile"] = dict(rec)
            if not rec["ok"] or rec["drift_count"] != 0:
                reasons.append(f"最近对账异常: ok={rec['ok']} drift={rec['drift_count']} {rec['summary']}")
            elif _age_seconds(rec["created_at"], now) > 180:
                reasons.append(f"最近对账记录已过期: {rec['created_at']}")
    except sqlite3.Error as exc:
        reasons.append(f"数据库检查失败: {exc}")
    finally:
        con.close()
    return reasons, facts


def inspect(client: httpx.Client) -> tuple[list[str], dict]:
    """Read-only safety check. Returns (blocking reasons, facts)."""
    reasons: list[str] = []
    facts: dict = {}
    try:
        health = client.get("/health/ready").json()
    except Exception as exc:
        return [f"Gate 后端不可达: {exc}"], facts

    ch = health.get("channels") or {}
    facts.update(
        execution_mode=health.get("execution_mode"),
        boot_stage=health.get("boot_stage"),
        trading_ready=health.get("trading_ready"),
        kill_switch=health.get("kill_switch"),
        reconcile=health.get("reconcile"),
        gate_status=(health.get("gate") or {}).get("status"),
        channels={k: ch.get(k) for k in (
            "feed_alive", "orchestrator_alive", "reconcile_alive", "watchdog_alive",
            "queue_depth", "stale_symbols", "market_source")},
    )
    if health.get("execution_mode") != "TESTNET":
        reasons.append(f"execution_mode={health.get('execution_mode')}")
    if health.get("boot_stage") != "READY":
        reasons.append(f"boot_stage={health.get('boot_stage')}")
    if health.get("trading_ready") is not True:
        reasons.append("trading_ready 不为 true")
    if health.get("kill_switch") is not False:
        reasons.append("kill_switch 已开启")
    if (health.get("reconcile") or {}).get("ok") is not True:
        reasons.append("reconcile.ok 不为 true")
    gate = health.get("gate") or {}
    if gate.get("status") != "VERIFIED":
        reasons.append(f"gate.status={gate.get('status')}")
    for key in ("feed_alive", "orchestrator_alive", "reconcile_alive", "watchdog_alive"):
        if ch.get(key) is not True:
            reasons.append(f"channels.{key} 不为 true")
    if ch.get("queue_depth") != 0:
        reasons.append(f"queue_depth={ch.get('queue_depth')}")
    time_sync = health.get("time_sync") or {}
    if time_sync.get("ok") is not True:
        reasons.append("time_sync.ok 不为 true")
    if time_sync.get("skew_tier") == "CRITICAL":
        reasons.append("时钟偏移 CRITICAL")

    try:
        strategies = _get_strategies(client)
    except Exception as exc:
        strategies = []
        reasons.append(f"读取策略失败: {exc}")
    by_id = {int(row["id"]): row for row in strategies if row.get("id") is not None}
    running = sorted(int(row["id"]) for row in strategies if row.get("status") == "RUNNING")
    if running:
        reasons.append(f"仍有运行中的策略: {running}")
    for sid, symbol in RESUME_STRATEGIES.items():
        row = by_id.get(sid)
        if row is None:
            reasons.append(f"缺少策略 {sid}")
            continue
        if row.get("symbol") != symbol:
            reasons.append(f"策略 {sid} 标的不符: {row.get('symbol')} != {symbol}")
        if row.get("status") != "PAUSED":
            reasons.append(f"策略 {sid} 状态为 {row.get('status')}，应为 PAUSED")
    facts["strategies"] = {sid: (by_id.get(sid) or {}).get("status") for sid in RESUME_STRATEGIES}

    try:
        overview = client.get("/api/trading/overview").json().get("data") or {}
    except Exception as exc:
        overview = {}
        reasons.append(f"读取 overview 失败: {exc}")
    positions = overview.get("positions") or []
    if positions:
        desc = ", ".join(f"#{p.get('id')} {p.get('symbol')} {p.get('side')}" for p in positions)
        reasons.append(f"overview 中仍有持仓: {desc}")
    if overview.get("running_strategies"):
        reasons.append(f"running_strategies={overview.get('running_strategies')}")

    try:
        settings = _get_settings(client)
    except Exception as exc:
        settings = {}
        reasons.append(f"读取设置失败: {exc}")
    facts["risk_profile"] = settings.get("risk_profile")

    db_reasons, db_facts = inspect_db()
    reasons += db_reasons
    facts.update(db_facts)
    return reasons, facts


def _is_fully_done(client: httpx.Client) -> bool:
    try:
        health = client.get("/health/ready").json()
        settings = _get_settings(client)
        strategies = _get_strategies(client)
    except Exception:
        return False
    by_id = {int(row["id"]): row for row in strategies if row.get("id") is not None}
    running = sorted(int(row["id"]) for row in strategies if row.get("status") == "RUNNING")
    return (
        db_revision() == NEW_REVISION
        and settings.get("risk_profile") == "BALANCED"
        and running == sorted(RESUME_STRATEGIES)
        and all((by_id.get(sid) or {}).get("symbol") == symbol for sid, symbol in RESUME_STRATEGIES.items())
        and health.get("execution_mode") == "TESTNET"
        and health.get("boot_stage") == "READY"
        and health.get("trading_ready") is True
    )


# ------------------------------------------------------------------ process control


def _run_ps(script: str, timeout: int = 60, capture: bool = True) -> tuple[int, str, str]:
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    args = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded]
    if not capture:
        # No pipes here: Start-Process inherits inheritable handles, so the long-lived uvicorn
        # child would keep a capture pipe open and subprocess.run() would block forever.
        proc = subprocess.run(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout
        )
        return proc.returncode, "", ""
    proc = subprocess.run(args, capture_output=True, timeout=timeout)
    out = proc.stdout.decode("utf-8-sig", errors="replace")
    err = proc.stderr.decode("utf-8-sig", errors="replace")
    return proc.returncode, out, err


def _list_gate_processes() -> list[dict]:
    script = r"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$items = @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" |
    Where-Object { $_.CommandLine -match 'app\.main.*--port[ =]+8000(\s|$)' } |
    ForEach-Object { [pscustomobject]@{ pid = [int]$_.ProcessId; exe = [string]$_.ExecutablePath; cmd = [string]$_.CommandLine } })
ConvertTo-Json -InputObject $items -Compress -Depth 3
"""
    code, out, err = _run_ps(script)
    if code != 0:
        raise RuntimeError(f"列举 Gate 进程失败: {err.strip()[:300]}")
    raw = out.strip()
    if not raw or raw == "null":
        return []
    data = json.loads(raw)
    return data if isinstance(data, list) else [data]


def _gate_processes_verified() -> list[dict]:
    procs = _list_gate_processes()
    expected = str(VENV_PYTHON).lower()
    foreign = [p for p in procs if expected not in (p.get("cmd") or "").lower()]
    if foreign:
        raise RuntimeError("发现 :8000 上并非本仓库 Gate 后端的进程，拒绝操作: " + json.dumps(foreign, ensure_ascii=False))
    return procs


def _port_open() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", 8000), timeout=0.5):
            return True
    except OSError:
        return False


def stop_gate_backend() -> None:
    procs = _gate_processes_verified()
    if not procs:
        raise RuntimeError("没有找到运行中的 Gate 后端进程")
    pids = ",".join(str(int(p["pid"])) for p in procs)
    script = f"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
foreach ($procId in @({pids})) {{ Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue }}
"""
    _run_ps(script, timeout=30)
    deadline = time.time() + 20
    while time.time() < deadline:
        if not _port_open() and not _list_gate_processes():
            return
        time.sleep(0.5)
    raise RuntimeError("停止 Gate 后端超时：端口仍被占用或进程仍存在")


def start_gate_backend() -> int:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for name in ("gate.out.log", "gate.err.log"):
        log_path = LOG_DIR / name
        if log_path.exists():
            try:
                log_path.rename(log_path.with_name(f"{name}.{stamp}"))
            except OSError:
                pass
    backend = str(BACKEND_DIR)
    out_log = str(LOG_DIR / "gate.out.log")
    err_log = str(LOG_DIR / "gate.err.log")
    script = f"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONPATH = '{backend}'
$proc = Start-Process -FilePath '{VENV_PYTHON}' -ArgumentList @('-m','uvicorn','app.main:app','--host','127.0.0.1','--port','8000') -WorkingDirectory '{backend}' -WindowStyle Hidden -RedirectStandardOutput '{out_log}' -RedirectStandardError '{err_log}' -PassThru
Write-Output $proc.Id
"""
    code, _, _ = _run_ps(script, timeout=60, capture=False)
    if code != 0:
        raise RuntimeError("启动 Gate 后端失败（PowerShell 返回非零）")
    return 0


def wait_ready(client: httpx.Client, timeout: float = 150.0) -> tuple[bool, dict]:
    deadline = time.time() + timeout
    last: dict = {}
    while time.time() < deadline:
        time.sleep(2)
        try:
            health = client.get("/health/ready", timeout=3).json()
        except Exception:
            continue
        last = {k: health.get(k) for k in ("boot_stage", "trading_ready", "execution_mode", "kill_switch",
                                          "reconcile", "gate")}
        if (
            health.get("boot_stage") == "READY"
            and health.get("trading_ready") is True
            and (health.get("reconcile") or {}).get("ok") is True
            and health.get("execution_mode") == "TESTNET"
            and health.get("kill_switch") is False
        ):
            return True, last
    return False, last


# ------------------------------------------------------------------------ backup


def backup_database() -> tuple[Path, dict]:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = BACKUP_DIR / f"gate_ai_trader.safe_upgrade_{stamp}.db"
    if dest.exists():
        raise RuntimeError(f"备份文件已存在: {dest}")
    src = sqlite3.connect(str(DB_PATH))
    dst = sqlite3.connect(str(dest))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    con = sqlite3.connect(f"file:{dest.as_posix()}?mode=ro", uri=True)
    try:
        integrity = con.execute("pragma integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"备份完整性检查失败: {integrity}")
        row = con.execute("select version_num from alembic_version").fetchone()
        rev = row[0] if row else None
        if rev != OLD_REVISION:
            raise RuntimeError(f"备份中的 Alembic 版本异常: {rev}")
        counts = {table: con.execute(f"select count(*) from {table}").fetchone()[0] for table in CORE_TABLES}
    finally:
        con.close()
    live_con = _db_ro()
    try:
        live_counts = {table: live_con.execute(f"select count(*) from {table}").fetchone()[0] for table in CORE_TABLES}
    finally:
        live_con.close()
    if counts != live_counts:
        raise RuntimeError(f"备份行数与实时库不一致: backup={counts} live={live_counts}")
    return dest, counts


# ---------------------------------------------------------------- profile + resume


def verify_balanced(client: httpx.Client) -> dict:
    from app.core.risk_profiles import PRESETS

    preset = PRESETS.get("BALANCED") or {}
    problems: list[str] = []
    for key, expected in EXPECTED_PRESET.items():
        if str(preset.get(key)) != str(Decimal(expected)):
            problems.append(f"PRESETS.BALANCED.{key}={preset.get(key)}，预期 {expected}")
    data = _get_settings(client)

    def dec(key: str) -> Decimal:
        return Decimal(str(data.get(key)))

    if data.get("risk_profile") != "BALANCED":
        problems.append(f"risk_profile={data.get('risk_profile')}")
    if data.get("execution_mode") != "TESTNET":
        problems.append(f"execution_mode={data.get('execution_mode')}")
    if dec("daily_loss_limit_pct") != Decimal("0.02"):
        problems.append(f"daily_loss_limit_pct={data.get('daily_loss_limit_pct')}")
    if dec("max_leverage") != Decimal("3"):
        problems.append(f"max_leverage={data.get('max_leverage')}")
    for flag in ("margin_auto_reduce", "liq_auto_lower_leverage", "protective_order_priority"):
        if data.get(flag) is not True:
            problems.append(f"{flag} 未开启")
    liq_order = [
        dec("liq_watch_distance_pct"),
        dec("liq_warn_distance_pct"),
        dec("liq_critical_distance_pct"),
        dec("liq_flatten_distance_pct"),
    ]
    if not (liq_order[0] > liq_order[1] > liq_order[2] > liq_order[3] > 0):
        problems.append("强平预警距离顺序不合规")
    if not dec("liq_target_distance_pct") > liq_order[1]:
        problems.append("liq_target_distance_pct 未高于 liq_warn_distance_pct")
    if dec("min_liq_distance_pct") <= 0 or not (Decimal("0") < dec("stop_to_liq_ratio_max") < Decimal("1")):
        problems.append("强平防护参数不合规")
    if not (Decimal("0") < dec("margin_reduce_ratio") <= Decimal("1")):
        problems.append("margin_reduce_ratio 不合规")
    if not (Decimal("0") < dec("max_unprotected_ms") <= Decimal("3000")):
        problems.append(f"max_unprotected_ms={data.get('max_unprotected_ms')}")
    if problems:
        raise RuntimeError("BALANCED 验证失败: " + "; ".join(problems))
    return {
        "risk_profile": "BALANCED",
        "single_pct": "0.25%",
        "total_pct": "0.5%",
        "daily_loss_limit_pct": "2%",
        "max_leverage": 3,
    }


def resume_strategies(client: httpx.Client) -> None:
    by_id = {int(row["id"]): row for row in _get_strategies(client) if row.get("id") is not None}
    for sid, symbol in RESUME_STRATEGIES.items():
        row = by_id.get(sid)
        if row is None:
            raise RuntimeError(f"缺少策略 {sid}")
        if row.get("symbol") != symbol:
            raise RuntimeError(f"策略 {sid} 标的不符: {row.get('symbol')}")
        status = row.get("status")
        if status == "PAUSED":
            body = _api_write(client, "POST", f"/api/strategies/{sid}/toggle")
            if (body.get("data") or {}).get("status") != "RUNNING":
                raise RuntimeError(f"策略 {sid} 恢复失败: {body.get('data')}")
        elif status != "RUNNING":
            raise RuntimeError(f"策略 {sid} 状态异常: {status}")
    by_id = {int(row["id"]): row for row in _get_strategies(client) if row.get("id") is not None}
    running = sorted(int(row["id"]) for row in by_id.values() if row.get("status") == "RUNNING")
    if running != sorted(RESUME_STRATEGIES):
        raise RuntimeError(f"运行中的策略为 {running}，预期 {sorted(RESUME_STRATEGIES)}")


def final_verify(client: httpx.Client) -> list[str]:
    problems: list[str] = []
    try:
        health = client.get("/health/ready").json()
    except Exception as exc:
        return [f"健康检查失败: {exc}"]
    if health.get("execution_mode") != "TESTNET":
        problems.append(f"execution_mode={health.get('execution_mode')}")
    if health.get("boot_stage") != "READY":
        problems.append(f"boot_stage={health.get('boot_stage')}")
    if health.get("trading_ready") is not True:
        problems.append("trading_ready 不为 true")
    if health.get("kill_switch") is not False:
        problems.append("kill_switch 已开启")
    if (health.get("reconcile") or {}).get("ok") is not True:
        problems.append("reconcile.ok 不为 true")
    ch = health.get("channels") or {}
    for key in ("feed_alive", "orchestrator_alive", "reconcile_alive", "watchdog_alive"):
        if ch.get(key) is not True:
            problems.append(f"channels.{key} 不为 true")
    if ch.get("queue_depth") != 0:
        problems.append(f"queue_depth={ch.get('queue_depth')}")
    try:
        verify_balanced(client)
    except Exception as exc:
        problems.append(str(exc))
    try:
        by_id = {int(row["id"]): row for row in _get_strategies(client) if row.get("id") is not None}
        running = sorted(int(row["id"]) for row in by_id.values() if row.get("status") == "RUNNING")
        if running != sorted(RESUME_STRATEGIES):
            problems.append(f"运行中的策略为 {running}，预期 {sorted(RESUME_STRATEGIES)}")
    except Exception as exc:
        problems.append(f"读取策略失败: {exc}")
    try:
        resp = client.get("/api/trading/overview")
        if resp.status_code != 200:
            problems.append(f"overview HTTP {resp.status_code}")
        else:
            overview = resp.json().get("data") or {}
            if overview.get("running_strategies") != len(RESUME_STRATEGIES):
                problems.append(f"running_strategies={overview.get('running_strategies')}")
    except Exception as exc:
        problems.append(f"读取概览失败: {exc}")
    return problems


# --------------------------------------------------------------------- entry points


def check(client: httpx.Client) -> dict:
    if _is_fully_done(client):
        return {"status": "ALREADY_DONE", "message": "已升级并已恢复策略 2/4，无需重复执行"}
    reasons, facts = inspect(client)
    if reasons:
        return {"status": "WAITING", "reasons": reasons, "facts": facts}
    return {"status": "READY", "message": "所有安全条件已满足，可以执行升级", "facts": facts}


def apply_upgrade(client: httpx.Client) -> dict:
    if _is_fully_done(client):
        _write_state({"stage": "done", "time": _utcnow().isoformat(), "note": "already done"})
        return {
            "status": "ALREADY_DONE",
            "message": "已升级并已恢复策略 2/4，无需重复执行",
            "risk_profile": _get_settings(client).get("risk_profile"),
            "revision": db_revision(),
        }

    reasons, facts = inspect(client)
    backend_unreachable = len(reasons) == 1 and reasons[0].startswith("Gate 后端不可达")
    if backend_unreachable and not _port_open() and _read_state().get("stage") == "stopping":
        # A previous --apply was interrupted after stopping the backend; bring it back first.
        try:
            start_gate_backend()
            ok, detail = wait_ready(client, 150.0)
        except Exception as exc:
            return {"status": "ERROR", "stage": "recover_start", "message": str(exc)}
        if not ok:
            return {"status": "ERROR", "stage": "recover_ready", "message": "上次中断后重启未进入 READY", "detail": detail}
        _write_state({"stage": "restarted", "time": _utcnow().isoformat(), "recovered": True})
        reasons, facts = inspect(client)
        if reasons:
            return {"status": "WAITING", "reasons": reasons, "facts": facts}

    if reasons:
        return {"status": "WAITING", "reasons": reasons, "facts": facts}

    revision = facts.get("alembic_version")
    backup_path: str | None = None
    backup_counts: dict | None = None
    if revision == OLD_REVISION:
        try:
            path, backup_counts = backup_database()
            backup_path = str(path)
        except Exception as exc:
            return {"status": "ERROR", "stage": "backup", "message": str(exc)}

        # Re-check right before stopping (停服前复核)
        re_reasons, _ = inspect(client)
        if re_reasons:
            return {"status": "WAITING", "reasons": re_reasons, "backup": backup_path,
                    "message": "停服前复核发现条件已不满足，未停止后端"}

        _write_state({"stage": "stopping", "time": _utcnow().isoformat(), "backup": backup_path})
        try:
            stop_gate_backend()
        except Exception as exc:
            return {"status": "ERROR", "stage": "stop", "message": str(exc), "backup": backup_path}
        try:
            start_gate_backend()
        except Exception as exc:
            return {"status": "ERROR", "stage": "start", "message": str(exc), "backup": backup_path}
        ok, detail = wait_ready(client, 150.0)
        if not ok:
            return {"status": "ERROR", "stage": "wait_ready",
                    "message": "后端重启后未在 150 秒内进入 READY，请检查 .run/logs/gate.err.log",
                    "detail": detail, "backup": backup_path}
        new_rev = db_revision()
        if new_rev != NEW_REVISION:
            return {"status": "ERROR", "stage": "migration",
                    "message": f"Alembic 版本为 {new_rev}，预期 {NEW_REVISION}", "backup": backup_path}
        _write_state({"stage": "restarted", "time": _utcnow().isoformat(), "backup": backup_path})
    elif revision != NEW_REVISION:
        return {"status": "ERROR", "stage": "precheck", "message": f"未知的 Alembic 版本: {revision}"}

    try:
        settings = _get_settings(client)
        if settings.get("risk_profile") != "BALANCED":
            _api_write(client, "PUT", "/api/settings", {"risk_profile": "BALANCED"})
        limits = verify_balanced(client)
    except Exception as exc:
        return {"status": "ERROR", "stage": "enable_balanced", "message": str(exc), "backup": backup_path}

    try:
        resume_strategies(client)
    except Exception as exc:
        return {"status": "ERROR", "stage": "resume_strategies", "message": str(exc), "backup": backup_path}

    time.sleep(5)
    problems = final_verify(client)
    if problems:
        # A single transient 500 (SQLite busy) during the first check should not fail the upgrade.
        time.sleep(5)
        problems = final_verify(client)
    if problems:
        return {"status": "ERROR", "stage": "final_verify", "message": "; ".join(problems), "backup": backup_path}

    _write_state({"stage": "done", "time": _utcnow().isoformat(), "backup": backup_path})
    health = client.get("/health/ready").json()
    return {
        "status": "DONE",
        "message": "升级完成：已启用 BALANCED 稳健型风控并恢复策略 2 和 4（测试盘）",
        "backup": backup_path,
        "backup_counts": backup_counts,
        "revision": db_revision(),
        "risk_profile": "BALANCED",
        "limits": limits,
        "strategies": {sid: symbol for sid, symbol in RESUME_STRATEGIES.items()},
        "execution_mode": health.get("execution_mode"),
        "boot_stage": health.get("boot_stage"),
        "trading_ready": health.get("trading_ready"),
        "reconcile": health.get("reconcile"),
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Gate TESTNET safe upgrade to risk-profile release")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="read-only status check (default)")
    group.add_argument("--apply", action="store_true", help="perform the upgrade when all gates pass")
    args = parser.parse_args()

    client = _client()
    payload = apply_upgrade(client) if args.apply else check(client)
    print(json.dumps(payload, ensure_ascii=False, default=str))
    return 1 if payload.get("status") == "ERROR" else 0


if __name__ == "__main__":
    raise SystemExit(main())

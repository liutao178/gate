from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Sequence

NewsFilterMode = Literal["off", "exclude", "only"]
MODES: tuple[str, ...] = ("off", "exclude", "only")


def to_epoch_seconds(ts: Any) -> float | None:
    """Accept unix seconds / milliseconds / naive-UTC datetime / ISO string."""
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        v = float(ts)
        return v / 1000.0 if v > 1e11 else v
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(ts, datetime):
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts.timestamp()
    return None


def normalize_windows(windows: Sequence[dict[str, Any]] | None) -> list[tuple[float, float]]:
    """-> sorted, merged [(start_epoch, end_epoch)] (naive datetimes treated as UTC)."""
    spans: list[tuple[float, float]] = []
    for w in windows or []:
        s = to_epoch_seconds(w.get("start_at"))
        e = to_epoch_seconds(w.get("end_at"))
        if s is not None and e is not None and e > s:
            spans.append((s, e))
    spans.sort()
    merged: list[tuple[float, float]] = []
    for s, e in spans:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


def ts_in_spans(ts: Any, spans: list[tuple[float, float]]) -> bool:
    t = to_epoch_seconds(ts)
    if t is None:
        return False
    for s, e in spans:
        if s <= t < e:
            return True
        if s > t:
            break
    return False


def candle_in_windows(ts: Any, windows: list[dict[str, Any]]) -> bool:
    return ts_in_spans(ts, normalize_windows(windows))


def entry_allowed(mode: str, in_window: bool) -> bool:
    """Entry gate only. Exits/stops are never blocked (same as live close path)."""
    if mode == "exclude":
        return not in_window
    if mode == "only":
        return in_window
    return True


def apply_news_window_filter(
    trades: list[dict[str, Any]],
    *,
    windows: list[dict[str, Any]],
    mode: NewsFilterMode,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Post-hoc filter (diagnostic only; the engine gates entries during replay)."""
    spans = normalize_windows(windows)
    if mode == "off" or not spans:
        return trades, {"mode": mode, "window_sample_ratio": 0.0, "filtered": 0}
    kept: list[dict[str, Any]] = []
    in_window = 0
    for tr in trades:
        inside = ts_in_spans(tr.get("open_ts"), spans)
        in_window += int(inside)
        if entry_allowed(mode, inside):
            kept.append(tr)
    return kept, {
        "mode": mode,
        "window_sample_ratio": round(in_window / max(1, len(trades)), 4),
        "filtered": len(trades) - len(kept),
        "original_trades": len(trades),
        "kept_trades": len(kept),
    }


def _f(v: Any) -> float:
    try:
        return float(v) if v is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def risk_adjusted(metrics: dict[str, Any], initial_equity: float) -> float | None:
    """Risk-adjusted score: Return%/MaxDD when profitable (Calmar-style).

    When return <= 0 the ratio is perverse (a smaller drawdown would make a loss look
    *worse*), so the plain return% is used instead; any profit ranks above any loss.
    """
    pnl = _f(metrics.get("realized_pnl"))
    dd = _f(metrics.get("max_drawdown"))
    ret = pnl / initial_equity if initial_equity else 0.0
    if ret > 0:
        return ret / dd if dd > 0 else float("inf")
    return ret


def build_verdict(
    rows: dict[str, dict[str, Any]],
    *,
    initial_equity: float,
    baseline_window_sample_ratio: float,
    min_trades: int = 30,
    min_window_trades: int = 10,
) -> dict[str, Any]:
    """Gate-v1.0.8 §8: exclude vs off — risk-adjusted return not worse AND max drawdown improved."""
    off, exc = rows["off"], rows["exclude"]
    ra_off = risk_adjusted(off["metrics"], initial_equity)
    ra_exc = risk_adjusted(exc["metrics"], initial_equity)
    dd_off = _f(off["metrics"].get("max_drawdown"))
    dd_exc = _f(exc["metrics"].get("max_drawdown"))
    n_off = int(off["metrics"].get("trade_count") or 0)
    n_win = int(round(n_off * baseline_window_sample_ratio))

    checks = {
        "risk_adjusted_not_worse": ra_exc is not None and ra_off is not None and ra_exc >= ra_off,
        "max_drawdown_improved": dd_exc < dd_off,
    }
    reasons: list[str] = []
    if baseline_window_sample_ratio <= 0 or n_win == 0:
        status = "INCONCLUSIVE"
        reasons.append("基线交易无一落在事件窗内（窗口与回测区间无重叠或样本为 0），无法判定")
    else:
        status = "PASS" if all(checks.values()) else "FAIL"
        if not checks["risk_adjusted_not_worse"]:
            reasons.append("exclude 的风险调整后收益劣于基线")
        if not checks["max_drawdown_improved"]:
            reasons.append("exclude 的最大回撤未改善")

    confidence = "OK"
    if n_off < min_trades or n_win < min_window_trades:
        confidence = "LOW"
        reasons.append(f"样本不足（基线 {n_off} 笔 / 窗内 {n_win} 笔；建议 ≥{min_trades} / ≥{min_window_trades}），结论仅供参考")

    if status == "FAIL":
        recommendation = "NONE"
        advice = "默认 position_action=none，仅保留 block/撤单类约束，并提示用户窗内收益证据不足"
    elif status == "PASS":
        recommendation = "KEEP"
        advice = "可保持当前 position_action 配置"
    else:
        recommendation = "NONE"
        advice = "证据不足：保守起见 position_action=none"

    def _num(x: float | None) -> float | None:
        return None if x is None or x in (float("inf"), float("-inf")) else round(x, 4)

    return {
        "status": status,
        "confidence": confidence,
        "recommendation": recommendation,
        "position_action_advice": advice,
        "checks": checks,
        "risk_adjusted": {"off": _num(ra_off), "exclude": _num(ra_exc)},
        "max_drawdown": {"off": dd_off, "exclude": dd_exc},
        "baseline_window_trades": n_win,
        "reasons": reasons,
    }

from __future__ import annotations

from typing import Any, Optional

from app.core.indicators import compute_snapshot


def evaluate_strategy(
    strategy_type: str,
    params: dict[str, Any],
    candles: list[dict],
    market_type: str = "futures",
) -> dict[str, Any]:
    snap = compute_snapshot(candles, params)
    if not snap.get("ready"):
        return {
            "signal": "NONE",
            "reason": snap.get("reason", "not_ready"),
            "indicators": snap,
        }

    if strategy_type == "EMA_PULLBACK":
        signal = _ema_pullback(snap, params)
    elif strategy_type == "RSI_REVERSAL":
        signal = _rsi_reversal(snap, params)
    elif strategy_type == "GRID_DYNAMIC":
        signal = _grid_dynamic(snap, params)
    elif strategy_type == "CUSTOM_RULE":
        signal = _custom_rule(snap, params)
    else:
        signal = {"signal": "NONE", "reason": f"unknown_strategy_type:{strategy_type}"}

    if market_type == "spot" and signal.get("signal") == "SHORT":
        return {
            "signal": "NONE",
            "reason": "spot_short_unsupported",
            "indicators": snap,
        }

    signal["indicators"] = snap
    return signal


def _ema_pullback(snap: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    close = snap["close"]
    ema_fast = snap["ema_fast"]
    ema_slow = snap["ema_slow"]
    atr_v = snap["atr"] or 1e-9
    pullback_tol = float(params.get("pullback_atr_tol", 0.5))
    if ema_fast > ema_slow and abs(close - ema_fast) <= pullback_tol * atr_v and close >= ema_fast:
        return {"signal": "LONG", "reason": "ema_pullback_long"}
    if ema_fast < ema_slow and abs(close - ema_fast) <= pullback_tol * atr_v and close <= ema_fast:
        return {"signal": "SHORT", "reason": "ema_pullback_short"}
    return {"signal": "NONE", "reason": "no_ema_pullback"}


def _rsi_reversal(snap: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    rsi_v = snap["rsi"]
    close = snap["close"]
    oversold = float(params.get("rsi_oversold", 30))
    overbought = float(params.get("rsi_overbought", 70))
    if rsi_v <= oversold and close <= snap["boll_lower"]:
        return {"signal": "LONG", "reason": "rsi_oversold_boll"}
    if rsi_v >= overbought and close >= snap["boll_upper"]:
        return {"signal": "SHORT", "reason": "rsi_overbought_boll"}
    return {"signal": "NONE", "reason": "no_rsi_reversal"}


def _grid_dynamic(snap: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    lower = float(params.get("grid_lower", snap["boll_lower"]))
    upper = float(params.get("grid_upper", snap["boll_upper"]))
    close = snap["close"]
    mid = (lower + upper) / 2
    if close <= lower:
        return {"signal": "LONG", "reason": "grid_near_lower", "grid_bounds": [lower, upper]}
    if close >= upper:
        return {"signal": "SHORT", "reason": "grid_near_upper", "grid_bounds": [lower, upper]}
    if close < mid * 0.995:
        return {"signal": "LONG", "reason": "grid_below_mid", "grid_bounds": [lower, upper]}
    return {"signal": "NONE", "reason": "grid_idle", "grid_bounds": [lower, upper]}


def _custom_rule(snap: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    rules = params.get("rules") or []
    combine = (params.get("combine") or "AND").upper()
    if not rules:
        return {"signal": "NONE", "reason": "empty_custom_rules"}

    results: list[bool] = []
    for rule in rules:
        indicator = rule.get("indicator")
        op = rule.get("op", ">")
        threshold = float(rule.get("threshold", 0))
        value = snap.get(indicator)
        if value is None:
            results.append(False)
            continue
        if op == ">":
            results.append(float(value) > threshold)
        elif op == "<":
            results.append(float(value) < threshold)
        elif op == "==":
            results.append(abs(float(value) - threshold) < 1e-9)
        else:
            results.append(False)

    ok = all(results) if combine == "AND" else any(results)
    direction = (params.get("direction") or "LONG").upper()
    if ok:
        return {"signal": direction if direction in {"LONG", "SHORT"} else "LONG", "reason": "custom_rule_hit"}
    return {"signal": "NONE", "reason": "custom_rule_miss"}


def suggest_stops(
    side: str,
    entry: float,
    atr_v: float,
    sl_mult: float,
    tp_mult: float,
) -> tuple[float, float]:
    atr_v = max(atr_v, 1e-9)
    if side == "LONG":
        return entry - sl_mult * atr_v, entry + tp_mult * atr_v
    return entry + sl_mult * atr_v, entry - tp_mult * atr_v

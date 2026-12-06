from __future__ import annotations

from typing import Any

from app.backtest.news_filter import (
    MODES,
    build_verdict,
    entry_allowed,
    normalize_windows,
    to_epoch_seconds,
    ts_in_spans,
)
from app.backtest.report import compute_metrics, meets_launch_gate
from app.core.strategy_engine import evaluate_strategy, suggest_stops


def run_backtest(
    *,
    strategy_type: str,
    params: dict[str, Any],
    candles: list[dict],
    market_type: str = "futures",
    initial_equity: float = 10000.0,
    risk_per_trade_pct: float = 0.01,
    fee_bps: float = 4.0,
    slip_bps: float = 2.0,
    train_ratio: float = 0.7,
    news_windows: list[dict[str, Any]] | None = None,
    news_mode: str = "off",
    news_compare: bool = False,
) -> dict[str, Any]:
    """Event replay using the same evaluate_strategy as live. No separate signal impl.

    news_mode gates *new entries* by NewsIntel windows (exits/stops never gated):
      off | exclude (no entries inside a window) | only (entries only inside windows).
    news_compare=True additionally replays all three modes on identical candles and
    returns a side-by-side report + Gate-v1.0.8 §8 verdict.
    """
    if len(candles) < 50:
        return {"ok": False, "error": "insufficient candles"}
    if news_mode not in MODES:
        return {"ok": False, "error": f"invalid news_window_filter: {news_mode}"}

    spans = normalize_windows(news_windows)
    if news_mode != "off" and not spans:
        # no window data -> filtering is a no-op; surface it rather than silently pretending
        news_mode_eff = "off"
    else:
        news_mode_eff = news_mode

    sigcache: dict = {}

    def rp(seg: list[dict], fee: float = fee_bps, mode: str = news_mode_eff) -> dict[str, Any]:
        return _replay(
            strategy_type, params, seg, market_type, initial_equity, risk_per_trade_pct,
            fee, slip_bps, spans, mode, sigcache,
        )

    split = int(len(candles) * train_ratio)
    folds = [("train", candles[:split]), ("test", candles[split:])]
    # Simple 3-fold walk-forward on full series
    fold_size = max(50, len(candles) // 3)
    wf_results = []
    for i in range(3):
        start = i * (len(candles) - fold_size) // 2
        segment = candles[start : start + fold_size]
        if len(segment) < 50:
            continue
        wf_results.append(rp(segment))

    train_m = rp(folds[0][1])
    test_m = rp(folds[1][1])
    stress = rp(folds[1][1], fee=fee_bps * 1.5)  # cost sensitivity: fee x1.5
    for r in (train_m, stress, *wf_results):
        r.pop("trades", None)  # keep payload small; test fold keeps its trades

    gate = meets_launch_gate(test_m["metrics"])
    if float(stress["metrics"].get("realized_pnl") or 0) <= 0:
        gate["checks"]["cost_stress_positive"] = False
        gate["ok"] = False
    else:
        gate["checks"]["cost_stress_positive"] = True

    out: dict[str, Any] = {
        "ok": True,
        "train": train_m,
        "test": test_m,
        "walk_forward": wf_results,
        "cost_stress": stress,
        "launch_gate": gate,
        "news_window_filter": {
            "mode": news_mode,
            "effective_mode": news_mode_eff,
            "windows": len(spans),
            "note": None if (news_mode == "off" or spans) else "未提供/未找到事件窗，已按 off 回测",
        },
    }
    if news_compare or news_mode != "off":
        out["news_compare"] = compare_news_modes(
            strategy_type=strategy_type,
            params=params,
            candles=candles,
            split=split,
            spans=spans,
            market_type=market_type,
            initial_equity=initial_equity,
            risk_per_trade_pct=risk_per_trade_pct,
            fee_bps=fee_bps,
            slip_bps=slip_bps,
            sigcache=sigcache,
        )
    return out


def compare_news_modes(
    *,
    strategy_type: str,
    params: dict[str, Any],
    candles: list[dict],
    split: int,
    spans: list[tuple[float, float]],
    market_type: str,
    initial_equity: float,
    risk_per_trade_pct: float,
    fee_bps: float,
    slip_bps: float,
    sigcache: dict | None = None,
) -> dict[str, Any]:
    """Replay off/exclude/only on identical candles; deterministic (no randomness)."""
    segments = {"full": candles, "test": candles[split:]}
    report: dict[str, Any] = {"segments": {}, "windows": len(spans)}
    for seg_name, seg in segments.items():
        if len(seg) < 50:
            continue
        rows: dict[str, dict[str, Any]] = {}
        for mode in MODES:
            r = _replay(
                strategy_type, params, seg, market_type, initial_equity, risk_per_trade_pct,
                fee_bps, slip_bps, spans, mode, sigcache,
            )
            trades = r.pop("trades")
            n = len(trades)
            in_win = sum(1 for t in trades if t["open_in_window"])
            rows[mode] = {
                "metrics": r["metrics"],
                "equity_end": r["equity_end"],
                "trade_count": r["trade_count"],
                "blocked_entries": r["blocked_entries"],
                "window_sample_ratio": round(in_win / n, 4) if n else 0.0,
            }
        base = rows["off"]["window_sample_ratio"]
        seg_ts = [to_epoch_seconds(c.get("ts")) for c in seg]
        in_cnt = sum(1 for t in seg_ts if t is not None and ts_in_spans(t, spans))
        report["segments"][seg_name] = {
            "candles": len(seg),
            "window_candle_ratio": round(in_cnt / len(seg), 4),
            "baseline_window_sample_ratio": base,
            "modes": rows,
            "verdict": build_verdict(
                rows, initial_equity=initial_equity, baseline_window_sample_ratio=base
            ),
        }
    # primary verdict = full series (larger sample); test shown alongside
    primary = report["segments"].get("full") or next(iter(report["segments"].values()), None)
    report["verdict"] = primary["verdict"] if primary else {"status": "INCONCLUSIVE", "reasons": ["K线不足"]}
    return report


def _replay(
    strategy_type: str,
    params: dict[str, Any],
    candles: list[dict],
    market_type: str,
    initial_equity: float,
    risk_per_trade_pct: float,
    fee_bps: float,
    slip_bps: float,
    spans: list[tuple[float, float]] | None = None,
    news_mode: str = "off",
    sigcache: dict | None = None,
) -> dict[str, Any]:
    spans = spans or []
    key = (candles[0].get("ts"), len(candles), strategy_type)
    if sigcache is not None and key in sigcache:
        sigs = sigcache[key]
    else:
        sigs = {}
        for j in range(40, len(candles)):
            sigs[j] = evaluate_strategy(strategy_type, params, candles[: j + 1], market_type)
        if sigcache is not None:
            sigcache[key] = sigs
    equity = initial_equity
    curve = [equity]
    trades: list[dict[str, Any]] = []
    position: dict[str, Any] | None = None
    blocked = 0

    for i in range(40, len(candles)):
        sig = sigs[i]
        close = float(candles[i]["close"])
        ts = candles[i].get("ts")
        atr = float((sig.get("indicators") or {}).get("atr") or 0)
        direction = sig.get("signal")

        if position:
            hit_sl = (position["side"] == "LONG" and close <= position["sl"]) or (
                position["side"] == "SHORT" and close >= position["sl"]
            )
            hit_tp = (position["side"] == "LONG" and close >= position["tp"]) or (
                position["side"] == "SHORT" and close <= position["tp"]
            )
            # exits / stops are never gated by news windows (mirrors live evaluate_close)
            # Reverse-signal exit is OPT-IN (params.exit_on_reverse_signal, default False) — identical
            # semantics to live (TradingOrchestrator): off => only SL/TP close a position.
            reverse_exit = bool(params.get("exit_on_reverse_signal", False)) and (
                direction in {"LONG", "SHORT"} and direction != position["side"]
            )
            if hit_sl or hit_tp or reverse_exit:
                exit_px = close * (1 - slip_bps / 10000) if position["side"] == "LONG" else close * (
                    1 + slip_bps / 10000
                )
                pnl = (exit_px - position["entry"]) * position["qty"]
                if position["side"] == "SHORT":
                    pnl = (position["entry"] - exit_px) * position["qty"]
                fee = abs(exit_px * position["qty"]) * fee_bps / 10000
                pnl -= fee
                equity += pnl
                trades.append(
                    {
                        "pnl": pnl,
                        "side": position["side"],
                        "open_ts": position["open_ts"],
                        "close_ts": ts,
                        "open_in_window": position["in_window"],
                    }
                )
                curve.append(equity)
                position = None
                if reverse_exit and not (hit_sl or hit_tp):
                    continue  # live closes on the reverse signal and does not flip on the same event

        if position is None and direction in {"LONG", "SHORT"} and atr > 0:
            in_win = ts_in_spans(ts, spans) if spans else False
            if not entry_allowed(news_mode, in_win):
                blocked += 1
                continue
            sl_mult = float(params.get("sl_atr_mult", 1.5))
            tp_mult = float(params.get("tp_atr_mult", 2.5))
            sl, tp = suggest_stops(direction, close, atr, sl_mult, tp_mult)
            stop_dist = abs(close - sl)
            if stop_dist <= 0:
                continue
            risk_budget = equity * risk_per_trade_pct
            qty = risk_budget / stop_dist
            entry = close * (1 + slip_bps / 10000) if direction == "LONG" else close * (1 - slip_bps / 10000)
            fee = abs(entry * qty) * fee_bps / 10000
            equity -= fee
            position = {
                "side": direction,
                "entry": entry,
                "qty": qty,
                "sl": sl,
                "tp": tp,
                "open_ts": ts,
                "in_window": in_win,
            }
            curve.append(equity)

    metrics = compute_metrics(trades, curve)
    return {
        "metrics": metrics,
        "equity_end": equity,
        "trade_count": len(trades),
        "blocked_entries": blocked,
        "trades": trades,
    }

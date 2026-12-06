from __future__ import annotations

from decimal import Decimal
from typing import Any


def compute_metrics(trades: list[dict[str, Any]], equity_curve: list[float]) -> dict[str, Any]:
    if not trades:
        return {
            "trade_count": 0,
            "win_rate": Decimal("0"),
            "profit_factor": Decimal("0"),
            "expectancy": Decimal("0"),
            "max_drawdown": Decimal("0"),
            "sharpe": None,
            "calmar": None,
            "realized_pnl": Decimal("0"),
        }
    pnls = [float(t.get("pnl") or 0) for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_win = sum(wins) if wins else 0.0
    gross_loss = abs(sum(losses)) if losses else 0.0
    pf = (gross_win / gross_loss) if gross_loss > 0 else (999.0 if gross_win > 0 else 0.0)
    win_rate = len(wins) / len(pnls) if pnls else 0.0
    expectancy = sum(pnls) / len(pnls)

    peak = equity_curve[0] if equity_curve else 0.0
    max_dd = 0.0
    for e in equity_curve:
        peak = max(peak, e)
        if peak > 0:
            max_dd = max(max_dd, (peak - e) / peak)

    # naive sharpe on trade returns
    import statistics

    sharpe = None
    if len(pnls) >= 2 and statistics.pstdev(pnls) > 0:
        sharpe = (statistics.mean(pnls) / statistics.pstdev(pnls)) * (len(pnls) ** 0.5)
    calmar = (sum(pnls) / max_dd) if max_dd > 0 else None

    return {
        "trade_count": len(trades),
        "win_rate": Decimal(str(round(win_rate, 6))),
        "profit_factor": Decimal(str(round(pf, 6))),
        "expectancy": Decimal(str(round(expectancy, 6))),
        "max_drawdown": Decimal(str(round(max_dd, 6))),
        "sharpe": Decimal(str(round(sharpe, 6))) if sharpe is not None else None,
        "calmar": Decimal(str(round(calmar, 6))) if calmar is not None else None,
        "realized_pnl": Decimal(str(round(sum(pnls), 6))),
    }


def meets_launch_gate(metrics: dict[str, Any]) -> dict[str, Any]:
    """Suggested launch thresholds from PRD §11."""
    checks = {
        "profit_factor_gt_1_2": float(metrics.get("profit_factor") or 0) > 1.2,
        "max_drawdown_lt_20": float(metrics.get("max_drawdown") or 1) < 0.20,
        "trade_count_ge_30": int(metrics.get("trade_count") or 0) >= 30,
    }
    return {"ok": all(checks.values()), "checks": checks}

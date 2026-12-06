from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd


def candles_to_df(candles: list[dict]) -> pd.DataFrame:
    if not candles:
        return pd.DataFrame(columns=["ts", "open", "high", "low", "close", "volume"])
    df = pd.DataFrame(candles)
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df.dropna().reset_index(drop=True)


def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high, low, close = df["high"], df["low"], df["close"]
    prev_close = close.shift(1)
    tr = pd.concat(
        [(high - low), (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    return tr.rolling(period).mean()


def rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0).rolling(period).mean()
    loss = (-delta.clip(upper=0)).rolling(period).mean()
    rs = gain / loss.replace(0, np.nan)
    return 100 - (100 / (1 + rs))


def bollinger(series: pd.Series, period: int = 20, num_std: float = 2.0) -> tuple[pd.Series, pd.Series, pd.Series]:
    mid = series.rolling(period).mean()
    std = series.rolling(period).std()
    upper = mid + num_std * std
    lower = mid - num_std * std
    return lower, mid, upper


def compute_snapshot(candles: list[dict], params: dict[str, Any] | None = None) -> dict[str, Any]:
    params = params or {}
    df = candles_to_df(candles)
    if len(df) < 30:
        return {"ready": False, "reason": "insufficient_candles", "count": len(df)}

    ema_fast_n = int(params.get("ema_fast", 20))
    ema_slow_n = int(params.get("ema_slow", 50))
    atr_n = int(params.get("atr_period", 14))
    rsi_n = int(params.get("rsi_period", 14))
    boll_n = int(params.get("boll_period", 20))

    close = df["close"]
    snap = {
        "ready": True,
        "close": float(close.iloc[-1]),
        "ema_fast": float(ema(close, ema_fast_n).iloc[-1]),
        "ema_slow": float(ema(close, min(ema_slow_n, len(df) - 1)).iloc[-1]),
        "atr": float(atr(df, atr_n).iloc[-1]),
        "rsi": float(rsi(close, rsi_n).iloc[-1]),
        "volume_ma": float(df["volume"].rolling(20).mean().iloc[-1]),
        "volume": float(df["volume"].iloc[-1]),
        "recent_returns_pct": [],
    }
    lower, mid, upper = bollinger(close, boll_n)
    snap["boll_lower"] = float(lower.iloc[-1])
    snap["boll_mid"] = float(mid.iloc[-1])
    snap["boll_upper"] = float(upper.iloc[-1])

    rets = close.pct_change().dropna().tail(5) * 100
    snap["recent_returns_pct"] = [float(x) for x in rets.tolist()]
    return snap

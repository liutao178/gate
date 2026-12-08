from __future__ import annotations

from typing import Any

import httpx


async def fetch_gate_strategies(base_url: str) -> list[dict[str, Any]]:
    url = base_url.rstrip("/") + "/api/strategies"
    # trust_env=False: Windows system proxy must not intercept 127.0.0.1 (else 502).
    async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        payload = resp.json()
    data = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(data, list):
        raise ValueError("unexpected Gate strategies response")
    return data


def map_symbol(
    gate_symbol: str,
    symbol_map: dict[str, Any] | None,
    force_symbol: str | None,
    default_symbol: str,
) -> str:
    if force_symbol:
        return force_symbol
    mapped = (symbol_map or {}).get(gate_symbol)
    if mapped:
        return str(mapped)
    return default_symbol

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from app.core.news_intel.defaults import SEVERITY_RANK
from app.models import NiWindowState


def _union_symbols(a: list[str] | None, b: list[str] | None) -> list[str]:
    out: list[str] = []
    for src in (a or []), (b or []):
        for s in src:
            if s not in out:
                out.append(s)
    return out


def _scope_union(a: str | None, b: str | None) -> str:
    if a == "ALL" or b == "ALL":
        return "ALL"
    if a == "SYMBOL_SET" or b == "SYMBOL_SET":
        return "SYMBOL_SET"
    return a or b or "ALL"


def plan_merges(
    windows: list[NiWindowState],
    *,
    merge_gap_min: int,
    now: datetime,
) -> list[dict[str, Any]]:
    """Return merge ops: survivor keeps identity; absorbed get closed.

    Gap rule: if next.start - current.end < merge_gap_min (and overlapping counts as merge),
    absorb next into current.
    """
    gap = timedelta(minutes=max(0, int(merge_gap_min)))
    candidates = [
        w
        for w in windows
        if w.state not in {"CLOSED"} and w.end_at >= now - timedelta(hours=1)
    ]
    candidates.sort(key=lambda w: (w.start_at, w.window_id))
    if len(candidates) < 2:
        return []

    ops: list[dict[str, Any]] = []
    survivor = candidates[0]
    absorbed: list[NiWindowState] = []

    def flush() -> None:
        nonlocal survivor, absorbed
        if absorbed:
            ops.append(
                {
                    "survivor_id": survivor.window_id,
                    "absorbed_ids": [a.window_id for a in absorbed],
                    "start_at": survivor.start_at,
                    "end_at": survivor.end_at,
                    "severity": survivor.severity,
                    "scope": survivor.scope,
                    "symbols": list(survivor.symbols_json or []),
                    "title": survivor.title,
                    "merged_from": list(survivor.merged_from_json or [])
                    + [a.window_id for a in absorbed],
                    "event_ids": list(survivor.event_ids_json or []),
                }
            )
        absorbed = []

    for nxt in candidates[1:]:
        # distance between intervals (0 if overlap)
        if nxt.start_at <= survivor.end_at:
            dist = timedelta(0)
        else:
            dist = nxt.start_at - survivor.end_at
        if dist < gap:
            # absorb
            survivor.start_at = min(survivor.start_at, nxt.start_at)
            survivor.end_at = max(survivor.end_at, nxt.end_at)
            if SEVERITY_RANK.get(nxt.severity, 0) > SEVERITY_RANK.get(survivor.severity, 0):
                survivor.severity = nxt.severity
            survivor.scope = _scope_union(survivor.scope, nxt.scope)
            survivor.symbols_json = _union_symbols(survivor.symbols_json, nxt.symbols_json)
            titles = [t for t in [survivor.title, nxt.title] if t]
            survivor.title = " + ".join(dict.fromkeys(titles))[:256]
            eids = list(survivor.event_ids_json or [])
            for eid in nxt.event_ids_json or []:
                if eid not in eids:
                    eids.append(eid)
            survivor.event_ids_json = eids
            absorbed.append(nxt)
        else:
            flush()
            survivor = nxt
            absorbed = []
    flush()
    return ops

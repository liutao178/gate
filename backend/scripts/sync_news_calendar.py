"""Force one NewsIntel calendar refresh (templates + FOMC + macro releases).

Useful after changing the adapter, or to confirm a source works without waiting for the hourly
`calendar_poll_min` tick. The macro source is deliberately throttled (4h) and backs off after a
failure, so a plain run may report `skipped: fresh/backoff` — pass `--force` only when you really
need to re-fetch right now (ForexFactory rate-limits by IP: three quick fetches earned a 429).

    cd backend
    .\\.venv\\Scripts\\python -m scripts.sync_news_calendar
    .\\.venv\\Scripts\\python -m scripts.sync_news_calendar --force
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))


def _utc_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _run(force: bool) -> int:
    from app.core.news_intel.adapters import economic_calendar, fomc_calendar
    from app.core.news_intel.calendar_sync import seed_templates
    from app.database import SessionLocal

    now = _utc_naive()
    async with SessionLocal() as session:
        try:
            n = await seed_templates(session, now)
            print(f"templates     : {n}")
        except Exception as exc:  # noqa: BLE001
            print(f"templates     : FAILED {exc}")

        try:
            res = await fomc_calendar.sync_fomc_to_db(session, now=now)
            print(f"fomc          : ok created={res['created']} updated={res['updated']} total={res['total']}")
        except Exception as exc:  # noqa: BLE001
            print(f"fomc          : FAILED {exc}")

        if force:
            economic_calendar.reset_throttle()
        try:
            res = await economic_calendar.sync_ff_calendar_to_db(session, now=now)
            if res.get("skipped"):
                print(f"macro releases: skipped ({res['skipped']})")
            else:
                print(
                    "macro releases: ok "
                    f"created={res['created']} updated={res['updated']} total={res['total']} "
                    f"rows={res.get('rows')} usd={res.get('usd')} kept={res.get('kept')} "
                    f"fed={res.get('fed')} low={res.get('impact')} offlist={res.get('family')}"
                )
        except Exception as exc:  # noqa: BLE001
            print(f"macro releases: FAILED {exc}")
            return 1
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Refresh the NewsIntel calendar sources once.")
    ap.add_argument("--force", action="store_true", help="ignore the 4h refresh window / backoff")
    args = ap.parse_args()
    return asyncio.run(_run(args.force))


if __name__ == "__main__":
    raise SystemExit(main())

"""Compare all seven baseline portfolios: python -m scripts.compare_portfolios."""

import asyncio
import json
from concurrent.futures import ProcessPoolExecutor, as_completed

from scripts.portfolio_replay import CACHE, END, INITIAL, START, config, prepare, run_scenario

GROUPS = {"A": (2,), "B": (4,), "C": (9,), "D": (2, 4), "E": (2, 9), "F": (4, 9), "G": (2, 4, 9)}


def compare(group, settings, rows):
    selected = [row for row in rows if row["id"] in GROUPS[group]]
    data, rates, _, events = prepare(selected)
    return {mode: asyncio.run(run_scenario(settings, data, rates, events, touch))
            for mode, touch in (("open", False), ("touch", True))}


def main():
    settings, strategies = config()
    rows = [dict(row) for row in strategies]
    report = dict(start=START, end=int(END.timestamp()), initial=INITIAL, settings=settings,
                  strategies=rows, groups=GROUPS, results={})
    with ProcessPoolExecutor(max_workers=4) as workers:
        jobs = {workers.submit(compare, group, settings, rows): group for group in "GFDBECA"}
        for job in as_completed(jobs):
            group = jobs[job]
            result = job.result()
            report["results"][group] = result
            print(group, {mode: round(case["return_pct"], 3) for mode, case in result.items()}, flush=True)
    path = CACHE / "combinations-20261201.json"
    path.write_text(json.dumps(report, default=str, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()

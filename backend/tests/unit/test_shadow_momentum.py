import json

import httpx
import pytest

from scripts import shadow_momentum as shadow
from scripts.trend_study import BAR, SPLIT


def test_closed_bars_only_resume_and_preserve_positions(monkeypatch, tmp_path):
    start = int(SPLIT.timestamp())
    monkeypatch.setattr(shadow, "ROOT", tmp_path)
    monkeypatch.setattr(shadow, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(shadow.time, "time", lambda: start - 600)
    missing = False

    def respond(request):
        assert request.method == "GET" and request.url.host == "api.gateio.ws"
        first = int(request.url.params["from"])
        end = int(request.url.params["to"]) + 1
        if request.url.path.endswith("funding_rate"):
            rows = [] if missing else [dict(t=stamp + 1, r=.001) for stamp in range(first, end, 2 * BAR)]
        else:
            rows = []
            for stamp in range(first, end, BAR):
                price = 100 if stamp < start - 120 * BAR else 110
                rows.append(dict(t=stamp, o=price, h=price + 1, l=price - 1, c=price))
        return httpx.Response(200, json=rows)

    def latest():
        return json.loads((tmp_path / "latest.json").read_text())

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        shadow.observe(client, start - BAR)
        assert latest()["start"] == start and latest()["equity"] == 2000
        shadow.observe(client, start)
        assert not latest()["positions"]
        shadow.observe(client, start + BAR)
        opened = latest()
        assert set(opened["positions"]) == set(shadow.MULT)
        assert opened["funding"] == 0 and opened["fees"] > 0 and not opened["trades"]
        shadow.observe(client, start + BAR)
        assert latest() == opened
        missing = True
        with pytest.raises(ValueError, match="Missing funding"):
            shadow.observe(client, start + BAR * 3)
        assert latest() == opened
        missing = False
        shadow.observe(client, start + BAR * 3)
        assert latest()["funding"] > 0 and not latest()["trades"]
        assert all(position["opened"] == start for position in latest()["positions"].values())
        assert latest()["equity"] == pytest.approx(opened["equity"] - latest()["funding"])
        assert latest()["fees"] == opened["fees"]
        assert len(list(tmp_path.glob("report-*.json"))) == 4

import json
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from app.backtest.paper_ema import BASE, PaperAccount
from scripts import shadow_ema
from scripts.long_ema import stats


def bar(ts, low=49999, high=50001):
    return SimpleNamespace(ts=ts, open=50000, high=high, low=low, close=50000)


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_paper_ledger_restores_position_and_resolves_stop_first(direction):
    account = PaperAccount()
    signal = (direction, 50000, 500, BASE)
    account.step(bar(60), signal)
    assert account.position["qty"] == 100
    restored = PaperAccount(**json.loads(json.dumps(asdict(account))))
    restored.step(bar(120, 48000, 52000), signal)
    assert restored.position is None
    assert restored.trades[0]["reason"] == "SL"
    assert restored.trades[0]["exit_fee"] > 0
    assert restored.trades[0]["slippage"] > 0
    assert restored.cash == pytest.approx(2000 + restored.trades[0]["net"])
    restored.step(bar(180), signal)
    assert restored.position is None
    result = stats(restored, 60, 300)
    assert result["max_losses"] == 1 and result["unrecovered"]


def test_shadow_rejects_missing_minutes_and_skips_repeated_poll(monkeypatch):
    state = dict(cursor=60, accounts={key: asdict(PaperAccount()) for key in shadow_ema.PARAMS},
                 pending={}, signals=dict.fromkeys(shadow_ema.PARAMS, 0), equity={}, observed_minutes=0)
    def decide(*args):
        return {"original": ("LONG", 50000, 500, BASE)}, {"decisions": {
            "original": dict(direction="LONG", reason="pending"),
            "filtered": dict(direction="LONG", reason="hourly"),
        }}

    monkeypatch.setattr(shadow_ema, "decide", decide)
    with pytest.raises(ValueError, match="Missing"):
        shadow_ema.advance(state, [vars(bar(120))], {}, 180)
    assert state["cursor"] == 60
    shadow_ema.advance(state, [vars(bar(60))], {}, 120)
    assert state["accounts"]["original"]["position"] is None
    shadow_ema.advance(state, [vars(bar(120))], {}, 180)
    shadow_ema.advance(state, [vars(bar(120))], {}, 180)
    assert state["observed_minutes"] == 2
    assert state["accounts"]["original"]["position"]["opened"] == 120
    assert state["accounts"]["filtered"]["position"] is None
    assert [point["ts"] for point in state["history"]] == [120, 180]
    assert [item["reason"] for item in state["decisions"]] == ["filled", "hourly", "pending", "hourly"]
    shadow_ema.advance(state, [vars(bar(180))], {}, 240)
    assert state["decisions"][2]["reason"] == "occupied"


def test_higher_timeframe_ignores_forming_bar():
    history = [dict(ts=index*3600) for index in range(151)]
    assert shadow_ema.closed(history, 150*3600+120, 3600) == history[:-1]
    with pytest.raises(ValueError, match="Incomplete"):
        shadow_ema.closed(history[1:], 150*3600+120, 3600)

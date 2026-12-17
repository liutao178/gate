"""Market feed: boot history backfill and the WS→REST degradation path.

Two silent-failure classes are covered here:

1. `bus.klines` starts empty after every restart, so no strategy fires until 40 live bars
   accumulate (15m = 10h, 1h = 40h, 4h never — the WS only subscribes 5m/15m/1h).
   `MarketFeed.backfill_once` fixes that over REST.
2. The old `_tick_rest` re-published the *cached* price and synthesised flat bars from it, so a
   frozen market looked fresh and ATR-derived stops shrank. It must publish the exchange price
   and leave `bus.klines` alone.
"""

from __future__ import annotations

import time
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.core import market_feed as mf_mod
from app.core.gate_client import gate_client
from app.core.market_feed import NEEDED_BARS, MarketFeed
from app.core.notifier import notifier
from app.core.shared_bus import bus


def _settings(**kw) -> SimpleNamespace:
    base = {"mock_market": False, "execution_mode": "TESTNET", "allowed_symbols_json": ["BTC_USDT"]}
    base.update(kw)
    return SimpleNamespace(**base)


def _bars(count: int, *, start: int = 1_700_000_000, step: int = 900, price: float = 40000.0):
    return [
        {
            "ts": start + i * step,
            "open": price,
            "high": price + 10,
            "low": price - 10,
            "close": price + (i % 5),
            "volume": 1.0,
        }
        for i in range(count)
    ]


@pytest.fixture
def feed() -> MarketFeed:
    return MarketFeed()


# --------------------------------------------------------------------- merge_klines
def test_live_kline_rejects_late_bar_but_updates_current_bar():
    key = "BTC_USDT:15m"
    previous, current = _bars(2, start=1797392700)
    bus.append_kline(key, previous)
    bus.append_kline(key, current)
    assert not bus.append_kline(key, {**previous, "close": 123})
    updated = {**current, "close": 40002}
    assert bus.append_kline(key, updated)
    assert bus.get_klines("BTC_USDT", "15m") == [previous, updated]


def test_merge_klines_appends_ascending_history():
    bus.append_kline("BTC_USDT:15m", {"ts": 100, "close": 1})
    accepted = bus.merge_klines("BTC_USDT:15m", [{"ts": 200, "close": 2}, {"ts": 300, "close": 3}])

    assert accepted == 2
    assert [c["ts"] for c in bus.get_klines("BTC_USDT", "15m")] == [100, 200, 300]


def test_merge_klines_never_rewrites_older_history():
    bus.append_kline("BTC_USDT:15m", {"ts": 500, "close": 9})
    accepted = bus.merge_klines(
        "BTC_USDT:15m", [{"ts": 300, "close": 3}, {"ts": 400, "close": 4}, {"ts": 600, "close": 6}]
    )

    # 300/400 are older than the live buffer's tail: dropping them keeps indicators stable.
    assert accepted == 1
    assert [c["ts"] for c in bus.get_klines("BTC_USDT", "15m")] == [500, 600]


def test_merge_klines_replaces_the_live_partial_bar():
    bus.append_kline("BTC_USDT:15m", {"ts": 900, "close": 1, "volume": 0.1})
    bus.merge_klines("BTC_USDT:15m", [{"ts": 900, "close": 2, "volume": 5.0}])

    bars = bus.get_klines("BTC_USDT", "15m")
    assert len(bars) == 1
    assert bars[0]["close"] == 2


# --------------------------------------------------------------------- backfill
async def test_backfill_fills_every_timeframe(feed, monkeypatch):
    calls: list[tuple[str, str]] = []

    async def fake_candles(settings, symbol, timeframe, *, limit=300):  # noqa: ANN001
        calls.append((symbol, timeframe))
        return _bars(120)

    monkeypatch.setattr(gate_client, "get_candlesticks", fake_candles)

    report = await feed.backfill_once(_settings(), ["BTC_USDT", "ETH_USDT"])

    assert report["failed"] == []
    assert set(report["filled"]) == {
        "BTC_USDT:5m", "BTC_USDT:15m", "BTC_USDT:1h", "BTC_USDT:4h",
        "ETH_USDT:5m", "ETH_USDT:15m", "ETH_USDT:1h", "ETH_USDT:4h",
    }
    assert len(calls) == 8
    # 4h is the case that could never warm up from the WS alone.
    assert len(bus.get_klines("BTC_USDT", "4h")) == 120
    assert len(bus.get_klines("BTC_USDT", "15m")) >= NEEDED_BARS


async def test_backfill_keeps_going_when_one_pair_fails(feed, monkeypatch):
    async def fake_candles(settings, symbol, timeframe, *, limit=300):  # noqa: ANN001
        if timeframe == "4h":
            raise RuntimeError("Gate HTTP 429")
        return _bars(60)

    monkeypatch.setattr(gate_client, "get_candlesticks", fake_candles)

    report = await feed.backfill_once(_settings(), ["BTC_USDT"])

    assert [f.split(":")[0] + ":" + f.split(":")[1] for f in report["failed"]] == ["BTC_USDT:4h"]
    assert len(bus.get_klines("BTC_USDT", "15m")) == 60
    assert bus.get_klines("BTC_USDT", "4h") == []


async def test_backfill_does_not_touch_a_mock_market(feed, monkeypatch):
    async def fake_candles(*a, **kw):  # noqa: ANN002, ANN003
        raise AssertionError("mock market must not call the exchange")

    # The guard lives inside the client method, so it must be exercised unpatched.
    assert await gate_client.get_candlesticks(_settings(mock_market=True), "BTC_USDT", "15m") == []

    # …and the backfill must not even ask when the feed is simulated.
    monkeypatch.setattr(gate_client, "get_candlesticks", fake_candles)
    assert await feed._backfill_attempt(_settings(mock_market=True)) is True
    assert feed._backfill_done is True
    assert bus.kline_backfill.get("skipped") == "mock_market"


# --------------------------------------------------------------------- REST fallback
async def test_rest_fallback_publishes_the_exchange_price(feed, monkeypatch):
    async def fake_meta(symbol, settings=None):  # noqa: ANN001
        return {"symbol": symbol, "raw": {"last_price": "80000.5", "mark_price": "80010"}}

    monkeypatch.setattr(gate_client, "get_market_meta", fake_meta)
    bus.set_price("BTC_USDT", Decimal("95000"), Decimal("95000"))

    await feed._tick_rest(_settings(), ["BTC_USDT"])

    # The whole point: the fallback must not republish the cached 95000.
    assert bus.latest_prices["BTC_USDT"] == Decimal("80000.5")
    assert bus.latest_marks["BTC_USDT"] == Decimal("80010")
    assert feed._last_price_ok_ms > 0


async def test_rest_fallback_does_not_synthesise_candles(feed, monkeypatch):
    async def fake_meta(symbol, settings=None):  # noqa: ANN001
        return {"symbol": symbol, "raw": {"last_price": "80000", "mark_price": "80000"}}

    monkeypatch.setattr(gate_client, "get_market_meta", fake_meta)

    for _ in range(5):
        await feed._tick_rest(_settings(), ["BTC_USDT"])

    # Flat synthetic bars here used to collapse ATR and shrink every ATR-derived stop.
    assert bus.get_klines("BTC_USDT", "15m") == []


async def test_rest_fallback_ignores_meta_without_a_price(feed, monkeypatch):
    async def fake_meta(symbol, settings=None):  # noqa: ANN001
        return {"symbol": symbol}  # DRY_RUN stub: no `raw`, no price

    monkeypatch.setattr(gate_client, "get_market_meta", fake_meta)
    bus.set_price("BTC_USDT", Decimal("95000"), Decimal("95000"))

    await feed._tick_rest(_settings(), ["BTC_USDT"])

    assert bus.latest_prices["BTC_USDT"] == Decimal("95000")
    assert feed._last_price_ok_ms == 0  # nothing fresh happened, so staleness must stay latched


# --------------------------------------------------------------------- degradation
def test_ws_silence_is_measured_from_connect_before_the_first_message(feed):
    feed._last_ws_msg_ms = 0
    feed._ws_started_at = 1_000.0

    # A WS that connected 31s ago and never delivered anything counts as dead.
    assert feed._ws_silent_seconds(now=1_031.0) > mf_mod.WS_SILENT_SECONDS
    assert feed._ws_silent_seconds(now=1_010.0) < mf_mod.WS_SILENT_SECONDS


def test_ws_silence_prefers_the_last_message(feed):
    feed._last_ws_msg_ms = 1_000_000  # = 1000.0 s
    feed._ws_started_at = 999.0

    assert feed._ws_silent_seconds(now=1_010.0) == pytest.approx(10.0)


def test_stale_market_blocks_opens_and_labels_the_source(feed):
    feed._last_price_ok_ms = 0
    feed._refresh_market_state(5000, ["BTC_USDT"])

    assert bus.open_blocked_stale_market is True
    assert bus.market_source in {"gate-ws-stale", "gate-ws-error"}


def test_fresh_ws_price_opens_the_gate(feed):
    bus.set_price("BTC_USDT", Decimal("100"), Decimal("100"))
    feed._last_price_ok_ms = bus.price_ts_ms["BTC_USDT"]
    feed._refresh_market_state(5000, ["BTC_USDT"])

    assert bus.open_blocked_stale_market is False
    assert bus.market_source == "gate-ws"


def test_fresh_rest_price_still_blocks_opens(feed):
    """Fail-closed: a real REST quote keeps stops honest but must not re-open entries."""
    bus.set_price("BTC_USDT", Decimal("100"), Decimal("100"))
    feed._last_price_ok_ms = bus.price_ts_ms["BTC_USDT"]
    feed._rest_fallback = True

    feed._refresh_market_state(5000, ["BTC_USDT"])

    assert bus.market_source == "gate-rest"
    assert bus.open_blocked_stale_market is True


def test_rest_fallback_with_a_stale_quote_is_named_stale(feed):
    feed._rest_fallback = True
    feed._last_price_ok_ms = 1
    feed._refresh_market_state(5000, ["BTC_USDT"])

    assert bus.market_source == "gate-rest-stale"
    assert bus.open_blocked_stale_market is True


def test_ws_error_is_surfaced_in_the_source_label(feed):
    feed._ws_error = "gate_ws import failed: no module named gate_ws"
    feed._last_price_ok_ms = 0

    feed._refresh_market_state(5000, ["BTC_USDT"])

    assert bus.market_source == "gate-ws-error"
    assert bus.open_blocked_stale_market is True


# ------------------------------------------------------------ freshness scope
# Regression: a symbol tracked only for the dashboard quotes every ~15s on Gate testnet. Requiring
# every tracked symbol to be fresh (<3s) closed the gate for the symbols we actually trade, and the
# dashboard blamed the WS. `tradeable` narrows the requirement to what we could open on.


def _stale(symbol: str, *, age_ms: int = 30_000) -> None:
    bus.set_price(symbol, Decimal("100"), Decimal("100"))
    bus.price_ts_ms[symbol] = int(time.time() * 1000) - age_ms


def test_a_quiet_symbol_with_no_strategy_cannot_close_the_gate(feed):
    bus.set_price("BTC_USDT", Decimal("100"), Decimal("100"))
    _stale("SOL_USDT")
    feed._last_price_ok_ms = bus.price_ts_ms["BTC_USDT"]

    feed._refresh_market_state(5000, ["BTC_USDT", "SOL_USDT"], {"BTC_USDT"})

    assert bus.open_blocked_stale_market is False
    assert bus.market_source == "gate-ws"
    assert bus.stale_symbols == []


def test_a_stale_symbol_we_do_trade_still_blocks_everything(feed):
    bus.set_price("BTC_USDT", Decimal("100"), Decimal("100"))
    _stale("SOL_USDT")
    feed._last_price_ok_ms = bus.price_ts_ms["BTC_USDT"]

    feed._refresh_market_state(5000, ["BTC_USDT", "SOL_USDT"], {"SOL_USDT"})

    assert bus.open_blocked_stale_market is True
    assert bus.market_source == "gate-ws-stale"
    # Named, so the banner can say which symbol instead of blaming the socket.
    assert bus.stale_symbols == ["SOL_USDT"]


def test_no_running_strategy_leaves_the_gate_to_the_feed(feed):
    bus.set_price("BTC_USDT", Decimal("100"), Decimal("100"))
    _stale("SOL_USDT")
    feed._last_price_ok_ms = bus.price_ts_ms["BTC_USDT"]

    feed._refresh_market_state(5000, ["BTC_USDT", "SOL_USDT"], set())

    # Nothing can open, so no symbol is "required". A dead feed must still close the gate.
    assert bus.open_blocked_stale_market is False
    feed._last_price_ok_ms = 0
    feed._refresh_market_state(5000, ["BTC_USDT", "SOL_USDT"], set())
    assert bus.open_blocked_stale_market is True


def test_without_tradeable_the_old_all_symbols_rule_applies(feed):
    """Direct callers (and the other tests here) keep the strict, unscoped behaviour."""
    bus.set_price("BTC_USDT", Decimal("100"), Decimal("100"))
    _stale("SOL_USDT")
    feed._last_price_ok_ms = bus.price_ts_ms["BTC_USDT"]

    feed._refresh_market_state(5000, ["BTC_USDT", "SOL_USDT"])

    assert bus.open_blocked_stale_market is True
    assert bus.stale_symbols == ["SOL_USDT"]


# ------------------------------------------------------- WS candlestick subscribe shape
# Regression: the feed sent `[[interval, contract]]`; Gate answers that with
# `error: {code: 1, message: "request payload does not follow ..."}`. `subscribe()` only enqueues a
# frame, so nothing raised and the candlestick channel never delivered a single bar — every bar
# built after boot carried volume 0 while `volume_ma` (backfilled) looked normal.


def test_candle_subscriptions_send_one_pair_per_frame():
    payloads = mf_mod._candle_subscriptions(["ETH_USDT", "BTC_USDT"])

    assert payloads, "no subscriptions built"
    for payload in payloads:
        assert isinstance(payload, list)
        assert len(payload) == 2, f"server rejects nested/odd payloads: {payload!r}"
        assert payload[0] in mf_mod.WS_CANDLE_TFS
        assert payload[1] in {"ETH_USDT", "BTC_USDT"}


def test_candle_subscriptions_cover_every_ws_timeframe_and_symbol():
    payloads = mf_mod._candle_subscriptions(["ETH_USDT", "BTC_USDT"])

    assert len(payloads) == len(mf_mod.WS_CANDLE_TFS) * 2
    assert ("4h" not in {p[0] for p in payloads}), "4h is ticker/backfill only by design"


async def test_degradation_alerts_once_and_recovery_requests_a_gap_fill(feed, monkeypatch):
    emitted: list[dict] = []

    async def fake_emit(**kw):  # noqa: ANN003
        emitted.append(kw)

    async def fake_meta(symbol, settings=None):  # noqa: ANN001
        return {"symbol": symbol, "raw": {"last_price": "100", "mark_price": "100"}}

    monkeypatch.setattr(notifier, "emit", fake_emit)
    monkeypatch.setattr(gate_client, "get_market_meta", fake_meta)

    await feed._enter_degraded(_settings(), ["BTC_USDT"])
    await feed._enter_degraded(_settings(), ["BTC_USDT"])
    assert [e["event_key"] for e in emitted] == ["WS_DISCONNECT"]
    assert feed._rest_fallback is True

    await feed._leave_degraded()
    await feed._leave_degraded()
    assert [e["event_key"] for e in emitted] == ["WS_DISCONNECT", "WS_RECOVERED"]
    assert feed._rest_fallback is False
    # The outage left a hole in the bar series; the backfill loop is asked to refill it.
    assert feed._gap_fill_requested is True


# --------------------------------------------------------------------- warm-up visibility
async def test_strategy_progress_exposes_warm_up(feed, monkeypatch):
    class _Scalars:
        def all(self):
            return [
                SimpleNamespace(
                    id=1,
                    symbol="BTC_USDT",
                    timeframe="15m",
                    market_type="futures",
                    strategy_type="EMA_PULLBACK",
                    params_json={},
                    version=1,
                    status="RUNNING",
                    archived=False,
                )
            ]

    class _Session:
        async def scalars(self, _stmt):
            return _Scalars()

    bus.append_kline("BTC_USDT:15m", {"ts": 900, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1})
    await feed._evaluate_strategies(_Session())

    progress = bus.kline_progress["BTC_USDT:15m"]
    assert progress["bars"] == 1
    assert progress["needed"] == NEEDED_BARS
    assert progress["eta_min"] == (NEEDED_BARS - 1) * 15  # 15m bars still to wait
    assert bus.status_snapshot()["kline_progress"]["BTC_USDT:15m"]["needed"] == NEEDED_BARS

    candles = _bars(NEEDED_BARS)
    bus.merge_klines("BTC_USDT:15m", candles)
    monkeypatch.setattr(feed._rng, "random", lambda: 0.0)
    monkeypatch.setattr(mf_mod, "evaluate_strategy", lambda *args: {"signal": "LONG"})
    await feed._evaluate_strategies(_Session())
    event = bus.event_queue.get_nowait()
    assert event.snapshot["bar_ts"] == candles[-1]["ts"]


# --------------------------------------------------------------------- live bar volume
def test_ticker_bars_do_not_invent_volume(feed):
    """A tick carries a price only. Fabricated volume reached the chart AND the AI prompt."""
    now = 1_700_000_000.0
    for _ in range(5):
        feed._update_candle("BTC_USDT", "15m", 900, 40000.0, now)

    bars = bus.get_klines("BTC_USDT", "15m")
    assert bars and all(bar["volume"] == 0 for bar in bars)


def test_candle_volume_is_adopted_and_survives_later_ticks(feed):
    now = 1_700_000_000.0
    bucket = int(now // 900) * 900
    feed._update_candle("BTC_USDT", "15m", 900, 40000.0, now)

    feed._apply_candle_volume("BTC_USDT:15m", bucket, 42.5)
    feed._update_candle("BTC_USDT", "15m", 900, 40010.0, now + 1)

    assert bus.get_klines("BTC_USDT", "15m")[-1]["volume"] == 42.5


def test_new_bar_carries_the_backfilled_partial_volume(feed):
    now = 1_700_000_000.0
    bucket = int(now // 900) * 900
    bus.merge_klines(
        "BTC_USDT:15m",
        [{"ts": bucket, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 7.0}],
    )

    feed._update_candle("BTC_USDT", "15m", 900, 40000.0, now)

    assert feed._candle_buckets["BTC_USDT:15m"]["volume"] == 7.0


def test_mock_feed_supplies_its_own_volume(feed):
    now = 1_700_000_000.0
    feed._update_candle("BTC_USDT", "15m", 900, 40000.0, now, volume_delta=1.5)
    feed._update_candle("BTC_USDT", "15m", 900, 40010.0, now + 1, volume_delta=1.5)

    assert bus.get_klines("BTC_USDT", "15m")[-1]["volume"] == 3.0


# ------------------------------------------------------- backfill vs the live feed's first bar
async def test_backfill_rebuilds_a_buffer_the_live_feed_opened_first(feed, monkeypatch):
    """A WS candle can land before the REST history: the monotonic merge would then drop all of it."""
    live_ts = 1_700_000_000 - (1_700_000_000 % 900)
    bus.append_kline("BTC_USDT:15m", {"ts": live_ts, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 3})

    async def fake_candles(_s, _symbol, _tf, *, limit=300):  # noqa: ANN001
        return _bars(300)  # oldest..newest, all before/at the live bar

    monkeypatch.setattr(gate_client, "get_candlesticks", fake_candles)

    await feed.backfill_once(_settings(), ["BTC_USDT"])

    # Without the rebuild this would be 1 bar (everything older than the live tail is dropped).
    assert len(bus.get_klines("BTC_USDT", "15m")) == 300


async def test_backfill_keeps_a_synced_buffer(feed, monkeypatch):
    """Once the buffer is strategy-ready, history is never rewritten mid-session."""
    for i in range(NEEDED_BARS + 5):
        bus.append_kline(
            "BTC_USDT:15m",
            {"ts": 1_700_000_000 + i * 900, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1},
        )

    async def fake_candles(_s, _symbol, _tf, *, limit=300):  # noqa: ANN001
        return _bars(300, start=1_000_000_000)

    monkeypatch.setattr(gate_client, "get_candlesticks", fake_candles)

    await feed.backfill_once(_settings(), ["BTC_USDT"])

    assert len(bus.get_klines("BTC_USDT", "15m")) == NEEDED_BARS + 5


async def test_backfill_is_not_done_while_the_buffer_is_short(feed, monkeypatch):
    async def thin_history(_s, _symbol, _tf, *, limit=300):  # noqa: ANN001
        return _bars(5, start=1_700_000_000)  # a freshly listed contract: the exchange has little

    monkeypatch.setattr(gate_client, "get_candlesticks", thin_history)

    done = await feed._backfill_attempt(_settings())

    assert done is False
    assert bus.kline_backfill["short"], bus.kline_backfill
    assert feed._backfill_done is False  # so the loop retries instead of declaring victory


# ------------------------------------------------------- mock -> live transition
def test_switching_to_a_real_feed_drops_simulated_bars(feed):
    feed.seed_mock_history()
    assert bus.klines["BTC_USDT:15m"]
    feed._backfill_done = True

    feed._reset_market_buffers("mock -> live")

    assert bus.klines == {}
    assert feed._candle_buckets == {}  # a stale mock OHLC would make the first real tick a huge bar
    assert feed._backfill_done is False
    assert feed._gap_fill_requested is True

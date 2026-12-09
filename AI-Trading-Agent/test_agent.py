import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier, Event
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import pytest
import httpx

from agent import State, Supervisor, state_for
from chat import respond
from config import IST, OHLCV, Settings, standard_day
from market import (MarketError, MarketObserver, ReadOnlySDK, aggregate, correct_candle, ingest,
                    missing_minutes, quote, valid_bar)
from paper import ExecutionAgent, Ticket, manage_account
from research import analysis, exact_labels, replay_capital, seed_strategies, technical, train
from store import Store, get, put

DAY = datetime(2026, 12, 9, 10, 0, tzinfo=IST)
NOW = int(DAY.timestamp())


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "paper.sqlite3")


@pytest.fixture
def env(store):
    settings = Settings(watchlist=["SBIN"], risk_fraction=0.02, fee_bps=10, spread_bps=4,
                        slippage_bps=0, exposure_fraction=0.9)
    engine = ExecutionAgent()
    with store.connect(write=True) as db:
        put(db, "calendar", DAY.date().isoformat())
        put(db, "verified_symbols", ["SBIN"])
        put(db, "supervisor", {"status": "RUNNING", "intent": "RUN", "ts": NOW})
        save_quote(db)
    return engine, settings


def save_quote(db, ts=NOW, price=100.0, depth=100):
    db.execute("INSERT OR REPLACE INTO quotes VALUES(?,?,?,?,?,?,?,?,?)",
               ("SBIN", ts, price, price - 0.05, price + 0.05, depth, depth, 100000, "{}"))
    return db.execute("SELECT * FROM quotes WHERE symbol='SBIN'").fetchone()


def candles(days=2):
    rng = np.random.default_rng(41)
    values = []
    for day_offset in range(days):
        day = datetime(2026, 2, 2, 9, 15, tzinfo=IST) + timedelta(days=day_offset)
        if not standard_day(day.date()):
            continue
        start = int(day.timestamp())
        close = 100 * np.exp(np.cumsum(rng.normal(0, 0.0015, 375)))
        for i, price in enumerate(close):
            opening = close[max(0, i - 1)]
            values.append((start + i * 60, opening, max(opening, price) + 0.01,
                           min(opening, price) - 0.01, price, 1000 + i))
    return pd.DataFrame(values, columns=["ts", *OHLCV]).set_index("ts")


@pytest.mark.parametrize("intent,healthy,ready,exposure,state", [
    ("IDLE", True, False, False, State.READY), ("RUN", True, True, False, State.RUNNING),
    ("RUN", True, False, False, State.DEGRADED), ("PAUSE", True, True, False, State.PAUSED),
    ("STOP", False, False, True, State.STOPPING), ("STOP", False, False, False, State.STOPPED),
    ("EMERGENCY", True, True, False, State.EMERGENCY_STOP),
])
def test_supervisor_state(intent, healthy, ready, exposure, state):
    assert state_for(intent, healthy, ready, exposure) == state


def test_config_validates_horizon_indicators_and_calendar():
    for values in ({"horizon": 20}, {"ema": [2, 5, 4, 200]}, {"watchlist": ["X/Y"]}, {"square_off": "16:00"}):
        with pytest.raises(ValueError):
            Settings(**values)
    assert not standard_day(datetime(2026, 1, 26).date())
    assert not standard_day(datetime(2027, 1, 4).date())


def test_no_external_order_route():
    sdk = ReadOnlySDK("local-test-key", "http://127.0.0.1:5000", None)
    try:
        for method in (sdk._post, sdk._make_request):
            with pytest.raises(MarketError, match="Read-only"):
                method("placeorder", {})
    finally:
        sdk.close()


def test_sdk_history_and_stream_wire_contract(monkeypatch):
    monkeypatch.setenv("OPENALGO_API_KEY", "local-test-key")
    observer = MarketObserver()
    observer.sdk.client.close()
    fixed = int(datetime.now(IST).timestamp())
    messages = iter([
        {"type": "auth", "status": "success", "broker": "shoonya"},
        {"type": "subscribe", "status": "success", "subscriptions": [{"symbol": "SBIN", "status": "success"}]},
        {"type": "market_data", "symbol": "SBIN", "exchange": "NSE",
         "data": {"shoonya_timestamp": fixed, "ltp": 100}},
    ])
    seen = []
    class Socket:
        def send(self, value):
            seen.append(json.loads(value))
        def recv(self):
            return json.dumps(next(messages))
        def close(self, timeout):
            pass
    import market
    monkeypatch.setattr(market.websocket, "create_connection", lambda *args, **kwargs: Socket())
    stop = Event()
    observer.stream(["SBIN"], stop, lambda tick: (seen.append(tick), stop.set()), seen.append)
    assert seen[0]["action"] == "authenticate"
    assert seen[1]["symbols"] == [{"exchange": "NSE", "symbol": "SBIN"}]
    assert seen[2] == "Shoonya depth subscribed" and seen[3][2] == 100
    def response(request):
        sent = json.loads(request.content)
        assert request.url.path == "/api/v1/history" and sent["source"] == "api"
        return httpx.Response(200, json={"status": "success", "data": [
            dict(timestamp=NOW, open=100, high=102, low=98, close=101, volume=500)]})
    with httpx.Client(transport=httpx.MockTransport(response)) as client:
        observer.sdk.client = client
        result = observer.history("SBIN", "1m", DAY.date(), DAY.date())
    assert result.index[0] == NOW and result.iloc[0].close == 101


def test_quote_freshness_and_depth():
    payload = {"shoonya_timestamp": NOW * 1000, "ltp": 100, "volume": 1000, "depth": {
        "buy": [{"price": 99.95, "quantity": 20}], "sell": [{"price": 100.05, "quantity": 24}]}}
    q = quote("SBIN", payload, NOW)
    assert q[:8] == ("SBIN", NOW, 100, 99.95, 100.05, 20, 24, 1000)
    assert quote("SBIN", payload, NOW + 61) is None
    assert quote("SBIN", {"ltp": 100}, NOW) is None


def test_candle_store_deduplicates_and_audits_conflicts(store):
    frame = candles(1).iloc[:7]
    result = ingest(store, "SBIN", "1m", frame, "api", NOW)
    assert result == {"added": 7, "invalid": 0, "conflicts": 0}
    assert ingest(store, "SBIN", "1m", frame, "csv", NOW)["conflicts"] == 0
    replacement = frame.copy()
    replacement.iloc[0, -1] = 300
    assert ingest(store, "SBIN", "1m", replacement, "csv", NOW)["conflicts"] == 1
    assert store.candles("SBIN", "1m").iloc[0].volume == 1000
    assert len(store.rows("SELECT * FROM audit")) == 2
    assert not valid_bar(NOW, (1, 2, 1, 1, 100), "1m", NOW + 60)
    assert not valid_bar(NOW + 60, (1, 2, 1, 1, 100), "1m", NOW)
    assert len(aggregate(frame, 5)) == 1
    assert aggregate(frame.drop(frame.index[0]), 5).empty
    day = datetime.fromtimestamp(frame.index[0], IST).date()
    assert missing_minutes(frame.index, day, day, NOW)[0]["missing_minutes"] == 368


def test_correction_keeps_raw_data_and_invalidates_models(store):
    frame = candles(1).iloc[:7]
    ingest(store, "SBIN", "1m", frame, "api", NOW)
    ts = int(frame.index[0])
    corrected = [*frame.iloc[0].tolist()[:4], 300.0]
    with store.connect(write=True) as db:
        seed_strategies(db)
        put(db, "intent", "EMERGENCY")
        put(db, "active_model_15", "previous")
    correct_candle(store, "SBIN", "1m", ts, corrected, "Reconciled to supplied exchange evidence", NOW)
    assert store.candles("SBIN", "1m").iloc[0].volume == 300
    with store.connect(write=True) as db:
        assert db.execute("SELECT volume FROM candles WHERE ts=?", (ts,)).fetchone()[0] == 1000
        assert get(db, "active_model_15") is None and get(db, "intent") == "EMERGENCY"
        with pytest.raises(Exception, match="append-only"):
            db.execute("DELETE FROM candles WHERE ts=?", (ts,))


def test_indicators_have_session_vwap_correct_ema_and_no_future_data():
    f = aggregate(candles(6), 5)
    settings = Settings(ema=(2, 3, 5, 8), atr=3, rsi=3)
    calculated = technical(f, settings)
    assert calculated.fast.iloc[1] == pytest.approx(f.close.iloc[0] / 3 + f.close.iloc[1] * 2 / 3)
    first_of_day = calculated.iloc[75]
    assert first_of_day.vwap == pytest.approx((first_of_day.high + first_of_day.low + first_of_day.close) / 3)
    unit = f.copy()
    for col in OHLCV[:4]:
        unit[col] = np.arange(len(unit)) + 10.0
    ref = technical(unit, settings)
    assert ref.rsi.iloc[12] == 100
    assert ref.atr.iloc[12] == pytest.approx(1 - (2 / 3) ** 10 / 3)
    shortened = technical(f.iloc[:215], settings)
    pd.testing.assert_frame_equal(calculated.iloc[:215], shortened)


def test_outcomes_do_not_cross_sessions_or_missing_candles():
    complete = aggregate(candles(), 5)
    with_gap = complete.drop(complete.index[4])
    labels = exact_labels(with_gap, 15)
    assert np.isnan(labels[1])
    assert np.isnan(labels[73])
    assert labels[5] == pytest.approx(with_gap.close.iloc[8] / with_gap.close.iloc[5] - 1)


def test_fill_partial_exit_and_net_cash_reconcile(store, env):
    engine, s = env
    with store.connect(write=True) as db:
        accepted = engine.submit(db, s, 1, "SBIN", Ticket(side="BUY", qty=10, stop=9500, target=11000), NOW)
        assert accepted["status"] == "OPEN"
        assert engine.submit(db, s, 1, "SBIN", Ticket(side="BUY", qty=1, stop=9500), NOW)["status"] == "REJECTED"
        engine.tick(db, s, save_quote(db, NOW + 1, depth=28), NOW + 1)
        assert db.execute("SELECT qty FROM positions").fetchone()[0] == 7
        engine.tick(db, s, save_quote(db, NOW + 2), NOW + 2)
        assert db.execute("SELECT qty FROM positions").fetchone()[0] == 10
        assert engine.submit(db, s, 1, "SBIN", Ticket(side="SELL", qty=4), NOW + 2)["status"] == "OPEN"
        engine.tick(db, s, save_quote(db, NOW + 3, price=102), NOW + 3)
        assert db.execute("SELECT qty FROM positions").fetchone()[0] == 6
        engine.tick(db, s, save_quote(db, NOW + 4, price=111), NOW + 4)
        assert db.execute("SELECT status FROM positions").fetchone()[0] == "CLOSED"
        assert db.execute("SELECT cash FROM accounts").fetchone()[0] == 1000000 + db.execute("SELECT sum(net) FROM trades").fetchone()[0]
        assert db.execute("SELECT count(*) FROM trades").fetchone()[0] == 2
        assert db.execute("SELECT status FROM signals").fetchone()[0] == "EXIT"
    assert store.integrity()["account_cash_errors"] == []


def test_limit_needs_depth_through_price_and_supports_cancel(store, env):
    engine, s = env
    with store.connect(write=True) as db:
        outcome = engine.submit(db, s, 1, "SBIN", Ticket(side="BUY", qty=5, kind="LIMIT", price=10000, stop=9700), NOW)
        assert outcome["status"] == "OPEN"
        engine.tick(db, s, save_quote(db, NOW + 1, 99.95), NOW + 1)
        assert db.execute("SELECT filled FROM orders").fetchone()[0] == 0
        engine.amend(db, s, outcome["order"], {"price": 9930}, NOW + 1)
        engine.tick(db, s, save_quote(db, NOW + 2, 99.1, 8), NOW + 2)
        assert db.execute("SELECT filled FROM orders").fetchone()[0] == 2
        engine.cancel(db, outcome["order"], NOW + 2, "Test cancel")
        assert tuple(db.execute("SELECT status,reserve FROM orders").fetchone()) == ("CANCELLED", 0)


@pytest.mark.parametrize("kind, price", [("SL", 10500), ("SL-M", None)])
def test_stop_order_remains_pending_until_trigger(store, env, kind, price):
    engine, s = env
    with store.connect(write=True) as db:
        ticket = Ticket(side="BUY", qty=1, kind=kind, trigger=10200, price=price, stop=9900)
        assert engine.submit(db, s, 1, "SBIN", ticket, NOW)["status"] == "OPEN"
        engine.tick(db, s, save_quote(db, NOW + 1, 101), NOW + 1)
        assert db.execute("SELECT status FROM orders").fetchone()[0] == "OPEN"
        engine.tick(db, s, save_quote(db, NOW + 2, 103), NOW + 2)
        assert db.execute("SELECT status FROM orders").fetchone()[0] == "FILLED"


def test_protection_remains_active_during_pause(store, env):
    engine, s = env
    with store.connect(write=True) as db:
        engine.submit(db, s, 1, "SBIN", Ticket(side="BUY", qty=3, stop=9700), NOW)
        engine.tick(db, s, save_quote(db, NOW + 1), NOW + 1)
        put(db, "supervisor", {"status": "PAUSED", "intent": "PAUSE", "ts": NOW + 2})
        result = engine.submit(db, s, 1, "SBIN", Ticket(side="BUY", qty=1, stop=9500), NOW + 2, source="AUTO")
        assert result["status"] == "REJECTED"
        engine.tick(db, s, save_quote(db, NOW + 3, 96), NOW + 3)
        assert db.execute("SELECT reason FROM trades").fetchone()[0] == "Protective stop"


def test_stale_calendar_short_and_daily_loss_fail_closed(store, env):
    engine, s = env
    with store.connect(write=True) as db:
        assert engine.submit(db, s, 1, "SBIN", Ticket(side="SELL", qty=1), NOW)["status"] == "REJECTED"
        put(db, "calendar", None)
        assert engine.submit(db, s, 1, "SBIN", Ticket(side="BUY", qty=1, stop=9000), NOW)["status"] == "REJECTED"
        put(db, "calendar", DAY.date().isoformat())
        assert engine.submit(db, s, 1, "SBIN", Ticket(side="BUY", qty=1, stop=9000), NOW + 60)["status"] == "REJECTED"
        s = s.model_copy(update={"daily_loss": 1})
        engine.submit(db, s, 1, "SBIN", Ticket(side="BUY", qty=2, stop=9900), NOW)
        engine.tick(db, s, save_quote(db, NOW + 1), NOW + 1)
        engine.tick(db, s, save_quote(db, NOW + 2, 95), NOW + 2)
        assert "Daily loss" in engine.submit(db, s, 1, "SBIN", Ticket(side="BUY", qty=1, stop=9000), NOW + 2)["reason"]


def test_concurrent_orders_do_not_duplicate(store, env):
    engine, s = env
    barrier = Barrier(2)
    def place():
        barrier.wait()
        with store.connect(write=True) as db:
            return engine.submit(db, s, 1, "SBIN", Ticket(side="BUY", qty=1, stop=9500), NOW)["status"]
    with ThreadPoolExecutor(2) as threads:
        assert sorted(f.result() for f in (threads.submit(place), threads.submit(place))) == ["OPEN", "REJECTED"]


def test_account_reset_preserves_history(store):
    with store.connect(write=True) as db:
        manage_account(db, "funds", 1, amount=10000)
        new = manage_account(db, "reset", 1)
    assert new == 2
    original, replacement = store.rows("SELECT * FROM accounts ORDER BY id")
    assert (original["archived"], original["cash"]) == (1, 1010000)
    assert (replacement["parent"], replacement["cash"]) == (1, 1000000)
    assert store.integrity() == {"sqlite": "ok", "foreign_key_errors": 0, "account_cash_errors": [],
                                 "order_fill_errors": [], "position_quantity_errors": [], "trade_pnl_errors": []}


def test_walk_forward_trains_real_models_in_isolation(store):
    settings = Settings(watchlist=["SBIN"])
    frame = candles(55)
    ingest(store, "SBIN", "1m", frame, "test", NOW)
    assert len(analysis(store, "SBIN", settings, limit=45000)) >= 2500
    output = train(store, settings)
    row = store.rows("SELECT * FROM models")[0]
    assert row["id"] == output["model"] and row["horizon"] == 15
    assert len(json.loads(row["metrics"])["folds"]) == 3
    assert (store.path.parent / "models" / row["path"]).is_file()
    with store.connect() as db:
        assert bool(get(db, "active_model_15")) == bool(row["approved"])


def test_backtest_capital_replay_respects_costs_parallel_positions_and_loss_limit():
    limits = Settings(max_positions=1, risk_fraction=0.01, daily_loss=10, fee_bps=10)
    records = [
        dict(symbol="A", entry_ts=NOW, ts=NOW + 300, entry=10000, exit=9800, stop=9800, reason="Stop"),
        dict(symbol="B", entry_ts=NOW, ts=NOW + 300, entry=10000, exit=11000, stop=9800, reason="Target"),
        dict(symbol="C", entry_ts=NOW + 600, ts=NOW + 900, entry=10000, exit=11000, stop=9800, reason="Target"),
    ]
    results, cash, drawdown = replay_capital(records, 1000000, limits)
    assert [t["symbol"] for t in results] == ["A"]
    assert results[0]["net_inr"] < -10
    assert drawdown == 1000000 - cash


def test_chat_previews_orders_without_submitting_and_blocks_index(store, env):
    _, settings = env
    order = respond(store, settings, 1, "Please paper buy 2 SBIN stop 95 target 108", NOW)
    assert order.kind == "submit"
    assert order.payload["ticket"] == Ticket(side="BUY", qty=2, stop=9500, target=10800).model_dump()
    assert not store.rows("SELECT id FROM orders")
    assert not store.rows("SELECT id FROM jobs")
    assert "market index" in respond(store, settings, 1, "buy 1 nifit50", NOW).message
    assert "short sales disabled" in respond(store, settings, 1, "sell 2 SBIN", NOW).message
    assert "Fresh Shoonya quote required" in respond(store, settings, 1, "buy 2 SBIN stop 95", NOW + 90).message
    assert respond(store, settings, 1, "buy 2 SBIN stop 95 and sell 3 ITC", NOW).kind is None


def test_chat_analysis_and_backtest_use_saved_records(store, env):
    _, settings = env
    with store.connect(write=True) as db:
        seed_strategies(db)
    assert "indicator analysis needs historical data" in respond(store, settings, 1, "analyze SBIN", NOW).message.lower()
    frame = aggregate(candles(2), 5)
    ingest(store, "SBIN", "5m", frame, "test", NOW)
    reply = respond(store, settings, 1, "analyse SBIN", NOW)
    assert "VWAP" in reply.message and "RSI" in reply.message and "Patterns:" in reply.message
    draft = respond(store, settings, 1, "backtest ORB", NOW)
    assert draft.kind == "backtest" and "Opening range breakout" in draft.message
    assert not store.rows("SELECT id FROM jobs")
    assert "no completed exits" in respond(store, settings, 1, "performance", NOW).message


def test_dashboard_navigation(monkeypatch, tmp_path):
    from streamlit.testing.v1 import AppTest
    monkeypatch.setenv("PAPER_DATA_DIR", str(tmp_path))
    demo = Store(tmp_path / "agent.sqlite3")
    with demo.connect(write=True) as db:
        put(db, "supervisor", {"status": "DEGRADED", "intent": "IDLE", "ts": int(time.time()),
                               "reason": "Configure the OpenAlgo API key in .env"})
    near_day = datetime.now(IST).replace(hour=9, minute=15, second=0, microsecond=0) - timedelta(days=1)
    history_data = aggregate(candles(1), 5).iloc[:30].copy()
    history_data.index = history_data.index - history_data.index[0] + int(near_day.timestamp())
    ingest(demo, "SBIN", "5m", history_data, "fixture")
    app = AppTest.from_file(str(Path(__file__).with_name("dashboard.py")), default_timeout=20).run()
    assert not app.exception
    metrics = {element.label: element.value for element in app.metric}
    assert metrics["Worker"] == "Online"
    assert metrics["Automatic entries"] == "Idle"
    assert metrics["Market data"] == "API key required"
    nav = app.sidebar.radio[0]
    for label in nav.options:
        app.sidebar.radio[0].set_value(label).run()
        assert not app.exception, label
        if label == "Market data history":
            assert len(app.get("plotly_chart")) == 1
    app.sidebar.radio[0].set_value("Paper accounts").run()
    app.text_input[0].set_value("Research")
    app.button[0].click().run()
    assert not app.exception
    assert len(Store(tmp_path / "agent.sqlite3").rows("SELECT id FROM accounts")) == 2
    app.sidebar.radio[0].set_value("Paper Desk Chat").run()
    app.chat_input[0].set_value("backtest EMA crossover").run()
    assert not app.exception
    assert not demo.rows("SELECT id FROM jobs")
    confirmation = next(button for button in app.button if button.label == "Confirm paper backtest")
    confirmation.click().run()
    assert not app.exception
    assert demo.rows("SELECT kind,state FROM jobs") == [{"kind": "backtest", "state": "QUEUED"}]

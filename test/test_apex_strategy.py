import sqlite3
from contextlib import closing
from threading import Event
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest

from strategies.examples import apex


def candles(index):
    steps = np.arange(len(index))
    close = 100 + 0.025 * steps + 5 * np.sin(steps / 11)
    return pd.DataFrame(
        {
            "open": close - 0.2,
            "high": close + 0.7,
            "low": close - 0.8,
            "close": close,
            "volume": 1_000 + steps,
        },
        index=index,
    )


def test_htf_and_signals_are_invariant_to_future_candles():
    data = candles(pd.date_range("2026-11-20 09:15", periods=600, freq="5min", tz=apex.IST))
    cutoff = 542
    complete = apex.apex_signal_matrix_pro(data)
    prefix = apex.apex_signal_matrix_pro(data.iloc[:cutoff])
    pd.testing.assert_frame_equal(prefix, complete.iloc[:cutoff])


def test_history_normalization_discards_bad_rows_and_deduplicates():
    start = pd.Timestamp("2026-12-14 09:15", tz=apex.IST)
    data = candles(pd.date_range(start, periods=2, freq="5min"))
    rows = data.to_dict("records")
    rows[0]["timestamp"] = start.timestamp()
    rows[1]["timestamp"] = (start + apex.BAR).timestamp() * 1000
    result = apex.candles_from(
        {
            "status": "success",
            "data": [*rows, rows[1], {**rows[0], "timestamp": "bad"}],
        }
    )
    pd.testing.assert_frame_equal(result, data.rename_axis("timestamp"), check_freq=False)
    with pytest.raises(apex.RetryLater, match="columns"):
        apex.candles_from(data.drop(columns="volume"))
    with pytest.raises(apex.RetryLater, match="429"):
        apex.candles_from({"status": "error", "code": 429})
    assert apex.candles_from({"status": "error", "error_type": "no_data"}).empty


def test_runner_waits_for_settle_and_rejects_missing_candles(monkeypatch):
    start = pd.Timestamp("2026-12-14 09:15", tz=apex.IST)
    data = candles(pd.date_range(start, periods=3, freq="5min"))
    client = Mock()
    client.history.return_value = data
    client.timings.return_value = {
        "status": "success",
        "data": [
            {
                "exchange": "NSE",
                "start_time": int(start.timestamp() * 1000),
                "end_time": int((start + pd.Timedelta(hours=6, minutes=15)).timestamp() * 1000),
            }
        ],
    }
    real_engine = apex.apex_signal_matrix_pro
    engine = Mock(wraps=real_engine)
    monkeypatch.setattr(apex, "apex_signal_matrix_pro", engine)
    with closing(sqlite3.connect(":memory:")) as db:
        runner = apex.ApexRunner(client, apex.Journal(db, ["test"]), Event())
        runner.market.history = data.iloc[:0]
        runner.tick(start + apex.BAR)
        client.history.assert_not_called()
        runner.tick(start + apex.BAR + apex.SETTLE)
        assert engine.call_args.args[0].index.tolist() == [start]
        runner.tick(start + apex.BAR + apex.SETTLE)
        assert engine.call_count == 1
        client.history.return_value = data.drop(data.index[1])
        with pytest.raises(apex.RetryLater, match="gap"):
            runner.tick(start + 2 * apex.BAR + apex.SETTLE)
        assert engine.call_count == 1
        client.placeorder.assert_not_called()


def test_holiday_does_not_fetch_or_order():
    client = Mock()
    client.timings.return_value = {"status": "success", "data": []}
    with closing(sqlite3.connect(":memory:")) as db:
        runner = apex.ApexRunner(client, apex.Journal(db, ["test"]), Event())
        runner.tick(pd.Timestamp("2026-12-13 12:00", tz=apex.IST))
    client.history.assert_not_called()
    client.placeorder.assert_not_called()


@pytest.mark.parametrize("side", [1, -1])
def test_paper_position_and_target_exit_survive_restart(tmp_path, side):
    client = Mock()
    bar = apex.ist_now().floor("5min")
    deadline = apex.ist_now() + pd.Timedelta(minutes=10)
    plan = {
        "side": side,
        "entry_bar": bar.isoformat(),
        "signal_entry": 100,
        "stop": 100 - 2 * side,
        "tp1": 100 + 2 * side,
        "tp2": 100 + 4 * side,
        "tp3": 100 + 6 * side,
        "trail": 100 - 2 * side,
        "reached": 0,
        "exit_reason": None,
        "rr": 2,
    }
    path = tmp_path / "apex.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        journal = apex.Journal(db, ["paper"])
        apex.Execution(client, journal).submit(bar, 100, None, plan, "entry", deadline)
    with closing(sqlite3.connect(path)) as db:
        journal = apex.Journal(db, ["paper"])
        position = journal.state["position"]
        assert position["side"] == side and position["fill_price"] == 100
        assert journal.state["last_bar"] == bar.isoformat()
        exit_bar = bar + apex.BAR
        exit_price = 100 + 7 * side
        rows = pd.DataFrame(
            [
                {
                    "close": exit_price,
                    "buy_signal": False,
                    "sell_signal": False,
                    "long_score": 75,
                    "short_score": 75,
                }
            ],
            index=[exit_bar],
        )
        managed = apex.manage_position(position, rows, {side: pd.Series([100], index=[exit_bar])})
        assert managed["reached"] == 3 and managed["exit_reason"] == "TP3"
        apex.Execution(client, journal).submit(exit_bar, exit_price, managed, None, "TP3", deadline)
        assert journal.state["position"] is None
        assert db.execute("SELECT count(*) FROM fills").fetchone()[0] == 2
    client.placeorder.assert_not_called()


@pytest.mark.parametrize("acknowledged", [True, False])
def test_live_pending_recovers_without_submitting_twice(monkeypatch, tmp_path, acknowledged):
    monkeypatch.setattr(apex, "PAPER_TRADING", False)
    monkeypatch.setattr(apex, "TRADE_SYMBOL", "ABC")
    monkeypatch.setattr(apex, "TRADE_EXCHANGE", "NSE")
    client = Mock()
    client.analyzerstatus.return_value = {"status": "success", "data": {"analyze_mode": False}}
    client.openposition.return_value = {"status": "success", "quantity": "0"}
    client.placeorder.return_value = (
        {"status": "success", "orderid": "123"}
        if acknowledged
        else {"status": "error", "error_type": "timeout"}
    )
    order = {
        "orderid": "123",
        "symbol": "ABC",
        "exchange": "NSE",
        "product": "MIS",
        "action": "BUY",
        "quantity": "1",
        "order_status": "open",
        "average_price": 0,
    }
    client.orderstatus.return_value = {"status": "success", "data": order}
    stamp = apex.ist_now()
    plan = {"side": 1}
    path = tmp_path / "live.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        journal = apex.Journal(db, ["mock-live"])
        with pytest.raises(apex.RetryLater):
            apex.Execution(client, journal).submit(
                stamp, 100, None, plan, "entry", stamp + apex.BAR
            )
        assert journal.state["position"] is None and journal.state["pending"]
    with closing(sqlite3.connect(path)) as db:
        journal = apex.Journal(db, ["mock-live"])
        if acknowledged:
            order.update(order_status="complete", average_price=102)
            client.openposition.return_value["quantity"] = "1"
            apex.Execution(client, journal).reconcile()
            assert journal.state["position"]["fill_price"] == 102
            assert journal.state["pending"] is None
        else:
            with pytest.raises(apex.RetryLater, match="outcome is unknown"):
                apex.Execution(client, journal).reconcile()
            assert journal.state["pending"]
        client.placeorder.assert_called_once_with(
            strategy="Apex Signal Matrix Pro",
            symbol="ABC",
            exchange="NSE",
            action="BUY",
            price_type="MARKET",
            product="MIS",
            quantity=1,
        )

from contextlib import nullcontext
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

from services.agent import paper_commands as paper


def payload(**changes):
    return {"symbol": "SBIN", "side": "BUY", "quantity": 2, "limit": "750",
            "request_id": "a" * 32, **changes}


def test_refuses_live_mode_and_index(monkeypatch):
    manager = Mock()
    monkeypatch.setattr(paper, "OrderManager", manager)
    monkeypatch.setattr(paper, "get_analyze_mode", lambda: False)
    assert paper.submit_paper_command("operator", "shoonya", payload())[1] == 409
    monkeypatch.setattr(paper, "get_analyze_mode", lambda: True)
    assert paper.submit_paper_command("operator", "shoonya", payload(symbol="BANKNIFTY"))[1] == 400
    assert paper.submit_paper_command("operator", "other", payload())[1] == 403
    manager.assert_not_called()


def test_uses_only_sandbox_manager_and_checks_sell_coverage(monkeypatch):
    monkeypatch.setattr(paper, "get_analyze_mode", lambda: True)
    monkeypatch.setattr(paper, "_standard_session", lambda _: True)
    monkeypatch.setattr(paper, "_ORDERS", SimpleNamespace(hold=lambda *a, **kw: nullcontext()))
    monkeypatch.setattr(paper, "position_lock", lambda *a: nullcontext())
    monkeypatch.setattr(paper, "db_session", Mock())
    pending = Mock()
    pending.first.return_value = None
    pending.filter.return_value.all.return_value = []
    monkeypatch.setattr(paper, "SandboxOrders", SimpleNamespace(query=Mock(filter_by=Mock(return_value=pending)),
                                                             order_status=Mock()))
    positions = Mock()
    positions.all.return_value = []
    monkeypatch.setattr(paper, "SandboxPositions", SimpleNamespace(query=Mock(filter_by=Mock(return_value=positions))))
    manager = Mock()
    manager.return_value.place_order.return_value = True, {"status": "success", "orderid": "paper1"}, 200
    monkeypatch.setattr(paper, "OrderManager", manager)
    result, status = paper.submit_paper_command("operator", "shoonya", payload())
    assert result == {"status": "success", "mode": "analyze", "orderid": "paper1"}
    assert status == 200
    order = manager.return_value.place_order.call_args.args[0]
    assert (order["price_type"], order["product"], order["exchange"], order["price"]) == ("LIMIT", "MIS", "NSE", Decimal("750"))
    assert paper.submit_paper_command("operator", "shoonya", payload(side="SELL"))[1] == 409
    positions.all.return_value = [SimpleNamespace(symbol="ITC", quantity=85, average_price=Decimal("110"))]
    assert paper.submit_paper_command("operator", "shoonya", payload())[1] == 409
    pending.first.return_value = SimpleNamespace(symbol="SBIN", action="BUY", quantity=2, price=Decimal("750"),
                                                 orderid="paper1")
    assert paper.submit_paper_command("operator", "shoonya", payload())[0]["orderid"] == "paper1"
    assert manager.call_count == 1


def test_calendar_requires_verified_regular_session(monkeypatch):
    stamp = datetime(2026, 12, 9, 10, 30, tzinfo=paper._IST)
    monkeypatch.setattr(paper, "get_market_timings_for_date", lambda _: [])
    assert not paper._standard_session(stamp)
    start = int(stamp.replace(hour=9, minute=15).timestamp() * 1000)
    end = int(stamp.replace(hour=15, minute=30).timestamp() * 1000)
    monkeypatch.setattr(paper, "get_market_timings_for_date",
                        lambda _: [{"exchange": "NSE", "start_time": start, "end_time": end}])
    assert paper._standard_session(stamp)
    assert not paper._standard_session(stamp.replace(hour=15))
    assert not paper._standard_session(stamp.replace(year=2027))

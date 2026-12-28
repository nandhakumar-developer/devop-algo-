import json
from types import SimpleNamespace

import pytest

from openscript_host import openscript_runner as runner
from openscript_host.template_targets import TargetCoordinator, snapshot


def configuration():
    stop = {
        "units": "Points",
        "trigger": 5,
        "plus": 1,
        "enabled": False,
        "steps": [
            {"loss": 5, "trigger": 10, "frequency": 2},
            {"loss": 4, "trigger": 15, "frequency": 2},
            {"loss": 3, "trigger": 20, "frequency": 1},
        ],
    }
    return {
        "entryStrategy": "buysell_template.oscript",
        "quantity": 3,
        "units": "Points",
        "tif": "DAY",
        "more": {"shadow": "none"},
        "targets": [
            {"quantity": 1, "loss": 5, "profit": profit, "selection": "custom", "stop": stop}
            for profit in (10, 20, 30)
        ],
    }


def coordinator():
    config = configuration()
    frozen = snapshot("test", "TEST_3TARGET_3STEP", config["entryStrategy"], config)
    config["targets"][0]["stop"]["steps"][0]["loss"] = 99
    assert frozen["targets"][0]["stop"]["steps"][0]["loss"] == 5
    result = TargetCoordinator(frozen, {"lotSize": 1, "tickSize": 0.05})
    result.reset(1)
    return result


def test_confirmed_fills_and_independent_trailing():
    targets = coordinator()
    targets.entry_fill(1, 100)
    assert [row.allocated for row in targets.targets] == [1, 0, 0]
    targets.entry_fill(2, 101)
    assert [row.allocated for row in targets.targets] == [1, 1, 1]
    assert targets.triggered(106) is None
    assert [row.stop for row in targets.targets] == pytest.approx([101, 102, 102])
    assert targets.triggered(111) == 0
    assert [row.step for row in targets.targets] == [0, 1, 1]
    assert targets.reserve(0) == 1
    targets.pending = {"id": "first"}
    with pytest.raises(ValueError, match="reservation"):
        targets.reserve(None)
    targets.exit_fill(1)
    targets.release("filled")
    assert [row.remaining for row in targets.targets] == [0, 1, 1]
    assert targets.triggered(116) is None
    assert targets.targets[1].step == 2
    assert targets.triggered(121) == 1
    assert targets.targets[2].step == 3
    assert targets.triggered(118) == 2


def test_rejected_and_partial_exit_only_reduce_confirmed_quantity():
    targets = coordinator()
    targets.entry_fill(3, 100)
    assert targets.reserve(None) == 3
    targets.pending = {"id": "close"}
    targets.exit_fill(1)
    assert [row.reserved for row in targets.targets] == [0, 1, 1]
    assert targets.quantity == 2
    targets.release("cancelled")
    assert sum(row.reserved for row in targets.targets) == 0
    assert targets.reserve(1) == 1
    targets.pending = {"id": "rejected"}
    targets.release("rejected")
    assert targets.quantity == 2
    assert targets.reserve(None) == 2


def test_script_close_waits_for_target_and_closes_only_the_remainder():
    held = object.__new__(runner.Session)
    held.targets = coordinator()
    held.targets.entry_fill(3, 100)
    held.targets.reserve(0)
    held.targets.pending = {"id": "target", "flattening": False, "cancel_sent": False}
    calls = []
    held.options = SimpleNamespace(strategy_name="test")
    held.client = SimpleNamespace(
        cancelorder=lambda **kwargs: (
            calls.append(("cancel", kwargs["order_id"])) or {"status": "success"}
        )
    )

    def send(effects, index, when, *, closing, flattening):
        calls.append(("close", effects[0].arguments[1], flattening))

    held._send_target_order = send
    close = [SimpleNamespace(name="close")]
    candle = SimpleNamespace(time=1, close=120)
    held._target_bar(close, 1, candle)
    held._target_bar([], 2, candle)
    assert calls == [("cancel", "target")]
    held.targets.exit_fill(1)
    held.targets.release("filled")
    held._target_bar([], 3, candle)
    assert calls[-1] == ("close", 2, True)


def test_stop_strategies_are_copied_and_unsupported_modes_refused():
    config = configuration()
    config["targets"][1]["stop"]["enabled"] = True
    with pytest.raises(ValueError, match="simulated"):
        snapshot("test", "test", config["entryStrategy"], config)


def test_engine_close_signature_creates_only_the_reserved_exit():
    from openscript.strategy.intents import IntentBar, OrderFrame
    from openscript.strategy.ledger import Ledger

    ledger = Ledger()
    position = SimpleNamespace(line=1, column=1)
    bar = IntentBar(index=0, time=1.0)
    bought = ledger.place("buy", ["entry", 3], bar, position)
    assert bought.refusal is None
    entry = bought.intents[0]
    ledger.deliver(
        OrderFrame(
            intent_id=entry.intent_id,
            status="filled",
            filled_qty=3,
            avg_fill_price=100,
        )
    )
    ledger.settle()
    assert ledger.size() == 3
    closed = ledger.place("close", [None, 1], IntentBar(index=1, time=2.0), position)
    assert closed.refusal is None
    assert len(closed.intents) == 1
    assert closed.intents[0].side == "sell"
    assert closed.intents[0].qty == 1
    assert ledger.size() == 3  # intent placement alone is never a fill


def test_runner_fold_allocates_confirmed_entry_and_releases_rejected_exit():
    from openscript.strategy.intents import IntentBar, OrderFrame
    from openscript.strategy.ledger import Ledger

    held = object.__new__(runner.Session)
    held.targets = coordinator()
    held.ledger = Ledger()
    held.engine = SimpleNamespace(OrderFrame=OrderFrame)
    position = SimpleNamespace(line=1, column=1)
    entry = held.ledger.place("buy", ["entry", 3], IntentBar(index=0, time=1.0), position)
    identifier = entry.intents[0].intent_id
    held._open, held._orders, held._shares = {identifier}, {identifier: "buy"}, {}
    held.targets.pending = {"id": "buy", "closing": False, "filled": 0}
    held._read_execution = lambda _: ("working", 1, 100)
    held._fold()
    held._fold()
    assert [target.allocated for target in held.targets.targets] == [1, 0, 0]
    held._read_execution = lambda _: ("filled", 3, 101)
    held._fold()
    assert [target.allocated for target in held.targets.targets] == [1, 1, 1]
    assert held.targets.pending is None

    assert held.targets.reserve(0) == 1
    closed = held.ledger.place("close", [None, 1], IntentBar(index=1, time=2.0), position)
    identifier = closed.intents[0].intent_id
    held._open.add(identifier)
    held._orders[identifier] = "sell"
    held.targets.pending = {"id": "sell", "closing": True, "filled": 0}
    held._read_execution = lambda _: ("rejected", 0, None)
    held._fold()
    assert held.targets.quantity == 3 and held.ledger.size() == 3
    assert held.targets.halted and not held.targets.uncertain
    assert not any(target.reserved for target in held.targets.targets)


def test_target_journal_keeps_confirmed_and_reserved_quantities(tmp_path, monkeypatch):
    from services.openscript_deployment import deployment_id

    monkeypatch.chdir(tmp_path)
    targets = coordinator()
    deployment = deployment_id("buysell_template.oscript", "BANKNIFTY", "NSE", "5m")
    targets.set_journal(deployment)
    targets.entry_fill(3, 100)
    targets.reserve(0)
    targets.pending = {"id": "exit-1"}
    targets.persist()
    disk = json.loads(targets.journal.read_text(encoding="utf-8"))
    assert disk["pending"]["id"] == "exit-1"
    assert [(row["remaining"], row["reserved"]) for row in disk["targets"]] == [
        (1, 1),
        (1, 0),
        (1, 0),
    ]
    targets.uncertain = True
    targets.persist()
    with pytest.raises(ValueError, match="uncertain"):
        coordinator().set_journal(deployment)


def test_deployment_persists_an_independent_snapshot(tmp_path, monkeypatch):
    from contextlib import nullcontext

    from database import settings_db, strategy_parameters_db, token_db_enhanced
    from services import openscript_instrument_service, openscript_run_config

    source = SimpleNamespace(
        id="sample",
        owner="owner",
        kind="strategy",
        name="TEST_3TARGET_3STEP",
        version=1,
        config=configuration(),
    )
    monkeypatch.setattr(
        strategy_parameters_db,
        "Session",
        lambda: nullcontext(SimpleNamespace(get=lambda *_: source)),
    )
    monkeypatch.setattr(settings_db, "get_analyze_mode", lambda: True)
    monkeypatch.setattr(
        token_db_enhanced, "get_symbol_info", lambda *_: SimpleNamespace(contract_value=1)
    )
    monkeypatch.setattr(
        openscript_instrument_service,
        "get_instrument_facts",
        lambda *_: {"instrument": {"lotSize": 1, "tickSize": 0.05}},
    )
    monkeypatch.setattr(openscript_run_config, "CONFIG_FILE", tmp_path / "configs.json")
    args = ("buysell_template.oscript", "BANKNIFTY", "NSE", "5m")
    ok, error = openscript_run_config.write_run_config(
        *args, product="MIS", user_id="owner", template_id="sample", template_version=1
    )
    assert ok, error
    source.config["targets"][0]["profit"] = 99
    source.version = 2
    _, error = openscript_run_config.write_run_config(
        *args, product="MIS", user_id="owner", template_id="sample", template_version=1
    )
    assert "changed" in error
    saved = next(iter(openscript_run_config.all_run_configs().values()))
    assert saved["template"]["targets"][0]["profit"] == 10
    assert saved["inputs"] == {"tradeQty": 3, "templateRisk": False, "externalManaged": True}


def test_paper_endpoint_refuses_overexit_and_any_new_entry_in_live_mode(monkeypatch):
    from contextlib import nullcontext

    from flask import Flask

    from restx_api import openscript_targets

    class Query:
        def __init__(self, row=None, values=()):
            self.row, self.values = row, values

        def filter_by(self, **_):
            return self

        def filter(self, *_):
            return self

        def with_entities(self, *_):
            return self

        def group_by(self, *_):
            return self

        def first(self):
            return self.row

        def all(self):
            return self.values

    order_status = SimpleNamespace(not_in=lambda _: None)
    account = SimpleNamespace(quantity=3)
    history = Query(values=[("BUY", 3)])
    placed = []
    monkeypatch.setattr(openscript_targets, "verify_api_key", lambda _: "owner")
    monkeypatch.setattr(openscript_targets, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(openscript_targets, "position_lock", lambda *_: nullcontext())
    monkeypatch.setattr(
        openscript_targets,
        "SandboxOrders",
        SimpleNamespace(query=Query(), order_status=order_status),
    )
    monkeypatch.setattr(
        openscript_targets, "SandboxPositions", SimpleNamespace(query=Query(account))
    )
    monkeypatch.setattr(
        openscript_targets,
        "SandboxTrades",
        SimpleNamespace(query=history, action="action", quantity=1),
    )
    monkeypatch.setattr(
        openscript_targets,
        "read_run_config",
        lambda _: {
            "deployment": "test",
            "user_id": "owner",
            "symbol": "BANKNIFTY",
            "exchange": "NSE",
            "product": "MIS",
            "template": {"quantity": 3},
        },
    )

    def place(data):
        placed.append(data)
        return True, {"status": "success", "orderid": "mock", "mode": "analyze"}, 200

    monkeypatch.setattr(
        openscript_targets, "OrderManager", lambda _: SimpleNamespace(place_order=place)
    )
    app = Flask(__name__)
    app.add_url_rule("/paper", view_func=openscript_targets.template_order, methods=["POST"])
    client = app.test_client()
    base = {
        "apikey": "mock-key",
        "deployment": "test",
        "operation": "place",
        "expected": 3,
        "side": "SELL",
    }
    assert client.post("/paper", json={**base, "quantity": 4}).status_code == 409
    assert not placed
    assert client.post("/paper", json={**base, "quantity": 1}).json["mode"] == "analyze"
    assert placed[0]["quantity"] == 1
    account.quantity = 0
    history.values = []
    assert (
        client.post(
            "/paper", json={**base, "expected": 0, "side": "BUY", "quantity": 3}
        ).status_code
        == 409
    )
    assert len(placed) == 1

import pytest
from flask import Flask
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from blueprints import strategy_parameters
from database.strategy_parameters_db import Base


def test_template_lifecycle_and_persistence(monkeypatch, tmp_path):
    url = f"sqlite:///{(tmp_path / 'parameters.db').as_posix()}"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    monkeypatch.setattr(strategy_parameters, "Session", sessionmaker(engine))
    monkeypatch.setattr("utils.session.is_session_valid", lambda: True)
    app = Flask(__name__)
    app.secret_key = "strategy-parameters-test"
    app.register_blueprint(strategy_parameters.strategy_parameters_bp)
    client = app.test_client()
    with client.session_transaction() as session:
        session["user"] = "first"

    stop = {
        "units": "Ticks",
        "trigger": 5,
        "plus": 1,
        "enabled": True,
        "volume": 100,
        "steps": [{"loss": 3, "trigger": 10, "frequency": 1}],
    }
    root = "/api/strategy-parameters"
    saved = client.post(f"{root}/stop", json={"name": "Trail", "config": stop})
    assert saved.status_code == 201
    stop_id = saved.json["data"]["id"]
    config = {
        "quantity": 2,
        "tif": "DAY",
        "units": "Ticks",
        "targets": [{"quantity": 2, "loss": 10, "profit": 20, "selection": stop_id, "stop": stop}],
        "more": {
            **dict.fromkeys(strategy_parameters.ADVANCED, False),
            "chaseLimit": 0,
            "shadow": "none",
        },
    }
    assert (
        client.post(
            f"{root}/strategy", json={"name": "Test", "config": {**config, "quantity": 3}}
        ).status_code
        == 400
    )
    response = client.post(f"{root}/strategy", json={"name": "Test", "config": config})
    assert response.status_code == 201
    row = response.json["data"]
    path = f"{root}/strategy/{row['id']}"
    assert (
        client.post(f"{root}/strategy", json={"name": "test", "config": config}).status_code == 409
    )
    assert client.patch(path, json={"name": "Renamed"}).json["data"]["name"] == "Renamed"
    copy = client.post(path + "/duplicate", json={"name": "Copy"})
    assert copy.json["data"]["config"] == config
    assert client.delete(f"{root}/strategy/{copy.json['data']['id']}").status_code == 200
    version = client.get(path).json["data"]["version"]
    linked = {**config, "entryStrategy": "apex.oscript"}
    assert (
        client.patch(path, json={"config": linked, "version": version}).json["data"]["config"]
        == linked
    )
    assert client.patch(path, json={"config": config, "version": version}).status_code == 409
    assert client.delete(f"{root}/stop/{stop_id}").status_code == 200
    with client.session_transaction() as session:
        session["user"] = "second"
    assert client.get(path).status_code == 404
    assert client.get(f"{root}/strategy").json["data"] == []
    engine.dispose()
    restarted = create_engine(url)
    monkeypatch.setattr(strategy_parameters, "Session", sessionmaker(restarted))
    with client.session_transaction() as session:
        session["user"] = "first"
    assert client.get(path).json["data"]["config"] == linked
    restarted.dispose()


def test_legacy_configuration_accepts_only_valid_entry_references():
    config = {
        "quantity": 1,
        "tif": "DAY",
        "units": "Ticks",
        "targets": [{"quantity": 1, "loss": 0, "profit": 0, "selection": "none"}],
        "more": {
            **dict.fromkeys(strategy_parameters.ADVANCED, False),
            "chaseLimit": 0,
            "shadow": "none",
        },
    }
    clean = strategy_parameters.strategy_config(config)
    assert "entryStrategy" not in clean
    assert strategy_parameters.strategy_config({**clean, "entryStrategy": "apex.oscript"}) == {
        **clean,
        "entryStrategy": "apex.oscript",
    }
    with pytest.raises(ValueError, match="entry strategy"):
        strategy_parameters.strategy_config({**clean, "entryStrategy": "../apex.oscript"})

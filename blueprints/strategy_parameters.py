import math
from uuid import UUID

from flask import Blueprint, jsonify, request, session
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from database.strategy_parameters_db import ParameterTemplate, Session
from services.openscript_store import SAFE_NAME
from utils.session import check_session_validity

strategy_parameters_bp = Blueprint(
    "strategy_parameters", __name__, url_prefix="/api/strategy-parameters"
)
UNITS = ("Ticks", "Points", "Percentage", "Currency (INR)")
ADVANCED = (
    "reverseStop",
    "reverseTarget",
    "targetChase",
    "chase",
    "chaseIfTouch",
    "stopLimit",
    "mit",
)


def obj(value):
    if not isinstance(value, dict):
        raise ValueError("Expected a configuration object")
    return value


def number(value, label, *, whole=False, minimum=0):
    if (
        type(value) not in (int, float)
        or not minimum <= value <= 100_000_000
        or not math.isfinite(value)
        or (whole and int(value) != value)
    ):
        raise ValueError(f"Invalid {label}")
    return int(value) if whole else value


def flag(value, label):
    if not isinstance(value, bool):
        raise ValueError(f"Invalid {label}")
    return value


def unit(value):
    if value not in UNITS:
        raise ValueError("Select a supported parameter type")
    return value


def stop_config(config):
    data = obj(config)
    trigger = number(data.get("trigger"), "profit trigger")
    plus = number(data.get("plus"), "breakeven offset")
    if plus and plus >= trigger:
        raise ValueError("Breakeven Plus must be smaller than its profit trigger")
    steps = data.get("steps")
    if not isinstance(steps, list) or len(steps) > 3:
        raise ValueError("Choose zero to three trailing steps")
    clean_steps = []
    last_trigger = 0
    for step in steps:
        step = obj(step)
        clean = {key: number(step.get(key), key) for key in ("loss", "trigger", "frequency")}
        if not clean["loss"] or not clean["frequency"] or clean["trigger"] <= last_trigger:
            raise ValueError(
                "Trailing steps need positive loss and frequency, with increasing triggers"
            )
        last_trigger = clean["trigger"]
        clean_steps.append(clean)
    enabled = flag(data.get("enabled"), "simulated stop")
    volume = number(data.get("volume"), "volume trigger", whole=True, minimum=int(enabled))
    return {
        "units": unit(data.get("units")),
        "trigger": trigger,
        "plus": plus,
        "steps": clean_steps,
        "enabled": enabled,
        "volume": volume,
    }


def strategy_config(config):
    data = obj(config)
    total = number(data.get("quantity"), "order quantity", whole=True, minimum=1)
    if data.get("tif") != "DAY":
        raise ValueError("The current Shoonya integration uses DAY validity")
    targets = data.get("targets")
    if not isinstance(targets, list) or not 1 <= len(targets) <= 30:
        raise ValueError("Configure one to thirty targets")
    rows = []
    for target in targets:
        row = obj(target)
        selection = row.get("selection")
        if not isinstance(selection, str):
            raise ValueError("Select a stop strategy")
        if selection not in ("none", "custom", "default"):
            try:
                selection = UUID(selection).hex
            except ValueError:
                raise ValueError("Invalid stop strategy ID") from None
        rows.append(
            {
                "quantity": number(row.get("quantity"), "target quantity", whole=True, minimum=1),
                "loss": number(row.get("loss"), "stop loss"),
                "profit": number(row.get("profit"), "profit"),
                "selection": selection,
                "stop": stop_config(row.get("stop"))
                if selection not in ("none", "default")
                else None,
            }
        )
    if sum(row["quantity"] for row in rows) != total:
        raise ValueError("Target quantities must add up to order quantity")
    more = obj(data.get("more"))
    script = data.get("entryStrategy")
    if script is not None and (not isinstance(script, str) or not SAFE_NAME.fullmatch(script)):
        raise ValueError("Choose an existing OpenScript entry strategy")
    if more.get("shadow") != "none":
        raise ValueError("The existing runner has no shadow-strategy support")
    return {
        **({"entryStrategy": script} if script else {}),
        "quantity": total,
        "tif": "DAY",
        "units": unit(data.get("units")),
        "targets": rows,
        "more": {
            **{key: flag(more.get(key), key) for key in ADVANCED},
            "chaseLimit": number(more.get("chaseLimit"), "chase limit"),
            "shadow": "none",
        },
    }


@strategy_parameters_bp.route("/<kind>", methods=["GET", "POST"])
@strategy_parameters_bp.route("/<kind>/<template_id>", methods=["GET", "PATCH", "DELETE"])
@strategy_parameters_bp.route(
    "/<kind>/<template_id>/duplicate", methods=["POST"], defaults={"duplicate": True}
)
@check_session_validity
def templates(kind, template_id=None, duplicate=False):
    owner = session.get("user")
    if not owner:
        return jsonify(message="Sign in to manage strategy templates"), 401
    validator = {"strategy": strategy_config, "stop": stop_config}.get(kind)
    if not validator:
        return jsonify(message="Unknown template type"), 404
    query = select(ParameterTemplate).filter_by(owner=owner, kind=kind)
    try:
        with Session.begin() as db:
            existing = db.scalar(query.filter_by(id=template_id)) if template_id else None
            if template_id and not existing:
                return jsonify(message="Template not found"), 404
            if request.method == "GET":
                if existing:
                    return jsonify(data=existing.serialize())
                return jsonify(
                    data=[
                        row.serialize()
                        for row in db.scalars(query.order_by(ParameterTemplate.name_key))
                    ]
                )
            if request.method == "DELETE":
                db.delete(existing)
                return jsonify(data=None)
            data = obj(request.get_json(silent=True))
            if existing and request.method == "PATCH" and "version" in data:
                if data["version"] != existing.version:
                    return jsonify(message="This template changed. Reload it and try again."), 409
            name = data.get("name", existing.name if existing and not duplicate else None)
            if (
                not isinstance(name, str)
                or not name.isprintable()
                or not 1 <= len(name.strip()) <= 64
            ):
                raise ValueError("Enter a printable template name of 1–64 characters")
            name = name.strip()
            collision = db.scalar(query.filter_by(name_key=name.casefold()))
            if collision and collision != existing:
                if (
                    existing
                    or data.get("overwrite_id") != collision.id
                    or data.get("overwrite_version") != collision.version
                ):
                    return jsonify(
                        message="This name is already in use", data=collision.serialize()
                    ), 409
                existing = collision
            config = (
                existing.config
                if duplicate or (existing and "config" not in data)
                else validator(data.get("config"))
            )
            if duplicate or not existing:
                row = ParameterTemplate(
                    owner=owner, kind=kind, name=name, name_key=name.casefold(), config=config
                )
                db.add(row)
            else:
                row = existing
                row.name, row.name_key, row.config = name, name.casefold(), config
            db.flush()
            return jsonify(data=row.serialize()), 201 if request.method == "POST" else 200
    except ValueError as error:
        return jsonify(message=str(error)), 400
    except (IntegrityError, StaleDataError):
        return jsonify(
            message="This template changed. Reload the template list and try again."
        ), 409

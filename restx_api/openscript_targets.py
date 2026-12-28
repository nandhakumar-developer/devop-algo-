"""Sandbox-only execution for a deployment with a validated target snapshot."""

from flask import jsonify, request
from sqlalchemy import func

from database.auth_db import verify_api_key
from database.sandbox_db import SandboxOrders, SandboxPositions, SandboxTrades
from database.settings_db import get_analyze_mode
from limiter import limiter
from sandbox.order_manager import OrderManager
from sandbox.position_locks import position_lock
from services.openscript_run_config import read_run_config


@limiter.limit("120 per minute")
def template_order():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(status="error", message="Invalid order request"), 400
    key, run = body.get("apikey"), body.get("deployment")
    if not isinstance(key, str) or not isinstance(run, str):
        return jsonify(status="error", message="Invalid deployment credentials"), 403
    owner = verify_api_key(key)
    saved = read_run_config(run) if owner else None
    if (
        not saved
        or saved.get("user_id") != owner
        or saved.get("deployment") != run
        or not saved.get("template")
    ):
        return jsonify(status="error", message="Managed deployment unavailable"), 404

    management = OrderManager(owner)
    instrument = {key: saved[key] for key in ("symbol", "exchange", "product")}
    with position_lock(owner, instrument["exchange"], instrument["symbol"], instrument["product"]):
        orders = SandboxOrders.query.filter_by(user_id=owner, **instrument)
        operation = body.get("operation")
        if operation in ("status", "cancel"):
            order_id = body.get("order_id")
            if (
                not isinstance(order_id, str)
                or not orders.filter_by(orderid=order_id, strategy=run).first()
            ):
                return jsonify(status="error", message="Managed order not found"), 404
            _, response, code = (
                management.get_order_status(order_id)
                if operation == "status"
                else management.cancel_order(order_id)
            )
            return jsonify(response), code

        position = SandboxPositions.query.filter_by(user_id=owner, **instrument).first()
        held = position.quantity if position else 0
        executions = (
            SandboxTrades.query.filter_by(user_id=owner, strategy=run, **instrument)
            .with_entities(SandboxTrades.action, func.sum(SandboxTrades.quantity))
            .group_by(SandboxTrades.action)
            .all()
        )
        tagged = sum(quantity if action == "BUY" else -quantity for action, quantity in executions)
        working = orders.filter(
            SandboxOrders.order_status.not_in(("complete", "rejected", "cancelled"))
        ).first()
        if operation == "check":
            if held or tagged or working:
                return jsonify(
                    status="error",
                    message="An open Sandbox position or order requires reconciliation before restart",
                ), 409
            return jsonify(status="success", mode="analyze")
        if operation == "reconcile":
            if held != body.get("expected") or held != tagged or working:
                return jsonify(status="error", message="Sandbox position or orders changed"), 409
            return jsonify(status="success", mode="analyze")
        if operation != "place":
            return jsonify(status="error", message="Unsupported managed order operation"), 400

        expected = body.get("expected")
        quantity = body.get("quantity")
        side = body.get("side")
        if (
            type(expected) is not int
            or type(quantity) is not int
            or quantity <= 0
            or side not in ("BUY", "SELL")
        ):
            return jsonify(status="error", message="Invalid managed order size"), 400
        if held != expected or held != tagged or working:
            return jsonify(
                status="error",
                message="Sandbox position or working orders no longer match the runner",
            ), 409
        if not held:
            if not get_analyze_mode() or quantity != saved["template"]["quantity"]:
                return jsonify(
                    status="error",
                    message="Managed entries require Analyzer and the saved template quantity",
                ), 409
        elif quantity > abs(held) or side != ("SELL" if held > 0 else "BUY"):
            return jsonify(status="error", message="Order exceeds the available exit quantity"), 409

        _, response, code = management.place_order(
            {
                **instrument,
                "strategy": run,
                "quantity": quantity,
                "action": side,
                "price_type": "MARKET",
            }
        )
        return jsonify(response), code

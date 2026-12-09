"""Submit a fully specified command only to OpenAlgo's Analyzer ledger."""

import re
from datetime import datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

from database.market_calendar_db import get_market_timings_for_date
from database.sandbox_db import SandboxOrders, SandboxPositions, db_session
from database.settings_db import get_analyze_mode
from sandbox.order_manager import OrderManager
from sandbox.position_locks import position_busy_response, position_lock
from utils.keyed_locks import KeyedLocks, LockBusy

_IST = ZoneInfo("Asia/Kolkata")
_BUDGET = Decimal("10000")
_ORDERS = KeyedLocks(name="assistant-paper")
_PENDING = ("open", "trigger pending")
_HOLIDAYS_2026 = {
    "01-26", "03-03", "03-26", "03-31", "04-03", "04-14", "05-01", "05-28",
    "06-26", "09-14", "10-02", "10-20", "11-10", "11-24", "12-25",
}


def _refuse(message, code=400):
    return {"status": "error", "message": message, "mode": "analyze"}, code


def _standard_session(now):
    day = now.date()
    if (day.year != 2026 or day.weekday() >= 5 or day.strftime("%m-%d") in _HOLIDAYS_2026
            or not time(9, 15) <= now.time() < time(15, 15)):
        return False
    start = int(datetime.combine(day, time(9, 15), _IST).timestamp() * 1000)
    end = int(datetime.combine(day, time(15, 30), _IST).timestamp() * 1000)
    nse = [row for row in get_market_timings_for_date(day) if row.get("exchange") == "NSE"]
    return len(nse) == 1 and nse[0].get("start_time") == start and nse[0].get("end_time") == end


def submit_paper_command(user, broker, payload):
    if broker != "shoonya":
        return _refuse("A connected Shoonya session is required.", 403)
    if not get_analyze_mode():
        return _refuse("Enable Analyzer mode before using paper order commands.", 409)
    symbol, side, qty, raw_price, nonce = (payload.get(field) for field in
                                         ("symbol", "side", "quantity", "limit", "request_id"))
    if (not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9][A-Z0-9&\-]{0,29}", symbol)
            or symbol in {"NIFTY", "NIFTY50", "BANKNIFTY"} or side not in ("BUY", "SELL")
            or type(qty) is not int or not 1 <= qty <= 10000
            or not isinstance(raw_price, str) or not re.fullmatch(r"\d{1,5}(?:\.\d{1,2})?", raw_price)
            or not isinstance(nonce, str) or not re.fullmatch(r"[a-f0-9]{32}", nonce)):
        return _refuse("Specify an NSE cash symbol, share quantity and limit price.")
    limit = Decimal(raw_price)
    if limit <= 0 or qty * limit > _BUDGET:
        return _refuse("Order value must be positive and at most ₹10,000.")
    if not _standard_session(datetime.now(_IST)):
        return _refuse("A verified regular NSE session before 15:15 IST is required.", 409)

    strategy = f"Chart Assistant {nonce}"
    try:
        with _ORDERS.hold(user, timeout=3), position_lock(user, "NSE", symbol, "MIS"):
            if not get_analyze_mode():
                return _refuse("Analyzer mode changed before submission.", 409)
            existing = SandboxOrders.query.filter_by(user_id=user, strategy=strategy).first()
            if existing:
                if (existing.symbol, existing.action, existing.quantity, existing.price) != (symbol, side, qty, limit):
                    return _refuse("This request was already used for a different order.", 409)
                return {"status": "success", "orderid": existing.orderid, "mode": "analyze"}, 200

            positions = SandboxPositions.query.filter_by(user_id=user, product="MIS", exchange="NSE").all()
            working = SandboxOrders.query.filter_by(user_id=user, product="MIS", exchange="NSE").filter(
                SandboxOrders.order_status.in_(_PENDING)
            ).all()
            if any(order.symbol == symbol for order in working):
                return _refuse("A paper order is already pending for this symbol.", 409)
            position = next((row for row in positions if row.symbol == symbol), None)
            if side == "SELL" and (not position or position.quantity < qty):
                return _refuse("Paper sell quantity must be covered by an existing long position.", 409)
            if side == "BUY":
                gross = sum(abs(row.quantity) * row.average_price for row in positions)
                for order in working:
                    if order.action == "BUY":
                        if not order.price:
                            return _refuse("A pending paper buy has an unpriced exposure.", 409)
                        gross += order.pending_quantity * order.price
                if gross + qty * limit > _BUDGET:
                    return _refuse("The paper order would exceed ₹10,000 of intraday exposure.", 409)
            db_session.rollback()
            _, response, status = OrderManager(user).place_order({
                "symbol": symbol, "exchange": "NSE", "action": side, "quantity": qty,
                "price": limit, "price_type": "LIMIT", "product": "MIS", "strategy": strategy,
            })
            return {**response, "mode": "analyze"}, status
    except LockBusy:
        _, response, status = position_busy_response(symbol)
        return response, status
    finally:
        db_session.remove()

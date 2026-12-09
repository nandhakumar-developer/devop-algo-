import math
import time
from datetime import time as clock_time
from decimal import Decimal, ROUND_HALF_UP

from pydantic import BaseModel, ConfigDict, Field, model_validator

from config import ist
from store import audit, encode, get

# Cash, accounting and order prices are stored as integer paise.
def money(value):
    return int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def charge(settings, value):
    return math.ceil(value * settings.fee_bps / 10000) + money(settings.fee_fixed)


def touch(quote, side, settings):
    ltp = quote["ltp"]
    direction = 1 if side == "BUY" else -1
    best = quote["ask" if direction == 1 else "bid"]
    best = best or ltp * (1 + direction * settings.spread_bps / 20000)
    raw = round(best * 100 * (1 + direction * settings.slippage_bps / 10000), 8)
    return max(1, math.ceil(raw) if direction == 1 else math.floor(raw))


class Ticket(BaseModel):
    model_config = ConfigDict(extra="forbid")
    side: str
    kind: str = "MARKET"
    qty: int = Field(ge=1, le=100000)
    price: int | None = Field(None, gt=0, le=100000000)
    trigger: int | None = Field(None, gt=0, le=100000000)
    stop: int | None = Field(None, gt=0, le=100000000)
    target: int | None = Field(None, gt=0, le=100000000)
    trail: int | None = Field(None, gt=0, le=100000000)

    @model_validator(mode="after")
    def validate_kind(self):
        if self.side not in ("BUY", "SELL") or self.kind not in ("MARKET", "LIMIT", "SL", "SL-M"):
            raise ValueError("Choose a valid paper order type and side")
        if self.kind in ("LIMIT", "SL") and self.price is None:
            raise ValueError("Set a limit price")
        if self.kind in ("SL", "SL-M") and self.trigger is None:
            raise ValueError("Set a trigger price")
        if self.kind == "SL" and ((self.side == "BUY" and self.price < self.trigger)
                                  or (self.side == "SELL" and self.price > self.trigger)):
            raise ValueError("Stop-limit price is on the wrong side of the trigger")
        return self


def fresh(q, now, settings):
    return q is not None and -1 <= now - q["ts"] <= settings.stale_seconds


def session_ok(db, now, settings, *, entries):
    stamp = ist(now)
    if get(db, "calendar") != stamp.date().isoformat():
        return False
    if entries:
        return settings.entry_start <= stamp.time() < settings.square_off
    return clock_time(9, 15) <= stamp.time() < clock_time(15, 30)


class RiskManager:
    def inspect(self, db, settings, account, symbol, ticket, q, now, source, *, exclude=0, qty=None, fill=None):
        qty = ticket.qty if qty is None else qty
        portfolio = db.execute("SELECT * FROM accounts WHERE id=? AND archived=0", (account,)).fetchone()
        if portfolio is None:
            return "Paper account unavailable", 0
        if not fresh(q, now, settings):
            return "Fresh Shoonya quote required", 0
        if not session_ok(db, now, settings, entries=ticket.side == "BUY"):
            return "Confirmed NSE session required", 0
        state = get(db, "supervisor", {})
        if ticket.side == "BUY" and (state.get("status") not in ("READY", "RUNNING", "PAUSED")
                                     or state.get("intent") in ("STOP", "EMERGENCY")
                                     or now - state.get("ts", 0) > 6):
            return "Supervisor is unavailable for new entries", 0
        if source == "AUTO" and ticket.side == "BUY" and state.get("status") != "RUNNING":
            return "Automatic entries are paused", 0
        pending = db.execute("SELECT id FROM orders WHERE account=? AND symbol=? AND id!=? AND status IN ('OPEN','PARTIAL')",
                             (account, symbol, exclude)).fetchone()
        if pending:
            return "A conflicting order is already pending", 0
        position = db.execute("SELECT * FROM positions WHERE account=? AND symbol=? AND status='OPEN'",
                              (account, symbol)).fetchone()
        if ticket.side == "SELL":
            return ("", 0) if position and qty <= position["qty"] else ("Insufficient position; short sales disabled", 0)
        if symbol not in settings.watchlist or symbol not in get(db, "verified_symbols", []):
            return "Symbol is outside the verified NSE watchlist", 0
        partial = position and exclude and db.execute("SELECT filled FROM orders WHERE id=?", (exclude,)).fetchone()[0] > 0
        if position and not partial:
            return "A position is already open for this symbol", 0
        estimate = fill or (ticket.price if ticket.kind in ("LIMIT", "SL") else
                            max(touch(q, "BUY", settings), ticket.trigger or 0))
        if not ticket.stop or ticket.stop >= estimate or (ticket.target and ticket.target <= estimate):
            return "A BUY requires a stop below entry and any target above entry", 0
        positions = db.execute("SELECT * FROM positions WHERE account=? AND status='OPEN'", (account,)).fetchall()
        used = sum(p["entry_value"] for p in positions)
        unrealized = sum(p["qty"] * p["mark"] - p["entry_value"] - p["entry_fee"]
                         - charge(settings, p["qty"] * p["mark"]) for p in positions)
        equity = max(0, portfolio["cash"] + used + unrealized)
        start = int(ist(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        realized = db.execute("SELECT coalesce(sum(net),0) FROM trades WHERE account=? AND ts>=?", (account, start)).fetchone()[0]
        if realized + unrealized <= -money(settings.daily_loss):
            return "Daily loss limit reached", 0
        reserved = db.execute("SELECT coalesce(sum(reserve),0),count(*) FROM orders "
                              "WHERE account=? AND side='BUY' AND id!=? AND status IN ('OPEN','PARTIAL')",
                              (account, exclude)).fetchone()
        value = estimate * qty
        funding = value + charge(settings, value)
        existing_risk = (position["entry_value"] - position["qty"] * min(ticket.stop, position["stop"])
                         + position["entry_fee"]) if partial else 0
        risk = existing_risk + (estimate - ticket.stop) * qty + charge(settings, value) + charge(settings, qty * ticket.stop)
        if risk > equity * settings.risk_fraction:
            return "Position risk exceeds the configured budget", 0
        if not partial and len(positions) + reserved[1] >= settings.max_positions:
            return "Maximum positions reached", 0
        if used + reserved[0] + funding > equity * settings.exposure_fraction:
            return "Exposure limit reached", 0
        if funding > portfolio["cash"] - reserved[0]:
            return "Insufficient available paper cash", 0
        return "", funding

    def size(self, db, settings, account, symbol, q, now, stop, target, trail):
        portfolio = db.execute("SELECT cash FROM accounts WHERE id=? AND archived=0", (account,)).fetchone()
        if not portfolio or not fresh(q, now, settings):
            return 0
        estimate = touch(q, "BUY", settings)
        upper = min(100000, portfolio["cash"] // max(estimate, 1))
        low = 0
        while low < upper:
            qty = (low + upper + 1) // 2
            ticket = Ticket(side="BUY", qty=qty, stop=stop, target=target, trail=trail)
            reason, _ = self.inspect(db, settings, account, symbol, ticket, q, now, "AUTO")
            if reason:
                upper = qty - 1
            else:
                low = qty
        return low


class ExecutionAgent:
    def __init__(self):
        self.risk = RiskManager()

    def submit(self, db, settings, account, symbol, ticket, now, *, source="MANUAL", signal=None, strategy=None, model=None):
        q = db.execute("SELECT * FROM quotes WHERE symbol=?", (symbol,)).fetchone()
        reason, reserve = self.risk.inspect(db, settings, account, symbol, ticket, q, now, source)
        if not db.execute("SELECT 1 FROM accounts WHERE id=?", (account,)).fetchone():
            raise ValueError("Unknown paper account")
        status = "REJECTED" if reason else "OPEN"
        oid = db.execute(
            "INSERT INTO orders(ts,account,symbol,side,kind,qty,price,trigger,status,reason,source,signal,"
            "strategy,model,stop,target,trail,reserve,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now, account, symbol, ticket.side, ticket.kind, ticket.qty, ticket.price, ticket.trigger, status,
             reason, source, signal, strategy, model, ticket.stop, ticket.target, ticket.trail, reserve, now),
        ).lastrowid
        audit(db, "paper_order_submitted", {"id": oid, "status": status, "reason": reason})
        return {"order": oid, "status": status, "reason": reason}

    def cancel(self, db, order, now, reason):
        if db.execute("UPDATE orders SET status='CANCELLED',reason=?,reserve=0,updated=? "
                      "WHERE id=? AND status IN ('OPEN','PARTIAL')", (reason, now, order)).rowcount:
            audit(db, "paper_order_cancelled", {"id": order, "reason": reason})

    def cancel_entries(self, db, now, reason):
        orders = db.execute("SELECT id FROM orders WHERE side='BUY' AND status IN ('OPEN','PARTIAL')").fetchall()
        for order in orders:
            self.cancel(db, order["id"], now, reason)

    def amend(self, db, settings, order, changes, now):
        o = db.execute("SELECT * FROM orders WHERE id=? AND status='OPEN' AND filled=0", (order,)).fetchone()
        if o is None:
            raise ValueError("Only unfilled pending orders can be amended")
        fields = ("side", "kind", "qty", "price", "trigger", "stop", "target", "trail")
        ticket = Ticket.model_validate({**{key: o[key] for key in fields}, **changes})
        if ticket.side != o["side"] or ticket.kind != o["kind"]:
            raise ValueError("Side and type cannot change on amendment")
        q = db.execute("SELECT * FROM quotes WHERE symbol=?", (o["symbol"],)).fetchone()
        reason, reserve = self.risk.inspect(db, settings, o["account"], o["symbol"], ticket, q, now, o["source"], exclude=order)
        if reason:
            raise ValueError(reason)
        db.execute("UPDATE orders SET qty=?,price=?,trigger=?,stop=?,target=?,trail=?,reserve=?,updated=?,triggered=0 WHERE id=?",
                   (ticket.qty, ticket.price, ticket.trigger, ticket.stop, ticket.target, ticket.trail, reserve, now, order))
        audit(db, "paper_order_amended", {"id": order, "before": dict(o), "after": ticket.model_dump()})

    def protect(self, db, position, changes):
        p = db.execute("SELECT * FROM positions WHERE id=? AND status='OPEN'", (position,)).fetchone()
        if p is None:
            raise ValueError("Position already closed")
        stop, target, trail = [changes.get(k, p[k]) for k in ("stop", "target", "trail")]
        if (not isinstance(stop, int) or not p["stop"] <= stop < p["mark"]
                or (target is not None and (not isinstance(target, int) or target <= p["mark"]))
                or (trail is not None and (not isinstance(trail, int) or trail <= 0))):
            raise ValueError("Stop may only tighten and must stay below the mark; target must be above the mark")
        db.execute("UPDATE positions SET stop=?,target=?,trail=? WHERE id=?", (stop, target, trail, position))
        audit(db, "paper_protection_amended", {"id": position, "before": dict(p), "after": changes})

    def tick(self, db, settings, q, now, force_exit=False):
        if not fresh(q, now, settings) or not session_ok(db, now, settings, entries=False):
            return
        symbol = q["symbol"]
        mark = money(q["bid"] or q["ltp"])
        positions = db.execute("SELECT * FROM positions WHERE symbol=? AND status='OPEN'", (symbol,)).fetchall()
        for p in positions:
            high, low = max(mark, p["high"]), min(mark, p["low"])
            stop = max(p["stop"], high - p["trail"]) if p["trail"] else p["stop"]
            db.execute("UPDATE positions SET high=?,low=?,mark=?,stop=? WHERE id=?", (high, low, mark, stop, p["id"]))
            reason = ""
            if force_exit or ist(now).time() >= settings.square_off or ist(p["ts"]).date() < ist(now).date():
                reason = "Intraday square-off" if not force_exit else "Requested close / emergency stop"
            elif mark <= stop:
                reason = "Protective stop"
            elif p["target"] and mark >= p["target"]:
                reason = "Target reached"
            if reason:
                if db.execute("SELECT 1 FROM orders WHERE account=? AND symbol=? AND source='PROTECTIVE' "
                              "AND status IN ('OPEN','PARTIAL')", (p["account"], symbol)).fetchone():
                    continue
                for pending in db.execute("SELECT id FROM orders WHERE account=? AND symbol=? AND status IN ('OPEN','PARTIAL')",
                                          (p["account"], symbol)).fetchall():
                    self.cancel(db, pending["id"], now, reason)
                label = f"Protective exit · {p['strategy'] or 'manual position'}"
                db.execute("INSERT OR IGNORE INTO signals(ts,candle,account,symbol,strategy,model,status,reason,details)"
                           " VALUES(?,?,?,?,?,?,?,?,?)", (now, now, p["account"], symbol, label, p["model"], "EXIT", reason,
                           encode({"position": p["id"], "mark_paise": mark, "protective_stop_paise": stop,
                                   "target_paise": p["target"], "risk": "Risk-reducing position exit"})))
                signal = db.execute("SELECT id FROM signals WHERE candle=? AND account=? AND symbol=? AND strategy=?",
                                    (now, p["account"], symbol, label)).fetchone()[0]
                outcome = self.submit(db, settings, p["account"], symbol, Ticket(side="SELL", qty=p["qty"]), now,
                                      source="PROTECTIVE", signal=signal, strategy=p["strategy"], model=p["model"])
                if outcome["status"] == "OPEN":
                    db.execute("UPDATE orders SET reason=? WHERE id=?", (reason, outcome["order"]))
        orders = db.execute("SELECT * FROM orders WHERE symbol=? AND status IN ('OPEN','PARTIAL')", (symbol,)).fetchall()
        available = {"BUY": q["ask_qty"], "SELL": q["bid_qty"]}
        for o in orders:
            immediate_protection = o["source"] == "PROTECTIVE" and o["filled"] == 0 and o["ts"] == now
            if not immediate_protection and q["ts"] <= o["updated"]:
                continue
            if ist(o["ts"]).date() != ist(now).date():
                self.cancel(db, o["id"], now, "Expired day order")
                continue
            side = o["side"]
            if o["kind"] in ("SL", "SL-M") and not o["triggered"]:
                ltp = money(q["ltp"])
                if (side == "BUY" and ltp < o["trigger"]) or (side == "SELL" and ltp > o["trigger"]):
                    continue
                db.execute("UPDATE orders SET triggered=1 WHERE id=?", (o["id"],))
            price = touch(q, side, settings)
            book = q["ask" if side == "BUY" else "bid"]
            limit = o["kind"] in ("LIMIT", "SL")
            # Require genuine depth and prices strictly through the limit to model queue priority.
            if limit and (not book or (side == "BUY" and price >= o["price"]) or (side == "SELL" and price <= o["price"])):
                continue
            remaining = o["qty"] - o["filled"]
            liquidity = available[side]
            if limit and liquidity < 4:
                continue
            qty = min(remaining, max(1, liquidity // 4)) if liquidity else remaining
            if not liquidity and book:
                continue
            ticket = Ticket.model_validate({key: o[key] for key in ("side", "kind", "qty", "price", "trigger", "stop", "target", "trail")})
            risk_qty = remaining if side == "BUY" else qty
            reason, reserve = self.risk.inspect(db, settings, o["account"], symbol, ticket, q, now,
                                                o["source"], exclude=o["id"], qty=risk_qty, fill=price)
            if reason:
                self.cancel(db, o["id"], now, reason)
                continue
            self.fill(db, o, qty, price, now, settings, reserve)
            available[side] = max(0, liquidity - qty)

    def fill(self, db, o, qty, price, now, settings, reserve):
        value = price * qty
        fee = charge(settings, value)
        account, symbol = o["account"], o["symbol"]
        p = db.execute("SELECT * FROM positions WHERE account=? AND symbol=? AND status='OPEN'", (account, symbol)).fetchone()
        if o["side"] == "BUY":
            db.execute("UPDATE accounts SET cash=cash-? WHERE id=?", (value + fee, account))
            if p:
                db.execute("UPDATE positions SET qty=qty+?,entry_qty=entry_qty+?,entry_value=entry_value+?,entry_fee=entry_fee+? WHERE id=?",
                           (qty, qty, value, fee, p["id"]))
            else:
                db.execute("INSERT INTO positions(ts,account,symbol,qty,entry_qty,entry_value,entry_fee,stop,target,"
                           "trail,high,low,mark,source,strategy,model) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (now, account, symbol, qty, qty, value, fee, o["stop"], o["target"], o["trail"],
                            price, price, price, o["source"], o["strategy"], o["model"]))
        else:
            db.execute("UPDATE accounts SET cash=cash+? WHERE id=?", (value - fee, account))
            basis = p["entry_value"] * qty // p["qty"]
            entry_fee = p["entry_fee"] * qty // p["qty"]
            gross = value - basis
            fees = entry_fee + fee
            closed = qty == p["qty"]
            db.execute("UPDATE positions SET qty=qty-?,entry_value=entry_value-?,entry_fee=entry_fee-?,status=?,closed=? WHERE id=?",
                       (qty, basis, entry_fee, "CLOSED" if closed else "OPEN", now if closed else None, p["id"]))
            db.execute("INSERT INTO trades(position,account,symbol,entry_ts,ts,qty,entry_value,exit_price,stop,target,"
                       "gross,fees,net,reason,source,strategy,model) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (p["id"], account, symbol, p["ts"], now, qty, basis, price, p["stop"], p["target"], gross, fees,
                        gross - fees, o["reason"] or "Manual exit", p["source"], p["strategy"], p["model"]))
        db.execute("INSERT INTO fills(order_id,ts,qty,price,fee) VALUES(?,?,?,?,?)", (o["id"], now, qty, price, fee))
        remaining = o["qty"] - o["filled"] - qty
        next_reserve = max(0, reserve - value - fee) if remaining else 0
        db.execute("UPDATE orders SET filled=filled+?,fill_value=fill_value+?,reserve=?,status=?,updated=? WHERE id=?",
                   (qty, value, next_reserve, "PARTIAL" if remaining else "FILLED", now, o["id"]))
        audit(db, "paper_fill", {"order": o["id"], "qty": qty, "price": price, "fee": fee})


def manage_account(db, action, account, name="", amount=0):
    if action == "create":
        if not name.strip() or amount <= 0:
            raise ValueError("Account requires a name and positive capital")
        account = db.execute("INSERT INTO accounts(name,initial,cash) VALUES(?,?,?)", (name.strip(), amount, amount)).lastrowid
    else:
        a = db.execute("SELECT * FROM accounts WHERE id=? AND archived=0", (account,)).fetchone()
        if not a:
            raise ValueError("Select an active account")
        pending = db.execute("SELECT coalesce(sum(reserve),0),count(*) FROM orders WHERE account=? AND status IN ('OPEN','PARTIAL')",
                             (account,)).fetchone()
        if action in ("archive", "reset"):
            if pending[1] or db.execute("SELECT 1 FROM positions WHERE account=? AND status='OPEN'", (account,)).fetchone():
                raise ValueError("Cancel pending orders and close positions first")
            db.execute("UPDATE accounts SET archived=1 WHERE id=?", (account,))
            if action == "reset":
                replacement = db.execute("INSERT INTO accounts(name,initial,cash,parent) VALUES(?,?,?,?)",
                                         (a["name"], a["initial"], a["initial"], account)).lastrowid
                audit(db, "account_reset", {"previous": account, "replacement": replacement})
                return replacement
        elif action == "rename" and name.strip():
            db.execute("UPDATE accounts SET name=? WHERE id=?", (name.strip(), account))
        elif action == "funds" and amount and a["cash"] + min(amount, 0) >= pending[0]:
            db.execute("UPDATE accounts SET cash=cash+? WHERE id=?", (amount, account))
        else:
            raise ValueError("Account change invalid or reserved funds unavailable")
    audit(db, f"account_{action}", {"account": account, "name": name, "amount": amount})
    return account

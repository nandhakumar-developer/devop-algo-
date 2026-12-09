import io
import json
import math
import time
from datetime import datetime, timedelta
from os import environ
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import psutil
import streamlit as st
from plotly.subplots import make_subplots

from chat import EXAMPLES, respond
from config import INTERVALS, IST, OHLCV, ROOT, Settings, ist
from market import correct_candle, ingest, missing_minutes, save_correction
from paper import Ticket, charge, fresh, manage_account, money, touch
from research import FAMILIES, Strategy, fingerprint, seed_strategies, strategy_fingerprint, technical
from store import Store, audit, get, put

st.set_page_config(page_title="NSE Paper Desk", page_icon="📈", layout="wide")


@st.cache_resource
def database(data_dir):
    result = Store(data_dir / "agent.sqlite3")
    with result.connect(write=True) as db:
        seed_strategies(db)
    return result


store = database(Path(environ.get("PAPER_DATA_DIR") or ROOT / "data"))
with store.connect() as connection:
    settings = store.settings(connection)
today = ist(time.time()).date()


def inr(paise):
    return f"₹{paise / 100:,.2f}"


def timestamp(value):
    return ist(value).strftime("%d %b %Y %H:%M:%S") if value else "—"


def account_options(archived=False):
    rows = store.rows("SELECT id,name,archived FROM accounts ORDER BY id" if archived else
                      "SELECT id,name,archived FROM accounts WHERE archived=0 ORDER BY id")
    return {row["id"]: f'{row["name"]} · #{row["id"]}' + (" (archived)" if row["archived"] else "") for row in rows}


def account_picker(label, *, key, archived=False):
    accounts = account_options(archived)
    if not accounts:
        st.info("Create a paper account on the Accounts page.")
        st.stop()
    ids = list(accounts)
    return st.selectbox(label, ids, index=ids.index(settings.account) if settings.account in ids else 0,
                        format_func=accounts.get, key=key)


def queue(kind, payload):
    job = store.job(kind, payload)
    st.session_state["last_job"] = job
    st.success(f"Request #{job} queued.")


@st.fragment(run_every=8)
def job_status():
    ident = st.session_state.get("last_job")
    if ident:
        rows = store.rows("SELECT kind,state,result FROM jobs WHERE id=?", (ident,))
        if rows:
            row = rows[0]
            st.caption(f'Last request #{ident} · {row["kind"]} · {row["state"]}')
            if row["result"]:
                output = json.loads(row["result"])
                if output.get("error"):
                    st.error(output["error"])
                elif output.get("reason"):
                    st.warning(output["reason"])
                else:
                    fields = {k: v for k, v in output.items() if k not in {"sample", "folds"}}
                    st.write(fields)


def controls(intent=None, close=False):
    with store.connect(write=True) as db:
        if intent:
            if get(db, "intent") == "EMERGENCY" and intent not in ("EMERGENCY", "IDLE"):
                st.warning("Reset emergency stop before starting or resuming.")
                return False
            if get(db, "intent") == "EMERGENCY" and intent == "IDLE":
                if db.execute("SELECT 1 FROM positions WHERE status='OPEN' LIMIT 1").fetchone():
                    st.warning("Wait for the emergency close before resetting.")
                    return False
            put(db, "intent", intent)
        if close:
            put(db, "close_all", True)
        audit(db, "operator_control", {"intent": intent, "close_all": close})
    return True


@st.fragment(run_every=10)
def overview():
    with store.connect() as db:
        status = get(db, "supervisor", {})
        account = db.execute("SELECT * FROM accounts WHERE id=?", (settings.account,)).fetchone()
        portfolio = db.execute("SELECT coalesce(sum(entry_value),0),coalesce(sum(qty*mark-entry_value-entry_fee),0),count(*) "
                               "FROM positions WHERE account=? AND status='OPEN'", (settings.account,)).fetchone()
        start = int(datetime.combine(today, datetime.min.time(), IST).timestamp())
        net = db.execute("SELECT coalesce(sum(net),0),coalesce(sum(CASE WHEN ts>=? THEN net ELSE 0 END),0) FROM trades WHERE account=?",
                         (start, settings.account)).fetchone()
        reserve = db.execute("SELECT coalesce(sum(reserve),0) FROM orders WHERE account=? AND status IN ('OPEN','PARTIAL')",
                             (settings.account,)).fetchone()[0]
        current = db.execute("SELECT symbol,ltp,bid,ask,volume,ts FROM quotes ORDER BY symbol").fetchall()
    now = time.time()
    heartbeat = status.get("ts", 0)
    recently = 0 <= now - heartbeat <= 15
    reason = status.get("reason", "")
    needs_key = reason.startswith("Configure the OpenAlgo API key")
    supervisor = status.get("status")
    intent = status.get("intent", "IDLE")
    automation = {
        "RUNNING": "Scanning",
        "STARTING": "Starting",
        "STOPPING": "Stopping",
        "STOPPED": "Stopped",
        "EMERGENCY_STOP": "Emergency stop",
        "ERROR": "Error",
    }.get(supervisor, {"RUN": "Waiting", "PAUSE": "Paused"}.get(intent, "Idle"))
    feed_status = status.get("feed", "")
    latest_quote = max((row["ts"] for row in current), default=0)
    if not recently:
        market = "Unavailable"
    elif needs_key:
        market = "API key required"
    elif feed_status == "Shoonya depth subscribed":
        market = "Receiving quotes" if -1 <= now - latest_quote <= settings.stale_seconds else "Waiting for fresh quotes"
    else:
        market = "Waiting for Shoonya"

    st.subheader("Agent status")
    worker, entries, feed = st.columns(3)
    worker.metric("Worker", "Online" if recently else "Offline")
    entries.metric("Automatic entries", automation if recently else "Unavailable")
    feed.metric("Market data", market)
    st.caption(f"Last heartbeat (IST) · {timestamp(heartbeat)}    |    Last Shoonya quote (IST) · "
               f"{timestamp(latest_quote) if latest_quote else 'None received'}")
    if not recently:
        st.warning("The background worker is offline. Simulated protection checks require a running worker.")
    elif needs_key:
        st.info("Save the OpenAlgo API key in `AI-Trading-Agent/.env` and restart the paper worker. "
                "The OpenAlgo dashboard login is separate from the paper worker’s API connection.")
    elif reason and supervisor != "RUNNING":
        st.info(reason)
    if status.get("close_pending"):
        st.warning("Flattening is pending until eligible Shoonya quotes are available during a confirmed session.")
    if recently and not needs_key:
        st.caption(f'NSE session · {status.get("calendar") or "Unconfirmed"}  |  Feed · {feed_status or "Unavailable"}')

    a, b, c, d = st.columns(4)
    a.metric("Supervisor", supervisor if recently else "OFFLINE")
    b.metric("Available paper cash", inr(account["cash"] - reserve) if account else "—")
    c.metric("Net realized today", inr(net[1]))
    d.metric("Open positions", portfolio[2])
    st.caption(f"Used cash {inr(portfolio[0])} · Reserved {inr(reserve)} · Unrealized {inr(portfolio[1])} · Total realized {inr(net[0])}")
    if current:
        display = pd.DataFrame([dict(item) for item in current])
        display["Freshness"] = display.ts.map(lambda ts: "Fresh" if market == "Receiving quotes" and -1 <= now - ts <= settings.stale_seconds else "Stale")
        display["IST"] = display.ts.map(timestamp)
        st.dataframe(display.drop(columns="ts"), hide_index=True, width="stretch")


def chart(frame, symbol, interval, *, key):
    if frame.empty:
        st.info("No completed candles in this range.")
        return
    f = technical(frame, settings, INTERVALS[interval])
    axis = pd.to_datetime(f.index, unit="s", utc=True).tz_convert(IST).tz_localize(None)
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.78, 0.22], vertical_spacing=0.05)
    fig.add_trace(go.Candlestick(x=axis, open=f.open, high=f.high, low=f.low, close=f.close,
                                 name=symbol, increasing_line_color="#39c6a0", decreasing_line_color="#f77577"), row=1, col=1)
    for line, color in (("fast", "#80a7ff"), ("medium", "#d9a7ff"), ("vwap", "#e1ba73")):
        if f[line].notna().any() and (interval != "D" or line != "vwap"):
            fig.add_trace(go.Scatter(x=axis, y=f[line], name=line.upper(), line=dict(width=1, color=color)), row=1, col=1)
    events = f.patterns.map(lambda items: [item for item in items if item not in
                                          ("Sideways", "Uptrend", "Downtrend", "Higher highs and lows", "Lower highs and lows")])
    flagged = events.map(bool).to_numpy()
    if flagged.any() and interval != "D":
        fig.add_trace(go.Scatter(x=axis[flagged], y=f.high.loc[flagged], mode="markers", name="Patterns",
                                 text=events.loc[flagged].map(", ".join), hovertemplate="%{text}<extra></extra>",
                                 marker={"size": 5, "color": "#e1ba73"}), row=1, col=1)
    fig.add_trace(go.Bar(x=axis, y=f.volume, marker_color="#536f96", name="Volume"), row=2, col=1)
    fig.update_layout(height=530, margin=dict(l=10, r=10, t=15, b=5), xaxis_rangeslider_visible=False,
                      legend=dict(orientation="h"), hovermode="x unified")
    fig.update_xaxes(title_text="India Standard Time", row=2, col=1)
    st.plotly_chart(fig, width="stretch", key=key)
    return f


def home():
    st.title("NSE Paper Desk")
    st.caption("Shoonya market data · Local paper execution")
    overview()
    left, right = st.columns([2, 1])
    with left:
        symbol = st.selectbox("Chart symbol", settings.watchlist)
        chart(store.candles(symbol, "5m", limit=320), symbol, "5m", key="home_chart")
    with right:
        latest_decisions()


@st.fragment(run_every=10)
def latest_decisions():
    st.subheader("Latest decisions")
    rows = store.rows("SELECT ts,symbol,status,reason FROM signals WHERE account=? ORDER BY id DESC LIMIT 8", (settings.account,))
    if rows:
        display = pd.DataFrame(rows)
        display["Time (IST)"] = display.pop("ts").map(timestamp)
        st.dataframe(display, hide_index=True, width="stretch")
    else:
        st.caption("No decisions recorded yet. The worker needs completed NSE candles to evaluate signals.")


def agent_chat():
    st.title("Paper Desk Chat")
    st.caption("Local commands for market analysis, backtests and paper trading.")
    account = account_picker("Chat paper account", key="chat_account")
    messages = st.session_state.setdefault("paper_chat_messages", [])
    if not messages:
        with st.chat_message("assistant"):
            st.write(EXAMPLES)
    for role, message in messages[-20:]:
        with st.chat_message(role):
            st.text(message)

    draft = st.session_state.get("paper_chat_draft")
    if draft:
        reply, drafted_account, submitted = draft
        captions = {"submit": "Confirm paper order", "backtest": "Confirm paper backtest", "control": "Confirm agent control"}
        valid = account == drafted_account and time.time() - submitted <= 60
        if not valid:
            st.caption("This preview expired or was prepared for a different account. Send the command again.")
        confirm, dismiss = st.columns(2)
        if confirm.button(captions[reply.kind], type="primary", disabled=not valid):
            outcome = None
            if reply.kind == "control":
                if controls(reply.payload["intent"]):
                    outcome = "Control requested. Use “status” to see the worker’s current state."
            else:
                job = store.job(reply.kind, reply.payload)
                st.session_state["last_job"] = job
                outcome = f"Paper request #{job} queued. The worker result appears below."
            if outcome:
                messages.append(("assistant", outcome))
                del st.session_state["paper_chat_draft"]
                st.rerun()
        if dismiss.button("Discard preview"):
            del st.session_state["paper_chat_draft"]
            st.rerun()
    job_status()

    if prompt := st.chat_input("Type a Paper Desk command", max_chars=240, key="paper_chat_input"):
        now = int(time.time())
        reply = respond(store, settings, account, prompt, now)
        messages.extend((("user", prompt), ("assistant", reply.message)))
        st.session_state["paper_chat_messages"] = messages[-20:]
        st.session_state.pop("paper_chat_draft", None)
        if reply.kind:
            st.session_state["paper_chat_draft"] = (reply, account, now)
        st.rerun()


def automatic():
    st.title("Automatic paper trading")
    overview()
    st.subheader("Operator controls")
    st.selectbox("Execution mode", ["Local paper simulator"])
    st.caption("OpenAlgo Analyzer execution is disabled because its global mode can change independently of order submission.")
    accounts = account_options()
    if accounts:
        selected = account_picker("Active paper account", key="auto_account")
        if selected != settings.account and st.button("Use selected paper account"):
            save_settings(settings.model_copy(update={"account": selected}))
    a, b, c, d = st.columns(4)
    if a.button("Start agent", type="primary"):
        controls("RUN")
    if b.button("Pause new entries"):
        controls("PAUSE")
    if c.button("Resume trading"):
        controls("RUN")
    if d.button("Stop and flatten"):
        controls("STOP")
    e, f, g = st.columns(3)
    if e.button("Close all paper positions"):
        controls("PAUSE", True)
    if f.button("Emergency stop", type="primary"):
        controls("EMERGENCY", True)
    if g.button("Reset to ready"):
        controls("IDLE")
    st.caption("Pause keeps protective exits running. Stop and emergency stop cancel entries and request a close during the next verified opportunity.")
    st.subheader("Recent worker requests")
    st.dataframe(pd.DataFrame(store.rows("SELECT id,kind,state,result FROM jobs ORDER BY id DESC LIMIT 12")),
                 hide_index=True, width="stretch")


def field_price(label, key):
    value = st.number_input(label, min_value=0.0, value=0.0, step=0.05, format="%.2f", key=key)
    return money(value) or None


def manual():
    st.title("Manual paper trading")
    account = account_picker("Paper account", key="manual_account")
    open_rows = store.rows("SELECT DISTINCT symbol FROM positions WHERE account=? AND status='OPEN'", (account,))
    symbol = st.selectbox("NSE stock", list(dict.fromkeys(settings.watchlist + [r["symbol"] for r in open_rows])))
    quotes = store.rows("SELECT * FROM quotes WHERE symbol=?", (symbol,))
    q = quotes[0] if quotes else None
    account_row = store.rows("SELECT cash-(SELECT coalesce(sum(reserve),0) FROM orders WHERE account=? AND "
                             "status IN ('OPEN','PARTIAL')) free FROM accounts WHERE id=?", (account, account))[0]
    a, b = st.columns(2)
    a.metric("Last price", f'₹{q["ltp"]:,.2f}' if q else "—")
    b.metric("Available virtual cash", inr(account_row["free"]))
    if not fresh(q, int(time.time()), settings):
        st.warning("A fresh Shoonya quote is required to place a paper order.")
    left, right = st.columns([3, 2])
    with left:
        chart(store.candles(symbol, "5m", limit=300), symbol, "5m", key="manual_chart")
    with right:
        st.subheader("Order ticket")
        with st.form("ticket"):
            side = st.radio("Side", ["BUY", "SELL"], horizontal=True)
            kind = st.selectbox("Order type", ["MARKET", "LIMIT", "SL", "SL-M"])
            qty = st.number_input("Quantity", min_value=1, value=1, step=1)
            price = field_price("Limit price (₹)", "ticket_limit")
            trigger = field_price("Trigger price (₹)", "ticket_trigger")
            stop = field_price("Protective stop (₹)", "ticket_stop")
            target = field_price("Target (₹)", "ticket_target")
            trail = field_price("Trailing distance (₹)", "ticket_trail")
            if st.form_submit_button("Preview paper order"):
                try:
                    order = Ticket(side=side, kind=kind, qty=qty, price=price, trigger=trigger, stop=stop, target=target, trail=trail)
                    st.session_state["preview"] = (account, symbol, order.model_dump(), int(time.time()))
                except ValueError as exc:
                    st.error(str(exc))
        preview = st.session_state.get("preview")
        if preview and preview[:2] == (account, symbol):
            ticket = Ticket.model_validate(preview[2])
            if q:
                px = ticket.price if ticket.kind in ("SL", "LIMIT") else touch(q, ticket.side, settings)
                risk = max(0, px - (ticket.stop or px)) * ticket.qty + charge(settings, px * ticket.qty)
                st.write(f"{ticket.side} {ticket.qty} {symbol} · {ticket.kind}")
                st.write(f"Value {inr(px * ticket.qty)} · Charges {inr(charge(settings, px * ticket.qty))} · Entry risk estimate {inr(risk)}")
            if st.button("Confirm paper order", type="primary", disabled=not fresh(q, int(time.time()), settings) or time.time() - preview[3] > 60):
                queue("submit", {"account": account, "symbol": symbol, "ticket": ticket.model_dump()})
                del st.session_state["preview"]
                st.rerun()
    job_status()
    st.subheader("Pending orders")
    pending = store.rows("SELECT * FROM orders WHERE account=? AND status IN ('OPEN','PARTIAL') ORDER BY id DESC", (account,))
    if pending:
        orders = {row["id"]: row for row in pending}
        oid = st.selectbox("Select pending order", list(orders), format_func=lambda i: f'{i} · {orders[i]["symbol"]} · {orders[i]["status"]}')
        o = orders[oid]
        if st.button("Cancel selected order"):
            queue("cancel", {"order": oid})
        if o["filled"] == 0:
            with st.form("amend"):
                quantity = st.number_input("Revised quantity", value=o["qty"], min_value=1)
                changes = {}
                for field in ("price", "trigger", "stop", "target", "trail"):
                    value = st.number_input(f"Revised {field} (₹)", min_value=0.0, value=(o[field] or 0) / 100, step=0.05)
                    changes[field] = money(value) or None
                if st.form_submit_button("Save order amendment"):
                    queue("amend", {"order": oid, "changes": {**changes, "qty": quantity}})
    else:
        st.caption("No pending orders for this account.")
    st.subheader("Open positions")
    rows = store.rows("SELECT * FROM positions WHERE account=? AND status='OPEN' ORDER BY id DESC", (account,))
    if rows:
        positions = {row["id"]: row for row in rows}
        pid = st.selectbox("Select position", list(positions), format_func=lambda i: f'{positions[i]["symbol"]} · {positions[i]["qty"]} shares')
        p = positions[pid]
        with st.form("close"):
            quantity = st.number_input("Shares to close", min_value=1, max_value=p["qty"], value=p["qty"])
            if st.form_submit_button("Confirm paper close"):
                queue("submit", {"account": account, "symbol": p["symbol"], "ticket": Ticket(side="SELL", qty=quantity).model_dump()})
        with st.form("protection"):
            changes = {}
            for field in ("stop", "target", "trail"):
                value = st.number_input(f"Position {field} (₹)", min_value=0.0, value=(p[field] or 0) / 100, step=0.05)
                changes[field] = money(value) or None
            if st.form_submit_button("Save position protection"):
                queue("protect", {"position": pid, "changes": changes})
    else:
        st.caption("No open positions for this account.")


def save_settings(new_settings):
    with store.connect(write=True) as db:
        previous = store.settings(db)
        put(db, "settings", new_settings.model_dump(mode="json"))
        if new_settings != previous:
            if get(db, "intent") == "RUN":
                put(db, "intent", "PAUSE")
            audit(db, "settings_changed", {"previous": previous.model_dump(mode="json"), "next": new_settings.model_dump(mode="json")})
    st.rerun()


def configuration():
    st.title("Settings")
    with st.form("settings"):
        text = st.text_input("NSE watchlist (comma-separated)", ", ".join(settings.watchlist))
        horizon = st.selectbox("Prediction horizon (minutes)", [5, 15, 30], index=[5, 15, 30].index(settings.horizon))
        a, b = st.columns(2)
        with a:
            st.subheader("Risk and session")
            risk = st.number_input("Risk per trade (%)", 0.01, 3.0, 100 * settings.risk_fraction, 0.1)
            loss = st.number_input("Maximum daily loss (₹)", 1.0, 100000.0, settings.daily_loss)
            exposure = st.number_input("Maximum capital exposure (%)", 1.0, 100.0, 100 * settings.exposure_fraction)
            positions = st.number_input("Maximum open positions", 1, 15, settings.max_positions)
            entry = st.time_input("Entries start (IST)", settings.entry_start)
            square = st.time_input("Square-off (IST)", settings.square_off)
        with b:
            st.subheader("Costs and freshness")
            fee = st.number_input("Per-side fee (basis points)", 0.0, 100.0, settings.fee_bps)
            fee_fixed = st.number_input("Fixed fee per fill (₹)", 0.0, 100.0, settings.fee_fixed)
            spread = st.number_input("Fallback bid–ask spread (basis points)", 0.01, 100.0, settings.spread_bps)
            slip = st.number_input("Slippage per fill (basis points)", 0.0, 100.0, settings.slippage_bps)
            stale = st.number_input("Quote freshness limit (seconds)", 3, 60, settings.stale_seconds)
            retrain = st.checkbox("Consider off-hours retraining", settings.retrain)
        st.subheader("Indicator and pattern settings")
        ema = st.text_input("EMA periods (four comma-separated values)", ",".join(map(str, settings.ema)))
        values = {}
        columns = st.columns(3)
        for i, (key, label, low, high, step) in enumerate((
            ("sma", "SMA period", 2, 100, 1), ("rsi", "RSI period", 2, 50, 1), ("atr", "ATR and ADX period", 2, 50, 1),
            ("bands", "Bollinger period", 2, 100, 1), ("opening_minutes", "Opening range (minutes)", 5, 60, 5),
            ("swing_window", "Swing lookback", 5, 50, 1), ("pattern_tolerance", "Pattern tolerance", 0.0001, 0.03, 0.0001),
        )):
            values[key] = columns[i % 3].number_input(label, low, high, getattr(settings, key), step, key=key)
        if st.form_submit_button("Save application settings", type="primary"):
            try:
                picked = Settings.model_validate({**settings.model_dump(), **values, "watchlist": text.split(","),
                                                  "horizon": horizon, "risk_fraction": risk / 100, "daily_loss": loss,
                                                  "exposure_fraction": exposure / 100, "max_positions": positions,
                                                  "entry_start": entry, "square_off": square, "fee_bps": fee,
                                                  "fee_fixed": fee_fixed, "spread_bps": spread, "slippage_bps": slip,
                                                  "stale_seconds": stale, "retrain": retrain, "ema": tuple(map(int, ema.split(",")))})
                save_settings(picked)
            except ValueError as exc:
                st.error(str(exc))


def market_data():
    st.title("Market data history")
    known = store.rows("SELECT DISTINCT symbol FROM candles ORDER BY symbol")
    options = list(dict.fromkeys(settings.watchlist + [r["symbol"] for r in known]))
    a, b, c = st.columns([1, 1, 2])
    symbol = a.selectbox("Stock", options)
    interval = b.selectbox("Candle timeframe", list(INTERVALS), index=1)
    dates = c.date_input("Date range", [today - timedelta(days=7), today], max_value=today)
    if len(dates) != 2:
        st.stop()
    first, last = dates
    if (last - first).days > 366:
        st.error("Choose up to 367 calendar days.")
        st.stop()
    start = int(datetime.combine(first, datetime.min.time(), IST).timestamp())
    end = int(datetime.combine(last + timedelta(days=1), datetime.min.time(), IST).timestamp()) - 1
    stats = store.rows("SELECT count(*) total,min(ts) earliest,max(ts) latest,max(imported) update_ts "
                       "FROM candles WHERE symbol=? AND interval=?", (symbol, interval))[0]
    selected = store.rows("SELECT count(*) n FROM candles WHERE symbol=? AND interval=? AND ts BETWEEN ? AND ?",
                          (symbol, interval, start, end))[0]["n"]
    st.caption(f'{selected:,} rows in range · {stats["total"]:,} total · Available {timestamp(stats["earliest"])} to {timestamp(stats["latest"])} IST')
    st.caption(f'Last successful write {timestamp(stats["update_ts"])} IST')
    page = page_control(selected, key="market")
    frame = store.candles(symbol, interval, start=start, end=end, limit=300, offset=(page - 1) * 300)
    f = chart(frame, symbol, interval, key="market_chart")
    if f is not None:
        f = f.join(frame[["source"]])
        f.insert(0, "timestamp", f.index)
        f.insert(1, "IST", f.index.map(timestamp))
        st.dataframe(f.drop(columns="patterns"), hide_index=True, width="stretch")
        csv_download(f[["timestamp", *OHLCV, "source"]].to_dict("records"), f"{symbol}-{interval}-page-{page}.csv")
    with st.expander("Data quality and missing candles"):
        if first.year != 2026 or last.year != 2026:
            st.info("Coverage checks use the verified 2026 NSE schedule.")
        rows = store.rows("SELECT ts FROM candles WHERE symbol=? AND interval='1m' AND ts BETWEEN ? AND ?", (symbol, start, end))
        gaps = missing_minutes((r["ts"] for r in rows), first, last, int(time.time()))
        if gaps:
            st.dataframe(pd.DataFrame(gaps), hide_index=True, width="stretch")
        else:
            st.caption("No missing one-minute intervals in the verified dates shown.")
    with st.expander("Import or backfill"):
        source = st.selectbox("History source", ["Shoonya broker", "OpenAlgo Historify"])
        intervals = st.multiselect("Timeframes to backfill", list(INTERVALS), default=["1m", "D"])
        if st.button("Queue historical backfill"):
            for backfill_interval in intervals:
                queue("backfill", dict(symbol=symbol, interval=backfill_interval, start=first.isoformat(),
                                       end=last.isoformat(), source="api" if source == "Shoonya broker" else "db"))
        months = st.selectbox("Watchlist backfill window", [6, 9, 12], format_func=lambda n: f"{n} months")
        if st.button("Queue watchlist backfill"):
            since = (pd.Timestamp(last) - pd.DateOffset(months=months)).date()
            for name in settings.watchlist:
                for target in ("1m", "D"):
                    queue("backfill", dict(symbol=name, interval=target, start=since.isoformat(), end=last.isoformat(),
                                           source="api" if source == "Shoonya broker" else "db"))
        st.caption("CSV columns are timestamp (Unix epoch seconds), open, high, low, close and volume.")
        uploaded = st.file_uploader("Local historical CSV", type="csv")
        if uploaded and st.button("Import CSV into selected stock and timeframe"):
            try:
                if uploaded.size > 20 * 1024**2:
                    raise ValueError("CSV must be 20 MB or smaller")
                data = pd.read_csv(io.BytesIO(uploaded.getvalue()), usecols=["timestamp", *OHLCV], chunksize=5000)
                results = [ingest(store, symbol, interval, part.set_index("timestamp"), "csv") for part in data]
                st.success({key: sum(r[key] for r in results) for key in ("added", "invalid", "conflicts")})
            except (ValueError, UnicodeError) as exc:
                st.error(str(exc))
    if not frame.empty:
        with st.expander("Record a historical candle correction"):
            stamp = st.selectbox("Candle to correct (IST)", list(frame.index), format_func=timestamp)
            baseline = frame.loc[stamp]
            with st.form(f"correction_{symbol}_{interval}_{stamp}"):
                fields = st.columns(5)
                values = [fields[i].number_input(name.title(), min_value=0.0, value=float(baseline[name]), format="%.4f")
                          for i, name in enumerate(OHLCV)]
                reason = st.text_area("Reason for candle correction", max_chars=1000)
                confirm = st.checkbox("Confirm correction and invalidate existing strategy and model approvals")
                if st.form_submit_button("Append candle correction"):
                    try:
                        if not confirm:
                            raise ValueError("Confirm the correction first")
                        correct_candle(store, symbol, interval, int(stamp), values, reason)
                        st.rerun()
                    except ValueError as exc:
                        st.error(str(exc))
    job_status()


def csv_download(records, name):
    if records:
        data = pd.DataFrame(records)
        for column in data.select_dtypes(include=["object", "string"]):
            data[column] = data[column].map(lambda v: "'" + v if isinstance(v, str) and v.startswith(("=", "+", "-", "@", "\t", "\r")) else v)
        st.download_button("Download this page as CSV", data.to_csv(index=False), name, "text/csv")


def page_control(total, key, size=300):
    pages = max(1, math.ceil(total / size))
    marker = f"page_{key}"
    if (st.session_state.get(marker) or 1) > pages:
        st.session_state[marker] = 1
    return st.number_input(f"Page (of {pages})", min_value=1, max_value=pages, value=None,
                           placeholder="1", key=marker) or 1


HISTORY = {
    "Order history": ("orders", "orders", "ts", "status", "strategy"),
    "Trade history": ("trades", "trades", "ts", None, "strategy"),
    "Position history": ("positions", "positions", "ts", "status", "strategy"),
    "Signal history": ("signals", "signals", "ts", "status", "strategy"),
    "AI prediction history": ("predictions", "predictions p LEFT JOIN outcomes AS o ON o.prediction=p.id", "ts", None, None),
}


def history(name):
    st.title(name)
    table, source, ts, status, strategy = HISTORY[name]
    alias = "p" if table == "predictions" else table
    a, b, c = st.columns(3)
    accounts = account_options(True)
    account = a.selectbox("Paper account", [None, *accounts], format_func=lambda i: accounts.get(i, "All accounts"))
    symbol = b.text_input("Symbol search")
    query = c.text_input("Record ID or text search")
    start, end = st.columns(2)
    dates = start.date_input("From and through (IST)", (today - timedelta(days=30), today))
    sort = end.selectbox("Sort records", ["Newest first", "Oldest first", "Symbol A–Z"])
    filters, params = [], []
    if len(dates) == 2:
        first, last = dates
        filters.append(f"{alias}.{ts}>=? AND {alias}.{ts}<?")
        params.extend([int(datetime.combine(first, datetime.min.time(), IST).timestamp()),
                       int(datetime.combine(last + timedelta(days=1), datetime.min.time(), IST).timestamp())])
    if account:
        filters.append(f"{alias}.account=?")
        params.append(account)
    if symbol:
        filters.append(f"instr({alias}.symbol,?)>0")
        params.append(symbol.upper().strip())
    if query:
        descriptions = f" || ' ' || coalesce({alias}.reason,'')" if table in ("orders", "signals", "trades") else ""
        filters.append(f"instr(lower(cast({alias}.id AS TEXT) || ' ' || {alias}.symbol{descriptions}),?)>0")
        params.append(query.lower())
    a, b = st.columns(2)
    if status:
        opts = store.rows(f"SELECT DISTINCT {status} value FROM {table} ORDER BY {status}")
        selected = a.selectbox("Status", [None, *[r["value"] for r in opts]], format_func=lambda s: s or "All statuses")
        if selected:
            filters.append(f"{alias}.{status}=?")
            params.append(selected)
    if strategy:
        value = b.text_input("Strategy filter")
        if value:
            filters.append(f"instr(lower(coalesce({alias}.{strategy},'')),?)>0")
            params.append(value.lower())
    if table == "predictions":
        model_filter = a.text_input("Model version filter")
        outcome_filter = b.selectbox("Outcome status", ["All predictions", "Resolved", "Pending"])
        if model_filter:
            filters.append("instr(p.model,?)>0")
            params.append(model_filter)
        if outcome_filter != "All predictions":
            filters.append("o.actual IS " + ("NOT NULL" if outcome_filter == "Resolved" else "NULL"))
    where = " WHERE " + " AND ".join(filters) if filters else ""
    total = store.rows(f"SELECT count(*) n FROM {source}{where}", params)[0]["n"]
    st.caption(f"{total:,} matching records")
    page = page_control(total, table)
    order = {"Newest first": f"{alias}.{ts} DESC", "Oldest first": f"{alias}.{ts} ASC", "Symbol A–Z": f"{alias}.symbol ASC"}[sort]
    what = f"{alias}.*"
    if table == "predictions":
        what += ",o.actual,o.actual-p.expected prediction_error"
    if table == "orders":
        what += ",qty-filled AS remaining, CASE WHEN filled>0 THEN fill_value/100.0/filled END AS executed_inr"
    if table == "signals":
        what += ",(SELECT status FROM orders WHERE signal=signals.id ORDER BY id DESC LIMIT 1) execution_status"
    if table == "positions":
        what += ",qty*mark-entry_value-entry_fee AS unrealized_paise"
    if table == "trades":
        what += ",ts-entry_ts AS holding_seconds,entry_value/100.0/qty AS entry_inr"
    rows = store.rows(f"SELECT {what} FROM {source}{where} ORDER BY {order},{alias}.id DESC LIMIT 300 OFFSET ?",
                      (*params, (page - 1) * 300))
    if not rows:
        st.info("No records match these filters.")
        return
    records = {row["id"]: row for row in rows}
    display = pd.DataFrame(rows)
    if "ts" in display:
        display["Time (IST)"] = display.pop("ts").map(timestamp)
    st.dataframe(display.drop(columns=[k for k in ("details", "triggered") if k in display]), hide_index=True, width="stretch")
    csv_download(rows, f"{table}-{page}.csv")
    ident = st.selectbox("Inspect record", list(records), format_func=lambda i: f'#{i} · {records[i]["symbol"]}')
    with st.expander("Record details"):
        detail = dict(records[ident])
        for key in ("ts", "entry_ts", "closed", "updated", "candle"):
            if key in detail:
                detail[f"{key}_ist"] = timestamp(detail[key])
        if detail.get("details"):
            detail["details"] = json.loads(detail["details"])
        if table == "orders":
            detail["fills"] = store.rows("SELECT * FROM fills WHERE order_id=? ORDER BY id", (ident,))
        if table == "positions":
            exits = store.rows("SELECT * FROM trades WHERE position=? ORDER BY id", (ident,))
            entered = detail["qty"] + sum(t["qty"] for t in exits)
            average = (detail["entry_value"] + sum(t["entry_value"] for t in exits)) / entered
            detail.update(partial_and_full_exits=exits, mfe_pct=100 * (detail["high"] / average - 1),
                          mae_pct=100 * (detail["low"] / average - 1), realized_paise=sum(t["net"] for t in exits))
        st.json(detail)
    if table == "trades":
        notes = store.rows("SELECT ts,note,tags FROM trade_notes WHERE trade=? ORDER BY id DESC LIMIT 20", (ident,))
        if notes:
            st.dataframe(pd.DataFrame(notes), hide_index=True, width="stretch")
        with st.form(f"notes_{ident}"):
            note = st.text_area("Trade note", max_chars=3000, value=notes[0]["note"] if notes else "")
            tags = st.text_input("Tags (comma-separated)", max_chars=200, value=notes[0]["tags"] if notes else "")
            if st.form_submit_button("Save note and tags"):
                with store.connect(write=True) as db:
                    db.execute("INSERT INTO trade_notes(ts,trade,note,tags) VALUES(?,?,?,?)", (int(time.time()), ident, note, tags))
                    audit(db, "trade_note_updated", {"trade": ident})
                st.rerun()
        with st.expander("Append trade correction record"):
            st.caption("Correction records attach an operator statement to the immutable trade and cash ledger.")
            prior = store.rows("SELECT ts,proposed,reason FROM corrections WHERE category='trade' AND record=? ORDER BY id DESC LIMIT 20",
                               (str(ident),))
            if prior:
                st.dataframe(pd.DataFrame(prior), hide_index=True, width="stretch")
            with st.form(f"trade_correction_{ident}"):
                proposed = st.text_area("Proposed correction", max_chars=2000)
                reason = st.text_area("Reason and supporting evidence", max_chars=1000)
                confirm = st.checkbox("Confirm append to audit log")
                if st.form_submit_button("Save trade correction record"):
                    try:
                        if not proposed.strip() or not confirm:
                            raise ValueError("Enter the correction and confirm the audit entry")
                        with store.connect(write=True) as db:
                            save_correction(db, "trade", ident, records[ident], {"operator_statement": proposed},
                                            reason, int(time.time()))
                        st.rerun()
                    except ValueError as exc:
                        st.error(str(exc))


def accounts():
    st.title("Paper accounts")
    performance = store.rows("SELECT a.id,a.name,a.initial/100.0 initial_inr,a.cash/100.0 cash_inr,a.archived,a.parent,"
                             "(SELECT coalesce(sum(net),0)/100.0 FROM trades WHERE account=a.id) realized_inr,"
                             "(SELECT count(*) FROM positions WHERE account=a.id AND status='OPEN') positions FROM accounts a ORDER BY a.id")
    st.dataframe(pd.DataFrame(performance), hide_index=True, width="stretch")
    action = st.selectbox("Account action", ["Create", "Rename", "Deposit", "Withdraw", "Reset", "Archive"])
    ident = account_picker("Account to update", key="account_update") if action != "Create" else 0
    with st.form("account"):
        name = st.text_input("Account name", max_chars=100) if action in ("Create", "Rename") else ""
        amount = st.number_input("Virtual funds (₹)", min_value=1.0, max_value=10000000.0,
                                 value=10000.0 if action == "Create" else 100.0) if action in ("Create", "Deposit", "Withdraw") else 0.0
        confirm = st.checkbox(f"Confirm {action.lower()}") if action in ("Archive", "Reset") else True
        if st.form_submit_button("Apply account change", disabled=False):
            if not confirm:
                st.warning("Confirm the account action first.")
                return
            try:
                with store.connect(write=True) as db:
                    verb = {"Deposit": "funds", "Withdraw": "funds"}.get(action, action.lower())
                    result = manage_account(db, verb, ident, name, money(-amount if action == "Withdraw" else amount))
                    if ident == settings.account and action == "Reset":
                        put(db, "settings", settings.model_copy(update={"account": result}).model_dump(mode="json"))
                        if get(db, "intent") == "RUN":
                            put(db, "intent", "PAUSE")
                st.rerun()
            except ValueError as exc:
                st.error(str(exc))


def strategies():
    st.title("Strategies and backtests")
    rows = store.rows("SELECT * FROM strategies ORDER BY archived,id")
    st.dataframe(pd.DataFrame([{"ID": r["id"], "Name": r["name"], "Version": r["version"], "Enabled": bool(r["enabled"]),
                               "Archived": bool(r["archived"]), "Held-out trades": json.loads(r["validation"] or "{}").get("trades"),
                               "Held-out sum of net returns": json.loads(r["validation"] or "{}").get("net_sum")} for r in rows]),
                 hide_index=True, width="stretch")
    lookup = {r["id"]: r for r in rows}
    selected = st.selectbox("Strategy version", list(lookup), format_func=lambda i: f'{lookup[i]["name"]} v{lookup[i]["version"]} · #{i}')
    row = lookup[selected]
    family = row["family"]
    st.write(FAMILIES[family][1])
    st.caption(f'5-minute signals and completed 15-minute trend confirmation · Regimes {", ".join(FAMILIES[family][2])} · Exit via stop, target, trailing stop or square-off')
    report = json.loads(row["validation"] or "{}")
    eligible = bool(report.get("eligible") and report.get("fingerprint") == strategy_fingerprint(settings))
    st.caption("Eligible for automation" if eligible else "Backtest validation for the current settings is required.")
    if report:
        with st.expander("Held-out backtest results"):
            st.write({k: v for k, v in report.items() if k not in ("sample", "fingerprint")})
            st.dataframe(pd.DataFrame(report.get("sample", [])), hide_index=True, width="stretch")
    a, b, c = st.columns(3)
    if a.button("Queue backtest", disabled=bool(row["archived"])):
        queue("backtest", {"strategy": selected})
    if b.button("Disable" if row["enabled"] else "Enable", disabled=bool(row["archived"] or not (row["enabled"] or eligible))):
        with store.connect(write=True) as db:
            db.execute("UPDATE strategies SET enabled=? WHERE id=?", (int(not row["enabled"]), selected))
            audit(db, "strategy_enabled_changed", {"strategy": selected, "enabled": not row["enabled"]})
        st.rerun()
    if c.button("Archive strategy version", disabled=bool(row["archived"])):
        with store.connect(write=True) as db:
            db.execute("UPDATE strategies SET archived=1,enabled=0 WHERE id=?", (selected,))
            audit(db, "strategy_archived", {"strategy": selected})
        st.rerun()
    params = Strategy.model_validate_json(row["params"])
    operation = st.radio("Save as", ["New revision", "Duplicate preset", "Restore defaults", "Rename preset"], horizontal=True)
    initial = Strategy() if operation == "Restore defaults" else params
    with st.form(f"strategy_{selected}_{operation}"):
        name = st.text_input("Preset name", row["name"], max_chars=100)
        values = {}
        for key, label, ceiling in (("stop_atr", "Stop ATR multiplier", 5.0), ("target_atr", "Target ATR multiplier", 10.0),
                                    ("trailing_atr", "Trailing ATR multiplier", 10.0), ("min_volume", "Minimum relative volume", 10.0),
                                    ("min_net_return", "Minimum expected net return", 0.05), ("min_probability", "Minimum profitable probability", 0.98)):
            if operation in ("New revision", "Duplicate preset"):
                values[key] = st.number_input(label, 0.0, ceiling, getattr(initial, key), 0.001 if key == "min_net_return" else 0.05,
                                              format="%.3f")
        if st.form_submit_button("Save strategy preset"):
            try:
                validated = Strategy.model_validate(values) if values else initial
                if not name.strip():
                    raise ValueError("Strategy name is required")
                with store.connect(write=True) as db:
                    if operation == "Rename preset":
                        db.execute("UPDATE strategies SET name=? WHERE id=?", (name.strip(), selected))
                        saved = selected
                    else:
                        version = 1 if operation == "Duplicate preset" else row["version"] + 1
                        saved = db.execute("INSERT INTO strategies(family,name,version,params,replaces) VALUES(?,?,?,?,?)",
                                           (family, name.strip(), version, validated.model_dump_json(), selected)).lastrowid
                        if operation != "Duplicate preset":
                            db.execute("UPDATE strategies SET enabled=0 WHERE id=?", (selected,))
                    audit(db, "strategy_preset_saved", {"id": saved, "operation": operation})
                st.rerun()
            except ValueError as exc:
                st.error(str(exc))
    job_status()


def models():
    st.title("Models and learning")
    st.caption("XGBoost and logistic regression with chronological holdouts, probability calibration and simulated transaction costs.")
    if st.button(f"Queue {settings.horizon}-minute training", type="primary"):
        queue("train", {})
    st.caption("Training runs outside market hours when the worker and memory budget are available.")
    rows = store.rows("SELECT * FROM models ORDER BY ts DESC LIMIT 200")
    ready = [r for r in rows if r["approved"] and r["horizon"] == settings.horizon and r["signature"] == fingerprint(settings)]
    if rows:
        st.dataframe(pd.DataFrame([{"Version": r["id"], "Trained (IST)": timestamp(r["ts"]), "Horizon": r["horizon"],
                                   "Passed validation": bool(r["approved"]), "Samples": json.loads(r["metrics"])["samples"]} for r in rows]),
                     hide_index=True, width="stretch")
        lookup = {r["id"]: r for r in rows}
        selected = st.selectbox("Inspect model validation", list(lookup))
        st.json(json.loads(lookup[selected]["metrics"]))
    if ready:
        with store.connect() as db:
            active = get(db, f"active_model_{settings.horizon}")
        st.caption(f"Active version · {active or 'None'}")
        ids = [r["id"] for r in ready]
        model = st.selectbox("Compatible model to activate or roll back to", ids, index=ids.index(active) if active in ids else 0)
        if st.button("Activate model"):
            with store.connect(write=True) as db:
                put(db, f"active_model_{settings.horizon}", model)
                if get(db, "intent") == "RUN":
                    put(db, "intent", "PAUSE")
                audit(db, "model_activated", {"previous": active, "selected": model})
            st.rerun()
    else:
        st.info("No model has passed validation for this horizon and configuration.")
    job_status()


def reports():
    st.title("Reports and audit")
    overview()
    st.caption(f"Dashboard process RSS · {psutil.Process().memory_info().rss // 2**20} MiB")
    days = store.rows("SELECT day,details FROM reports ORDER BY day DESC LIMIT 365")
    if days:
        by_day = {r["day"]: r["details"] for r in days}
        selected = st.selectbox("Daily report", list(by_day))
        report = json.loads(by_day[selected])
        st.write(report["summary"])
        st.json(report)
        st.download_button("Download daily report", by_day[selected], f"{selected}.json", "application/json")
    else:
        st.info("Daily reports are saved after 15:35 IST while the worker is running.")
    if st.button("Run database integrity check"):
        st.json(store.integrity())
    st.subheader("Audit log")
    n = store.rows("SELECT count(*) n FROM audit")[0]["n"]
    page = page_control(n, "audit")
    audit_rows = store.rows("SELECT * FROM audit ORDER BY id DESC LIMIT 300 OFFSET ?", ((page - 1) * 300,))
    st.dataframe(pd.DataFrame(audit_rows), hide_index=True, width="stretch")
    csv_download(audit_rows, f"audit-{page}.csv")


PAGES = {
    "Overview": home, "Paper Desk Chat": agent_chat, "Automatic paper trading": automatic, "Manual paper trading": manual,
    "Market data history": market_data, "Strategies and backtests": strategies, "Models and learning": models,
    "Paper accounts": accounts, "Settings": configuration, "Reports and audit": reports,
}
with st.sidebar:
    st.markdown("### NSE Paper Desk")
    pages = [*list(PAGES)[:5], *HISTORY, *list(PAGES)[5:]]
    default_page = "Paper Desk Chat" if st.query_params.get("view") == "chat" else "Overview"
    page = st.radio("Workspace", pages, index=pages.index(default_page))
    st.caption("Local paper account · IST")
if page in HISTORY:
    history(page)
else:
    PAGES[page]()

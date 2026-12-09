import argparse
import os

os.environ["OMP_NUM_THREADS"] = "2"
os.environ["OPENBLAS_NUM_THREADS"] = "2"
os.environ["MKL_NUM_THREADS"] = "2"

import json
import logging
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as clock_time, timedelta
from enum import StrEnum
from logging.handlers import RotatingFileHandler

import numpy as np
import psutil

from config import IST, ist, standard_day
from market import MarketError, MarketObserver, aggregate, ingest, sync_range
from paper import ExecutionAgent, Ticket, fresh, money, session_ok, touch
from research import (PredictionAgent, Strategy, analysis, backtest, entries, fingerprint,
                      seed_strategies, strategy_fingerprint, train)
from store import Store, audit, encode, get, put

LOG = logging.getLogger("paper_agent")


class State(StrEnum):
    STARTING = "STARTING"
    READY = "READY"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"
    DEGRADED = "DEGRADED"
    ERROR = "ERROR"
    EMERGENCY_STOP = "EMERGENCY_STOP"


def state_for(intent, healthy, ready, exposure, *, starting=False, fatal=False):
    if intent == "EMERGENCY":
        return State.EMERGENCY_STOP
    if intent == "STOP":
        return State.STOPPING if exposure else State.STOPPED
    if fatal:
        return State.ERROR
    if starting:
        return State.STARTING
    if intent == "PAUSE":
        return State.PAUSED if healthy else State.DEGRADED
    if not healthy or (intent == "RUN" and not ready):
        return State.DEGRADED
    return State.RUNNING if intent == "RUN" else State.READY


class Supervisor:
    def __init__(self, store, market):
        self.store, self.market = store, market
        self.execution = ExecutionAgent()
        self.prediction = PredictionAgent(store.path.parent / "models")
        self.stop = threading.Event()
        self.feed_stop = threading.Event()
        self.feed_thread = None
        self.feed_key = None
        self.feed_status = "Waiting for Shoonya"
        self.tick_lock = threading.Lock()
        self.ticks = {}
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="paper")
        self.future = self.research_job = None
        self.verified = []
        self.calendar = None
        self.feed_initialized = False
        self.next_sync = 0
        self.last_synced = ()
        self.last_decisions = set()
        self.last_failure = ""
        self.day = None
        self.previous_state = None
        self.clock_snapshot = 0
        self.resource = {}

    def status(self, value):
        with self.tick_lock:
            self.feed_status = value
            if value != "Shoonya depth subscribed":
                self.ticks.clear()

    def tick(self, quote):
        with self.tick_lock:
            existing = self.ticks.get(quote[0])
            if existing is None or quote[1] >= existing[1]:
                self.ticks[quote[0]] = quote

    def pull(self):
        with self.tick_lock:
            values = list(self.ticks.values())
            self.ticks.clear()
            return values, self.feed_status

    def start_feed(self, symbols):
        pair = tuple(symbols)
        if pair == self.feed_key and (not pair or (self.feed_thread and self.feed_thread.is_alive())):
            return
        if self.feed_thread and self.feed_thread.is_alive():
            self.feed_stop.set()
            return
        self.feed_key = pair
        self.feed_stop = threading.Event()
        self.status("Waiting for Shoonya")
        if pair and self.market.sdk:
            self.feed_thread = threading.Thread(target=self.market.stream, daemon=True, name="shoonya-stream",
                                                args=(pair, self.feed_stop, self.tick, self.status), kwargs={"index": True})
            self.feed_thread.start()

    def sync(self, symbols, day, startup):
        confirmed = self.market.calendar(day)
        if startup:
            found = [s for s in symbols if self.market.search(s)]
        else:
            found = list(symbols)
        if confirmed:
            before = day - timedelta(days=3) if startup else day
            for symbol in found:
                frame = self.market.history(symbol, "1m", before, day)
                ingest(self.store, symbol, "1m", frame, "shoonya")
                saved = self.store.candles(symbol, "1m", limit=2000)
                for interval, size in (("5m", 5), ("15m", 15)):
                    ingest(self.store, symbol, interval, aggregate(saved, size), "derived")
                if startup or ist(time.time()).time() >= clock_time(15, 32):
                    daily = self.market.history(symbol, "D", day - timedelta(days=7), day)
                    ingest(self.store, symbol, "D", daily, "shoonya")
        return found, day.isoformat() if confirmed else None

    def schedule_data(self, settings, now):
        day = ist(now).date()
        if self.day != day:
            self.day = day
            self.previous_state = None
            self.last_decisions.clear()
            self.next_sync = 0
            self.last_synced = ()
            self.calendar = None
        if self.future and self.future.done():
            future = self.future
            self.future = None
            try:
                self.verified, calendar = future.result()
                self.calendar = calendar if calendar == day.isoformat() else None
                self.last_failure = ""
                self.feed_initialized = True
            except (MarketError, ValueError) as exc:
                self.last_failure = str(exc)
                self.calendar = None
                self.next_sync = now + 30
        if not self.market.sdk:
            self.last_failure = "Configure the OpenAlgo API key in .env"
            return
        key = tuple(settings.watchlist)
        needed = key != self.last_synced or not self.feed_initialized
        market_time = ist(now).time()
        due = (standard_day(day) and clock_time(9, 15) <= market_time <= clock_time(16, 0))
        if not self.future and now >= self.next_sync and (needed or due):
            self.last_synced = key
            self.next_sync = now - now % 300 + 320
            self.future = self.pool.submit(self.sync, key, day, needed)
        old_positions = self.store.rows("SELECT DISTINCT symbol FROM positions WHERE status='OPEN'")
        symbols = list(dict.fromkeys([s for s in self.verified if s in key] + [p["symbol"] for p in old_positions]))
        self.start_feed(symbols if due or old_positions else [])

    def report(self, now):
        stamp = ist(now)
        if stamp.time() < clock_time(15, 35):
            return
        day = stamp.date().isoformat()
        start = int(stamp.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        with self.store.connect(write=True) as db:
            if db.execute("SELECT 1 FROM reports WHERE day=?", (day,)).fetchone():
                return
            trades = [dict(x) for x in db.execute("SELECT account,count(*) exits,coalesce(sum(net),0)/100.0 net_inr "
                                                 "FROM trades WHERE ts>=? GROUP BY account", (start,))]
            signals = [dict(x) for x in db.execute("SELECT status,count(*) total FROM signals WHERE ts>=? GROUP BY status", (start,))]
            market = [dict(x) for x in db.execute("SELECT symbol,count(*) candles,min(low) low,max(high) high "
                                                 "FROM candles WHERE ts>=? AND interval='1m' GROUP BY symbol", (start,))]
            scores = [dict(x) for x in db.execute("SELECT model,count(*) resolved,avg(abs(o.actual-p.expected)) mae "
                                                "FROM predictions p JOIN outcomes o ON o.prediction=p.id WHERE p.ts>=? GROUP BY model", (start,))]
            details = dict(trades=trades, signals=signals, market=market, prediction_scores=scores,
                           system=get(db, "supervisor", {}), summary=f"{sum(x['exits'] for x in trades)} paper exits for {day} IST.")
            db.execute("INSERT INTO reports VALUES(?,?,?)", (day, now, encode(details)))

    def learn(self):
        with self.store.connect(write=True) as db:
            # Every close must be from a distinct completed 5m candle within the same session.
            rows = db.execute("SELECT p.id,p.candle,p.symbol,p.horizon,original.close AS base,later.close AS end "
                              "FROM predictions p JOIN candles original ON original.symbol=p.symbol AND original.interval='5m' "
                              "AND original.ts=p.candle JOIN candles later ON later.symbol=p.symbol AND later.interval='5m' "
                              "AND later.ts=p.candle+p.horizon*60 LEFT JOIN outcomes o ON o.prediction=p.id "
                              "WHERE o.prediction IS NULL ORDER BY p.id LIMIT 500").fetchall()
            for row in rows:
                ts = row["candle"]
                end = ts + row["horizon"] * 60
                count = db.execute("SELECT count(*) FROM candles WHERE symbol=? AND interval='5m' AND ts BETWEEN ? AND ?",
                                   (row["symbol"], ts, end)).fetchone()[0]
                if count == row["horizon"] // 5 + 1 and ist(ts).date() == ist(end).date():
                    db.execute("INSERT INTO outcomes VALUES(?,?,?)", (row["id"], end + 300, row["end"] / row["base"] - 1))

    def compatible(self, db, settings):
        selected = get(db, f"active_model_{settings.horizon}")
        row = db.execute("SELECT * FROM models WHERE id=? AND horizon=? AND signature=? AND approved=1",
                         (selected, settings.horizon, fingerprint(settings))).fetchone()
        if row is None:
            return None
        recent = db.execute("SELECT avg(err),count(*) FROM (SELECT abs(o.actual-p.expected) err FROM predictions p "
                            "JOIN outcomes o ON o.prediction=p.id WHERE p.model=? ORDER BY p.id DESC LIMIT 100",
                            (row["id"],)).fetchone()
        baseline = json.loads(row["metrics"])["folds"][-1]["return_mae"]
        if recent[1] >= 50 and recent[0] > max(0.002, baseline * 2):
            return None
        return row

    def process(self, now):
        with self.store.connect() as db:
            settings = self.store.settings(db)
        self.schedule_data(settings, now)
        ticks, feed_message = self.pull()
        if now - self.clock_snapshot >= 5:
            self.resource = {"available_mb": psutil.virtual_memory().available // 2**20,
                             "worker_rss_mb": psutil.Process().memory_info().rss // 2**20,
                             "system_cpu_pct": psutil.cpu_percent()}
            self.clock_snapshot = now
        with self.store.connect(write=True) as db:
            put(db, "verified_symbols", self.verified)
            put(db, "calendar", self.calendar)
            intent = get(db, "intent", "IDLE")
            close_requested = get(db, "close_all", False)
            market_open = session_ok(db, now, settings, entries=False)
            for q in ticks:
                db.execute("INSERT INTO quotes VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET "
                           "ts=excluded.ts,ltp=excluded.ltp,bid=excluded.bid,ask=excluded.ask,bid_qty=excluded.bid_qty,"
                           "ask_qty=excluded.ask_qty,volume=excluded.volume,payload=excluded.payload WHERE excluded.ts>=quotes.ts", q)
            account = db.execute("SELECT id FROM accounts WHERE id=? AND archived=0", (settings.account,)).fetchone()
            by_symbol = {q["symbol"]: q for q in db.execute("SELECT * FROM quotes WHERE ts>=?", (now - settings.stale_seconds,))}
            stream_ok = feed_message == "Shoonya depth subscribed"
            liquid = all(fresh(by_symbol.get(symbol), now, settings) for symbol in settings.watchlist)
            healthy = bool(account and market_open and stream_ok and liquid and set(settings.watchlist) <= set(self.verified)
                           and self.resource["available_mb"] >= 350)
            model = self.compatible(db, settings)
            strategy_rows = db.execute("SELECT * FROM strategies WHERE enabled=1 AND archived=0 AND validation IS NOT NULL").fetchall()
            strategies = [r for r in strategy_rows if (v := json.loads(r["validation"])).get("eligible")
                          and v["fingerprint"] == strategy_fingerprint(settings)]
            exposure = bool(db.execute("SELECT 1 FROM positions WHERE status='OPEN' LIMIT 1").fetchone())
            state = state_for(intent, healthy, bool(model and strategies), exposure)
            status = dict(status=state, intent=intent, ts=now, feed=feed_message, calendar=self.calendar,
                          reason=self.last_failure or ("Compatible model and validated strategies required" if not (model and strategies) else ""),
                          market_open=market_open, verified=self.verified, resources=self.resource,
                          close_pending=close_requested or intent in ("STOP", "EMERGENCY") and exposure)
            put(db, "supervisor", status)
            if state != self.previous_state:
                audit(db, "supervisor_state", status)
                self.previous_state = state
            if not market_open or intent in ("STOP", "EMERGENCY") or close_requested or ist(now).time() >= settings.square_off:
                self.execution.cancel_entries(db, now, "Session gate or shutdown")
            elif state != State.RUNNING:
                for order in db.execute("SELECT id FROM orders WHERE side='BUY' AND source='AUTO' AND status IN ('OPEN','PARTIAL')").fetchall():
                    self.execution.cancel(db, order["id"], now, "Automatic entries are paused")
            if stream_ok:
                for item in ticks:
                    if item[0] in by_symbol:
                        self.execution.tick(db, settings, by_symbol[item[0]], now,
                                            close_requested or intent in ("STOP", "EMERGENCY"))
            if close_requested and not db.execute("SELECT 1 FROM positions WHERE status='OPEN'").fetchone():
                put(db, "close_all", False)
        if market_open and not self.future and self.resource["available_mb"] >= 650:
            self.decide(settings, model, strategies, now)
        if now % 15 < 2:
            self.learn()
            self.report(now)
        self.jobs(settings, now)

    def decide(self, settings, model, strategies, now):
        time_bucket = (now - 12) // 300 * 300 - 300
        candidates = []
        for symbol in settings.watchlist:
            key = (symbol, time_bucket, settings.account)
            if key in self.last_decisions:
                continue
            expected = self.store.rows("SELECT 1 FROM candles WHERE symbol=? AND interval='5m' AND ts=?", (symbol, time_bucket))
            if not expected:
                continue
            self.last_decisions.add(key)
            frame = analysis(self.store, symbol, settings, limit=10000)
            frame = frame.loc[:time_bucket]
            if frame.empty or frame.index[-1] != time_bucket:
                continue
            x = frame.iloc[-1]
            contiguous = len(frame) >= 4 and np.all(np.diff(frame.index[-4:]) == 300)
            pred = None
            if model and contiguous and x.regime not in ("High volatility", "Unsuitable"):
                self.prediction.load(model)
                pred = self.prediction.predict(x, settings)
            with self.store.connect(write=True) as db:
                db.executemany("INSERT OR IGNORE INTO patterns VALUES(?,'5m',?,?)",
                               [(symbol, time_bucket, p) for p in x.patterns])
                if pred:
                    db.execute("INSERT OR IGNORE INTO predictions(ts,candle,symbol,account,model,horizon,up,down,sideways,"
                               "expected,profitable,uncertainty) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                               (now, time_bucket, symbol, settings.account, model["id"], settings.horizon,
                                *(pred[k] for k in ("up", "down", "sideways", "expected", "profitable", "uncertainty"))))
                for strategy in strategies or [None]:
                    label = f"{strategy['name']} v{strategy['version']} #{strategy['id']}" if strategy else "Supervisor"
                    reason = "No validated strategy and compatible model" if not (strategy and pred) else ""
                    ready = False
                    if strategy and pred:
                        params = Strategy.model_validate_json(strategy["params"])
                        condition = entries(frame.iloc[-3:], strategy["family"], params, frame.higher_trend.iloc[-3:]).iloc[-1]
                        ready = (condition and pred["expected"] - pred["cost"] >= params.min_net_return
                                 and pred["profitable"] >= params.min_probability
                                 and ist(now + settings.horizon * 60).time() < settings.square_off)
                        reason = "After-cost and technical conditions passed" if ready else "Strategy or after-cost thresholds not met"
                    details = {k: float(x[k]) if np.isfinite(x[k]) else None
                               for k in ("close", "fast", "medium", "slow", "long", "rsi", "vwap", "atr", "adx", "relative_volume")}
                    details.update({"patterns": x.patterns, "regime": x.regime, "prediction": pred})
                    result = db.execute("INSERT OR IGNORE INTO signals(ts,candle,account,symbol,strategy,model,status,reason,details)"
                                        " VALUES(?,?,?,?,?,?,?,?,?)", (now, time_bucket, settings.account, symbol,
                                        label, model["id"] if model else None, "WAIT", str(reason), encode(details)))
                    if ready and result.rowcount:
                        candidates.append((pred["expected"] - pred["cost"], result.lastrowid, symbol, label, x.atr, params))
        for _, sid, symbol, label, atr, params in sorted(candidates, reverse=True):
            with self.store.connect(write=True) as db:
                q = db.execute("SELECT * FROM quotes WHERE symbol=?", (symbol,)).fetchone()
                reason = "Supervisor is not running or quote expired"
                decision = "WAIT"
                now = int(time.time())
                if get(db, "intent") == "RUN" and get(db, "supervisor", {}).get("status") == State.RUNNING and fresh(q, now, settings):
                    estimate = touch(q, "BUY", settings)
                    stop = max(1, estimate - money(atr * params.stop_atr))
                    target = estimate + money(atr * params.target_atr)
                    trail = money(atr * params.trailing_atr) or None
                    qty = self.execution.risk.size(db, settings, settings.account, symbol, q, now, stop, target, trail)
                    reason = "Risk or capital limits prevent a position"
                    if qty:
                        outcome = self.execution.submit(db, settings, settings.account, symbol,
                                                        Ticket(side="BUY", qty=qty, stop=stop, target=target, trail=trail), now,
                                                        source="AUTO", signal=sid, strategy=label, model=model["id"])
                        reason = outcome["reason"] or f"Local paper order {outcome['order']} accepted"
                        decision = "BUY" if outcome["status"] == "OPEN" else "REJECTED"
                db.execute("UPDATE signals SET status=?,reason=? WHERE id=?", (decision, reason, sid))

    def interactive(self, db, settings, job, payload, now):
        kind = job["kind"]
        if kind == "submit":
            return self.execution.submit(db, settings, int(payload["account"]), payload["symbol"],
                                         Ticket.model_validate(payload["ticket"]), now)
        if kind == "cancel":
            self.execution.cancel(db, int(payload["order"]), now, "Cancelled by operator")
        elif kind == "amend":
            self.execution.amend(db, settings, int(payload["order"]), payload["changes"], now)
        elif kind == "protect":
            self.execution.protect(db, int(payload["position"]), payload["changes"])
        else:
            raise ValueError("Unsupported job")
        return {"result": "Saved"}

    def batch(self, job, payload, settings):
        if job["kind"] == "backfill":
            start, end = date.fromisoformat(payload["start"]), date.fromisoformat(payload["end"])
            symbol = payload["symbol"]
            if not self.market.search(symbol):
                raise ValueError("Symbol was not verified in the NSE master")
            interval = payload["interval"]
            results = sync_range(self.store, self.market, symbol, interval, start, end, payload["source"])
            if interval == "1m":
                cursor = start
                while cursor <= end:
                    chunk_end = min(end + timedelta(days=1), cursor + timedelta(days=5))
                    first = int(datetime.combine(cursor, clock_time(0), IST).timestamp())
                    last = int(datetime.combine(chunk_end, clock_time(0), IST).timestamp()) - 1
                    frame = self.store.candles(symbol, "1m", limit=2000, start=first, end=last)
                    for target, size in (("5m", 5), ("15m", 15)):
                        ingest(self.store, symbol, target, aggregate(frame, size), "derived")
                    cursor = chunk_end
            return results
        if job["kind"] == "train":
            return train(self.store, settings)
        rows = self.store.rows("SELECT * FROM strategies WHERE id=? AND archived=0", (int(payload["strategy"]),))
        if not rows:
            raise ValueError("Strategy unavailable")
        return backtest(self.store, rows[0], settings)

    def jobs(self, settings, now):
        if self.research_job and self.research_job[1].done():
            ident, future = self.research_job
            self.research_job = None
            try:
                state, result = "DONE", future.result()
            except Exception as exc:
                state, result = "ERROR", {"error": str(exc) if isinstance(exc, (MarketError, ValueError)) else type(exc).__name__}
                LOG.warning("Background job %d failed (%s)", ident, type(exc).__name__)
            with self.store.connect(write=True) as db:
                db.execute("UPDATE jobs SET state=?,result=? WHERE id=?", (state, encode(result), ident))
        stamp = ist(now)
        off_hours = not clock_time(9, 0) <= stamp.time() <= clock_time(15, 35)
        with self.store.connect(write=True) as db:
            for job in db.execute("SELECT * FROM jobs WHERE state='QUEUED' AND kind IN ('submit','cancel','amend','protect') ORDER BY id LIMIT 15").fetchall():
                db.execute("SAVEPOINT ticket")
                try:
                    if now - job["ts"] > 45:
                        raise ValueError("Interactive request expired")
                    output = self.interactive(db, settings, job, json.loads(job["payload"]), now)
                    state = "DONE"
                except (ValueError, KeyError, TypeError) as exc:
                    db.execute("ROLLBACK TO ticket")
                    output, state = {"error": str(exc)}, "ERROR"
                db.execute("RELEASE ticket")
                db.execute("UPDATE jobs SET state=?,result=? WHERE id=?", (state, encode(output), job["id"]))
            if self.research_job or self.resource["available_mb"] < 750:
                return
            if off_hours and settings.retrain and stamp.time() >= clock_time(16) and standard_day(stamp.date()):
                today = stamp.date().isoformat()
                yesterday = get(db, "last_training_requested", "")
                learned = db.execute("SELECT count(*) FROM outcomes WHERE ts>=?", (now - 86400 * 7,)).fetchone()[0]
                row = db.execute("SELECT 1 FROM models WHERE signature=? AND horizon=?", (fingerprint(settings), settings.horizon)).fetchone()
                data_days = db.execute("SELECT count(*) FROM candles WHERE interval='1m' AND ts>=?", (now - 86400 * 45,)).fetchone()[0]
                if today != yesterday and (learned >= 30 or not row) and data_days >= 5000:
                    if not db.execute("SELECT 1 FROM jobs WHERE state IN ('QUEUED','RUNNING') AND kind='train'").fetchone():
                        db.execute("INSERT INTO jobs(ts,kind,payload) VALUES(?,'train','{}')", (now,))
                    put(db, "last_training_requested", today)
            kinds = "'backfill','backtest','train'" if off_hours else "'backfill'"
            job = db.execute(f"SELECT * FROM jobs WHERE state='QUEUED' AND kind IN ({kinds}) ORDER BY id LIMIT 1").fetchone()
            if job:
                db.execute("UPDATE jobs SET state='RUNNING' WHERE id=?", (job["id"],))
                self.research_job = (job["id"], self.pool.submit(self.batch, dict(job), json.loads(job["payload"]), settings))

    def run(self):
        now = int(time.time())
        with self.store.connect(write=True) as db:
            seed_strategies(db)
            db.execute("UPDATE jobs SET state='ERROR',result=? WHERE state='RUNNING'", (encode({"error": "Previous worker interrupted"}),))
            self.execution.cancel_entries(db, now, "Worker restart requires fresh authorization")
            if get(db, "intent") not in ("EMERGENCY", "STOP"):
                put(db, "intent", "IDLE")
            put(db, "supervisor", {"status": State.STARTING, "ts": now})
        try:
            while not self.stop.is_set():
                now = int(time.time())
                try:
                    self.process(now)
                except Exception as exc:
                    LOG.error("Supervisor loop failed (%s)", type(exc).__name__)
                    with self.store.connect(write=True) as db:
                        intent = get(db, "intent", "IDLE")
                        self.execution.cancel_entries(db, now, "Supervisor error")
                        put(db, "supervisor", {"status": state_for(intent, False, False, True, fatal=True),
                                               "intent": intent, "ts": now, "reason": type(exc).__name__})
                self.stop.wait(1)
        finally:
            self.feed_stop.set()
            self.pool.shutdown(wait=False, cancel_futures=True)
            with self.store.connect(write=True) as db:
                self.execution.cancel_entries(db, int(time.time()), "Worker process stopped")
                put(db, "supervisor", {"status": State.STOPPED, "ts": int(time.time()),
                                       "reason": "Worker offline; protection requires the worker to run"})


def inspect_market(market):
    now = ist(time.time())
    results = {}
    def live_quote():
        market.verify_broker()
        return market.require().quotes(symbol="SBIN", exchange="NSE")["data"]["ltp"]

    probes = {
        "intervals": lambda: market.info("intervals")["data"],
        "analyzer_enabled": lambda: market.info("analyzer")["data"]["analyze_mode"],
        "shoonya_identity_verified": lambda: market.verify_broker() is None,
        "calendar_normal_session": lambda: market.calendar(now.date()),
        "symbols": lambda: {s: market.search(s) for s in ("SBIN", "ITC", "WIPRO", "NTPC", "TATASTEEL")},
        "quote_ltp": live_quote,
        "shoonya_candles": lambda: len(market.history("SBIN", "1m", now.date() - timedelta(days=5), now.date())),
        "historify_candles": lambda: len(market.history("SBIN", "1m", now.date() - timedelta(days=5), now.date(), "db")),
    }
    for key, probe in probes.items():
        try:
            results[key] = probe()
        except (MarketError, KeyError, TypeError) as exc:
            results[key] = str(exc) if isinstance(exc, MarketError) else "Unexpected response schema"
            if not market.sdk or ("Connect" in results[key] and key == "intervals"):
                break
    if market.sdk and isinstance(results.get("intervals"), dict):
        stop = threading.Event()
        results["websocket"] = "No subscription acknowledgement within 12 seconds"
        def status(message):
            results["websocket"] = message
            if message == "Shoonya depth subscribed":
                results["websocket"] = "Shoonya authenticated and subscribed; no fresh tick observed"
        def tick(_):
            results["websocket"] = "Shoonya authenticated, subscribed and sent a fresh tick"
            stop.set()
        thread = threading.Thread(target=market.stream, args=(["SBIN"], stop, tick, status), daemon=True)
        thread.start()
        thread.join(timeout=12)
        stop.set()
    return results


def main():
    parser = argparse.ArgumentParser()
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--inspect", action="store_true")
    actions.add_argument("--integrity", action="store_true")
    args = parser.parse_args()
    if args.inspect:
        print(json.dumps(inspect_market(MarketObserver()), indent=2))
        return
    store = Store()
    if args.integrity:
        result = store.integrity()
        print(json.dumps(result, indent=2))
        raise SystemExit(0 if result["sqlite"] == "ok" and not any(v for k, v in result.items() if k != "sqlite") else 1)
    market = MarketObserver()
    log = RotatingFileHandler(store.path.parent / "worker.log", maxBytes=2**20, backupCount=2, encoding="utf-8")
    logging.basicConfig(handlers=[log], level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with (store.path.parent / "worker.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        agent = Supervisor(store, market)
        signal.signal(signal.SIGINT, lambda *_: agent.stop.set())
        signal.signal(signal.SIGTERM, lambda *_: agent.stop.set())
        agent.run()


if __name__ == "__main__":
    main()

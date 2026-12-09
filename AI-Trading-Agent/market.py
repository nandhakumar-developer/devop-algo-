import json
import math
import os
import ssl
import threading
import time
from datetime import date, datetime, timedelta
from urllib.parse import urlsplit

import httpx
import pandas as pd
import websocket
from dotenv import dotenv_values
from openalgo import DataAPI

from config import INTERVALS, IST, OHLCV, ROOT, ist, standard_day
from store import audit, encode, get, put


class MarketError(RuntimeError):
    pass


def local_url(value, schemes):
    parsed = urlsplit(value)
    if (parsed.scheme not in schemes or parsed.hostname not in {"127.0.0.1", "::1", "localhost", "openalgo.local"}
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise MarketError("Configure a local OpenAlgo URL")
    return value.rstrip("/")


class ReadOnlySDK(DataAPI):
    def __init__(self, key, host, ca):
        super().__init__(key, host=host, timeout=12)
        self.client.close()
        context = ssl.create_default_context(cafile=ca) if ca else True
        self.client = httpx.Client(timeout=12, follow_redirects=False, trust_env=False, verify=context)
        self.lock = threading.Lock()
        self.next_call = 0

    def _make_request(self, endpoint, payload):
        allowed = {"history", "quotes", "search", "intervals", "analyzer", "market/timings", "market/holidays"}
        if endpoint not in allowed:
            raise MarketError("Read-only data route required")
        with self.lock:
            time.sleep(max(0, self.next_call - time.monotonic()))
            try:
                response = self.client.post(self.base_url + endpoint, json=payload)
                if response.status_code == 429:
                    retry = response.headers.get("Retry-After", "5")
                    self.next_call = time.monotonic() + min(60, int(retry) if retry.isdecimal() else 10)
                    raise MarketError("OpenAlgo rate limit")
                self.next_call = time.monotonic() + 0.8
                body = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                self.next_call = time.monotonic() + 3
                raise MarketError(f"OpenAlgo {endpoint}: {type(exc).__name__}") from None
        if response.status_code in (401, 403):
            raise MarketError("OpenAlgo rejected authentication or broker session")
        if not isinstance(body, dict) or body.get("status") != "success":
            if (endpoint == "history" and isinstance(body, dict)
                    and (body.get("error_type") == "no_data" or (response.status_code == 404 and payload.get("source") == "db"))):
                return {"status": "error", "error_type": "no_data"}
            raise MarketError(f"OpenAlgo {endpoint} failed (HTTP {response.status_code})")
        return body

    _post = _make_request


class MarketObserver:
    def __init__(self):
        env = {**dotenv_values(ROOT / ".env"), **os.environ}
        self.key = (env.get("OPENALGO_API_KEY") or "").strip()
        self.host = local_url(env.get("OPENALGO_URL") or "http://127.0.0.1:5000", {"http", "https"})
        self.ws = local_url(env.get("OPENALGO_WS_URL") or "ws://127.0.0.1:8765", {"ws", "wss"})
        self.ca = env.get("OPENALGO_CA_FILE")
        self.sdk = ReadOnlySDK(self.key, self.host, self.ca) if self.key else None
        self.authentication_lock = threading.Lock()
        self.last_identity = -float("inf")

    def require(self):
        if not self.sdk:
            raise MarketError("Set OPENALGO_API_KEY in the agent .env and restart the worker")
        return self.sdk

    def info(self, route, **fields):
        return self.require()._make_request(route, {"apikey": self.key, **fields})

    def search(self, symbol):
        response = self.require().search(query=symbol, exchange="NSE")
        return any(item.get("symbol") == symbol and item.get("exchange") == "NSE"
                   for item in response.get("data", []))

    def calendar(self, day):
        if not standard_day(day):
            return False
        response = self.info("market/timings", date=day.isoformat())
        sessions = [s for s in response.get("data", []) if s.get("exchange") == "NSE"]
        start = int(datetime.combine(day, datetime.strptime("09:15", "%H:%M").time(), IST).timestamp())
        return (len(sessions) == 1 and sessions[0].get("start_time") == start * 1000
                and sessions[0].get("end_time") == (start + 375 * 60) * 1000)

    def connect_stream(self):
        sock = websocket.create_connection(self.ws, timeout=5, http_no_proxy=["*"],
                                           sslopt={"ca_certs": self.ca} if self.ca else {})
        try:
            sock.send(encode({"action": "authenticate", "api_key": self.key}))
            auth = json.loads(sock.recv())
            if (auth.get("type") != "auth" or auth.get("status") != "success"
                    or str(auth.get("broker", "")).lower() != "shoonya"):
                raise MarketError("WebSocket did not authenticate with Shoonya")
            self.last_identity = time.monotonic()
            return sock
        except BaseException:
            sock.close(timeout=1)
            raise

    def verify_broker(self):
        self.require()
        with self.authentication_lock:
            if time.monotonic() - self.last_identity < 300:
                return
            try:
                self.connect_stream().close(timeout=1)
            except (OSError, websocket.WebSocketException, ValueError) as exc:
                raise MarketError(f"Shoonya identity check: {type(exc).__name__}") from None

    def history(self, symbol, interval, start, end, source="api", exchange="NSE"):
        if source == "api":
            self.verify_broker()
        frame = self.require().history(symbol=symbol, exchange=exchange, interval=interval,
                                       start_date=str(start), end_date=str(end), source=source)
        if isinstance(frame, dict) and frame.get("error_type") == "no_data":
            return pd.DataFrame(columns=OHLCV)
        if not isinstance(frame, pd.DataFrame) or not set(OHLCV).issubset(frame.columns):
            raise MarketError("Unexpected OpenAlgo candle schema")
        frame = frame[OHLCV].copy()
        frame.index = frame.index.tz_localize("UTC") if frame.index.tz is None else frame.index
        frame.index = frame.index.as_unit("s").asi8
        return frame

    def stream(self, symbols, stop, on_tick, on_status, *, index=False):
        self.require()
        backoff = 1
        requests = [{"exchange": "NSE", "symbol": s} for s in symbols]
        if index:
            requests.append({"exchange": "NSE_INDEX", "symbol": "NIFTY"})
        while not stop.is_set():
            socket = None
            try:
                socket = self.connect_stream()
                socket.send(encode({"action": "subscribe", "symbols": requests, "mode": "Depth"}))
                acknowledged = False
                deadline = time.monotonic() + 15
                while not stop.is_set():
                    if not acknowledged and time.monotonic() > deadline:
                        raise MarketError("WebSocket did not acknowledge subscriptions")
                    message = json.loads(socket.recv())
                    if message.get("type") == "subscribe":
                        accepted = {x.get("symbol") for x in message.get("subscriptions", [])
                                    if x.get("status") == "success"}
                        if not set(symbols) <= accepted:
                            raise MarketError("Shoonya did not accept every NSE watchlist subscription")
                        acknowledged = True
                        backoff = 1
                        on_status("Shoonya depth subscribed")
                    elif acknowledged and message.get("type") == "market_data":
                        exchange, symbol = message.get("exchange"), message.get("symbol")
                        if (exchange == "NSE" and symbol in symbols) or (index and exchange == "NSE_INDEX" and symbol == "NIFTY"):
                            parsed = quote(symbol, message.get("data", {}))
                            if parsed:
                                on_tick(parsed)
            except (OSError, websocket.WebSocketException, ValueError, MarketError) as exc:
                on_status(str(exc) if isinstance(exc, MarketError) else f"WebSocket reconnecting ({type(exc).__name__})")
            finally:
                if socket is not None:
                    socket.close(timeout=1)
            stop.wait(backoff)
            backoff = min(backoff * 2, 60)


def quote(symbol, data, now=None):
    now = int(time.time()) if now is None else now
    if not isinstance(data, dict):
        return None

    def positive(value):
        try:
            num = float(value)
            return num if math.isfinite(num) and num > 0 else None
        except (ValueError, TypeError):
            return None

    stamp, ltp = positive(data.get("shoonya_timestamp")), positive(data.get("ltp"))
    if not stamp or not ltp:
        return None
    ts = int(stamp / 1000 if stamp > 10**11 else stamp)
    if not now - 60 <= ts <= now + 1:
        return None
    depth = data.get("depth") or {}
    bids, asks = depth.get("buy") or [{}], depth.get("sell") or [{}]
    bid, ask = positive(bids[0].get("price")), positive(asks[0].get("price"))
    if not bid or not ask or bid > ask or ask / bid > 1.10:
        bid, ask = None, None
    payload = {key: positive(data.get(key)) for key in ("open", "high", "low", "close", "average_price")}
    return (symbol, ts, ltp, bid, ask,
            int(positive(bids[0].get("quantity")) or 0), int(positive(asks[0].get("quantity")) or 0),
            positive(data.get("volume")), encode(payload))


def valid_bar(ts, row, interval, now):
    if interval not in INTERVALS or ts < 946684800 or ts > now:
        return False
    if len(row) != 5 or not all(math.isfinite(x) for x in row):
        return False
    o, h, low, c, v = row
    if not (0 < low <= min(o, c) <= max(o, c) <= h and 0 <= v):
        return False
    stamp = ist(ts)
    minute = stamp.hour * 60 + stamp.minute - 555
    size = INTERVALS[interval]
    if interval == "D":
        return stamp.date() < ist(now).date() or ist(now).hour * 60 + ist(now).minute >= 932
    return (stamp.second == 0 and 0 <= minute < 375 and minute % size == 0
            and ts + 60 * size <= now - 3)


def ingest(store, symbol, interval, frame, source, now=None):
    now = int(time.time()) if now is None else now
    added = invalid = conflicts = 0
    with store.connect(write=True) as db:
        for entry in frame[OHLCV].itertuples(name=None):
            try:
                raw = entry[0]
                ts = int(raw)
                values = tuple(map(float, entry[1:]))
                if float(raw) != ts or not valid_bar(ts, values, interval, now):
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                invalid += 1
                continue
            if interval == "D":
                ts = int(datetime.combine(ist(ts).date(), datetime.min.time(), IST).timestamp())
            cur = db.execute("INSERT OR IGNORE INTO candles VALUES(?,?,?,?,?,?,?,?,?,?)",
                             (symbol, interval, ts, *values, source, now))
            added += cur.rowcount
            if not cur.rowcount:
                existing = db.execute("SELECT open,high,low,close,volume FROM candles WHERE symbol=? AND interval=? AND ts=?",
                                      (symbol, interval, ts)).fetchone()
                conflicts += not all(math.isclose(a, b, abs_tol=1e-6) for a, b in zip(values, existing))
        if added or invalid or conflicts:
            audit(db, "candle_ingest", dict(symbol=symbol, interval=interval, source=source,
                                           added=added, invalid=invalid, conflicts=conflicts))
    return dict(added=added, invalid=invalid, conflicts=conflicts)


def correct_candle(store, symbol, interval, ts, values, reason, now=None):
    now = int(time.time()) if now is None else now
    values = tuple(map(float, values))
    if not reason.strip() or len(reason) > 1000 or not valid_bar(ts, values, interval, now):
        raise ValueError("Supply valid OHLCV values and a reason for the correction")
    if now - ts < 86400:
        raise ValueError("Corrections are limited to historical records older than 24 hours")
    with store.connect(write=True) as db:
        original = db.execute("SELECT * FROM candles WHERE symbol=? AND interval=? AND ts=?",
                              (symbol, interval, ts)).fetchone()
        if original is None:
            raise ValueError("Candle does not exist")
        ident = save_correction(db, "candle", f"{symbol}/{interval}/{ts}", dict(original),
                                dict(zip(OHLCV, values)), reason, now)
        db.execute("INSERT INTO candle_edits VALUES(?,?,?,?,?,?,?,?,?)", (ident, symbol, interval, ts, *values))
        put(db, "data_revision", ident)
        db.execute("UPDATE strategies SET enabled=0,validation=NULL WHERE validation IS NOT NULL")
        db.execute("UPDATE models SET approved=0 WHERE approved=1")
        for horizon in (5, 15, 30):
            put(db, f"active_model_{horizon}", None)
        if get(db, "intent") == "RUN":
            put(db, "intent", "PAUSE")
    return ident


def save_correction(db, category, record, original, proposed, reason, now):
    if not reason.strip() or len(reason) > 1000:
        raise ValueError("A correction requires a documented reason")
    ident = db.execute("INSERT INTO corrections(ts,category,record,original,proposed,reason) VALUES(?,?,?,?,?,?)",
                       (now, category, str(record), encode(original), encode(proposed), reason.strip())).lastrowid
    audit(db, "correction_recorded", {"id": ident, "category": category, "record": str(record)})
    return ident


def aggregate(frame, size):
    if frame.empty:
        return frame[OHLCV]
    width = size * 60
    # IST session start is 03:45 UTC, aligned for both target intervals.
    keys = frame.index // width * width
    groups = frame.groupby(keys)
    bars = groups.agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
    return bars.loc[groups.size().eq(size)]


def sync_range(store, market, symbol, interval, start, end, source="api"):
    totals = dict(added=0, invalid=0, conflicts=0)
    if end < start or (end - start).days > 366 or end > ist(time.time()).date():
        raise MarketError("Choose an ordered date range of at most 367 days ending today or earlier")
    size = 4 if interval == "1m" else 29
    while start <= end:
        last = min(start + timedelta(days=size), end)
        frame = market.history(symbol, interval, start, last, source)
        result = ingest(store, symbol, interval, frame, source)
        for key in totals:
            totals[key] += result[key]
        start = last + timedelta(days=1)
    return totals


def missing_minutes(rows, start: date, end: date, now):
    found = set(rows)
    result = []
    while start <= end:
        if standard_day(start):
            first = int(datetime.combine(start, datetime.min.time(), IST).timestamp()) + 555 * 60
            missing = sum(ts not in found for ts in range(first, min(first + 375 * 60, now - 62), 60))
            if missing:
                result.append({"date": str(start), "missing_minutes": missing})
        start += timedelta(days=1)
    return result

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from config import ROOT, Settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS candles(
 symbol TEXT, interval TEXT, ts INTEGER, open REAL, high REAL, low REAL, close REAL, volume REAL,
 source TEXT NOT NULL, imported INTEGER NOT NULL, PRIMARY KEY(symbol,interval,ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS quotes(
 symbol TEXT PRIMARY KEY, ts INTEGER, ltp REAL, bid REAL, ask REAL, bid_qty INTEGER, ask_qty INTEGER,
 volume REAL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS accounts(
 id INTEGER PRIMARY KEY, name TEXT NOT NULL, initial INTEGER NOT NULL, cash INTEGER NOT NULL,
 archived INTEGER NOT NULL DEFAULT 0, parent INTEGER REFERENCES accounts(id)
);
CREATE TABLE IF NOT EXISTS orders(
 id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, account INTEGER NOT NULL REFERENCES accounts(id),
 symbol TEXT NOT NULL, side TEXT NOT NULL, kind TEXT NOT NULL, qty INTEGER NOT NULL,
 price INTEGER, trigger INTEGER, filled INTEGER NOT NULL DEFAULT 0, fill_value INTEGER NOT NULL DEFAULT 0,
 status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', source TEXT NOT NULL,
 mode TEXT NOT NULL DEFAULT 'LOCAL_PAPER', signal INTEGER, strategy TEXT, model TEXT,
 stop INTEGER, target INTEGER, trail INTEGER, reserve INTEGER NOT NULL DEFAULT 0, updated INTEGER NOT NULL,
 triggered INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_per_symbol
 ON orders(account,symbol) WHERE status IN ('OPEN','PARTIAL');
CREATE INDEX IF NOT EXISTS order_history ON orders(account,ts);
CREATE INDEX IF NOT EXISTS orders_by_signal ON orders(signal) WHERE signal IS NOT NULL;
CREATE TABLE IF NOT EXISTS fills(
 id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES orders(id), ts INTEGER NOT NULL,
 qty INTEGER NOT NULL, price INTEGER NOT NULL, fee INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS positions(
 id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, account INTEGER NOT NULL REFERENCES accounts(id),
 symbol TEXT NOT NULL, qty INTEGER NOT NULL, entry_qty INTEGER NOT NULL,
 entry_value INTEGER NOT NULL, entry_fee INTEGER NOT NULL, stop INTEGER NOT NULL, target INTEGER,
 trail INTEGER, high INTEGER NOT NULL, low INTEGER NOT NULL, mark INTEGER NOT NULL,
 status TEXT NOT NULL DEFAULT 'OPEN', source TEXT NOT NULL, strategy TEXT, model TEXT,
 mode TEXT NOT NULL DEFAULT 'LOCAL_PAPER', closed INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS one_position_per_symbol
 ON positions(account,symbol) WHERE status='OPEN';
CREATE TABLE IF NOT EXISTS trades(
 id INTEGER PRIMARY KEY, position INTEGER NOT NULL REFERENCES positions(id), account INTEGER NOT NULL,
 symbol TEXT NOT NULL, entry_ts INTEGER NOT NULL, ts INTEGER NOT NULL, qty INTEGER NOT NULL,
 entry_value INTEGER NOT NULL, exit_price INTEGER NOT NULL, stop INTEGER NOT NULL, target INTEGER,
 gross INTEGER NOT NULL, fees INTEGER NOT NULL, net INTEGER NOT NULL, reason TEXT NOT NULL,
 source TEXT NOT NULL, strategy TEXT, model TEXT, mode TEXT NOT NULL DEFAULT 'LOCAL_PAPER'
);
CREATE INDEX IF NOT EXISTS trade_history ON trades(account,ts);
CREATE TABLE IF NOT EXISTS trade_notes(
 id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, trade INTEGER NOT NULL REFERENCES trades(id),
 note TEXT NOT NULL, tags TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS strategies(
 id INTEGER PRIMARY KEY, family TEXT NOT NULL, name TEXT NOT NULL, version INTEGER NOT NULL,
 params TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0,
 validation TEXT, replaces INTEGER REFERENCES strategies(id)
);
CREATE TABLE IF NOT EXISTS signals(
 id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, candle INTEGER NOT NULL, account INTEGER NOT NULL,
 symbol TEXT NOT NULL, strategy TEXT NOT NULL, model TEXT, status TEXT NOT NULL,
 reason TEXT NOT NULL, details TEXT NOT NULL, UNIQUE(candle,account,symbol,strategy)
);
CREATE INDEX IF NOT EXISTS signal_history ON signals(account,ts);
CREATE TABLE IF NOT EXISTS predictions(
 id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, candle INTEGER NOT NULL, symbol TEXT NOT NULL,
 account INTEGER NOT NULL, model TEXT NOT NULL, horizon INTEGER NOT NULL, up REAL NOT NULL,
 down REAL NOT NULL, sideways REAL NOT NULL, expected REAL NOT NULL, profitable REAL NOT NULL,
 uncertainty REAL NOT NULL, UNIQUE(candle,symbol,model,account)
);
CREATE INDEX IF NOT EXISTS prediction_history ON predictions(account,ts);
CREATE TABLE IF NOT EXISTS outcomes(
 prediction INTEGER PRIMARY KEY REFERENCES predictions(id), ts INTEGER NOT NULL, actual REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS patterns(
 symbol TEXT, interval TEXT, ts INTEGER, name TEXT, PRIMARY KEY(symbol,interval,ts,name)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS models(
 id TEXT PRIMARY KEY, ts INTEGER NOT NULL, horizon INTEGER NOT NULL, path TEXT NOT NULL,
 approved INTEGER NOT NULL, signature TEXT NOT NULL, metrics TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit(
 id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, event TEXT NOT NULL, details TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs(
 id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'QUEUED', result TEXT
);
CREATE TABLE IF NOT EXISTS reports(day TEXT PRIMARY KEY, ts INTEGER NOT NULL, details TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS corrections(
 id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, category TEXT NOT NULL, record TEXT NOT NULL,
 original TEXT NOT NULL, proposed TEXT NOT NULL, reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS candle_edits(
 id INTEGER PRIMARY KEY REFERENCES corrections(id), symbol TEXT NOT NULL, interval TEXT NOT NULL, ts INTEGER NOT NULL,
 open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL, volume REAL NOT NULL,
 FOREIGN KEY(symbol,interval,ts) REFERENCES candles(symbol,interval,ts)
);
CREATE INDEX IF NOT EXISTS candle_edit_lookup ON candle_edits(symbol,interval,ts,id DESC);
"""

IMMUTABLE = ("candles", "fills", "trades", "trade_notes", "predictions", "outcomes", "audit", "corrections", "candle_edits")


def encode(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False)


def get(db, key, default=None):
    row = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def put(db, key, value):
    db.execute("INSERT INTO kv VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, encode(value)))


def audit(db, event, details):
    db.execute("INSERT INTO audit(ts,event,details) VALUES(?,?,?)", (int(time.time()), event, encode(details)))


class Store:
    def __init__(self, path=None):
        directory = Path(os.environ.get("PAPER_DATA_DIR") or ROOT / "data")
        self.path = Path(path) if path is not None else directory / "agent.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            for table in IMMUTABLE:
                for operation in ("UPDATE", "DELETE"):
                    db.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_{table}_{operation.lower()} BEFORE {operation} ON {table} "
                               f"BEGIN SELECT raise(ABORT,'{table} is append-only'); END")
            db.execute("INSERT OR IGNORE INTO accounts(id,name,initial,cash) VALUES(1,'Paper account',1000000,1000000)")

    @contextmanager
    def connect(self, *, write=False):
        db = sqlite3.connect(self.path, timeout=8)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA recursive_triggers=ON")
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def settings(self, db):
        return Settings.model_validate(get(db, "settings", {}))

    def rows(self, sql, params=()):
        with self.connect() as db:
            return [dict(row) for row in db.execute(sql, params)]

    def job(self, kind, payload):
        with self.connect(write=True) as db:
            return db.execute("INSERT INTO jobs(ts,kind,payload) VALUES(?,?,?)",
                              (int(time.time()), kind, encode(payload))).lastrowid

    def candles(self, symbol, interval, *, limit=700, start=0, end=2**40, offset=0, ascending=False):
        import pandas as pd
        order = "ASC" if ascending else "DESC"
        rows = self.rows("SELECT c.ts,coalesce(e.open,c.open) open,coalesce(e.high,c.high) high,"
                         "coalesce(e.low,c.low) low,coalesce(e.close,c.close) close,coalesce(e.volume,c.volume) volume,"
                         "CASE WHEN e.id IS NULL THEN c.source ELSE 'corrected' END source FROM candles c "
                         "LEFT JOIN candle_edits e ON e.id=(SELECT id FROM candle_edits WHERE symbol=c.symbol AND "
                         "interval=c.interval AND ts=c.ts ORDER BY id DESC LIMIT 1) "
                         f"WHERE c.symbol=? AND c.interval=? AND c.ts BETWEEN ? AND ? ORDER BY c.ts {order} LIMIT ? OFFSET ?",
                         (symbol, interval, start, end, limit, offset))
        columns = ["ts", "open", "high", "low", "close", "volume", "source"]
        frame = pd.DataFrame(rows, columns=columns).sort_values("ts")
        return frame.set_index("ts")

    def integrity(self):
        with self.connect() as db:
            db.execute("BEGIN")
            result = {"sqlite": db.execute("PRAGMA quick_check").fetchone()[0],
                      "foreign_key_errors": len(db.execute("PRAGMA foreign_key_check").fetchall())}
            result["account_cash_errors"] = [
                r["id"] for r in db.execute("""
                WITH flow AS (
                    SELECT cast(json_extract(details,'$.account') AS INTEGER) AS account_id,
                           sum(json_extract(details,'$.amount')) AS delta
                    FROM audit WHERE event='account_funds' GROUP BY account_id
                ), executions AS (
                    SELECT o.account, sum(CASE WHEN o.side='BUY' THEN -f.qty*f.price ELSE f.qty*f.price END-f.fee) AS delta
                    FROM fills f JOIN orders o ON o.id=f.order_id GROUP BY o.account
                )
                SELECT a.id FROM accounts a LEFT JOIN flow ON flow.account_id=a.id
                LEFT JOIN executions e ON e.account=a.id
                WHERE a.cash!=a.initial+coalesce(flow.delta,0)+coalesce(e.delta,0)""")
            ]
            result["order_fill_errors"] = [
                r["id"] for r in db.execute("""
                SELECT o.id FROM orders o LEFT JOIN fills f ON f.order_id=o.id GROUP BY o.id
                HAVING o.filled!=coalesce(sum(f.qty),0) OR o.fill_value!=coalesce(sum(f.qty*f.price),0)
                   OR o.filled>o.qty OR (o.status='FILLED' AND o.filled!=o.qty)""")
            ]
            result["position_quantity_errors"] = [
                r["id"] for r in db.execute("""
                SELECT p.id FROM positions p LEFT JOIN trades t ON t.position=p.id GROUP BY p.id
                HAVING p.entry_qty!=p.qty+coalesce(sum(t.qty),0) OR (p.status='CLOSED' AND p.qty!=0)
                   OR (p.status='OPEN' AND p.qty<=0)""")
            ]
            result["trade_pnl_errors"] = [
                r["id"] for r in db.execute("SELECT id FROM trades WHERE gross!=qty*exit_price-entry_value OR net!=gross-fees")
            ]
        return result

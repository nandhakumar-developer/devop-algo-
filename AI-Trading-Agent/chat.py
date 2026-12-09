import re
from dataclasses import dataclass

from config import ist
from paper import RiskManager, Ticket, charge, money, touch
from research import technical
from store import get

PRICE = r"\d{1,7}(?:\.\d{1,2})?"
TRADE = re.compile(
    rf"(?P<side>buy|sell) (?P<qty>\d{{1,6}}) (?:shares? of )?"
    rf"(?P<symbol>[a-z\d][a-z\d&-]{{0,29}})"
    rf"(?: at (?P<price>{PRICE}))?"
    rf"(?: stop(?: loss|-loss)? (?P<stop>{PRICE}))?"
    rf"(?: target (?P<target>{PRICE}))?",
    re.IGNORECASE,
)
ALIASES = {"ema": "ema crossover", "vwap": "ema crossover", "orb": "opening range breakout",
           "opening range": "opening range breakout", "pullback": "trend pullback"}
CONTROLS = {
    "start agent": ("RUN", "Start automatic paper scanning"),
    "resume agent": ("RUN", "Resume automatic paper scanning"),
    "pause agent": ("PAUSE", "Pause new automatic paper entries"),
    "stop agent": ("STOP", "Stop the agent and request that paper positions close"),
}
EXAMPLES = (
    "Try: status · analyze NIFTY 50 · analyze SBIN · show market · show positions · "
    "performance · backtest EMA crossover · buy 2 SBIN stop 750 target 820 · sell 2 SBIN"
)


@dataclass(frozen=True)
class Reply:
    message: str
    kind: str | None = None
    payload: dict | None = None


def format_inr(paise):
    return f"₹{paise / 100:,.2f}"


def normalize(text):
    result = " ".join(text.strip().rstrip("?.!").split()).casefold()
    result = re.sub(r"\b(?:nifty\s*50|nifit\s*50)\b", "nifty", result)
    for prefix in ("please ", "can you "):
        if result.startswith(prefix):
            result = result[len(prefix):]
    return re.sub(r"^(?:paper )(?=buy |sell )", "", result)


def order_preview(store, settings, account, match, now):
    args = match.groupdict()
    symbol = args["symbol"].upper()
    if symbol == "NIFTY":
        return Reply("NIFTY 50 is a market index. Use “analyze NIFTY 50” to see its data, or name a verified NSE cash symbol for a paper order.")
    side = args["side"].upper()
    if side == "BUY" and not args["stop"]:
        return Reply("A buy needs a protective stop. Format: buy QUANTITY SYMBOL stop STOP_PRICE target TARGET_PRICE.")
    if side == "SELL" and (args["stop"] or args["target"]):
        return Reply("Use “sell QUANTITY SYMBOL” to reduce a paper position, or include “at PRICE” for a limit exit.")
    values = {key: money(args[key]) if args[key] else None for key in ("price", "stop", "target")}
    try:
        ticket = Ticket(side=side, qty=int(args["qty"]), kind="LIMIT" if values["price"] else "MARKET", **values)
    except ValueError:
        return Reply("Check the quantity and prices. Enter a positive whole share quantity and prices in rupees.")

    with store.connect() as db:
        if side == "BUY" and symbol not in settings.watchlist:
            return Reply(f"{symbol} is outside the active watchlist. Add it in Settings for NSE symbol verification.")
        q = db.execute("SELECT * FROM quotes WHERE symbol=?", (symbol,)).fetchone()
        reason, _ = RiskManager().inspect(db, settings, account, symbol, ticket, q, now, "MANUAL")
    if reason:
        return Reply(f"Paper order blocked. {reason}. No order was queued.")

    price = ticket.price if ticket.kind == "LIMIT" else touch(q, ticket.side, settings)
    value = price * ticket.qty
    protection = f" · stop {format_inr(ticket.stop)}" if ticket.stop else ""
    protection += f" · target {format_inr(ticket.target)}" if ticket.target else ""
    return Reply(f"Paper account #{account} · {ticket.side} {ticket.qty} {symbol} · {ticket.kind} at an estimated "
                 f"{format_inr(price)}{protection}\nEstimated value {format_inr(value)} · fees {format_inr(charge(settings, value))}. "
                 "Review and confirm below.", "submit", {"account": account, "symbol": symbol, "ticket": ticket.model_dump()})


def analysis_reply(store, settings, symbol, now):
    if symbol != "NIFTY" and symbol not in settings.watchlist:
        return Reply(f"{symbol} is outside the watchlist. Add it in Settings before requesting analysis.")
    name = "NIFTY 50" if symbol == "NIFTY" else symbol
    quote = store.rows("SELECT ltp,ts FROM quotes WHERE symbol=?", (symbol,))
    lines = []
    if quote:
        tick = quote[0]
        freshness = "recent" if -1 <= now - tick["ts"] <= settings.stale_seconds else "stale"
        lines.append(f"{name} last recorded price {tick['ltp']:,.2f} at {ist(tick['ts']):%d %b %H:%M:%S} IST ({freshness}).")
    bars = store.candles(symbol, "5m", limit=400)
    if bars.empty:
        lines.append(f"No completed five-minute candles are stored for {name}. Indicator analysis needs historical data.")
        return Reply("\n".join(lines))
    row = technical(bars, settings).iloc[-1]
    levels = [f"{label} {row[key]:,.2f}" for key, label in (
        ("close", "Close"), ("vwap", "VWAP"), ("rsi", "RSI"), ("support", "Support"), ("resistance", "Resistance")
    ) if row[key] == row[key]]
    lines += [f"{name} completed five-minute candle at {ist(int(bars.index[-1]) + 300):%d %b %H:%M} IST.",
              " · ".join(levels) + f" · Regime {row.regime}.",
              "Patterns: " + (", ".join(row.patterns) or "none detected") + "."]
    return Reply("\n".join(lines))


def backtest_reply(store, argument):
    name = ALIASES.get(argument, argument)
    choices = store.rows("SELECT id,name,version,validation FROM strategies WHERE archived=0 ORDER BY id")
    matches = [r for r in choices if r["name"].casefold() == name or str(r["id"]) == name.lstrip("#")]
    if len(matches) == 1:
        row = matches[0]
        return Reply(f"Run a paper backtest for {row['name']} v{row['version']} (#{row['id']}) on stored watchlist candles? "
                     "Confirm below. The worker runs it outside market hours and records the results after costs.",
                     "backtest", {"strategy": row["id"]})
    listing = ", ".join(f"#{r['id']} {r['name']} v{r['version']}" for r in (matches or choices))
    return Reply(f"Choose a saved strategy by name or ID. {listing}" if listing else "Create a strategy preset before backtesting.")


def respond(store, settings, account, text, now):
    command = normalize(text)
    if match := TRADE.fullmatch(command):
        return order_preview(store, settings, account, match, now)
    if command.startswith(("buy ", "sell ")):
        return Reply("Enter one order at a time with an exact quantity and symbol. "
                     "Examples: buy 2 SBIN stop 750 target 820 · sell 2 SBIN · sell 2 SBIN at 810.")
    if command in ("status", "agent status", "is the agent working"):
        with store.connect() as db:
            status = get(db, "supervisor", {})
        heartbeat = status.get("ts", 0)
        if not 0 <= now - heartbeat <= 15:
            return Reply("The paper worker is offline. Its last heartbeat is missing or older than 15 seconds.")
        return Reply(f"Paper worker online · {status.get('status', 'Starting')} · intent {status.get('intent', 'IDLE')}. "
                     f"{status.get('feed', 'Feed unavailable')}. {status.get('reason', '')}".rstrip())
    if command in CONTROLS:
        intent, label = CONTROLS[command]
        return Reply(f"{label}? Confirm below.", "control", {"intent": intent})
    if command in ("market", "show market", "analyze market", "analyse market"):
        symbols = {"NIFTY", *settings.watchlist}
        quotes = [row for row in store.rows("SELECT symbol,ltp,ts FROM quotes ORDER BY symbol") if row["symbol"] in symbols]
        if not quotes:
            return Reply("No Shoonya quotes have reached the paper worker yet. Type “status” to check the connection.")
        return Reply("\n".join(f"{r['symbol']} {r['ltp']:,.2f} · {ist(r['ts']):%d %b %H:%M:%S} IST"
                               + (" · stale" if not -1 <= now - r["ts"] <= settings.stale_seconds else "") for r in quotes))
    if match := re.fullmatch(r"analy[sz]e(?: the)? ([a-z\d&-]+)", command):
        return analysis_reply(store, settings, match[1].upper(), now)
    if command.startswith("backtest "):
        return backtest_reply(store, command.removeprefix("backtest ").removeprefix("the ").removesuffix(" indicator"))
    if command in ("positions", "show positions", "show paper positions"):
        positions = store.rows("SELECT symbol,qty,mark FROM positions WHERE account=? AND status='OPEN' ORDER BY id", (account,))
        return Reply("\n".join(f"{p['symbol']} · {p['qty']} shares · last mark {format_inr(p['mark'])}" for p in positions)
                     if positions else f"Paper account #{account} has no open positions.")
    if command in ("performance", "show performance", "profit", "profitability", "p&l"):
        totals = store.rows("SELECT count(*) n,coalesce(sum(net),0) net,coalesce(sum(fees),0) fees,"
                            "coalesce(sum(net>0),0) wins FROM trades WHERE account=?", (account,))[0]
        if not totals["n"]:
            return Reply(f"Paper account #{account} has no completed exits to evaluate yet.")
        return Reply(f"Paper account #{account} · {totals['n']} completed exits · {totals['wins']} profitable after costs. "
                     f"Net realized P&L {format_inr(totals['net'])} after {format_inr(totals['fees'])} in fees.")
    return Reply(EXAMPLES)

import hashlib
import os
import time
import uuid

os.environ["OMP_NUM_THREADS"] = "2"
os.environ["OPENBLAS_NUM_THREADS"] = "2"
os.environ["MKL_NUM_THREADS"] = "2"

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field

from config import IST, OHLCV
from market import aggregate
from paper import charge, money
from store import audit, encode, get, put

FAMILIES = {
    "ema_cross": ("EMA crossover", "Fast EMA crosses above the medium EMA with price above session VWAP.", ("Bullish",)),
    "opening_range": ("Opening range breakout", "Close breaks the completed opening range with relative volume.", ("Bullish", "Sideways")),
    "trend_pullback": ("Trend pullback", "Price reclaims the medium EMA in an established bullish trend.", ("Bullish",)),
}
FEATURES = ["return1", "roc", "relative_volume", "rsi", "atr_pct", "adx", "ema_gap", "trend_gap",
            "vwap_gap", "macd_pct", "band_position", "body", "upper_wick", "lower_wick", "slope", "hour"]


class Strategy(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, validate_default=True)
    stop_atr: float = Field(1.5, gt=0.1, le=5)
    target_atr: float = Field(2.5, gt=0.1, le=10)
    trailing_atr: float = Field(1.5, ge=0, le=10)
    min_volume: float = Field(1.15, ge=0, le=10)
    min_net_return: float = Field(0.001, ge=0, le=0.05)
    min_probability: float = Field(0.55, ge=0.5, le=0.98)


def seed_strategies(db):
    for family, (name, _, _) in FAMILIES.items():
        if db.execute("SELECT 1 FROM strategies WHERE family=?", (family,)).fetchone() is None:
            db.execute("INSERT INTO strategies(family,name,version,params) VALUES(?,?,1,?)",
                       (family, name, Strategy().model_dump_json()))


def smooth(values, length):
    # Wilder seed is the SMA of the first complete window.
    seed = values.rolling(length, min_periods=length).mean().first_valid_index()
    result = values.astype("float64").copy()
    if seed is None:
        return result * np.nan
    result.loc[:seed] = np.nan
    result.loc[seed] = values.loc[:seed].tail(length).mean()
    return result.ewm(alpha=1 / length, adjust=False, ignore_na=True).mean()


def technical(bars, settings, size=5):
    frame = bars[OHLCV].astype("float64").copy()
    if frame.empty:
        return frame
    index = pd.to_datetime(frame.index, unit="s", utc=True).tz_convert(IST)
    day = pd.Series(index.date, index=frame.index)
    minute = pd.Series(index.hour * 60 + index.minute - 555, index=frame.index)
    o, h, low, c, v = (frame[k] for k in OHLCV)
    ema = [c.ewm(span=n, min_periods=n, adjust=False).mean() for n in settings.ema]
    frame[["fast", "medium", "slow", "long"]] = pd.concat(ema, axis=1).to_numpy()
    frame["sma"] = c.rolling(settings.sma).mean()
    frame["macd"] = c.ewm(span=12, min_periods=12, adjust=False).mean() - c.ewm(span=26, min_periods=26, adjust=False).mean()
    frame["macd_signal"] = frame.macd.ewm(span=9, min_periods=9, adjust=False).mean()
    frame["macd_histogram"] = frame.macd - frame.macd_signal
    typical = (h + low + c) / 3
    frame["vwap"] = (typical * v).groupby(day).cumsum() / v.groupby(day).cumsum().replace(0, np.nan)
    delta = c.diff()
    gains, losses = smooth(delta.clip(lower=0), settings.rsi), smooth(-delta.clip(upper=0), settings.rsi)
    frame["rsi"] = (100 * gains / (gains + losses)).mask((gains == 0) & (losses == 0), 50)
    rlo, rhi = frame.rsi.rolling(settings.rsi).min(), frame.rsi.rolling(settings.rsi).max()
    frame["stoch_rsi"] = ((frame.rsi - rlo) / (rhi - rlo).replace(0, np.nan)).rolling(3).mean()
    tr = pd.concat([h - low, (h - c.shift()).abs(), (low - c.shift()).abs()], axis=1).max(axis=1)
    frame["atr"] = smooth(tr, settings.atr)
    up, down = h.diff(), -low.diff()
    plus, minus = smooth(up.where((up > down) & (up > 0), 0), settings.atr), smooth(down.where((down > up) & (down > 0), 0), settings.atr)
    dx = 100 * (plus - minus).abs() / (plus + minus).replace(0, np.nan)
    frame["adx"] = smooth(dx.mask((plus == 0) & (minus == 0), 0), settings.atr)
    frame["supertrend"] = supertrend(c, (h + low) / 2, frame.atr)
    mean, std = c.rolling(settings.bands).mean(), c.rolling(settings.bands).std(ddof=0)
    frame["upper_band"], frame["lower_band"] = mean + 2 * std, mean - 2 * std
    frame["volume_ma"] = v.shift().rolling(20).mean()
    frame["relative_volume"] = (v / frame.volume_ma.replace(0, np.nan)).clip(upper=20)
    frame["return1"], frame["roc"] = c.pct_change(), c.pct_change(6)
    n = settings.swing_window
    frame["resistance"], frame["support"] = h.shift().rolling(n).max(), low.shift().rolling(n).min()
    frame["swing_high"], frame["swing_low"] = h.ge(frame.resistance), low.le(frame.support)
    completed = frame.groupby(day).agg({"high": "max", "low": "min", "close": "last"})
    complete_session = frame.groupby(day).size().eq(375 // size) & minute.groupby(day).max().eq(375 - size)
    previous = completed.where(complete_session, np.nan).shift()
    frame["previous_high"], frame["previous_low"] = day.map(previous.high), day.map(previous.low)
    frame["previous_close"] = day.map(previous.close)
    opening = frame.loc[minute.lt(settings.opening_minutes)].groupby(day).agg({"high": "max", "low": "min"})
    enough = minute.loc[minute.lt(settings.opening_minutes)].groupby(day).size().eq(settings.opening_minutes // size)
    frame["range_high"] = day.map(opening.high.where(enough)).where(minute.ge(settings.opening_minutes))
    frame["range_low"] = day.map(opening.low.where(enough)).where(minute.ge(settings.opening_minutes))
    span = (h - low).replace(0, np.nan)
    frame["body"] = ((c - o) / span).fillna(0)
    frame["upper_wick"] = ((h - np.maximum(o, c)) / span).fillna(0)
    frame["lower_wick"] = ((np.minimum(o, c) - low) / span).fillna(0)
    frame["slope"] = ema[1].pct_change(3)
    frame["atr_pct"], frame["ema_gap"], frame["trend_gap"] = frame.atr / c, ema[0] / ema[1] - 1, ema[2] / ema[3] - 1
    frame["vwap_gap"], frame["macd_pct"] = c / frame.vwap - 1, frame.macd / c
    frame["band_position"] = ((c - frame.lower_band) / (4 * std).replace(0, np.nan)).fillna(0.5)
    frame["hour"] = minute / 375
    enough = frame[FEATURES].notna().all(axis=1)
    bullish = (c > ema[1]) & (ema[0] > ema[1]) & (ema[1] > ema[2]) & (frame.adx > 20)
    bearish = (c < ema[1]) & (ema[0] < ema[1]) & (ema[1] < ema[2]) & (frame.adx > 20)
    frame["regime"] = np.select([~enough, frame.atr_pct > 0.012, bullish, bearish],
                                ["Unsuitable", "High volatility", "Bullish", "Bearish"], default="Sideways")
    frame["patterns"] = patterns(frame, minute, settings)
    frame[FEATURES] = frame[FEATURES].astype("float32")
    return frame


def supertrend(close, mid, atr):
    normal_upper = (mid + 3 * atr).to_numpy()
    normal_lower = (mid - 3 * atr).to_numpy()
    output = np.full(len(close), np.nan)
    closes = close.to_numpy()
    upper = lower = np.nan
    direction = -1
    for i in range(len(close)):
        if not np.isfinite(normal_upper[i]):
            continue
        if i == 0 or not np.isfinite(upper):
            upper, lower = normal_upper[i], normal_lower[i]
        else:
            if normal_upper[i] < upper or closes[i - 1] > upper:
                upper = normal_upper[i]
            if normal_lower[i] > lower or closes[i - 1] < lower:
                lower = normal_lower[i]
        if direction == -1 and closes[i] > upper:
            direction = 1
        elif direction == 1 and closes[i] < lower:
            direction = -1
        output[i] = lower if direction == 1 else upper
    return output


def patterns(f, minute, settings):
    o, h, low, c = (f[key] for key in OHLCV[:4])
    tol = settings.pattern_tolerance
    breakout, breakdown = c.gt(f.resistance), c.lt(f.support)
    upper, lower = h.rolling(4).max(), low.rolling(4).min()
    higher, declining = upper.gt(upper.shift(4)) & lower.gt(lower.shift(4)), upper.lt(upper.shift(4)) & lower.lt(lower.shift(4))
    prior_break = f.resistance.where(breakout).ffill(limit=5).shift()
    last_peak, last_trough = h.shift(2), low.shift(2)
    two_peaks = (h.shift(6) / last_peak - 1).abs().le(tol) & h.shift(4).lt(last_peak * (1 - tol))
    two_troughs = (low.shift(6) / last_trough - 1).abs().le(tol) & low.shift(4).gt(last_trough * (1 + tol))
    crossed_range = c.gt(f.range_high) & c.shift().le(f.range_high)
    flags = {
        "Uptrend": f.regime.eq("Bullish"), "Downtrend": f.regime.eq("Bearish"), "Sideways": f.regime.eq("Sideways"),
        "Higher highs and lows": higher, "Lower highs and lows": declining, "Breakout": breakout,
        "Breakdown": breakdown, "Breakout retest": low.le(prior_break * (1 + tol)) & c.ge(prior_break) & ~breakout,
        "False breakout": breakout.shift(fill_value=False) & c.lt(f.resistance.shift()),
        "Double top": two_peaks & c.lt(low.shift(4)), "Double bottom": two_troughs & c.gt(h.shift(4)),
        "Bullish engulfing": c.gt(o) & c.shift().lt(o.shift()) & o.le(c.shift()) & c.ge(o.shift()),
        "Bearish engulfing": c.lt(o) & c.shift().gt(o.shift()) & o.ge(c.shift()) & c.le(o.shift()),
        "Hammer": f.lower_wick.ge(2 * f.body.abs()) & f.lower_wick.ge(0.55) & f.upper_wick.le(0.15),
        "Shooting star": f.upper_wick.ge(2 * f.body.abs()) & f.upper_wick.ge(0.55) & f.lower_wick.le(0.15),
        "Doji": f.body.abs().le(0.1) & h.gt(low), "Trend reversal": (higher & declining.shift(4, fill_value=False)) | (declining & higher.shift(4, fill_value=False)),
        "Momentum continuation": higher & f.roc.gt(tol) & f.macd_histogram.gt(0),
        "Volume breakout": (breakout | breakdown) & f.relative_volume.ge(1.5),
        "Gap-up": minute.eq(0) & o.gt(f.previous_close * (1 + tol)),
        "Gap-down": minute.eq(0) & o.lt(f.previous_close * (1 - tol)), "Opening range breakout": crossed_range,
    }
    matrix = pd.DataFrame(flags).fillna(False).to_numpy()
    names = list(flags)
    return [[names[i] for i in np.flatnonzero(row)] for row in matrix]


def entries(frame, family, params, trend=None):
    eligible = frame.regime.isin(FAMILIES[family][2]) & frame.relative_volume.ge(params.min_volume)
    if trend is not None:
        eligible &= trend
    c, medium = frame.close, frame.medium
    if family == "ema_cross":
        condition = frame.fast.gt(medium) & frame.fast.shift().le(medium.shift()) & c.gt(frame.vwap)
    elif family == "opening_range":
        condition = c.gt(frame.range_high) & c.shift().le(frame.range_high)
    else:
        condition = c.gt(medium) & c.shift().le(medium.shift()) & frame.slope.gt(0) & c.gt(frame.vwap)
    return eligible & condition


def fingerprint(settings):
    ignored = {"account", "risk_fraction", "daily_loss", "exposure_fraction", "max_positions", "stale_seconds", "retrain"}
    return hashlib.sha256(encode(settings.model_dump(mode="json", exclude=ignored)).encode()).hexdigest()


def strategy_fingerprint(settings):
    return hashlib.sha256(encode([fingerprint(settings), settings.risk_fraction, settings.daily_loss,
                                  settings.exposure_fraction, settings.max_positions]).encode()).hexdigest()


def analysis(store, symbol, settings, limit=6000):
    minutes = store.candles(symbol, "1m", limit=limit)
    five = technical(aggregate(minutes, 5), settings)
    fifteen = technical(aggregate(minutes, 15), settings, 15)
    if not five.empty and not fifteen.empty:
        higher = (fifteen.fast > fifteen.medium) & fifteen.regime.isin(["Bullish", "Sideways"])
        higher.index = higher.index + 15 * 60
        end = five.index + 5 * 60
        aligned = higher.reindex(end, method="ffill", tolerance=15 * 60)
        five["higher_trend"] = aligned.eq(True).to_numpy()
    elif not five.empty:
        five["higher_trend"] = False
    return five


def exact_labels(frame, horizon):
    future_index = frame.index + horizon * 60
    aligned = frame.close.reindex(future_index)
    current_dates = pd.to_datetime(frame.index, unit="s", utc=True).tz_convert(IST).date
    future_dates = pd.to_datetime(future_index, unit="s", utc=True).tz_convert(IST).date
    target = aligned.to_numpy() / frame.close.to_numpy() - 1
    target[current_dates != future_dates] = np.nan
    # A matching endpoint is insufficient if bars are missing between entry and outcome.
    for gap in range(300, horizon * 60, 300):
        target[~(frame.index + gap).isin(frame.index)] = np.nan
    return target


def round_trip_cost(price, settings, qty=1):
    cents = int(round(price * 100)) * qty
    return (settings.spread_bps + 2 * settings.slippage_bps) / 10000 + 2 * charge(settings, cents) / cents


class PredictionAgent:
    def __init__(self, directory):
        self.version = None
        self.model = None
        self.directory = directory

    def load(self, row):
        if row["id"] != self.version:
            from joblib import load
            path = self.directory / f"{uuid.UUID(row['id']).hex}.joblib"
            self.model = load(path)
            self.version = row["id"]

    def predict(self, record, settings):
        if self.model is None:
            raise ValueError("No compatible model is loaded")
        data = pd.DataFrame([record[FEATURES].to_dict()], columns=FEATURES, dtype="float32")
        if not np.isfinite(data.to_numpy()).all():
            raise ValueError("Model inputs contain missing or invalid values")
        raw = self.model["move"].predict_proba(data).clip(1e-8, 1)
        probs = self.model["calibration"].predict_proba(np.log(raw))[0]
        profit = self.model["profit"].predict_proba(data)[0, 1]
        predicted = float(self.model["return"].predict(data)[0])
        return dict(down=float(probs[0]), sideways=float(probs[1]), up=float(probs[2]),
                    expected=predicted, profitable=float(profit), uncertainty=float(1 - max(probs)),
                    cost=round_trip_cost(record.close, settings))


def train(store, settings):
    from joblib import dump
    from sklearn.linear_model import LogisticRegression
    from sklearn.model_selection import TimeSeriesSplit
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    from sklearn.metrics import log_loss
    from threadpoolctl import threadpool_limits
    from xgboost import XGBClassifier, XGBRegressor

    with store.connect() as db:
        revision = get(db, "data_revision", 0)
    frames = []
    for symbol in settings.watchlist:
        f = analysis(store, symbol, settings, limit=45000)
        if f.empty:
            continue
        f["actual"] = exact_labels(f, settings.horizon)
        f["cost"] = f.close.map(lambda price: round_trip_cost(price, settings))
        frames.append(f[FEATURES + ["actual", "cost"]].dropna())
    if not frames:
        raise ValueError("Import or backfill completed 1-minute candles first")
    data = pd.concat(frames).sort_index()
    times = data.index.unique()
    if len(times) < 900:
        raise ValueError("Training needs at least 900 distinct usable five-minute timestamps")
    horizon = settings.horizon * 60
    x = data[FEATURES]
    y = np.select([data.actual.lt(-0.001), data.actual.gt(0.001)], [0, 2], default=1)
    profitable = data.actual.gt(data.cost).astype("int8").to_numpy()
    params = dict(n_estimators=100, max_depth=4, learning_rate=0.05, tree_method="hist", max_bin=128,
                  n_jobs=2, device="cpu", subsample=0.8, colsample_bytree=0.8, random_state=42)
    splits = []
    with threadpool_limits(limits=2):
        for train_idx, test_idx in TimeSeriesSplit(n_splits=3).split(times):
            cutoff = times[train_idx[len(train_idx) * 4 // 5]]
            start = times[test_idx[0]]
            fit = data.index < cutoff - horizon
            calibration = (data.index >= cutoff) & (data.index < start - horizon)
            test = (data.index >= start) & (data.index <= times[test_idx[-1]])
            if any(len(np.unique(y[mask])) < 3 for mask in (fit, calibration, test)) or any(len(np.unique(profitable[mask])) < 2 for mask in (fit, calibration)):
                raise ValueError("A chronological fold lacks both profitable outcomes and all three movement classes")
            move = XGBClassifier(**params).fit(x.loc[fit], y[fit])
            baseline = make_pipeline(StandardScaler(), LogisticRegression(max_iter=400)).fit(x.loc[fit], y[fit])
            calibrator = LogisticRegression(max_iter=500).fit(np.log(move.predict_proba(x.loc[calibration]).clip(1e-8, 1)), y[calibration])
            probabilities = calibrator.predict_proba(np.log(move.predict_proba(x.loc[test]).clip(1e-8, 1)))
            base_probs = baseline.predict_proba(x.loc[test])
            profit = make_pipeline(StandardScaler(), LogisticRegression(max_iter=400)).fit(x.loc[fit], profitable[fit])
            returns = XGBRegressor(**params).fit(x.loc[fit], data.actual.loc[fit])
            select = (probabilities[:, 2] >= 0.5) & (profit.predict_proba(x.loc[test])[:, 1] >= 0.55)
            net = (data.actual - data.cost).loc[test].to_numpy()
            splits.append(dict(samples=int(test.sum()), signals=int(select.sum()), net_sum=float(net[select].sum()),
                               baseline_net_sum=float(net[base_probs[:, 2] >= 0.5].sum()),
                               log_loss=float(log_loss(y[test], probabilities)),
                               baseline_log_loss=float(log_loss(y[test], base_probs)),
                               return_mae=float(np.abs(returns.predict(x.loc[test]) - data.actual.loc[test]).mean())))
    last = splits[-1]
    approved = (sum(f["signals"] for f in splits) >= 15 and last["signals"] >= 5 and last["net_sum"] > 0
                and sum(f["net_sum"] for f in splits) > max(0, sum(f["baseline_net_sum"] for f in splits))
                and last["log_loss"] <= last["baseline_log_loss"] * 1.1)
    model_id = uuid.uuid4().hex
    directory = store.path.parent / "models"
    directory.mkdir(parents=True, exist_ok=True)
    file = directory / f"{model_id}.joblib"
    dump(dict(move=move, calibration=calibrator, profit=profit, **{"return": returns}), file.with_suffix(".tmp"))
    file.with_suffix(".tmp").replace(file)
    metrics = {"folds": splits, "samples": len(data), "validation_cutoff": int(times[-1])}
    with store.connect(write=True) as db:
        approved = approved and revision == get(db, "data_revision", 0)
        signature = fingerprint(settings)
        db.execute("INSERT INTO models VALUES(?,?,?,?,?,?,?)",
                   (model_id, int(time.time()), settings.horizon, file.name, int(approved), signature, encode(metrics)))
        key = f"active_model_{settings.horizon}"
        existing_row = db.execute("SELECT approved,signature FROM models WHERE id=?", (get(db, key),)).fetchone()
        if approved and (not existing_row or not existing_row["approved"] or existing_row["signature"] != signature):
            put(db, key, model_id)
        audit(db, "model_trained", {"model": model_id, "eligible": approved})
    return {"model": model_id, "eligible": approved, **metrics}


def backtest(store, row, settings):
    params = Strategy.model_validate_json(row["params"])
    with store.connect() as db:
        revision = get(db, "data_revision", 0)
        capital = db.execute("SELECT initial FROM accounts WHERE id=?", (settings.account,)).fetchone()
        starting_cash = capital["initial"] if capital else money(10000)
    results = []
    for symbol in settings.watchlist:
        f = analysis(store, symbol, settings, limit=45000)
        if len(f) < 450:
            continue
        signal = entries(f, row["family"], params, f.higher_trend)
        split = len(f) * 2 // 3
        pos = None
        # Start the held-out period flat. Signal bar cannot fill its own entry.
        for i in range(split + 1, len(f)):
            bar, prior = f.iloc[i], f.iloc[i - 1]
            when, previous = pd.to_datetime([f.index[i], f.index[i - 1]], unit="s", utc=True).tz_convert(IST)
            if pos and when.date() != pos["day"]:
                results.append(simulated_trade(symbol, f.index[i], pos, bar.open, "Next available open after gap"))
                pos = None
            if (not pos and signal.iloc[i - 1] and f.index[i] - f.index[i - 1] == 300
                    and when.date() == previous.date() and settings.entry_start <= when.time() < settings.square_off):
                friction = (settings.spread_bps / 2 + settings.slippage_bps) / 10000
                price = bar.open * (1 + friction)
                pos = dict(day=when.date(), price=price, stop=price - prior.atr * params.stop_atr,
                           target=price + prior.atr * params.target_atr, trail=prior.atr * params.trailing_atr,
                           initial_stop=price - prior.atr * params.stop_atr,
                           ts=int(f.index[i]), friction=friction)
            if pos:
                raw, reason = None, ""
                if when.time() >= settings.square_off:
                    raw, reason = bar.open, "Square-off"
                elif bar.low <= pos["stop"]:
                    raw, reason = min(bar.open, pos["stop"]), "Stop"
                elif bar.high > pos["target"]:
                    raw, reason = pos["target"], "Target"
                if raw is not None:
                    results.append(simulated_trade(symbol, f.index[i], pos, raw, reason))
                    pos = None
                elif pos["trail"]:
                    pos["stop"] = max(pos["stop"], bar.high - pos["trail"])
    results, ending_cash, drawdown = replay_capital(results, starting_cash, settings)
    wins = sum(item["net"] > 0 for item in results)
    net = sum(item["net"] for item in results)
    approved = len(results) >= 15 and ending_cash > starting_cash and net > 0 and wins >= 5
    report = dict(eligible=approved, trades=len(results), net_sum=net, wins=wins, starting_cash_inr=starting_cash / 100,
                  ending_cash_inr=ending_cash / 100, max_realized_drawdown_inr=drawdown / 100,
                  fingerprint=strategy_fingerprint(settings), sample=results[-200:])
    with store.connect(write=True) as db:
        if revision != get(db, "data_revision", 0):
            report["eligible"] = False
        db.execute("UPDATE strategies SET validation=? WHERE id=?", (encode(report), row["id"]))
        audit(db, "strategy_backtest", {"strategy": row["id"], "trades": len(results), "eligible": approved})
    return report


def simulated_trade(symbol, ts, position, raw_exit, reason):
    return dict(symbol=symbol, entry_ts=position["ts"], ts=int(ts), entry=money(position["price"]),
                exit=money(raw_exit * (1 - position["friction"])), stop=money(position["initial_stop"]), reason=reason)


def replay_capital(candidates, starting_cash, settings):
    from collections import defaultdict
    from config import ist

    events = defaultdict(lambda: [[], []])
    for i, trade in enumerate(candidates):
        events[trade["entry_ts"]][0].append(i)
        events[trade["ts"]][1].append(i)
    cash, basis, peak, drawdown = starting_cash, 0, starting_cash, 0
    held, daily, results = {}, defaultdict(int), []

    def exit_trade(i, day):
        nonlocal cash, basis, peak, drawdown
        if i not in held:
            return
        qty, buy_fee = held.pop(i)
        trade = candidates[i]
        entry, exit_value = trade["entry"] * qty, trade["exit"] * qty
        sell_fee = charge(settings, exit_value)
        net = exit_value - entry - buy_fee - sell_fee
        cash += exit_value - sell_fee
        basis -= entry
        daily[day] += net
        peak = max(peak, cash + basis)
        drawdown = max(drawdown, peak - cash - basis)
        results.append({**trade, "qty": qty, "net": net / entry, "net_inr": net / 100})

    for ts, (opening, closing) in sorted(events.items()):
        day = ist(ts).date()
        for i in closing:
            if candidates[i]["entry_ts"] < ts:
                exit_trade(i, day)
        for i in sorted(opening, key=lambda j: candidates[j]["symbol"]):
            trade = candidates[i]
            entry, stop = trade["entry"], trade["stop"]
            equity = cash + basis
            if len(held) >= settings.max_positions or daily[day] <= -money(settings.daily_loss) or not 0 < stop < entry:
                continue
            budget = min(cash, int(equity * settings.exposure_fraction) - basis)
            risk_budget = int(equity * settings.risk_fraction)
            upper = max(0, min(budget // entry, risk_budget // (entry - stop)))
            low = 0
            while low < upper:
                qty = (low + upper + 1) // 2
                fee = charge(settings, qty * entry)
                risk = qty * (entry - stop) + fee + charge(settings, qty * stop)
                if qty * entry + fee <= budget and risk <= risk_budget:
                    low = qty
                else:
                    upper = qty - 1
            if low:
                fee = charge(settings, entry * low)
                cash -= entry * low + fee
                basis += entry * low
                held[i] = (low, fee)
        for i in closing:
            if candidates[i]["entry_ts"] == ts:
                exit_trade(i, day)
    return results, cash, drawdown

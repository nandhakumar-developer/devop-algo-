"""Apex Signal Matrix Pro for the OpenAlgo Python Strategy Manager."""

import hashlib
import json
import logging
import os
import re
import signal
import sqlite3
from contextlib import closing, contextmanager
from datetime import timedelta
from pathlib import Path
from threading import Event
from zoneinfo import ZoneInfo

import httpx
import numpy as np
import pandas as pd
from openalgo import api

# OPENALGO CONFIGURATION
HOST = "http://127.0.0.1:5000"
SYMBOL = "NIFTY"
EXCHANGE = "NSE_INDEX"
INTERVAL = "5m"
QUANTITY = 1
PAPER_TRADING = True

# Leave empty for virtual fills on the signal instrument in paper mode.
# For a real instrument, enter the exact OpenAlgo symbol and exchange and set
# QUANTITY in units (a multiple of the contract lot size). Live requires both.
TRADE_SYMBOL = ""
TRADE_EXCHANGE = ""
PRODUCT = "MIS"  # MIS for intraday; NRML is also supported for NSE/BSE F&O.
MIS_FLATTEN_MINUTES = 20  # Close early and block fresh entries after this cutoff.
HISTORY_DAYS = 210
HISTORY_BATCH_DAYS = 14  # Reduce for a broker with a smaller request limit.
SETTLE_SECONDS = 8
POLL_SECONDS = 5
API_TIMEOUT = 15
STATE_DIRECTORY = Path(".run") / "apex"

# ==========================================================
# APEX SIGNAL MATRIX PRO - PYTHON VERSION
# ==========================================================

# ENGINE SETTINGS
LOOKBACK = 34
SWING_LEN = 4
ATR_LEN = 14
EMA_FAST = 21
EMA_MID = 55
EMA_SLOW = 200
ADX_LEN = 14
SMOOTH = 3

# SIGNAL THRESHOLDS
ENTRY_THRESHOLD = 67
STRONG_THRESHOLD = 80
EXIT_THRESHOLD = 48
BIAS_EDGE = 8
COOLDOWN = 6

# FILTERS
USE_HTF = True
HTF = "4h"
AVOID_CHOP = True
USE_SESSION_FILTER = False
SESSION_START = "07:00"
SESSION_END = "17:00"
MIN_RR = 1.2

# RISK MANAGEMENT
STOP_ATR = 1.4
TRAIL_ATR = 1.2
TRAIL_LOOKBACK = 10

RR1 = 1.0
RR2 = 2.0
RR3 = 3.0

RESET_PLAN_ON_EXIT = False

# SCORING WEIGHTS
WEIGHT_TREND = 0.28
WEIGHT_MOMENTUM = 0.28
WEIGHT_STRUCTURE = 0.22
WEIGHT_PARTICIPATION = 0.10
WEIGHT_RISK = 0.12

# ZONE SETTINGS
ZONE_DEPTH = 24
ZONE_WIDTH_ATR = 0.22
MIN_TICK = 0.01


# ==========================================================
# HELPER FUNCTIONS
# ==========================================================

def clamp(value, minimum=0, maximum=100):
    return np.clip(value, minimum, maximum)


def norm_score(value, minimum, maximum):
    if maximum == minimum:
        return 50.0

    return clamp(
        (value - minimum) /
        (maximum - minimum) * 100
    )


def ema(series, length):
    return series.ewm(
        span=length,
        adjust=False,
        ignore_na=True
    ).mean()


def sma(series, length):
    return series.rolling(length).mean()


def rma(series, length):
    # Wilder's moving average with SMA initialization
    values = series.to_numpy(dtype=float)
    result = np.full(len(values), np.nan)

    seed = []
    previous = np.nan

    for i, value in enumerate(values):

        if np.isnan(value):
            result[i] = previous
            continue

        if np.isnan(previous):
            seed.append(value)

            if len(seed) == length:
                previous = np.mean(seed)

        else:
            previous = (
                previous * (length - 1) + value
            ) / length

        result[i] = previous

    return pd.Series(result, index=series.index)


def atr(data, length=14):

    high = data["high"]
    low = data["low"]
    close = data["close"]

    tr = pd.concat(
        [
            high - low,
            abs(high - close.shift(1)),
            abs(low - close.shift(1))
        ],
        axis=1
    ).max(axis=1)

    return rma(tr, length)


def rsi(series, length=14):

    change = series.diff()

    gain = change.clip(lower=0)
    loss = -change.clip(upper=0)

    avg_gain = rma(gain, length)
    avg_loss = rma(loss, length)

    rs = avg_gain / avg_loss

    result = 100 - (100 / (1 + rs))

    result = result.mask(avg_loss == 0, 100)
    result = result.mask(
        (avg_gain == 0) & (avg_loss > 0), 0
    )

    return result


def macd(series, fast=12, slow=26, signal=9):

    macd_line = ema(series, fast) - ema(series, slow)

    signal_line = ema(macd_line, signal)

    histogram = macd_line - signal_line

    return macd_line, signal_line, histogram


def adx(data, length=14):

    high = data["high"]
    low = data["low"]
    close = data["close"]

    up = high.diff()
    down = -low.diff()

    plus_dm = pd.Series(
        np.where(
            (up > down) & (up > 0),
            up,
            0.0
        ),
        index=data.index
    )

    minus_dm = pd.Series(
        np.where(
            (down > up) & (down > 0),
            down,
            0.0
        ),
        index=data.index
    )

    tr = pd.concat(
        [
            high - low,
            abs(high - close.shift(1)),
            abs(low - close.shift(1))
        ],
        axis=1
    ).max(axis=1)

    plus_dm.iloc[0] = np.nan
    minus_dm.iloc[0] = np.nan
    tr.iloc[0] = np.nan

    atr_value = rma(tr, length)

    plus_di = 100 * rma(
        plus_dm, length
    ) / atr_value

    minus_di = 100 * rma(
        minus_dm, length
    ) / atr_value

    di_sum = plus_di + minus_di

    dx = (
        100 * abs(plus_di - minus_di) /
        di_sum.replace(0, np.nan)
    )

    dx = dx.mask(di_sum == 0, 0)

    return rma(dx, length)


# ==========================================================
# SUPPLY AND DEMAND ZONES
# ==========================================================

def get_zone(
    levels,
    price,
    tolerance,
    atr_value,
    direction
):

    best_level = np.nan
    best_score = 0.0

    if not levels or atr_value <= 0:
        return best_level, best_score

    for level in levels:

        if direction == "above":
            distance = (level - price) / atr_value
        else:
            distance = (price - level) / atr_value

        if 0.2 <= distance <= 6.0:

            cluster = sum(
                abs(peer - level) <= tolerance
                for peer in levels
            )

            score = (
                cluster * 18.0 +
                (6.0 - distance) * 7.0
            )

            if score > best_score:
                best_score = score
                best_level = level

    return best_level, clamp(best_score)


# ==========================================================
# HIGHER TIMEFRAME DATA
# ==========================================================

def calculate_htf(data):

    htf_data = data.resample(
        HTF,
        label="left",
        closed="left",
        origin="start_day"
    ).agg({
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum"
    }).dropna(subset=["close"])

    htf_data["htf_fast"] = ema(
        htf_data["close"], EMA_MID
    )

    htf_data["htf_slow"] = ema(
        htf_data["close"], EMA_SLOW
    )

    htf_data["htf_adx"] = adx(
        htf_data, ADX_LEN
    )

    htf_data["htf_close"] = htf_data["close"]

    columns = [
        "htf_fast",
        "htf_slow",
        "htf_adx",
        "htf_close"
    ]

    # Use historical HTF values only.
    # Pine uses [1] with lookahead_off.

    htf_values = htf_data[columns].shift(1)

    # Make values available when HTF candle closes.
    htf_values.index = (
        htf_values.index +
        pd.tseries.frequencies.to_offset(HTF)
    )

    if len(data) > 1:
        bar_duration = (
            data.index.to_series().diff().median()
        )
    else:
        bar_duration = pd.Timedelta(0)

    aligned = htf_values.reindex(
        data.index + bar_duration,
        method="ffill"
    )

    aligned.index = data.index

    return aligned


# ==========================================================
# MAIN INDICATOR
# ==========================================================

def apex_signal_matrix_pro(df):

    df = df.copy()

    df.columns = [
        str(column).strip().lower()
        for column in df.columns
    ]

    df = df.sort_index()

    if not isinstance(df.index, pd.DatetimeIndex):
        raise ValueError(
            "DataFrame requires a DatetimeIndex."
        )

    required = ["open", "high", "low", "close"]

    for column in required:
        if column not in df.columns:
            raise ValueError(
                f"Missing column: {column}"
            )

    if "volume" not in df.columns:
        df["volume"] = np.nan

    o = df["open"]
    h = df["high"]
    l = df["low"]  # noqa: E741
    c = df["close"]
    v = df["volume"]

    has_volume = v.notna()

    # ======================================================
    # CORE METRICS
    # ======================================================

    df["atr"] = atr(df, ATR_LEN)

    atr_safe = df["atr"].fillna(c * 0.01)

    range_safe = (h - l).clip(lower=MIN_TICK)

    avg_volume = sma(v, LOOKBACK)

    volume_ratio = pd.Series(
        np.where(
            has_volume & (avg_volume > 0),
            v / avg_volume,
            1.0
        ),
        index=df.index
    )

    df["ema_fast"] = ema(c, EMA_FAST)
    df["ema_mid"] = ema(c, EMA_MID)
    df["ema_slow"] = ema(c, EMA_SLOW)

    ef = df["ema_fast"]
    em = df["ema_mid"]
    es = df["ema_slow"]

    df["adx"] = adx(df, ADX_LEN)

    trend_slope = (
        (ef - ef.shift(5)) /
        (atr_safe * 5.0)
    )

    trend_compression = (
        abs(ef - em) / atr_safe
    )

    # ======================================================
    # TREND SCORES
    # ======================================================

    df["long_trend_score"] = clamp(
        (ef > em).astype(float) * 28 +
        (em > es).astype(float) * 24 +
        (c > ef).astype(float) * 10 +
        norm_score(df["adx"], 10, 40) * 0.25 +
        norm_score(trend_slope, -0.2, 0.9) * 0.13 +
        norm_score(trend_compression, 0.15, 1.8) * 0.10
    )

    df["short_trend_score"] = clamp(
        (ef < em).astype(float) * 28 +
        (em < es).astype(float) * 24 +
        (c < ef).astype(float) * 10 +
        norm_score(df["adx"], 10, 40) * 0.25 +
        norm_score(-trend_slope, -0.2, 0.9) * 0.13 +
        norm_score(trend_compression, 0.15, 1.8) * 0.10
    )

    # ======================================================
    # HIGHER TIMEFRAME ALIGNMENT
    # ======================================================

    htf_values = calculate_htf(df)

    df = df.join(htf_values)

    df["htf_long_aligned"] = (
        (df["htf_fast"] > df["htf_slow"]) &
        (df["htf_close"] > df["htf_fast"])
    )

    df["htf_short_aligned"] = (
        (df["htf_fast"] < df["htf_slow"]) &
        (df["htf_close"] < df["htf_fast"])
    )

    htf_long_score = np.where(
        df["htf_long_aligned"],
        65 + norm_score(
            df["htf_adx"], 10, 35
        ) * 0.35,
        35.0
    )

    htf_short_score = np.where(
        df["htf_short_aligned"],
        65 + norm_score(
            df["htf_adx"], 10, 35
        ) * 0.35,
        35.0
    )

    # ======================================================
    # MOMENTUM
    # ======================================================

    df["rsi"] = rsi(c, 14)

    (
        df["macd"],
        df["macd_signal"],
        df["macd_hist"]
    ) = macd(c)

    hist_mean = sma(
        df["macd_hist"], LOOKBACK
    )

    hist_std = df["macd_hist"].rolling(
        LOOKBACK
    ).std(ddof=0)

    hist_z = pd.Series(
        np.where(
            hist_std > 0,
            (df["macd_hist"] - hist_mean) /
            hist_std,
            0.0
        ),
        index=df.index
    )

    roc = (
        (c - c.shift(5)) /
        c.shift(5) * 100
    )

    body_pct = (
        (c - o) / range_safe * 100
    )

    up_down_volume = (
        v.fillna(0) * np.sign(c - o)
    )

    cvd = up_down_volume.cumsum()

    cvd_baseline = sma(cvd, 21)

    cvd_delta = cvd - cvd_baseline

    cvd_base = pd.Series(
        np.where(
            has_volume,
            sma(v, 21).clip(lower=1),
            1.0
        ),
        index=df.index
    )

    cvd_norm = cvd_delta / cvd_base

    df["long_momentum_score"] = clamp(
        norm_score(df["rsi"], 45, 75) * 0.30 +
        norm_score(hist_z, -0.3, 1.8) * 0.24 +
        norm_score(roc, -0.5, 2.8) * 0.20 +
        norm_score(body_pct, -20, 80) * 0.16 +
        np.where(
            has_volume,
            norm_score(cvd_norm, -0.5, 4) * 0.10,
            5.0
        )
    )

    df["short_momentum_score"] = clamp(
        norm_score(100 - df["rsi"], 45, 75) * 0.30 +
        norm_score(-hist_z, -0.3, 1.8) * 0.24 +
        norm_score(-roc, -0.5, 2.8) * 0.20 +
        norm_score(-body_pct, -20, 80) * 0.16 +
        np.where(
            has_volume,
            norm_score(-cvd_norm, -0.5, 4) * 0.10,
            5.0
        )
    )

    df["participation_score"] = np.where(
        has_volume,
        norm_score(volume_ratio, 0.7, 2.6),
        55.0
    )

    # ======================================================
    # MARKET REGIME
    # ======================================================

    bb_basis = sma(c, 20)

    bb_dev = c.rolling(20).std(ddof=0)

    bb_width = pd.Series(
        np.where(
            bb_basis != 0,
            bb_dev * 4 / bb_basis,
            0.0
        ),
        index=df.index
    )

    bb_width_avg = sma(bb_width, 100)

    bb_width_ratio = np.where(
        bb_width_avg > 0,
        bb_width / bb_width_avg,
        1.0
    )

    noise = sma(
        abs(c.diff()), LOOKBACK
    ) * LOOKBACK

    efficiency = pd.Series(
        np.where(
            (noise > 0) & c.shift(LOOKBACK).notna(),
            abs(c - c.shift(LOOKBACK)) / noise,
            0.0
        ),
        index=df.index
    )

    df["trend_regime"] = (
        (df["adx"] >= 20) &
        (efficiency >= 0.22)
    )

    df["chop_regime"] = (
        (df["adx"] <= 16) &
        (efficiency <= 0.17) &
        (bb_width_ratio < 0.95)
    )

    df["regime"] = np.select(
        [
            df["trend_regime"],
            df["chop_regime"]
        ],
        [
            "TREND",
            "CHOP"
        ],
        default="BALANCED"
    )

    df["regime_score"] = np.select(
        [
            df["trend_regime"],
            df["chop_regime"]
        ],
        [
            100.0,
            25.0
        ],
        default=60.0
    )

    # ======================================================
    # MARKET STRUCTURE AND PIVOTS
    # ======================================================

    pivot_highs = []
    pivot_lows = []

    last_swing_high = np.nan
    last_swing_low = np.nan

    zone_above_list = []
    zone_below_list = []

    above_strength_list = []
    below_strength_list = []

    bos_long_list = []
    bos_short_list = []

    pivot_high_list = []
    pivot_low_list = []

    for i in range(len(df)):

        ph = np.nan
        pl = np.nan

        # Pivots are confirmed SWING_LEN bars later.

        if i >= SWING_LEN * 2:

            center = i - SWING_LEN

            left_high = h.iloc[
                center - SWING_LEN:center
            ]

            right_high = h.iloc[
                center + 1:i + 1
            ]

            left_low = l.iloc[
                center - SWING_LEN:center
            ]

            right_low = l.iloc[
                center + 1:i + 1
            ]

            if (
                h.iloc[center] >= left_high.max()
                and h.iloc[center] > right_high.max()
            ):

                ph = h.iloc[center]

                pivot_highs.append(ph)

                pivot_highs = pivot_highs[-ZONE_DEPTH:]

                last_swing_high = ph

            if (
                l.iloc[center] <= left_low.min()
                and l.iloc[center] < right_low.min()
            ):

                pl = l.iloc[center]

                pivot_lows.append(pl)

                pivot_lows = pivot_lows[-ZONE_DEPTH:]

                last_swing_low = pl

        price = c.iloc[i]

        atr_value = atr_safe.iloc[i]

        tolerance = atr_value * ZONE_WIDTH_ATR

        zone_above, above_strength = get_zone(
            pivot_highs,
            price,
            tolerance,
            atr_value,
            "above"
        )

        zone_below, below_strength = get_zone(
            pivot_lows,
            price,
            tolerance,
            atr_value,
            "below"
        )

        zone_above_list.append(zone_above)
        zone_below_list.append(zone_below)

        above_strength_list.append(above_strength)
        below_strength_list.append(below_strength)

        pivot_high_list.append(ph)
        pivot_low_list.append(pl)

        previous_close = (
            c.iloc[i - 1] if i > 0 else np.nan
        )

        bos_long = (
            not np.isnan(last_swing_high)
            and price > last_swing_high
            and previous_close <= last_swing_high
        )

        bos_short = (
            not np.isnan(last_swing_low)
            and price < last_swing_low
            and previous_close >= last_swing_low
        )

        bos_long_list.append(bos_long)
        bos_short_list.append(bos_short)

    df["pivot_high"] = pivot_high_list
    df["pivot_low"] = pivot_low_list

    df["supply_zone"] = zone_above_list
    df["demand_zone"] = zone_below_list

    df["supply_strength"] = above_strength_list
    df["demand_strength"] = below_strength_list

    df["bos_long"] = bos_long_list
    df["bos_short"] = bos_short_list

    tolerance = atr_safe * ZONE_WIDTH_ATR

    df["supply_top"] = (
        df["supply_zone"] + tolerance
    )

    df["supply_bottom"] = (
        df["supply_zone"] - tolerance
    )

    df["demand_top"] = (
        df["demand_zone"] + tolerance
    )

    df["demand_bottom"] = (
        df["demand_zone"] - tolerance
    )

    # ======================================================
    # LIQUIDITY SWEEPS
    # ======================================================

    sweep_lookback = max(
        8, int(np.floor(LOOKBACK / 2 + 0.5))
    )

    prior_lowest = l.shift(1).rolling(
        sweep_lookback,
        min_periods=1
    ).min()

    prior_highest = h.shift(1).rolling(
        sweep_lookback,
        min_periods=1
    ).max()

    df["liquidity_sweep_long"] = (
        (l < prior_lowest) &
        (c > prior_lowest)
    )

    df["liquidity_sweep_short"] = (
        (h > prior_highest) &
        (c < prior_highest)
    )

    # ======================================================
    # STRUCTURE SCORES
    # ======================================================

    zone_above = df["supply_zone"]
    zone_below = df["demand_zone"]

    dist_support = (
        (c - zone_below) / atr_safe
    ).fillna(2.5)

    dist_resistance = (
        (zone_above - c) / atr_safe
    ).fillna(2.5)

    support_proximity = np.where(
        zone_below.notna(),
        norm_score(3.5 - dist_support, 0, 3.5),
        50.0
    )

    resistance_proximity = np.where(
        zone_above.notna(),
        norm_score(3.5 - dist_resistance, 0, 3.5),
        50.0
    )

    room_up = np.where(
        zone_above.notna(),
        norm_score(dist_resistance, 0.5, 4.5),
        60.0
    )

    room_down = np.where(
        zone_below.notna(),
        norm_score(dist_support, 0.5, 4.5),
        60.0
    )

    df["long_structure_score"] = clamp(
        support_proximity * 0.24 +
        room_up * 0.30 +
        (100 - df["supply_strength"]) * 0.12 +
        df["bos_long"].astype(float) * 20 +
        df["liquidity_sweep_long"].astype(float) * 16
    )

    df["short_structure_score"] = clamp(
        resistance_proximity * 0.24 +
        room_down * 0.30 +
        (100 - df["demand_strength"]) * 0.12 +
        df["bos_short"].astype(float) * 20 +
        df["liquidity_sweep_short"].astype(float) * 16
    )

    # ======================================================
    # RISK MODEL
    # ======================================================

    fallback_low = l.rolling(
        SWING_LEN * 2,
        min_periods=1
    ).min()

    fallback_high = h.rolling(
        SWING_LEN * 2,
        min_periods=1
    ).max()

    long_struct_stop = np.where(
        zone_below.notna(),
        zone_below - atr_safe * 0.35,
        fallback_low - atr_safe * 0.25
    )

    short_struct_stop = np.where(
        zone_above.notna(),
        zone_above + atr_safe * 0.35,
        fallback_high + atr_safe * 0.25
    )

    long_atr_stop = c - atr_safe * STOP_ATR

    short_atr_stop = c + atr_safe * STOP_ATR

    df["long_stop_candidate"] = np.minimum(
        long_atr_stop,
        long_struct_stop
    )

    df["short_stop_candidate"] = np.maximum(
        short_atr_stop,
        short_struct_stop
    )

    df["long_stop_candidate"] = np.minimum(
        df["long_stop_candidate"],
        c - atr_safe * 0.15
    )

    df["short_stop_candidate"] = np.maximum(
        df["short_stop_candidate"],
        c + atr_safe * 0.15
    )

    long_risk = np.maximum(
        c - df["long_stop_candidate"],
        atr_safe * 0.15
    )

    short_risk = np.maximum(
        df["short_stop_candidate"] - c,
        atr_safe * 0.15
    )

    long_tp1 = c + np.maximum(
        long_risk * RR1,
        atr_safe * 0.2
    )

    long_tp2 = c + np.maximum(
        long_risk * RR2,
        atr_safe * 0.4
    )

    long_tp3 = c + np.maximum(
        long_risk * RR3,
        atr_safe * 0.6
    )

    short_tp1 = c - np.maximum(
        short_risk * RR1,
        atr_safe * 0.2
    )

    short_tp2 = c - np.maximum(
        short_risk * RR2,
        atr_safe * 0.4
    )

    short_tp3 = c - np.maximum(
        short_risk * RR3,
        atr_safe * 0.6
    )

    long_tp1 = np.where(
        zone_above.notna(),
        np.minimum(
            long_tp1,
            zone_above - atr_safe * 0.05
        ),
        long_tp1
    )

    long_tp1 = np.maximum(
        long_tp1, c + atr_safe * 0.2
    )

    short_tp1 = np.where(
        zone_below.notna(),
        np.maximum(
            short_tp1,
            zone_below + atr_safe * 0.05
        ),
        short_tp1
    )

    short_tp1 = np.minimum(
        short_tp1, c - atr_safe * 0.2
    )

    df["long_tp1_candidate"] = long_tp1
    df["long_tp2_candidate"] = long_tp2
    df["long_tp3_candidate"] = long_tp3

    df["short_tp1_candidate"] = short_tp1
    df["short_tp2_candidate"] = short_tp2
    df["short_tp3_candidate"] = short_tp3

    df["rr_long"] = np.where(
        long_risk > 0,
        (long_tp2 - c) / long_risk,
        0
    )

    df["rr_short"] = np.where(
        short_risk > 0,
        (c - short_tp2) / short_risk,
        0
    )

    rr_score_long = norm_score(
        df["rr_long"], 0.9, 3.5
    )

    rr_score_short = norm_score(
        df["rr_short"], 0.9, 3.5
    )

    # ======================================================
    # COMPOSITE SCORING
    # ======================================================

    weights = np.array([
        WEIGHT_TREND,
        WEIGHT_MOMENTUM,
        WEIGHT_STRUCTURE,
        WEIGHT_PARTICIPATION,
        WEIGHT_RISK
    ])

    if weights.sum() > 0:
        weights = weights / weights.sum()
    else:
        weights = np.array([
            0.28, 0.28, 0.22, 0.10, 0.12
        ])

    wt, wm, ws, wp, wr = weights

    long_composite = (
        df["long_trend_score"] * wt +
        df["long_momentum_score"] * wm +
        df["long_structure_score"] * ws +
        df["participation_score"] * wp +
        rr_score_long * wr
    )

    short_composite = (
        df["short_trend_score"] * wt +
        df["short_momentum_score"] * wm +
        df["short_structure_score"] * ws +
        df["participation_score"] * wp +
        rr_score_short * wr
    )

    if USE_HTF:

        long_composite = (
            long_composite * 0.82 +
            htf_long_score * 0.18
        )

        short_composite = (
            short_composite * 0.82 +
            htf_short_score * 0.18
        )

    if AVOID_CHOP:

        regime_factor = np.where(
            df["chop_regime"],
            0.65,
            np.where(
                df["trend_regime"],
                1.05,
                0.9
            )
        )

        long_composite *= regime_factor
        short_composite *= regime_factor

    df["long_score"] = clamp(
        ema(long_composite, SMOOTH)
    )

    df["short_score"] = clamp(
        ema(short_composite, SMOOTH)
    )

    df["spread"] = (
        df["long_score"] - df["short_score"]
    )

    df["bias"] = np.select(
        [
            df["spread"] > BIAS_EDGE,
            df["spread"] < -BIAS_EDGE
        ],
        [1, -1],
        default=0
    )

    df["bias_label"] = np.select(
        [
            df["bias"] == 1,
            df["bias"] == -1
        ],
        [
            "LONG",
            "SHORT"
        ],
        default="NEUTRAL"
    )

    df["confidence"] = clamp(
        np.maximum(
            df["long_score"],
            df["short_score"]
        ) * 0.65 +
        abs(df["spread"]) * 0.70
    )

    # ======================================================
    # SESSION FILTER
    # ======================================================

    df["session_allowed"] = True

    if USE_SESSION_FILTER:

        bar_interval = (
            df.index.to_series().diff().median()
        )

        if bar_interval < pd.Timedelta(days=1):

            times = df.index.strftime("%H:%M")

            if SESSION_START <= SESSION_END:

                df["session_allowed"] = (
                    (times >= SESSION_START) &
                    (times < SESSION_END)
                )

            else:

                df["session_allowed"] = (
                    (times >= SESSION_START) |
                    (times < SESSION_END)
                )

    chop_allowed = (
        ~df["chop_regime"]
        if AVOID_CHOP else True
    )

    df["filters_long"] = (
        df["session_allowed"] &
        chop_allowed &
        (
            df["htf_long_aligned"]
            if USE_HTF else True
        )
    )

    df["filters_short"] = (
        df["session_allowed"] &
        chop_allowed &
        (
            df["htf_short_aligned"]
            if USE_HTF else True
        )
    )

    # ======================================================
    # ENTRY CONDITIONS
    # ======================================================

    quality_long = (
        (df["long_score"] >= ENTRY_THRESHOLD) &
        (df["bias"] == 1) &
        (df["long_trend_score"] >= 45) &
        (df["long_momentum_score"] >= 45) &
        (df["rr_long"] >= MIN_RR)
    )

    quality_short = (
        (df["short_score"] >= ENTRY_THRESHOLD) &
        (df["bias"] == -1) &
        (df["short_trend_score"] >= 45) &
        (df["short_momentum_score"] >= 45) &
        (df["rr_short"] >= MIN_RR)
    )

    long_cross = (
        (df["long_score"] >= ENTRY_THRESHOLD) &
        (df["long_score"].shift(1) < ENTRY_THRESHOLD)
    )

    short_cross = (
        (df["short_score"] >= ENTRY_THRESHOLD) &
        (df["short_score"].shift(1) < ENTRY_THRESHOLD)
    )

    long_acceleration = (
        (df["long_score"] >= STRONG_THRESHOLD) &
        (
            df["long_score"] >
            df["long_score"].shift(1) + 2
        )
    )

    short_acceleration = (
        (df["short_score"] >= STRONG_THRESHOLD) &
        (
            df["short_score"] >
            df["short_score"].shift(1) + 2
        )
    )

    raw_long = (
        df["filters_long"] &
        quality_long &
        (long_cross | long_acceleration)
    )

    raw_short = (
        df["filters_short"] &
        quality_short &
        (short_cross | short_acceleration)
    )

    # ======================================================
    # TRADE MANAGEMENT
    # ======================================================

    active_side = 0
    map_side = 0

    map_entry = np.nan
    map_stop = np.nan
    map_tp1 = np.nan
    map_tp2 = np.nan
    map_tp3 = np.nan

    active_trail = np.nan

    last_signal_bar = -100000
    map_signal_bar = None

    long_trail_base = (
        h.rolling(
            TRAIL_LOOKBACK,
            min_periods=1
        ).max() -
        atr_safe * TRAIL_ATR
    )

    short_trail_base = (
        l.rolling(
            TRAIL_LOOKBACK,
            min_periods=1
        ).min() +
        atr_safe * TRAIL_ATR
    )

    results = []

    for i in range(len(df)):

        row = df.iloc[i]

        price = row["close"]

        atr_value = atr_safe.iloc[i]

        previous_trail = active_trail

        cooldown_ready = (
            i - last_signal_bar >= COOLDOWN
        )

        signal_long = bool(
            raw_long.iloc[i] and cooldown_ready
        )

        signal_short = bool(
            raw_short.iloc[i] and cooldown_ready
        )

        if signal_long or signal_short:
            last_signal_bar = i

        strong_long = (
            signal_long and
            row["long_score"] >= STRONG_THRESHOLD and
            row["confidence"] >= 70
        )

        strong_short = (
            signal_short and
            row["short_score"] >= STRONG_THRESHOLD and
            row["confidence"] >= 70
        )

        signal = "WAIT"

        # LONG ENTRY

        if signal_long:

            active_side = 1
            map_side = 1

            map_entry = price

            map_stop = row["long_stop_candidate"]

            risk = max(
                map_entry - map_stop,
                atr_value * 0.15
            )

            map_tp1 = map_entry + risk * RR1
            map_tp2 = map_entry + risk * RR2
            map_tp3 = map_entry + risk * RR3

            active_trail = long_trail_base.iloc[i]

            map_signal_bar = i

            signal = "BUY+" if strong_long else "BUY"

        # SHORT ENTRY

        if signal_short:

            active_side = -1
            map_side = -1

            map_entry = price

            map_stop = row["short_stop_candidate"]

            risk = max(
                map_stop - map_entry,
                atr_value * 0.15
            )

            map_tp1 = map_entry - risk * RR1
            map_tp2 = map_entry - risk * RR2
            map_tp3 = map_entry - risk * RR3

            active_trail = short_trail_base.iloc[i]

            map_signal_bar = i

            signal = "SELL+" if strong_short else "SELL"

        # ADAPTIVE TRAILING STOP

        if active_side == 1:

            trail_base = long_trail_base.iloc[i]

            active_trail = (
                trail_base
                if np.isnan(previous_trail)
                else max(previous_trail, trail_base)
            )

        elif active_side == -1:

            trail_base = short_trail_base.iloc[i]

            active_trail = (
                trail_base
                if np.isnan(previous_trail)
                else min(previous_trail, trail_base)
            )

        else:

            active_trail = np.nan

        # EXIT CONDITIONS

        exit_long = (
            active_side == 1 and
            (
                price <= map_stop or
                (
                    not np.isnan(active_trail) and
                    price <= active_trail
                ) or
                row["long_score"] <= EXIT_THRESHOLD or
                row["short_score"] >
                row["long_score"] + 4
            )
        )

        exit_short = (
            active_side == -1 and
            (
                price >= map_stop or
                (
                    not np.isnan(active_trail) and
                    price >= active_trail
                ) or
                row["short_score"] <= EXIT_THRESHOLD or
                row["long_score"] >
                row["short_score"] + 4
            )
        )

        if exit_long or exit_short:

            if not (signal_long or signal_short):

                signal = (
                    "EXIT LONG"
                    if exit_long
                    else "EXIT SHORT"
                )

            active_side = 0
            active_trail = np.nan

            if RESET_PLAN_ON_EXIT:

                map_side = 0

                map_entry = np.nan
                map_stop = np.nan

                map_tp1 = np.nan
                map_tp2 = np.nan
                map_tp3 = np.nan

                map_signal_bar = None

        # TRADE STATUS

        if map_side == 1:

            map_state = (
                "LONG ACTIVE"
                if active_side == 1
                else "LONG LOCKED"
            )

        elif map_side == -1:

            map_state = (
                "SHORT ACTIVE"
                if active_side == -1
                else "SHORT LOCKED"
            )

        else:
            map_state = "NONE"

        results.append({

            "signal": signal,

            "buy_signal": signal_long,
            "sell_signal": signal_short,

            "strong_buy": strong_long,
            "strong_sell": strong_short,

            "exit_long": exit_long,
            "exit_short": exit_short,

            "active_side": active_side,
            "map_side": map_side,
            "map_state": map_state,

            "entry_price": map_entry,
            "stop_loss": map_stop,

            "tp1": map_tp1,
            "tp2": map_tp2,
            "tp3": map_tp3,

            "trailing_stop": active_trail,

            "bars_from_signal": (
                i - map_signal_bar
                if map_signal_bar is not None
                else 0
            )
        })

    trade_data = pd.DataFrame(
        results,
        index=df.index
    )

    df = df.join(trade_data)

    df["htf_bias"] = np.select(
        [
            df["htf_long_aligned"],
            df["htf_short_aligned"]
        ],
        [
            "BULL",
            "BEAR"
        ],
        default="MIXED"
    )

    # Numeric signal for automation
    #  1 = BUY
    # -1 = SELL
    #  2 = STRONG BUY
    # -2 = STRONG SELL
    #  0 = WAIT
    #  3 = EXIT LONG
    # -3 = EXIT SHORT

    df["signal_code"] = df["signal"].map({
        "BUY": 1,
        "SELL": -1,
        "BUY+": 2,
        "SELL+": -2,
        "WAIT": 0,
        "EXIT LONG": 3,
        "EXIT SHORT": -3
    })

    return df


# ==========================================================
# OPENALGO DATA, EXECUTION AND STRATEGY MANAGER ENTRY POINT
# ==========================================================

IST = ZoneInfo("Asia/Kolkata")
BAR = pd.Timedelta(minutes=5)
SETTLE = pd.Timedelta(seconds=SETTLE_SECONDS)
OHLCV = ["open", "high", "low", "close", "volume"]
LOG = logging.getLogger("apex")
MARKET_EXCHANGE = {"NSE_INDEX": "NSE", "BSE_INDEX": "BSE"}
EXECUTABLE = {"NSE", "BSE", "NFO", "BFO"}


class RetryLater(Exception):
    """A data/API problem or execution state that requires another check."""


def ist_now():
    return pd.Timestamp.now(tz=IST)


def number(value):
    """Return a finite float or None, including for malformed API values."""
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if np.isfinite(result) else None


def positive(value):
    result = number(value)
    return result if result is not None and result > 0 else None


def api_error(endpoint, response):
    # Avoid dumping request/response bodies into Strategy Manager logs.
    kind = "unexpected response"
    if isinstance(response, dict):
        code = response.get("code")
        kind = (
            str(code)
            if isinstance(code, int)
            else re.sub(r"[^a-z0-9_]", "", str(response.get("error_type", "api_error")).lower())[
                :40
            ]
        )
    return RetryLater(f"{endpoint} failed ({kind})")


def payload(response, endpoint):
    if not isinstance(response, dict) or response.get("status") != "success":
        raise api_error(endpoint, response)
    return response.get("data")


def candles_from(response):
    if isinstance(response, dict) and response.get("status") != "success":
        if response.get("error_type") == "no_data":
            return pd.DataFrame(columns=OHLCV, index=pd.DatetimeIndex([], tz=IST))
        raise api_error("history", response)
    if isinstance(response, dict):
        response = pd.DataFrame(response.get("data"))
    if not isinstance(response, pd.DataFrame):
        raise RetryLater("history returned an unexpected response")
    if response.empty:
        return pd.DataFrame(columns=OHLCV, index=pd.DatetimeIndex([], tz=IST))

    frame = response.copy()
    frame.columns = frame.columns.str.strip().str.lower()
    if frame.columns.has_duplicates or not set(OHLCV).issubset(frame.columns):
        raise RetryLater("history is missing required OHLCV columns or has duplicate columns")
    if isinstance(frame.index, pd.DatetimeIndex):
        index = (
            frame.index.tz_localize(IST) if frame.index.tz is None else frame.index.tz_convert(IST)
        )
    elif "timestamp" in frame:
        epoch = pd.to_numeric(frame["timestamp"], errors="coerce")
        seconds = epoch.where(epoch.abs() < 1e11, epoch / 1000)
        index = pd.DatetimeIndex(
            pd.to_datetime(seconds, unit="s", errors="coerce", utc=True)
        ).tz_convert(IST)
    else:
        raise RetryLater("history has no timestamp index")
    frame = frame[OHLCV].apply(pd.to_numeric, errors="coerce")
    frame.index = index.rename("timestamp")
    valid = (
        frame.index.notna()
        & (frame.index.floor("5min") == frame.index)
        & np.isfinite(frame).all(axis=1)
        & (frame["low"] > 0)
        & (frame["volume"] >= 0)
        & (frame["high"] >= frame[["open", "low", "close"]].max(axis=1))
        & (frame["low"] <= frame[["open", "close"]].min(axis=1))
    )
    if not valid.all():
        LOG.warning("Discarding %d rows with invalid timestamps or OHLCV", int((~valid).sum()))
    frame = frame.loc[valid]
    return frame.loc[~frame.index.duplicated(keep="last")].sort_index()


def merge_candles(older, newer):
    if older.empty:
        return newer
    if newer.empty:
        return older
    merged = pd.concat([older, newer])
    return merged.loc[~merged.index.duplicated(keep="last")].sort_index()


class MarketData:
    def __init__(self, client, shutdown):
        self.client = client
        self.shutdown = shutdown
        self.calendar_day = None
        self.sessions = {}
        self.history = None

    def refresh_calendar(self, day):
        if day == self.calendar_day:
            return
        rows = payload(self.client.timings(date=day.isoformat()), "market timings")
        if not isinstance(rows, list):
            raise RetryLater("market timings did not return a session list")
        sessions = {}
        exchanges = {MARKET_EXCHANGE.get(EXCHANGE, EXCHANGE), TRADE_EXCHANGE}
        for row in rows:
            if not isinstance(row, dict) or row.get("exchange") not in exchanges:
                continue
            start = pd.to_datetime(
                number(row.get("start_time")), unit="ms", utc=True, errors="coerce"
            )
            end = pd.to_datetime(number(row.get("end_time")), unit="ms", utc=True, errors="coerce")
            if pd.isna(start) or pd.isna(end) or start >= end:
                raise RetryLater("market timings contained an invalid session")
            sessions[row["exchange"]] = (start.tz_convert(IST), end.tz_convert(IST))
        self.sessions = sessions
        self.calendar_day = day

    def fetch(self, start, end):
        arguments = {
            "symbol": SYMBOL,
            "exchange": EXCHANGE,
            "interval": INTERVAL,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
        }
        response = self.client.history(**arguments)
        if isinstance(response, dict) and response.get("error_type") == "processing_error":
            # SDK can reject a batch before returning a frame when a timestamp is malformed.
            response = {"status": "success", "data": response.get("raw_data")}
        frame = candles_from(response)
        if not frame.empty:
            in_range = (frame.index.date >= start) & (frame.index.date <= end)
            frame = frame.loc[in_range]
        return frame

    def warmup(self, day):
        start = day - timedelta(days=HISTORY_DAYS)
        LOG.info(
            "Loading %s:%s five-minute history from %s through %s", EXCHANGE, SYMBOL, start, day
        )
        batches = []
        while start <= day and not self.shutdown.is_set():
            end = min(start + timedelta(days=HISTORY_BATCH_DAYS - 1), day)
            for attempt in range(3):
                try:
                    batch = self.fetch(start, end)
                    break
                except RetryLater as failure:
                    if attempt == 2:
                        raise
                    LOG.warning("History batch %s through %s failed, retrying", start, end)
                    if self.shutdown.wait(2 ** (attempt + 1)):
                        raise RetryLater("warmup interrupted") from failure
            if not batch.empty:
                batches.append(batch)
            start = end + timedelta(days=1)
            self.shutdown.wait(0.55)
        if self.shutdown.is_set():
            raise RetryLater("warmup interrupted")
        if not batches:
            raise RetryLater("no historical candles available")
        history = pd.concat(batches).sort_index()
        history = history.loc[~history.index.duplicated(keep="last")]
        # Match the unchanged Apex resampling origin and require an extra bucket
        # for its conservative one-HTF-bar confirmation delay.
        finished = history.loc[history.index + BAR <= ist_now() - SETTLE]
        buckets = finished["close"].resample(HTF, origin="start_day").last().dropna()
        if len(finished) < EMA_SLOW or len(buckets) < EMA_SLOW + 2:
            raise RetryLater(
                f"insufficient history: {len(finished)} candles and {len(buckets)} HTF buckets"
            )
        self.history = history
        LOG.info(
            "History ready: %d completed five-minute candles, %d HTF buckets",
            len(finished),
            len(buckets),
        )


@contextmanager
def state_lock(path):
    """One runner per state file, including across abrupt Manager stops."""
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield  # Closing the handle releases the OS lock.


class Journal:
    def __init__(self, connection, identity):
        self.db = connection
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, body TEXT NOT NULL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS fills (id INTEGER PRIMARY KEY, time TEXT, body TEXT)"
        )
        row = self.db.execute("SELECT body FROM state WHERE id = 1").fetchone()
        self.state = (
            json.loads(row[0])
            if row
            else {
                "identity": identity,
                "last_bar": None,
                "position": None,
                "pending": None,
            }
        )
        if self.state["identity"] != identity:
            if self.state["position"] or self.state["pending"]:
                raise ValueError(
                    "Apex has an open position or pending order; reconcile it before changing settings"
                )
            last_bar = (
                self.state["last_bar"] if self.state["identity"][2:5] == identity[2:5] else None
            )
            self.save({"identity": identity, "last_bar": last_bar})

    def save(self, updates, fill=None):
        updated = {**self.state, **updates}
        with self.db:
            self.db.execute(
                "INSERT INTO state VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET body = excluded.body",
                (json.dumps(updated, allow_nan=False),),
            )
            if fill is not None:
                self.db.execute(
                    "INSERT INTO fills (time, body) VALUES (?, ?)",
                    (ist_now().isoformat(), json.dumps(fill, allow_nan=False)),
                )
        self.state = updated


def validate_configuration():
    if (
        INTERVAL != "5m"
        or not isinstance(QUANTITY, int)
        or isinstance(QUANTITY, bool)
        or QUANTITY < 1
    ):
        raise ValueError("Apex requires INTERVAL = '5m' and a positive integer QUANTITY")
    if type(PAPER_TRADING) is not bool or not 1 <= HISTORY_BATCH_DAYS <= HISTORY_DAYS:
        raise ValueError("Apex requires a boolean PAPER_TRADING and a valid history batch size")
    if not SYMBOL or MARKET_EXCHANGE.get(EXCHANGE, EXCHANGE) not in EXECUTABLE:
        raise ValueError("Use an NSE/BSE cash, index or derivatives symbol for Apex signals")
    if bool(TRADE_SYMBOL) != bool(TRADE_EXCHANGE) or (not PAPER_TRADING and not TRADE_SYMBOL):
        raise ValueError("Specify both TRADE_SYMBOL and TRADE_EXCHANGE for instrument execution")
    if PRODUCT not in {"MIS", "NRML"} or (
        TRADE_SYMBOL
        and (
            TRADE_EXCHANGE not in EXECUTABLE
            or (PRODUCT == "NRML" and TRADE_EXCHANGE in {"NSE", "BSE"})
        )
    ):
        raise ValueError(
            "Use MIS on eligible cash instruments or MIS/NRML on eligible F&O instruments"
        )


def entry_plan(row, side, stamp, trail):
    if int(row["active_side"]) != side:
        return None  # The original engine already exited on this candle.
    levels = {key: positive(row[key]) for key in ("close", "stop_loss", "tp1", "tp2", "tp3")}
    if any(value is None for value in levels.values()) or positive(trail) is None:
        return None
    close, stop = levels["close"], levels["stop_loss"]
    if side * (close - stop) <= 0 or side * (close - trail) <= 0:
        return None
    return {
        "side": side,
        "entry_bar": stamp.isoformat(),
        "signal_entry": close,
        "stop": stop,
        "tp1": levels["tp1"],
        "tp2": levels["tp2"],
        "tp3": levels["tp3"],
        "trail": trail,
        "reached": 0,
        "exit_reason": None,
        "rr": number(row["rr_long" if side == 1 else "rr_short"]),
    }


def manage_position(position, rows, trail_bases):
    """Keep trade levels anchored to the confirmed entry, even if Apex remaps a setup."""
    position = position.copy()
    side = position["side"]
    for stamp, row in rows.iterrows():
        if stamp <= pd.Timestamp(position["entry_bar"]) or position["exit_reason"]:
            continue
        close = positive(row["close"])
        if close is None:
            continue
        trail = positive(trail_bases[side].loc[stamp])
        if trail is not None:
            position["trail"] = (max if side == 1 else min)(position["trail"], trail)
        for target in range(position["reached"] + 1, 4):
            if side * (close - position[f"tp{target}"]) >= 0:
                position["reached"] = target
                LOG.info("Target TP%d reached on signal candle %s", target, stamp)
        current = number(row["long_score" if side == 1 else "short_score"])
        opposite = number(row["short_score" if side == 1 else "long_score"])
        if side * (close - position["stop"]) <= 0:
            position["exit_reason"] = "stop-loss"
        elif side * (close - position["trail"]) <= 0:
            position["exit_reason"] = "trailing stop"
        elif position["reached"] == 3:
            position["exit_reason"] = "TP3"
        elif row["sell_signal" if side == 1 else "buy_signal"]:
            position["exit_reason"] = "opposite Apex entry"
        elif row.get("exit_long" if side == 1 else "exit_short", False):
            position["exit_reason"] = "Apex exit signal"
        elif current is not None and (
            current <= EXIT_THRESHOLD or (opposite is not None and opposite > current + 4)
        ):
            position["exit_reason"] = "Apex score exit"
    return position


class Execution:
    def __init__(self, client, journal, shutdown=None):
        self.client = client
        self.journal = journal
        self.shutdown = shutdown if shutdown is not None else Event()
        self.strategy = os.environ.get("STRATEGY_NAME") or "Apex Signal Matrix Pro"
        self.validated_day = None

    def validate_instrument(self, day):
        if not TRADE_SYMBOL or self.validated_day == day:
            return
        info = payload(self.client.symbol(symbol=TRADE_SYMBOL, exchange=TRADE_EXCHANGE), "symbol")
        if not isinstance(info, dict) or (info.get("symbol"), info.get("exchange")) != (
            TRADE_SYMBOL,
            TRADE_EXCHANGE,
        ):
            raise RetryLater("execution instrument could not be verified")
        lot = positive(info.get("lotsize"))
        freeze = positive(info.get("freeze_qty"))
        if (
            lot is None
            or not lot.is_integer()
            or QUANTITY % int(lot)
            or (freeze is not None and QUANTITY > freeze)
        ):
            raise RetryLater(
                f"invalid order quantity for execution instrument (lot={lot}, freeze={freeze})"
            )
        if TRADE_EXCHANGE in {"NFO", "BFO"}:
            expiry = pd.to_datetime(info.get("expiry"), format="mixed", errors="coerce")
            if pd.isna(expiry) or expiry.date() < day:
                raise RetryLater("execution contract expiry is missing or has passed")
        self.validated_day = day

    def check_live_position(self, expected):
        status = payload(self.client.analyzerstatus(), "analyzer status")
        if not isinstance(status, dict) or status.get("analyze_mode") is not False:
            raise RetryLater("live execution is paused until OpenAlgo is in Live mode")
        response = self.client.openposition(
            strategy=self.strategy, symbol=TRADE_SYMBOL, exchange=TRADE_EXCHANGE, product=PRODUCT
        )
        payload(response, "open position")
        if number(response.get("quantity")) != expected:
            raise RetryLater(
                f"broker position differs from expected quantity {expected}; reconcile in OpenAlgo"
            )

    def reconcile(self):
        pending = self.journal.state["pending"]
        if pending is None:
            return
        if not pending.get("order_id"):
            raise RetryLater(
                "live submission outcome is unknown; check the broker order book and Apex journal before recovery"
            )
        response = self.client.orderstatus(order_id=pending["order_id"], strategy=self.strategy)
        result = payload(response, "order status")
        if (
            not isinstance(result, dict)
            or response.get("mode") == "analyze"
            or str(result.get("orderid")) != pending["order_id"]
            or result.get("symbol") != TRADE_SYMBOL
            or result.get("exchange") != TRADE_EXCHANGE
            or result.get("product") != PRODUCT
            or result.get("action") != pending["action"]
            or number(result.get("quantity")) != QUANTITY
        ):
            raise RetryLater("live order details could not be reconciled")
        status = str(result.get("order_status", "")).lower()
        if status in {"rejected", "cancelled", "canceled"}:
            self.check_live_position(pending["before"])
            self.journal.save({"pending": None})
            LOG.warning("Live order %s %s with no position change", pending["order_id"], status)
            return
        price = positive(result.get("average_price"))
        if status not in {"complete", "filled"} or price is None:
            raise RetryLater(f"live order {pending['order_id']} has no confirmed full fill yet")
        self.check_live_position(pending["after"])
        self.record_fill(pending, price)

    def record_fill(self, order, price):
        plan = order["plan"]
        position = {**plan, "fill_price": price} if plan else None
        self.journal.save(
            {"position": position, "pending": None, "last_bar": order["bar"]},
            {**order, "fill_price": price},
        )
        LOG.info(
            "%s fill %s %d %s at %.2f (%s)",
            "Paper" if PAPER_TRADING else "Live",
            order["action"],
            QUANTITY,
            TRADE_SYMBOL or SYMBOL,
            price,
            order["reason"],
        )

    def submit(self, bar, close, position, plan, reason, deadline):
        before = position["side"] * QUANTITY if position else 0
        after = plan["side"] * QUANTITY if plan else 0
        order = {
            "bar": bar.isoformat(),
            "before": before,
            "after": after,
            "plan": plan,
            "reason": reason,
            "action": "BUY" if after > before else "SELL",
            "quantity": QUANTITY,
        }
        if PAPER_TRADING:
            price = close
            if TRADE_SYMBOL:
                quote = payload(
                    self.client.quotes(symbol=TRADE_SYMBOL, exchange=TRADE_EXCHANGE), "quotes"
                )
                price = positive(quote.get("ltp")) if isinstance(quote, dict) else None
            if price is None:
                raise RetryLater("execution instrument has no valid paper fill price")
            if self.shutdown.is_set() or ist_now() >= deadline:
                raise RetryLater("execution window closed before the paper fill")
            self.record_fill(order, price)
            return

        self.check_live_position(before)
        if self.shutdown.is_set() or ist_now() >= deadline:
            raise RetryLater("execution window closed before live order submission")
        # Commit the intent before sending, then never blindly resubmit after a timeout or crash.
        self.journal.save({"pending": order, "last_bar": order["bar"], "position": position})
        result = self.client.placeorder(
            strategy=self.strategy,
            symbol=TRADE_SYMBOL,
            exchange=TRADE_EXCHANGE,
            action=order["action"],
            price_type="MARKET",
            product=PRODUCT,
            quantity=QUANTITY,
        )
        if (
            not isinstance(result, dict)
            or result.get("status") != "success"
            or not result.get("orderid")
            or result.get("mode") == "analyze"
        ):
            raise RetryLater(
                "live submission has no confirmed broker order ID; automatic resubmission is blocked"
            )
        self.journal.save({"pending": {**order, "order_id": str(result["orderid"])}})
        self.reconcile()


def format_level(value):
    value = number(value)
    return f"{value:.2f}" if value is not None else "-"


def dashboard(stamp, row, state, connection="connected"):
    position = state["position"]
    side = {1: "LONG", -1: "SHORT"}[position["side"]] if position else "FLAT"
    LOG.info(
        "%s IST | %s | %s:%s close %s (candle %s) | Long %s Short %s Confidence %s%% "
        "| Regime %s HTF %s Signal %s | Position %s%s | Execution %s:%s "
        "| Fill %s | Signal entry %s SL %s TP1 %s TP2 %s TP3 %s Trail %s R:R %s | API %s",
        ist_now().strftime("%Y-%m-%d %H:%M:%S"),
        "PAPER" if PAPER_TRADING else "LIVE",
        EXCHANGE,
        SYMBOL,
        format_level(row["close"]),
        stamp.strftime("%H:%M"),
        format_level(row["long_score"]),
        format_level(row["short_score"]),
        format_level(row["confidence"]),
        row["regime"],
        row["htf_bias"],
        row["signal"],
        side,
        " (order pending)" if state["pending"] else "",
        TRADE_EXCHANGE or EXCHANGE,
        TRADE_SYMBOL or SYMBOL,
        format_level((position or {}).get("fill_price")),
        *(
            format_level(position.get(key) if position else row.get(column))
            for key, column in (
                ("signal_entry", "entry_price"),
                ("stop", "stop_loss"),
                ("tp1", "tp1"),
                ("tp2", "tp2"),
                ("tp3", "tp3"),
                ("trail", "trailing_stop"),
                ("rr", "rr_long" if row["map_side"] == 1 else "rr_short"),
            )
        ),
        connection,
    )


class ApexRunner:
    def __init__(self, client, journal, shutdown):
        self.shutdown = shutdown
        self.market = MarketData(client, shutdown)
        self.execution = Execution(client, journal, shutdown)
        self.journal = journal
        self.closed_notice = None

    def tick(self, now):
        self.execution.reconcile()
        day = now.date()
        self.market.refresh_calendar(day)
        session = self.market.sessions.get(MARKET_EXCHANGE.get(EXCHANGE, EXCHANGE))
        if session is None or not session[0] <= now < session[1] + BAR:
            notice = (day, "closed")
            if self.closed_notice != notice:
                LOG.info(
                    "%s:%s market closed or outside the session; API calendar connected (%s)",
                    EXCHANGE,
                    SYMBOL,
                    day,
                )
                self.closed_notice = notice
            return 30

        start, end = session
        settled = min(now - SETTLE, end)
        elapsed = (settled - start) // BAR
        if elapsed < 1:
            return POLL_SECONDS
        expected = start + (elapsed - 1) * BAR
        last = self.journal.state["last_bar"]
        if last and expected <= pd.Timestamp(last):
            return POLL_SECONDS
        if self.market.history is None:
            self.market.warmup(day)
        tail = self.market.history.index[-1].date() if not self.market.history.empty else day
        if tail < day - timedelta(days=1):
            if (day - tail).days > HISTORY_BATCH_DAYS:
                self.market.warmup(day)
            else:
                previous = self.market.fetch(tail, day - timedelta(days=1))
                self.market.history = merge_candles(self.market.history, previous)
        # A same-day refresh can repair gaps and replace the forming bar from warmup.
        newer = self.market.fetch(day, day)
        if newer.empty:
            raise RetryLater("no five-minute candles returned for the current session")
        dates = self.market.history.index.date
        history = self.market.history.loc[
            (dates >= day - timedelta(days=HISTORY_DAYS)) & (dates < day)
        ]
        today = newer.loc[(newer.index >= start) & (newer.index + BAR <= min(end, now - SETTLE))]
        wanted = pd.date_range(start, expected, freq=BAR)
        if not wanted.isin(today.index).all():
            raise RetryLater(
                f"completed candle data has a gap or is delayed (expected through {expected:%H:%M})"
            )
        self.market.history = merge_candles(history, today)
        completed = self.market.history.loc[self.market.history.index <= expected]
        result = apex_signal_matrix_pro(completed)
        if self.shutdown.is_set():
            return 0
        row = result.loc[expected]
        trail_bases = {
            1: completed["high"].rolling(TRAIL_LOOKBACK, min_periods=1).max()
            - result["atr"] * TRAIL_ATR,
            -1: completed["low"].rolling(TRAIL_LOOKBACK, min_periods=1).min()
            + result["atr"] * TRAIL_ATR,
        }
        position = self.journal.state["position"]
        if position:
            position = manage_position(
                position, result.loc[result.index > pd.Timestamp(last)], trail_bases
            )

        trade_session = self.market.sessions.get(TRADE_EXCHANGE) if TRADE_SYMBOL else session
        if trade_session:
            trade_open, trade_end = max(start, trade_session[0]), min(end, trade_session[1])
            if (
                position
                and PRODUCT == "MIS"
                and expected + BAR >= trade_end - timedelta(minutes=MIS_FLATTEN_MINUTES)
            ):
                position["exit_reason"] = position["exit_reason"] or "MIS session cutoff"
            cutoff = (
                trade_end - timedelta(minutes=MIS_FLATTEN_MINUTES)
                if PRODUCT == "MIS"
                else trade_end
            )
            current = ist_now()
            # Never enter from a candle that is no longer the latest settled candle.
            if trade_open <= current < trade_end and (
                position or current < expected + 2 * BAR + SETTLE
            ):
                ready = all(
                    number(row[key]) is not None
                    for key in (
                        "atr",
                        "rsi",
                        "adx",
                        "htf_fast",
                        "htf_slow",
                        "htf_adx",
                        "long_score",
                        "short_score",
                        "confidence",
                    )
                )
                side = int(bool(row["buy_signal"])) - int(bool(row["sell_signal"]))
                plan = None
                if not ready:
                    LOG.warning(
                        "Indicators are not fully initialized on %s; entries paused", expected
                    )
                if position is None and current < cutoff and side and ready:
                    plan = entry_plan(row, side, expected, number(trail_bases[side].loc[expected]))
                close = positive(row["close"])
                exiting = position and position["exit_reason"]
                if exiting or plan:
                    # Keep exit intent across failures without marking the candle as handled.
                    if exiting:
                        self.journal.save({"position": position})
                    deadline = trade_end if exiting else min(cutoff, expected + 2 * BAR + SETTLE)
                    self.execution.validate_instrument(day)
                    self.execution.submit(
                        expected, close, position, plan, exiting or row["signal"], deadline
                    )
                    dashboard(expected, row, self.journal.state)
                    return POLL_SECONDS
        self.journal.save({"last_bar": expected.isoformat(), "position": position})
        dashboard(expected, row, self.journal.state)
        return POLL_SECONDS

    def run(self, shutdown):
        delay = POLL_SECONDS
        while not shutdown.is_set():
            try:
                wait = self.tick(ist_now())
                if delay != POLL_SECONDS:
                    LOG.info("API/data checks recovered")
                delay = POLL_SECONDS
            except (RetryLater, httpx.RequestError) as failure:
                if shutdown.is_set():
                    break
                message = (
                    str(failure) if isinstance(failure, RetryLater) else type(failure).__name__
                )
                LOG.warning("API/data or execution check: %s; retry in %ds", message, delay)
                wait = delay
                delay = min(delay * 2, 60)
            shutdown.wait(wait)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    shutdown = Event()

    def request_stop(_signum, _frame):
        shutdown.set()

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), request_stop)

    try:
        validate_configuration()
        key = os.environ.get("OPENALGO_API_KEY", "").strip()
        if not key:
            raise ValueError(
                "Set OPENALGO_API_KEY or generate an API key for your OpenAlgo Python Strategy account"
            )
        host = os.environ.get("OPENALGO_HOST", HOST) if HOST == "http://127.0.0.1:5000" else HOST
        mode = "paper" if PAPER_TRADING else "live"
        # Live state is shared across Apex copies on this server for the same instrument/product.
        scope = (
            [os.environ.get("STRATEGY_ID", "apex"), host, mode]
            if PAPER_TRADING
            else [
                mode,
                TRADE_EXCHANGE,
                TRADE_SYMBOL,
                PRODUCT,
            ]
        )
        state_id = hashlib.sha256(json.dumps(scope).encode()).hexdigest()[:16]
        identity = [
            host,
            mode,
            EXCHANGE,
            SYMBOL,
            INTERVAL,
            TRADE_EXCHANGE,
            TRADE_SYMBOL,
            PRODUCT,
            QUANTITY,
        ]
        STATE_DIRECTORY.mkdir(parents=True, exist_ok=True)
        path = STATE_DIRECTORY / f"apex-{mode}-{state_id}.sqlite3"
        client = api(api_key=key, host=host, timeout=API_TIMEOUT)
        with state_lock(path.with_suffix(".lock")):
            with closing(sqlite3.connect(path)) as connection:
                journal = Journal(connection, identity)
                LOG.info(
                    "Apex %s started | signals %s:%s | execution %s:%s | state %s",
                    mode.upper(),
                    EXCHANGE,
                    SYMBOL,
                    TRADE_EXCHANGE or EXCHANGE,
                    TRADE_SYMBOL or SYMBOL,
                    path,
                )
                try:
                    ApexRunner(client, journal, shutdown).run(shutdown)
                finally:
                    client.client.close()
                    LOG.info("Apex stopped")
    except (ValueError, OSError, sqlite3.Error) as failure:
        LOG.error("Apex stopped: %s", failure)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""The trading rules. The backtest and the bot both use this file, so they can't disagree."""
import math

import numpy as np
import pandas as pd


def to_candles(minute_bars, minutes):
    """Build larger candles from 1-minute bars. Each candle is labelled with its start time."""
    out = minute_bars.resample(f"{minutes}min").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
    return out.dropna(subset=["close"])


def add_signals(candles, cfg):
    """signal is 1 (buy), -1 (short) or 0, known once that candle has closed.

    range_high and range_low cover the previous candles of the same day, not the signal candle.
    """
    df, n = candles.copy(), cfg["range_candles"]
    day = pd.Series(df.index.date, index=df.index)
    df["range_high"] = df["high"].groupby(day).transform(lambda s: s.shift(1).rolling(n).max())
    df["range_low"] = df["low"].groupby(day).transform(lambda s: s.shift(1).rolling(n).min())
    typical = (df["high"] + df["low"] + df["close"]) / 3
    df["vwap"] = (typical * df["volume"]).groupby(day).cumsum() / df["volume"].groupby(day).cumsum()
    # The candle itself must break out: open inside the range (or on its edge), close outside.
    up = (df["close"] > df["range_high"]) & (df["open"] <= df["range_high"])
    down = (df["close"] < df["range_low"]) & (df["open"] >= df["range_low"])
    if cfg["trend_filter"]:
        up, down = up & (df["close"] > df["vwap"]), down & (df["close"] < df["vwap"])
    df["signal"] = np.where(up, 1, np.where(down, -1, 0))
    df["reversal"] = reversal_signs(df, day, cfg)
    return df


def reversal_signs(df, day, cfg):
    """-1 for a bearish candle, 1 for a bullish one, 0 for neither. Two patterns count:

    Engulfing: a red candle closing below the open of the green candle before it (bullish is the mirror image).
    Rejection: a long upper wick, so buyers were pushed back (bullish: a long lower wick).
    """
    o, c = df["open"], df["close"]
    prev_o, prev_c = o.groupby(day).shift(1), c.groupby(day).shift(1)
    top, bottom = np.maximum(o, c), np.minimum(o, c)
    wick = cfg["reversal_wick_pct"] / 100 * (df["high"] - df["low"])
    moved = df["high"] > df["low"]
    bearish = ((prev_c > prev_o) & (c < o) & (c < prev_o)) | (moved & (df["high"] - top >= wick))
    bullish = ((prev_c < prev_o) & (c > o) & (c > prev_o)) | (moved & (bottom - df["low"] >= wick))
    return np.where(bearish & ~bullish, -1, np.where(bullish & ~bearish, 1, 0))


def should_take_profit(side, entry, candle, cfg):
    """True when a completed candle turns against a trade that is in profit."""
    return bool(cfg["reversal_take_profit"] and candle["reversal"] == -side and (candle["close"] - entry) * side > 0)


def plan_trade(side, price, range_high, range_low, cfg):
    """(stop, target) for entering at `price`, or None if price is already back at the stop."""
    size = (range_high - range_low) * cfg["stop_position"]
    stop = round(range_high - size if side > 0 else range_low + size, 2)
    risk = (price - stop) * side
    if risk < 0.02:
        return None
    return stop, round(price + side * risk * cfg["reward_to_risk"], 2)


def trade_qty(equity, cash, price, cfg):
    """Whole shares, never more than max_position_pct of equity."""
    budget = min(equity * cfg["max_position_pct"] / 100, cash)
    return max(0, math.floor(budget / (price * (1 + cfg["sizing_buffer_pct"] / 100))))

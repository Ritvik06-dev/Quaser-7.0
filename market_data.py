"""Price bars from Alpaca. The backtest's 1-minute history is cached in data/."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pandas as pd
from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

from settings import ROOT

NY = "America/New_York"
COLS = {"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"}


def fetch(keys, symbol, start, end, minutes, feed):
    client = StockHistoricalDataClient(*keys, raw_data=True)
    raw = client.get_stock_bars(StockBarsRequest(
        symbol_or_symbols=symbol, timeframe=TimeFrame(minutes, TimeFrameUnit.Minute), start=start, end=end,
        feed=DataFeed(feed), adjustment=Adjustment.SPLIT)).get(symbol) or []
    df = pd.DataFrame(raw, columns=["t", *COLS]).rename(columns=COLS)
    df.index = pd.DatetimeIndex(pd.to_datetime(df.pop("t"), utc=True)).tz_convert(NY)
    return df.astype(float)


def history(keys, symbol, start, minutes=1, feed="sip"):
    """Bars from `start` until now, extending the cached copy if there is one."""
    path = ROOT / "data" / f"{symbol}_{minutes}min_{feed}.pkl"
    start = pd.Timestamp(start, tz=NY)
    end = pd.Timestamp(datetime.now(timezone.utc) - timedelta(minutes=16)).tz_convert(NY)  # free plan: 15 min delay
    old = pd.read_pickle(path) if path.exists() else None
    if old is not None and old.attrs.get("start") and pd.Timestamp(old.attrs["start"]) <= start:
        begin, first = old.index[-1].normalize(), old.attrs["start"]
        old = old[old.index < begin]
    else:
        old, begin, first = None, start, str(start)
    edges = [*pd.date_range(begin, end, freq="60D"), end]
    with ThreadPoolExecutor(4) as pool:
        parts = list(pool.map(lambda e: fetch(keys, symbol, e[0], e[1], minutes, feed), zip(edges, edges[1:])))
    df = pd.concat([p for p in [old, *parts] if p is not None and len(p)])
    df = df[~df.index.duplicated(keep="last")].sort_index()
    if df.empty:
        raise RuntimeError(f"Alpaca returned no data for {symbol}")
    df.attrs["start"] = first
    path.parent.mkdir(exist_ok=True)
    df.to_pickle(path)
    return df[df.index >= start]


def regular_hours(df, sessions):
    """Keep bars inside each session. sessions: {date: (open, close)} so half days are right."""
    days = pd.Series(df.index.date, index=df.index)
    known = days.isin(sessions).to_numpy()
    df, days = df[known], days[known]
    opens = pd.DatetimeIndex([sessions[d][0] for d in days])
    closes = pd.DatetimeIndex([sessions[d][1] for d in days])
    return df[(df.index >= opens) & (df.index < closes)]

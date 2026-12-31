import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import backtest
import broker as broker_module
from bot import Bot
from broker import NY, DryRunBroker, PaperBroker
from settings import load_config, load_keys
from strategy import add_signals, plan_trade, should_take_profit, to_candles, trade_qty

# Fixed here so changing config.yaml does not change what the tests check.
CFG = {**load_config(), "reward_to_risk": 2, "reversal_take_profit": True, "trend_filter": False, "stop_position": 0.5}
DAY = pd.Timestamp("2026-03-02", tz=NY)


def at(text, day=DAY):
    return day + pd.Timedelta(text + ":00" if text.count(":") == 1 else text)


def candles(rows, volume=1000.0):
    """rows of (high, low, close) from 9:30."""
    idx = pd.date_range(at("09:30"), periods=len(rows), freq="15min")
    df = pd.DataFrame(rows, columns=["high", "low", "close"], index=idx, dtype=float)
    return df.assign(open=df["close"].shift(1).fillna(df["close"]), volume=volume)


def ohlc(rows, start="09:30"):
    idx = pd.date_range(at(start), periods=len(rows), freq="15min")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx, dtype=float).assign(volume=1.0)


UP = candles([(101, 99, 100), (102, 100, 101), (103.5, 101, 103)])      # third candle closes above 102
DOWN = candles([(101, 99, 100), (102, 100, 101), (101, 97, 98)])        # third candle closes below 99


class FakeBroker:
    """In-memory Alpaca with stops and targets that fill the way the backtest assumes."""
    name = "FAKE"

    def __init__(self, bars=None):
        self.bars, self.now, self.is_open, self.close_at = bars, at("10:15:05"), True, at("16:00")
        self.price, self.trades, self.open, self.protected = 103.0, [], None, True
        self.used, self.other, self.foreign, self.calls = set(), 0, 0, []

    def clock(self):
        return self.now, self.is_open, self.close_at

    def candles(self, now):
        return self.bars[self.bars.index + pd.Timedelta(minutes=15) <= now]

    def last_price(self):
        return self.price

    def equity_and_cash(self):
        return 100000.0, 100000.0

    def snapshot(self):
        t = self.open
        return {"position": t["side"] * t["qty"] if t else self.foreign, "ours": bool(t),
                "opened": t["time"] if t else None, "entry": t["entry"] if t else None, "working": ["legs"] if t and self.protected else [],
                "other_orders": self.other, "used": self.used}

    def open_trade(self, side, qty, stop, target, client_id, price):
        assert client_id not in self.used and self.open is None
        self.used.add(client_id)
        self.open = {"side": side, "qty": qty, "stop": stop, "target": target, "entry": price, "time": self.now.floor("min")}
        self.trades.append(self.open)
        self.protected = True
        self.calls.append("open")
        return "ok"

    def cancel(self, ids):
        self.protected = False
        self.calls.append("cancel")

    def close(self, price, reason):
        self.finish(reason)
        self.calls.append("close")
        return "ok"

    def finish(self, reason):
        self.open.update(reason=reason, exit_time=self.now.floor("min"))
        self.open = None

    def pass_minute(self, high, low):
        t = self.open
        if t and self.protected:
            long = t["side"] > 0
            if low <= t["stop"] if long else high >= t["stop"]:
                self.finish("stop")
            elif high >= t["target"] if long else low <= t["target"]:
                self.finish("target")


# --- rules ---

def test_signal_needs_a_close_outside_the_previous_two_candles():
    assert list(add_signals(UP, CFG)["signal"]) == [0, 0, 1]
    assert list(add_signals(DOWN, CFG)["signal"]) == [0, 0, -1]
    wick = candles([(101, 99, 100), (102, 100, 101), (105, 95, 102)])  # pokes out both sides, closes at the edge
    assert list(add_signals(wick, CFG)["signal"]) == [0, 0, 0]


def test_candle_that_opens_outside_the_range_is_not_a_breakout():
    rows = [(100, 101, 99, 100), (100, 102, 100, 101), (101, 104, 101, 103)]
    assert add_signals(ohlc(rows), CFG)["signal"].iloc[-1] == 1
    rows[2] = (102.5, 104, 102.2, 103)
    assert add_signals(ohlc(rows), CFG)["signal"].iloc[-1] == 0


@pytest.mark.parametrize("last,sign", [
    ((102, 102.1, 99.4, 99.5), -1),    # red, wipes out the green candle before it
    ((102, 102.1, 100.9, 101), 0),     # red, but only gives back part of it
    ((102, 105, 101.9, 102.3), -1),    # long upper wick
    ((102, 102.4, 99, 102.3), 1),      # long lower wick
    ((102, 104, 101.9, 103.9), 0),     # plain green candle
])
def test_reversal_candles(last, sign):
    df = add_signals(ohlc([(100, 101, 99, 100), (100, 102.2, 99.9, 102), last]), CFG)
    assert df["reversal"].iloc[-1] == sign


def test_bullish_engulfing():
    df = add_signals(ohlc([(102, 102.1, 99.9, 100), (100, 102.6, 99.9, 102.5)]), CFG)
    assert df["reversal"].iloc[-1] == 1


def test_reversal_only_takes_profit_when_there_is_one():
    bearish, bullish = {"reversal": -1, "close": 103}, {"reversal": 1, "close": 103}
    assert should_take_profit(1, 102, bearish, CFG) and should_take_profit(-1, 104, bullish, CFG)
    assert not should_take_profit(1, 104, bearish, CFG)       # losing: the stop deals with it
    assert not should_take_profit(-1, 104, bearish, CFG)      # bearish is good news for a short
    assert not should_take_profit(1, 102, bearish, {**CFG, "reversal_take_profit": False})


def test_range_does_not_reach_into_yesterday():
    old = UP.copy()
    old.index = old.index - pd.Timedelta(days=1)
    both = add_signals(pd.concat([old, UP]), CFG)
    assert both["range_high"].isna().tolist() == [True, True, False] * 2


def test_stop_in_the_middle_and_target_twice_the_risk():
    assert plan_trade(1, 103, 102, 99, CFG) == (100.5, 108.0)
    assert plan_trade(-1, 98, 102, 99, CFG) == (100.5, 93.0)
    assert plan_trade(1, 100.4, 102, 99, CFG) is None  # already fell back past the stop


def test_one_to_one_target():
    assert plan_trade(1, 103, 102, 99, {**CFG, "reward_to_risk": 1}) == (100.5, 105.5)
    assert plan_trade(-1, 98, 102, 99, {**CFG, "reward_to_risk": 1}) == (100.5, 95.5)


def test_position_never_over_ten_percent():
    for price in (3.33, 340.0, 9999.0, 10001.0):
        assert trade_qty(100000, 100000, price, CFG) * price <= 10000


def test_trend_filter_only_removes_trades():
    plain = add_signals(UP, CFG)["signal"]
    filtered = add_signals(UP, {**CFG, "trend_filter": True})["signal"]
    assert ((filtered == plain) | (filtered == 0)).all()


def test_half_day_and_stop_first_when_one_minute_touches_both():
    idx = pd.date_range(at("09:30"), at("12:59"), freq="1min")
    m = pd.DataFrame({"open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0, "volume": 1.0}, index=idx)
    m.loc[at("10:14"), ["high", "close"]] = 101.0
    sessions = {DAY.date(): (at("09:30"), at("13:00"))}
    m.loc[at("10:15"), "open"] = 101.0
    cfg = {**CFG, "backtest": {**CFG["backtest"], "slippage_pct": 0}}
    t, _ = backtest.run(m, add_signals(to_candles(m, 15), cfg), sessions, cfg)
    assert t["reason"].iloc[0] == "stop" and t["exit"].iloc[0] == 100.0
    m.loc[at("10:15"):, ["low", "open"]] = 100.8
    m.loc[at("10:15"):, "high"] = 100.9
    m.loc[at("10:15"):, "close"] = 100.8
    t, _ = backtest.run(m, add_signals(to_candles(m, 15), cfg), sessions, cfg)
    assert t["reason"].iloc[0] == "end_of_day" and t["exit_time"].iloc[0] == at("12:55")


# --- bot ---

def test_buys_and_shorts_once_per_candle():
    for bars, price, action in ((UP, 103, "BUY"), (DOWN, 98, "SHORT")):
        b = FakeBroker(bars)
        b.price = float(price)
        bot = Bot(CFG, b)
        assert bot.tick()[0] == action
        assert [bot.tick()[0] for _ in range(3)] == ["HOLD"] * 3
        b.finish("stop")
        assert bot.tick()[0] == "HOLD"           # flat again, same candle: no second trade
        assert Bot(CFG, b).tick()[0] == "HOLD"   # nor after a restart
        assert len(b.trades) == 1


@pytest.mark.parametrize("now,why", [("10:15:02", "settle"), ("10:17:00", "too late to act"), ("15:31:00", "too late in the day")])
def test_no_entry_at_the_wrong_time(now, why):
    b = FakeBroker(UP)
    b.now = at(now)
    action, reason = Bot(CFG, b).tick()
    assert action == "HOLD" and why in reason and not b.trades


def test_missing_candle_or_old_price_means_no_trade_yet():
    b = FakeBroker(UP.iloc[:2])
    bot = Bot(CFG, b)
    assert "not available" in bot.tick()[1]
    b.bars, b.price = UP, None
    assert "too old" in bot.tick()[1]
    b.price = 103.0
    assert bot.tick()[0] == "BUY"


def test_market_closed_and_foreign_shares_and_orders():
    b = FakeBroker(UP)
    b.is_open = False
    assert Bot(CFG, b).tick() == ("HOLD", "market closed")
    b.is_open, b.foreign = True, 7
    assert "did not open" in Bot(CFG, b).tick()[1]
    b.now = at("15:56")
    assert "did not open" in Bot(CFG, b).tick()[1]
    b.now, b.foreign, b.other = at("10:15:05"), 0, 1
    assert "waiting" in Bot(CFG, b).tick()[1]
    assert not b.calls


def test_flat_before_the_close_and_leftovers_closed_next_day():
    b = FakeBroker(UP)
    bot = Bot(CFG, b)
    bot.tick()
    b.now = at("15:55")
    assert [bot.tick()[0] for _ in range(3)] == ["CANCEL", "CLOSE", "HOLD"]
    b = FakeBroker(UP)
    bot = Bot(CFG, b)
    bot.tick()
    b.now, b.close_at = b.now + pd.Timedelta(days=1), b.close_at + pd.Timedelta(days=1)
    assert [bot.tick()[0] for _ in range(2)] == ["CANCEL", "CLOSE"]


def test_long_is_sold_on_a_bearish_candle():
    b = FakeBroker(pd.concat([UP, ohlc([(103, 106, 102.9, 103.8)], "10:15")]))
    bot = Bot(CFG, b)
    assert bot.tick()[0] == "BUY"
    b.now = at("10:29:59")
    assert bot.tick()[0] == "HOLD"      # that candle has not closed yet
    b.now, b.price = at("10:30:05"), 103.8
    assert [bot.tick()[0] for _ in range(2)] == ["CANCEL", "CLOSE"]
    assert b.trades[0]["reason"] == "reversal" and b.open is None


def test_position_that_lost_its_stop_is_closed_on_the_second_look():
    b = FakeBroker(UP)
    bot = Bot(CFG, b)
    bot.tick()
    b.protected = False
    assert [bot.tick()[0] for _ in range(2)] == ["HOLD", "CLOSE"]


@pytest.mark.parametrize("ratio,reversal", [(2, True), (1, False)])
@pytest.mark.parametrize("seed", range(6))
def test_bot_makes_the_same_trades_as_the_backtest(seed, ratio, reversal):
    """Walk the real bot through every minute of 8 random days and compare."""
    rng, frames, sessions = np.random.default_rng(seed), [], {}
    price = 200.0
    for d in pd.bdate_range("2026-03-02", periods=8, tz=NY):
        close = at("13:00" if d.day == 4 else "16:00", d)
        idx = pd.date_range(at("09:30", d), close, freq="1min", inclusive="left")
        c = price * np.exp(np.cumsum(rng.normal(0, 0.0009, len(idx))))
        o = np.r_[price, c[:-1]]
        w = 1 + abs(rng.normal(0, 0.0003, len(idx)))
        frames.append(pd.DataFrame({"open": o, "high": np.maximum(o, c) * w, "low": np.minimum(o, c) / w,
                                    "close": c, "volume": 100.0}, index=idx))
        sessions[d.date()], price = (idx[0], close), c[-1]
    m = pd.concat(frames)
    c15 = to_candles(m, 15)
    cfg = {**CFG, "reward_to_risk": ratio, "reversal_take_profit": reversal,
           "backtest": {**CFG["backtest"], "slippage_pct": 0}}
    expected, _ = backtest.run(m, add_signals(c15, cfg), sessions, cfg)

    b = FakeBroker()
    bot = Bot(cfg, b)
    for t, bar in zip(m.index, m.itertuples()):
        b.now, b.price, b.close_at = t + pd.Timedelta(seconds=5), bar.open, sessions[t.date()][1]
        b.bars = c15[c15.index.date == t.date()]
        while bot.tick()[0] in ("CANCEL", "CLOSE"):
            pass
        b.pass_minute(bar.high, bar.low)
    assert len(expected) > 10 and {"stop", "target"} <= set(expected["reason"])
    assert ("reversal" in set(expected["reason"])) == reversal
    got = [(x["time"], "long" if x["side"] > 0 else "short", x["stop"], x["target"], x["exit_time"], x["reason"]) for x in b.trades]
    assert got == list(expected[["entry_time", "side", "stop", "target", "exit_time", "reason"]].itertuples(index=False, name=None))


# --- brokers ---

def order(cid, side, filled, status="filled", legs=(), when="2026-03-02T15:15:05Z"):
    from alpaca.trading.enums import OrderSide
    return NS(id=cid, client_order_id=cid, side=OrderSide(side), filled_qty=str(filled), status=NS(value=status),
              legs=list(legs), submitted_at=pd.Timestamp(when))


def paper(orders, qty):
    b = PaperBroker("k", "s", CFG)
    b.api = NS(get_orders=lambda _: orders, get_open_position=lambda _: NS(qty=str(qty), avg_entry_price="103"))
    return b


def test_snapshot_reads_long_short_and_foreign_positions():
    legs = lambda side: [order("tp", side, 0, "new"), order("sl", side, 0, "held")]
    s = paper([order("qbot-1", "buy", 29, legs=legs("sell"))], 29).snapshot()
    assert s["ours"] and s["working"] == ["tp", "sl"] and s["opened"] == at("10:15:05") and s["entry"] == 103
    s = paper([order("qbot-1", "sell", 29, legs=legs("buy"))], -29).snapshot()
    assert s["ours"] and s["position"] == -29
    s = paper([order("manual", "buy", 5, "new"), order("qbot-1", "buy", 29, legs=[order("sl", "sell", 29)])], 5).snapshot()
    assert not s["ours"] and s["other_orders"] == 1 and not s["working"]


def test_entry_is_a_bracket_order():
    sent = []
    b = paper([], 0)
    b.api.submit_order = lambda r: sent.append(r) or NS(id="x", status=NS(value="accepted"))
    b.api.get_asset = lambda _: NS(shortable=False, easy_to_borrow=False)
    b.api.get_account = lambda: NS(shorting_enabled=True)
    b.open_trade(1, 29, 100.5, 108.0, "qbot-c", 103)
    r = json.loads(sent[0].model_dump_json())
    assert (r["order_class"], r["side"], r["stop_loss"]["stop_price"], r["take_profit"]["limit_price"]) == ("bracket", "buy", 100.5, 108.0)
    with pytest.raises(RuntimeError, match="shorting"):
        b.open_trade(-1, 29, 100.5, 93.0, "qbot-d", 98)
    assert len(sent) == 1


def test_dry_run_never_sends_and_survives_restart(tmp_path):
    path = tmp_path / "s" / "t.json"
    b = DryRunBroker("k", "s", CFG, path=path)
    b.api = None  # any call to Alpaca trading would crash
    b.last_price = lambda: 103.0
    b.open_trade(-1, 10, 105.0, 99.0, "c1", 103.0)
    again = DryRunBroker("k", "s", CFG, path=path)
    again.api, again.last_price = None, lambda: 98.5
    s = again.snapshot()
    assert s["position"] == 0 and s["used"] == {"c1"} and again.trades[0]["reason"] == "target"


def test_paper_endpoint_dry_run_default_and_no_live_url():
    assert "paper-api.alpaca.markets" in PaperBroker("k", "s", CFG).api._base_url.value
    assert CFG["dry_run"] is True
    source = Path(broker_module.__file__).read_text(encoding="utf-8")
    assert "paper=False" not in source and "TRADING_LIVE" not in source


def test_env_formats(tmp_path):
    p = tmp_path / ".env"
    p.write_text('"ALPACA_API_KEY": "a",\n"ALPACA_SECRET_KEY": "b",\n"ALPACA_PAPER_TRADE": "true"')
    assert load_keys(p) == ("a", "b")
    p.write_text("ALPACA_API_KEY=a\nALPACA_SECRET_KEY=b\nALPACA_PAPER_TRADE=false")
    with pytest.raises(RuntimeError):
        load_keys(p)

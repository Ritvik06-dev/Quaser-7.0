"""Backtest the rules in strategy.py.

python backtest.py                                       the symbol and start date in config.yaml
python backtest.py --symbol AVGO --start 2026-12-01      another stock or period

A signal enters at the first 1-minute price after its candle closes. Stops and targets are then
checked minute by minute; if one minute touches both, it counts as the stop. A reversal candle exits
at the first price after it closes, and that same candle may open a trade the other way.
Saves results/<SYMBOL>.json (candles, daily account value, trades) and <SYMBOL>_trades.csv.
"""
import argparse
import json

import numpy as np
import pandas as pd

from market_data import NY, history, regular_hours
from settings import ROOT, load_config, load_keys
from strategy import add_signals, plan_trade, should_take_profit, to_candles, trade_qty

COLUMNS = ["side", "entry_time", "exit_time", "qty", "entry", "stop", "target", "exit", "pnl", "r", "reason", "size_pct"]


def run(minute, candles, sessions, cfg):
    """minute: regular-hours 1-minute bars. candles: from add_signals. Returns (trades, account value per day)."""
    slip = cfg["backtest"]["slippage_pct"] / 100
    cash, trades, equity = float(cfg["backtest"]["starting_cash"]), [], {}
    step = pd.Timedelta(minutes=cfg["candle_minutes"])
    t, o, h, l = minute.index, minute["open"].to_numpy(), minute["high"].to_numpy(), minute["low"].to_numpy()
    signals = candles[candles["signal"] != 0]
    by_day = dict(list(signals.groupby(signals.index.date)))
    signs = candles[candles["reversal"] != 0]
    signs_by_day = dict(list(signs.groupby(signs.index.date)))

    for day in sorted(set(candles.index.date)):
        close = sessions[day][1]
        flat_at = t.searchsorted(close - pd.Timedelta(minutes=cfg["flatten_minutes_before_close"]))
        day_end = t.searchsorted(close)
        last_entry = close - pd.Timedelta(minutes=cfg["no_entry_minutes_before_close"])
        free_from = 0  # first minute at which we are flat again
        for start, s in by_day[day].iterrows() if day in by_day else ():
            now = start + step
            i = t.searchsorted(now)
            if now >= last_entry or i < free_from or i >= flat_at or t[i] - now > pd.Timedelta(minutes=1):
                continue
            side = int(s["signal"])
            plan = plan_trade(side, o[i], s["range_high"], s["range_low"], cfg)
            qty = trade_qty(cash, cash, o[i], cfg)
            if not plan or not qty:
                continue
            stop, target = plan
            entry = o[i] * (1 + side * slip)
            hit_stop = (l[i:flat_at] <= stop) if side > 0 else (h[i:flat_at] >= stop)
            hit_target = (h[i:flat_at] >= target) if side > 0 else (l[i:flat_at] <= target)
            hits = np.flatnonzero(hit_stop | hit_target)
            turn = None  # first minute after a reversal candle that began after we entered
            for began, sign in signs_by_day[day].loc[now:].iterrows() if day in signs_by_day else ():
                if should_take_profit(side, entry, sign, cfg):
                    turn = t.searchsorted(began + step)
                    break
            if turn is not None and turn < flat_at and (not len(hits) or turn <= i + hits[0]):
                j = turn
                out, reason = o[j] * (1 - side * slip), "reversal"
            elif len(hits):
                j = i + hits[0]
                if hit_stop[hits[0]]:
                    raw = min(o[j], stop) if side > 0 else max(o[j], stop)
                    out, reason = raw * (1 - side * slip), "stop"
                else:
                    out, reason = target, "target"
            else:
                j = min(flat_at, day_end - 1)
                out, reason = o[j] * (1 - side * slip), "end_of_day"
            pnl = qty * (out - entry) * side
            trades.append(("long" if side > 0 else "short", t[i], t[j], qty, entry, stop, target, out, pnl,
                           pnl / (qty * abs(o[i] - stop)), reason, 100 * qty * entry / cash))
            cash += pnl
            free_from = j if reason == "reversal" else j + 1
        equity[day] = cash
    return pd.DataFrame(trades, columns=COLUMNS), pd.Series(equity, dtype=float)


def always_hold(candles, cfg):
    """Benchmark: max_position_pct of the account in the stock the whole time, rebalanced daily."""
    close = candles["close"].groupby(candles.index.date).last()
    daily = close.pct_change()
    daily.iloc[0] = close.iloc[0] / candles["open"].iloc[0] - 1
    return cfg["backtest"]["starting_cash"] * (1 + daily * cfg["max_position_pct"] / 100).cumprod()


def stats(trades, equity, start):
    curve = pd.concat([pd.Series([start]), equity.reset_index(drop=True)])
    n = len(trades)
    return {"return_pct": 100 * (equity.iloc[-1] / start - 1),
            "max_drawdown_pct": 100 * (curve / curve.cummax() - 1).min(),
            "trades": n,
            "win_rate_pct": 100 * (trades["pnl"] > 0).mean() if n else 0.0,
            "avg_r": trades["r"].mean() if n else 0.0}


def line(name, s):
    print(f"{name:<34} {s['return_pct']:>+8.2f}% {s['max_drawdown_pct']:>9.2f}% {s['trades']:>7} "
          f"{s['win_rate_pct']:>8.1f}% {s['avg_r']:>+8.3f}")


def main():
    cfg = load_config()
    args = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    args.add_argument("--symbol", default=cfg["symbol"], type=str.upper)
    args.add_argument("--start", help="YYYY-MM-DD")
    args = args.parse_args()
    cfg["symbol"], name = args.symbol, args.symbol
    if args.start:
        cfg["backtest"]["start"], name = args.start, f"{args.symbol}_from_{args.start}"
    start, cash, keys = cfg["backtest"]["start"], cfg["backtest"]["starting_cash"], load_keys()

    from broker import PaperBroker
    today = pd.Timestamp.now(NY).date()
    sessions = PaperBroker(*keys, cfg).sessions(pd.Timestamp(start).date(), today)
    if today in sessions and pd.Timestamp.now(NY) < sessions[today][1] + pd.Timedelta(minutes=20):
        del sessions[today]  # not finished yet
    minute = regular_hours(history(keys, cfg["symbol"], start), sessions)
    base = to_candles(minute, cfg["candle_minutes"])

    def test(signal_candles=base, slippage=None, **changes):
        c = {**cfg, **changes, "backtest": {**cfg["backtest"]}}
        if slippage is not None:
            c["backtest"]["slippage_pct"] = slippage
        candles = add_signals(signal_candles, c)
        return (candles, *run(minute, candles, sessions, c))

    candles, trades, equity = test()
    hold = always_hold(base, cfg)
    print(f"{cfg['symbol']} {cfg['candle_minutes']}-minute breakout, {equity.index[0]} to {equity.index[-1]}, "
          f"{len(equity)} trading days, {cash:,} start\n")
    print(f"{'':<34} {'return':>9} {'drawdown':>10} {'trades':>7} {'win rate':>9} {'avg R':>8}")
    line("Your rules", stats(trades, equity, cash))
    for side in ("long", "short"):
        part = trades[trades["side"] == side]
        print(f"  {side + ' trades only':<32} {'':>9} {'':>10} {len(part):>7} {100 * (part['pnl'] > 0).mean():>8.1f}% "
              f"{part['r'].mean():>+8.3f}   total {part['pnl'].sum():+,.0f}")
    variants = {"1:2 target instead": test(reward_to_risk=2),
                "With reversal candle exits": test(reversal_take_profit=True),
                "With VWAP trend filter": test(trend_filter=True),
                "Stop at far side of range": test(stop_position=1),
                "Your rules, zero slippage": test(slippage=0),
                "Your rules, 0.05% slippage": test(slippage=0.05)}
    live = regular_hours(history(keys, cfg["symbol"], start, cfg["candle_minutes"], cfg["live_feed"]), sessions)
    variants[f"Your rules, signals from {cfg['live_feed']} feed"] = test(signal_candles=live)
    for label, (_, t, e) in variants.items():
        line(label, stats(t, e, cash))
    print(f"{'Always hold ' + str(cfg['max_position_pct']) + '%':<34} {100 * (hold.iloc[-1] / cash - 1):>+8.2f}% "
          f"{stats(trades, hold, cash)['max_drawdown_pct']:>9.2f}%")
    print("\nExits: " + ", ".join(f"{r} {len(g)} (avg {g['r'].mean():+.2f}R)" for r, g in trades.groupby("reason")))
    if len(trades):
        print(f"Largest position {trades['size_pct'].max():.2f}% of equity")

    out = ROOT / "results"
    out.mkdir(exist_ok=True)
    c = candles[["open", "high", "low", "close", "range_high", "range_low", "vwap", "signal", "reversal"]].round(3)
    c.insert(0, "time", c.index.strftime("%Y-%m-%d %H:%M"))
    c = c.reset_index(drop=True)
    tr = trades.copy()
    for col in ("entry_time", "exit_time"):
        tr[col] = [x.strftime("%Y-%m-%d %H:%M") for x in tr[col]]
    tr = tr.round(4)
    data = {"symbol": cfg["symbol"], "settings": cfg, "summary": stats(trades, equity, cash),
            "variants": {k: stats(t, e, cash) for k, (_, t, e) in variants.items()},
            "daily": [{"date": str(d), "strategy": round(e, 2), "always_hold": round(hold[d], 2)} for d, e in equity.items()],
            "trades": json.loads(tr.to_json(orient="records")), "candles": json.loads(c.to_json(orient="records"))}
    (out / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")
    tr.to_csv(out / f"{name}_trades.csv", index=False)
    print(f"Saved {out / name}.json and {name}_trades.csv")


if __name__ == "__main__":
    main()

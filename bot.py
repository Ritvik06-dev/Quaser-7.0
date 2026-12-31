"""15-minute range breakout bot for an Alpaca paper account.

python bot.py          one check, then exit
python bot.py --loop   keep running

Stops and targets sit at Alpaca, but new trades and the end-of-day exit need --loop running.
"""
import argparse
import logging
import time

import pandas as pd

from broker import PREFIX, DryRunBroker, PaperBroker
from settings import ROOT, load_config, load_keys
from strategy import add_signals, plan_trade, should_take_profit, trade_qty

log = logging.getLogger("bot")


class Bot:
    def __init__(self, cfg, broker):
        self.cfg, self.broker = cfg, broker
        self.decided, self.decision = None, None  # the last candle we decided on, and what
        self.unprotected, self.logged = 0, None
        self.exit_checked, self.taking_profit = None, None  # last candle checked for a reversal; why we are leaving

    def tick(self):
        """One check. Logs every new decision, but not the same one every few seconds."""
        result = self.decide()
        if result != self.logged:
            log.info("[%s] %s | %s", self.broker.name, *result)
            self.logged = result
        return result

    def decide(self):
        cfg, broker = self.cfg, self.broker
        now, is_open, close = broker.clock()
        if not is_open:
            return "HOLD", "market closed"
        snap = broker.snapshot()
        pos, minutes_left = snap["position"], (close - now).total_seconds() / 60

        if snap["other_orders"]:
            return "HOLD", "waiting: there are orders for this stock that are closing or not from this bot"
        if pos and not snap["ours"] and not snap["working"]:
            return "HOLD", f"WARNING: holding {pos:g} shares this bot did not open; not touching them"

        leftover = pos and snap["opened"].date() != now.date()
        if minutes_left <= cfg["flatten_minutes_before_close"] or leftover:
            why = "left over from an earlier day" if leftover else "end of day"
            if snap["working"]:
                broker.cancel(snap["working"])
                return "CANCEL", f"{why}: cancelling the stop and target so the position can be closed"
            if pos:
                return "CLOSE", f"{pos:g} shares, {why}; {broker.close(broker.last_price(), 'end_of_day')}"
            return "HOLD", "flat, done for the day"

        if not pos:
            self.taking_profit = None
        elif not self.taking_profit:
            self.taking_profit = self.reversal(now, snap)
        if self.taking_profit:
            self.decided = None  # the reversal candle may also be a breakout the other way
            if snap["working"]:
                broker.cancel(snap["working"])
                return "CANCEL", f"{self.taking_profit}: cancelling the stop and target so the position can be closed"
            return "CLOSE", f"{pos:g} shares, {self.taking_profit}; {broker.close(broker.last_price(), 'reversal')}"

        if snap["working"]:
            self.unprotected = 0
            # A signal that closes while we are in a trade stays ignored, even if the trade ends seconds later.
            self.decided = now.floor(pd.Timedelta(minutes=cfg["candle_minutes"]))
            self.decision = "HOLD", "flat, but was still in a trade when the last candle closed"
            return "HOLD", f"in a trade ({pos:g} shares), stop and target are working; new signals ignored"
        if pos:
            # Seen twice, so it isn't just Alpaca updating the order and the position at different moments.
            self.unprotected += 1
            if self.unprotected < 2:
                return "HOLD", "position has no stop, checking again"
            self.unprotected = 0
            return "CLOSE", f"{pos:g} shares had no stop or target; {broker.close(broker.last_price(), 'no_stop')}"
        self.unprotected = 0
        return self.look_for_entry(now, minutes_left, snap["used"])

    def reversal(self, now, snap):
        """Why to take profit now, or None. Looks once at each candle that began after we entered."""
        step = pd.Timedelta(minutes=self.cfg["candle_minutes"])
        closed_at = now.floor(step)
        if (not self.cfg["reversal_take_profit"] or self.exit_checked == closed_at
                or closed_at - step < snap["opened"].floor(step)
                or (now - closed_at).total_seconds() < self.cfg["candle_settle_seconds"]):
            return None
        candles = self.broker.candles(now)
        if candles.empty or candles.index[-1] != closed_at - step:
            return None  # not available yet, look again next time
        self.exit_checked = closed_at
        c = add_signals(candles, self.cfg).iloc[-1]
        side = 1 if snap["position"] > 0 else -1
        if not should_take_profit(side, snap["entry"], c, self.cfg):
            return None
        return (f"take profit on a {'bearish' if side > 0 else 'bullish'} candle {closed_at - step:%H:%M}-{closed_at:%H:%M} "
                f"(close {c['close']:.2f}, entry {snap['entry']:.2f})")

    def look_for_entry(self, now, minutes_left, used):
        cfg = self.cfg
        step = pd.Timedelta(minutes=cfg["candle_minutes"])
        closed_at = now.floor(step)  # when the latest candle finished
        age = (now - closed_at).total_seconds()
        if self.decided == closed_at:
            return self.decision
        if age < cfg["candle_settle_seconds"]:
            return self.logged or ("HOLD", "waiting for the candle to settle")

        def done(action, reason):
            self.decided, self.decision = closed_at, ("HOLD", reason)
            return action, reason

        label = f"candle {closed_at - step:%H:%M}-{closed_at:%H:%M}"
        if minutes_left <= cfg["no_entry_minutes_before_close"]:
            return done("HOLD", "flat, too late in the day for new trades")
        if age > cfg["max_entry_delay_seconds"]:
            return done("HOLD", f"{label}: too late to act on it, waiting for the next one")
        candles = self.broker.candles(now)
        if candles.empty or candles.index[-1] != closed_at - step:
            return "HOLD", f"{label}: not available yet"
        c = add_signals(candles, cfg).iloc[-1]
        if pd.isna(c["range_high"]):
            return done("HOLD", f"{label}: need {cfg['range_candles']} earlier candles today")
        seen = f"{label}: close {c['close']:.2f}, range {c['range_low']:.2f}-{c['range_high']:.2f}"
        side = int(c["signal"])
        if not side:
            return done("HOLD", f"{seen}: no breakout")

        client_id = f"{PREFIX}{cfg['symbol']}-{closed_at:%Y-%m-%dT%H%M}"  # Alpaca rejects a repeated id
        if client_id in used:
            return done("HOLD", f"{seen}: already traded this candle")
        price = self.broker.last_price()
        if price is None:
            return "HOLD", f"{seen}: breakout, but the last price is too old"
        plan = plan_trade(side, price, c["range_high"], c["range_low"], cfg)
        if plan is None:
            return done("HOLD", f"{seen}: breakout, but price {price:.2f} is already back at the stop")
        equity, cash = self.broker.equity_and_cash()
        qty = trade_qty(equity, cash, price, cfg)
        if not qty:
            return done("HOLD", f"{seen}: breakout, but one share is over the position limit")
        stop, target = plan
        result = self.broker.open_trade(side, qty, stop, target, client_id, price)
        return done("BUY" if side > 0 else "SHORT",
                    f"{seen}: {qty} shares near {price:.2f}, stop {stop:.2f}, target {target:.2f}, "
                    f"{100 * qty * price / equity:.2f}% of equity; {result}")


def main():
    args = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    args.add_argument("--loop", action="store_true", help="keep running")
    args = args.parse_args()

    (ROOT / "logs").mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler(ROOT / "logs" / "bot.log", encoding="utf-8")])
    cfg = load_config()
    if cfg["dry_run"]:
        broker = DryRunBroker(*load_keys(), cfg, path=ROOT / "state" / "dry_run_trades.json")
    else:
        broker = PaperBroker(*load_keys(), cfg)
    bot = Bot(cfg, broker)
    log.info("started: %s, %s %d-minute breakout", broker.name, cfg["symbol"], cfg["candle_minutes"])
    while True:
        try:
            bot.tick()
        except Exception:
            if not args.loop:
                raise
            log.exception("check failed, will retry")
        if not args.loop:
            return
        time.sleep(cfg["poll_seconds"])


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("stopped")

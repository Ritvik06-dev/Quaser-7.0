"""Alpaca paper account, plus a dry-run version that simulates trades in a local file."""
import json
from datetime import date, datetime, timedelta, timezone

import pandas as pd
from alpaca.common.enums import BaseURL
from alpaca.common.exceptions import APIError
from alpaca.data.enums import DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockLatestTradeRequest
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderClass, OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import (GetCalendarRequest, GetOrdersRequest, MarketOrderRequest, StopLossRequest,
                                     TakeProfitRequest)

from market_data import NY, fetch

PREFIX = "qbot-"  # marks this bot's orders
FINISHED = {"filled", "canceled", "expired", "rejected", "replaced", "done_for_day"}


class PaperBroker:
    name = "PAPER"

    def __init__(self, key, secret, cfg):
        self.api = TradingClient(key, secret, paper=True)
        if self.api._base_url != BaseURL.TRADING_PAPER:
            raise RuntimeError("Not the Alpaca paper endpoint, refusing to start")
        self.keys, self.cfg, self.symbol = (key, secret), cfg, cfg["symbol"]
        self.data = StockHistoricalDataClient(key, secret)

    # --- reading ---

    def clock(self):
        """(now, is the market open, when it next closes), in New York time."""
        c = self.api.get_clock()
        return (pd.Timestamp(c.timestamp).tz_convert(NY), c.is_open, pd.Timestamp(c.next_close).tz_convert(NY))

    def sessions(self, start: date, end: date):
        ny = lambda ts: pd.Timestamp(ts).tz_localize(NY) if ts.tzinfo is None else pd.Timestamp(ts).tz_convert(NY)
        return {c.date: (ny(c.open), ny(c.close))
                for c in self.api.get_calendar(GetCalendarRequest(start=start, end=end))}

    def candles(self, now):
        """Today's completed candles from the live feed."""
        minutes = self.cfg["candle_minutes"]
        day = now.normalize()
        df = fetch(self.keys, self.symbol, day + pd.Timedelta(hours=9, minutes=30), now, minutes, self.cfg["live_feed"])
        return df[df.index + pd.Timedelta(minutes=minutes) <= now]

    def last_price(self):
        """Latest trade, or None if it is too old to act on."""
        t = self.data.get_stock_latest_trade(StockLatestTradeRequest(
            symbol_or_symbols=self.symbol, feed=DataFeed(self.cfg["live_feed"])))[self.symbol]
        age = (datetime.now(timezone.utc) - t.timestamp).total_seconds()
        return float(t.price) if age <= self.cfg["max_price_age_seconds"] else None

    def equity_and_cash(self):
        a = self.api.get_account()
        if a.trading_blocked or a.account_blocked:
            raise RuntimeError("Alpaca says this account is blocked from trading")
        return float(a.equity), float(a.cash)

    def snapshot(self):
        """Everything open for the symbol right now.

        position: signed shares, negative when short. ours: the position is exactly what the bot's last
        trade left open, and opened is when. working: this bot's live order ids. other_orders: someone else's live orders.
        """
        # Orders are read before the position, so a fill in between can't make the bot think it is idle.
        parents = self.api.get_orders(GetOrdersRequest(
            status=QueryOrderStatus.ALL, symbols=[self.symbol], limit=200, nested=True))
        working, other, last = [], 0, None
        for o in parents:  # newest first
            live = [x for x in [o, *(o.legs or [])] if x.status.value not in FINISHED]
            if (o.client_order_id or "").startswith(PREFIX):
                working += [str(x.id) for x in live]
                if last is None and float(o.filled_qty or 0):
                    last = o
            else:
                other += len(live)
        entry = None
        try:
            p = self.api.get_open_position(self.symbol)
            position, entry = float(p.qty), float(p.avg_entry_price)
        except APIError as e:
            if e.status_code != 404:
                raise
            position = 0.0
        left, opened = 0.0, None
        if last is not None:
            left = float(last.filled_qty) - sum(float(x.filled_qty or 0) for x in last.legs or [])
            left *= 1 if last.side == OrderSide.BUY else -1
            opened = pd.Timestamp(last.submitted_at).tz_convert(NY)
        return {"position": position, "entry": entry, "ours": position != 0 and position == left, "opened": opened,
                "working": working, "other_orders": other, "used": {o.client_order_id for o in parents}}

    # --- acting ---

    def open_trade(self, side, qty, stop, target, client_id, price):
        """Market entry with the stop and target attached; Alpaca holds those even if this PC is off."""
        if side < 0:
            asset = self.api.get_asset(self.symbol)
            if not (self.api.get_account().shorting_enabled and asset.shortable and asset.easy_to_borrow):
                raise RuntimeError(f"Alpaca won't allow shorting {self.symbol} on this account right now")
        o = self.api.submit_order(MarketOrderRequest(
            symbol=self.symbol, qty=qty, side=OrderSide.BUY if side > 0 else OrderSide.SELL,
            time_in_force=TimeInForce.GTC, client_order_id=client_id, order_class=OrderClass.BRACKET,
            take_profit=TakeProfitRequest(limit_price=target), stop_loss=StopLossRequest(stop_price=stop)))
        return f"order {o.id} {o.status.value}"

    def cancel(self, order_ids):
        for i in order_ids:
            try:
                self.api.cancel_order_by_id(i)
            except APIError as e:
                if e.status_code not in (404, 422):  # already gone: cancelling one side cancels its partner
                    raise

    def close(self, price, reason):
        """Alpaca's own close-position call: it can't flip us into the opposite position."""
        o = self.api.close_position(self.symbol)
        return f"order {o.id} {o.status.value}"


class DryRunBroker(PaperBroker):
    """Real clock, prices and account equity. Trades only ever go into a JSON file."""
    name = "DRY RUN"

    def __init__(self, *args, path):
        super().__init__(*args)
        self.path = path
        self.trades = json.loads(path.read_text()) if path.exists() else []

    def _open(self):
        return self.trades[-1] if self.trades and self.trades[-1]["exit"] is None else None

    def _save(self):
        self.path.parent.mkdir(exist_ok=True)
        self.path.write_text(json.dumps(self.trades, indent=1))

    def _finish(self, price, reason):
        self._open().update(exit=price, reason=reason, closed=datetime.now(timezone.utc).isoformat())
        self._save()

    def snapshot(self):
        """Checks the open trade against the latest price, then reports it the way Alpaca would."""
        t = self._open()
        if t and not t["unprotected"]:
            price = self.last_price()
            if price is not None and (price - t["stop"]) * t["side"] <= 0:
                self._finish(price, "stop")
            elif price is not None and (price - t["target"]) * t["side"] >= 0:
                self._finish(t["target"], "target")
        t = self._open()
        return {"position": t["side"] * t["qty"] if t else 0, "ours": bool(t),
                "opened": pd.Timestamp(t["opened"]).tz_convert(NY) if t else None, "entry": t["entry"] if t else None,
                "working": ["simulated"] if t and not t["unprotected"] else [], "other_orders": 0,
                "used": {x["client_id"] for x in self.trades}}

    def open_trade(self, side, qty, stop, target, client_id, price):
        self.trades.append({"client_id": client_id, "side": side, "qty": qty, "entry": price, "stop": stop,
                            "target": target, "opened": datetime.now(timezone.utc).isoformat(), "closed": None,
                            "exit": None, "reason": None, "unprotected": False})
        self._save()
        return f"simulated fill at {price:.2f}, nothing sent to Alpaca"

    def cancel(self, order_ids):
        self._open()["unprotected"] = True
        self._save()

    def close(self, price, reason):
        if price is None:
            raise RuntimeError("no fresh price to simulate closing at, will retry")
        self._finish(price, reason)
        return f"simulated fill at {price:.2f}, nothing sent to Alpaca"

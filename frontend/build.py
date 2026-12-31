"""Puts results/*.json into page.html and saves index.html, one file that opens offline.

python frontend/build.py       run it again after a new backtest or after editing page.html
"""
import json
from pathlib import Path

ROOT = Path(__file__).parent.parent
RESULTS = ROOT / "results"
STOCKS = {"AAPL": "Apple", "AVGO": "Broadcom", "MSFT": "Microsoft", "NVDA": "NVIDIA"}
MONTH = "2026-12-01"


def pack(path):
    d = json.loads(path.read_text(encoding="utf-8"))
    trades = [[t["side"], t["entry_time"], t["exit_time"], t["qty"], round(t["entry"], 2), t["stop"], t["target"],
               round(t["exit"], 2), round(t["pnl"], 2), t["reason"]] for t in d["trades"]]
    return d, {"summary": d["summary"], "variants": d["variants"], "trades": trades,
               "daily": [[x["date"], x["strategy"], x["always_hold"]] for x in d["daily"]]}


out = {"stocks": {}, "old": {}}
for symbol, company in STOCKS.items():
    full, packed = pack(RESULTS / f"{symbol}.json")
    days = {}
    for c in full["candles"]:
        hour, minute = map(int, c["time"][11:].split(":"))
        slot = (hour * 60 + minute - 570) // 15  # 0 is the 9:30 candle
        days.setdefault(c["time"][:10], []).append([slot] + [round(c[k], 2) for k in ("open", "high", "low", "close")])
    out["stocks"][symbol] = {"company": company, "full": packed, "candles": days,
                             "month": pack(RESULTS / f"{symbol}_from_{MONTH}.json")[1]}
    s = full["settings"]
    out["settings"] = {k: s[k] for k in ("reward_to_risk", "stop_position", "max_position_pct", "candle_minutes",
                                         "range_candles", "reversal_take_profit", "trend_filter", "backtest")}
for path in sorted((RESULTS / "old_ma_strategy").glob("*.json")):
    if "_from_" not in path.name:
        d = json.loads(path.read_text(encoding="utf-8"))
        closed = [t for t in d["trades"] if t["exit_date"]]
        last, cash = d["daily"][-1], d["settings"]["backtest"]["starting_cash"]
        out["old"][d["symbol"]] = {"from": d["daily"][0]["date"], "trades": len(closed),
                                   "win": 100 * sum(t["pnl"] > 0 for t in closed) / len(closed),
                                   "ret": 100 * (last["strategy_equity"] / cash - 1),
                                   "hold": 100 * (last["always_hold_equity"] / cash - 1)}
target = Path(__file__).parent / "index.html"
page = (Path(__file__).parent / "page.html").read_text(encoding="utf-8")
data = "<script>window.QUASAR=" + json.dumps(out, separators=(",", ":")).replace("<", "\\u003c") + ";</script>"
if page.count("<!--DATA-->") != 1:
    raise SystemExit("page.html must contain <!--DATA--> exactly once")
target.write_text(page.replace("<!--DATA-->", data), encoding="utf-8")
print(f"{target} ({target.stat().st_size / 1e6:.1f} MB)")

"""Loads config.yaml and the API keys in .env."""
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).parent


def load_config(path=ROOT / "config.yaml"):
    cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(cfg["dry_run"], bool):
        raise ValueError("dry_run must be true or false")
    if cfg["candle_minutes"] not in (1, 5, 15, 30) or cfg["range_candles"] < 1:
        raise ValueError("candle_minutes must be 1, 5, 15 or 30, and range_candles at least 1")
    if not 0 < cfg["stop_position"] <= 1 or cfg["reward_to_risk"] <= 0:
        raise ValueError("stop_position must be above 0 and at most 1, reward_to_risk above 0")
    if not isinstance(cfg["reversal_take_profit"], bool) or not 0 < cfg["reversal_wick_pct"] <= 100:
        raise ValueError("reversal_take_profit must be true or false, reversal_wick_pct above 0 and at most 100")
    if not 0 < cfg["max_position_pct"] <= 100:
        raise ValueError("max_position_pct must be between 0 and 100")
    if not 0 < cfg["flatten_minutes_before_close"] < cfg["no_entry_minutes_before_close"]:
        raise ValueError("need 0 < flatten_minutes_before_close < no_entry_minutes_before_close")
    return cfg


def load_keys(path=ROOT / ".env"):
    """Accepts KEY=value lines and the JSON style  "KEY": "value",  ."""
    env = {}
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        m = re.match(r'\s*"?(\w+)"?\s*[=:]\s*["\']?([^"\',\s]*)', line)
        if m:
            env[m[1]] = m[2]
    missing = [k for k in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY") if not env.get(k)]
    if missing:
        raise RuntimeError(f".env is missing {', '.join(missing)}")
    if env.get("ALPACA_PAPER_TRADE", "true").lower() != "true":
        raise RuntimeError("ALPACA_PAPER_TRADE is not true; this bot is paper only")
    return env["ALPACA_API_KEY"], env["ALPACA_SECRET_KEY"]

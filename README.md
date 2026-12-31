# Quasar 7.0

Quasar is a Python bot that day-trades one US stock using a 15-minute breakout rule. It runs against an [Alpaca](https://alpaca.markets) paper account, so it only ever uses pretend money. The project also has a backtester that replays the same rule on past prices, and a web page that shows the results.

The rule loses money in the full backtest on all four stocks tested. See [Results](#results).

## How it trades

1. Take the highest and lowest price of the last two 15-minute candles from the same day. That is the range.
2. If the next candle opens inside the range and closes above it, buy. If it closes below it, short.
3. Put the stop in the middle of the range, and the target the same distance from the entry on the other side (1:1 risk to reward).
4. Use at most 10% of the account per trade, and hold one trade at a time. Signals that appear during a trade are ignored.
5. Open nothing in the last 30 minutes of the day, and close any open trade 5 minutes before the market closes.

## Setup

You need Python (developed on 3.14) and a free Alpaca account. To only look at the results, skip this and open `frontend/index.html`.

The commands below are for Windows PowerShell, run from the project folder.

1. Create a virtual environment and install the packages:

   ```powershell
   python -m venv .venv
   .venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```

   If PowerShell blocks the activate script, run `Set-ExecutionPolicy -Scope Process RemoteSigned` and try again.

2. Copy the example key file:

   ```powershell
   Copy-Item .env.example .env
   ```

3. Generate API keys for your **paper** account in the Alpaca dashboard and put them in `.env`. Leave `ALPACA_PAPER_TRADE=true`, or the bot won't start. Git ignores `.env`, so your keys stay out of commits.

## Running it

### See the results

Open `frontend/index.html` in a browser. It is a single file and works offline.

```powershell
start frontend\index.html
```

### Run the bot

```powershell
python bot.py          # check once, then exit
python bot.py --loop   # keep running; Ctrl+C to stop
```

Use `--loop` for actual trading, and start it while the US market is open or before it opens (9:30 to 16:00 New York time). Outside those hours it just reports "market closed". Decisions are printed and saved to `logs/bot.log`.

There are two modes, set by `dry_run` in `config.yaml`:

- `dry_run: true` (the default) uses real prices but simulates the trades in `state/dry_run_trades.json`. Nothing is sent to Alpaca.
- `dry_run: false` places orders in your Alpaca paper account.

Keep the bot running until the market closes. In paper mode the stop and target are held by Alpaca and still work if your PC is off, but the end-of-day exit needs the bot running. In dry-run mode nothing is checked while the bot is stopped.

### Run a backtest

```powershell
python backtest.py                                    # stock and start date from config.yaml
python backtest.py --symbol NVDA                      # another stock
python backtest.py --symbol NVDA --start 2026-12-01   # another start date
```

This needs the API keys. The first run for a stock downloads its price history into `data/`; later runs only fetch what is new. Results go to `results/`, replacing the earlier files for the same stock and start date.

### Update the results page

```powershell
python frontend/build.py
```

Run this after a new backtest or after editing `frontend/page.html`. Don't edit `index.html` directly, because it gets overwritten. The page expects results for AAPL, AVGO, MSFT and NVDA, each with a full run and one starting 2026-12-01.

### Run the tests

```powershell
python -m pytest
```

## Settings

Everything is in `config.yaml`, with a comment beside most settings. The main ones:

| Setting | Default | Meaning |
| --- | --- | --- |
| `symbol` | `AAPL` | Stock to trade |
| `dry_run` | `true` | Simulate trades instead of sending them to Alpaca |
| `candle_minutes` | `15` | Candle length: 1, 5, 15 or 30 |
| `range_candles` | `2` | How many earlier candles form the range |
| `stop_position` | `0.5` | Where the stop sits: 0.5 is the middle of the range, 1 is the far side |
| `reward_to_risk` | `1` | Target distance as a multiple of the stop distance |
| `max_position_pct` | `10` | Largest trade, as a % of the account |

The backtest reads the same settings. The results page is built for 15-minute candles, so changing `candle_minutes` will break its charts.

## Results

Backtests from 2 January 2024 to 31 December 2026, starting with $100,000 and assuming each entry, stop and end-of-day exit fills 0.02% worse than the quoted price (slippage):

| Stock | Trades | Winning trades | Bot | Always holding 10% in the stock |
| --- | --- | --- | --- | --- |
| AAPL | 2,567 | 48.6% | -7.89% | +7.09% |
| AVGO | 2,546 | 48.9% | -7.62% | +17.69% |
| MSFT | 2,560 | 47.5% | -7.76% | +3.04% |
| NVDA | 2,482 | 50.0% | -2.23% | +14.66% |

Winning and losing trades are about the same size, so a win rate near 50% roughly breaks even before costs, and slippage over about 2,500 trades turns that into a loss. With slippage set to zero, AAPL, AVGO and MSFT come out within 0.4% of break-even and NVDA gains 5.56%.

In December 2026 alone, MSFT (+0.61%) and NVDA (+1.05%) made money while AAPL (-0.15%) and AVGO (-0.48%) lost. One month is too short to say the rule works.

These are simulated results on past prices, not a prediction, and nothing here is financial advice.

## Files

| File | What it does |
| --- | --- |
| `strategy.py` | The trading rules, shared by the bot and the backtest |
| `bot.py` | The bot: checks the market and decides what to do |
| `broker.py` | Talks to Alpaca, and simulates trades in dry-run mode |
| `market_data.py` | Downloads and caches prices |
| `backtest.py` | Replays the rules on past prices |
| `settings.py` | Loads `config.yaml` and `.env` |
| `frontend/` | The results page and the script that builds it |
| `results/` | Saved backtests; `old_ma_strategy/` holds an earlier strategy's results |
| `tests/` | Automated tests |

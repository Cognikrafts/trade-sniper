# Order-Flow Trading Bot (MNQ)

A Python bot that reads live trades in MNQ (Micro Nasdaq-100 futures), looks for one specific order-flow setup, and manages the trade from entry to exit.

The rules are based on the four-step process Chris Creamer explains in [this IQCapital video](https://www.youtube.com/watch?v=PL7LKUsCgIQ).

> **Status: not proven profitable.** The bot has only been tested on simulated data built to contain the setup. The order code has only run against a mock broker, never a real Interactive Brokers (IBKR) connection. Use a paper account first.

> **Kept for reference only.** The version for Indian stocks is `../nse-intraday`, and new work goes there.

## Quick start

Needs Python 3.9 or later. The demo and replay modes have no other dependencies.

```bash
python orderflow_bot.py demo
python orderflow_bot.py demo --short
```

On Windows, also run `pip install tzdata` if you see a time zone error.

## The strategy

Described for a long trade. Shorts are the mirror image.

| Step | Rule |
| --- | --- |
| 1. Environment | Value areas of the last two cash sessions are rising, and the overnight point of control (most-traded price) is higher again. No trade if the hourly chart clearly disagrees. |
| 2. Location | Price pulls back 70.5-88.6% of the day's up-leg, outside the overnight value area, after making a swing low on the way. Trading beyond 88.6% cancels the setup. |
| 3. Confirmation | A 5-minute candle with at least 20,000 contracts shows heavy selling absorbed at its low and closes up. Then a second push down fails at a higher price, with 400% buy imbalances. |
| 4. Execution | Buy as price turns up. Stop goes below the absorption low, target just before the swing high. |

**While in a trade**, the bot:
- moves the stop to breakeven when price passes the point of control or the gamma wall
- trails the stop behind candles where buyers make progress, once price is back inside value
- exits, or moves to breakeven, if buyers push but cannot get back inside value
- closes any position still open at 15:55 New York time

**Limits:** entries 9:30-11:00 New York time, 2 trades a day, stop after 2 straight losses or a $250 daily loss.

## Running it

| Mode | Command | Orders sent? |
| --- | --- | --- |
| Demo | `python orderflow_bot.py demo` | No |
| Replay your data | `python orderflow_bot.py replay --csv ticks.csv` | No |
| Live data, simulated fills | `python orderflow_bot.py live` | No |
| IBKR paper account | `python orderflow_bot.py live --execute` | Yes, paper |
| IBKR real account | `python orderflow_bot.py live --execute --real-money` | **Yes, real money** |

### Options

| Option | Purpose |
| --- | --- |
| `--gamma-flip`, `--call-wall`, `--put-wall` | Today's gamma levels, in MNQ prices |
| `--news 08:30 10:00` | Block entries around these New York times |
| `--risk 100` | Dollars risked per trade, before slippage |
| `--journal trades.csv` | Where closed trades are saved |
| `--host`, `--port`, `--client-id` | IBKR connection (default `127.0.0.1`, `7497`, `17`) |

Gamma levels are optional. The flip level is only displayed; it does not block trades. The walls only affect when the stop moves to breakeven.

### Replay file format

| Column | Required | Meaning |
| --- | --- | --- |
| `ts` | Yes | ISO time or epoch seconds. No time zone means UTC. |
| `price` | Yes | Trade price |
| `size` | Yes | Contracts traded |
| `side` | No | `1` aggressive buyer, `-1` aggressive seller |
| `bid`, `ask` | No | Used to work out the side if `side` is missing |

Rows must be in time order. Include overnight trades and at least two full cash sessions before the first day you want traded. Without `side` or `bid`/`ask`, the side is guessed from price changes, which is less accurate.

### Live setup

1. Run `pip install -r requirements.txt`.
2. Subscribe to CME real-time market data at IBKR.
3. Start TWS or IB Gateway and enable API access. Turn off its read-only API setting if you will use `--execute`.
4. Start the bot before 9:30 New York time.

Press Ctrl-C to stop. This closes any open position.

## Settings

All settings are in the `Config` class at the top of `orderflow_bot.py`. Each strategy and risk setting is marked `[video]` (stated in the video) or `[mine]` (chosen for this bot, so test it).

| Setting | Default | Source |
| --- | --- | --- |
| `fib_top` / `fib_bottom` | 0.705 / 0.886 | video |
| `min_bar_volume` | 20,000 | video |
| `imbalance_ratio` | 4.0 | video |
| `min_rr` | 1.5 | video |
| `extreme_vol_share` | 0.40 | chosen |
| `extreme_delta` | -0.10 | chosen |
| `min_leg_pts` | 60 | chosen |
| `risk_usd` | 100 | chosen |
| `max_contracts` | 5 | chosen |
| `commission_side` | 0.75 | chosen; use your own rate |

## Known limits

- **Early-close days are not handled.** The bot expects a normal session and would try to exit at 15:55, after the market has shut. Do not run it on those days, or set `flat_time` earlier.
- **No automatic reconnect.** If the connection drops, the bot stops. With `--execute`, the stop and target stay at the broker but no longer trail. Check TWS.
- **It will not take over an open position.** With `--execute`, it refuses to start if you already hold the contract.
- **Orders last for the day only**, so never leave a position open overnight.
- **History is approximate.** Live mode rebuilds past volume profiles from 1-minute bars, so levels can differ slightly from a tick-based chart.
- **Futures only.** It does not trade options.

## Before using real money

1. Replay several months of real MNQ ticks. Look at the number of trades, average R and worst losing run.
2. Run `live` and compare its levels with your own chart.
3. Run `live --execute` on a paper account for a few weeks. Check every order in TWS.
4. Start with one contract (`max_contracts = 1`).

## Tests

```bash
python test_orderflow_bot.py
```

The 12 tests cover long and short entries, rejected setups, stops, risk limits and order handling with a mock broker.

## Files

| File | Purpose |
| --- | --- |
| `orderflow_bot.py` | Strategy, brokers, data sources and command line |
| `test_orderflow_bot.py` | Tests |
| `requirements.txt` | Packages for live mode |

## Disclaimer

Educational code, not financial advice. Futures trading can lose more than you deposit. You are responsible for any orders this software sends.

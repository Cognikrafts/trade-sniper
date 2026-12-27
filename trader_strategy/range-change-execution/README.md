# Range, Change, Execution

A feasibility check and backtest of the strategy in [this Craig Percoco video](https://www.youtube.com/watch?v=-4IPHZwse0M) (28 minutes, 5 April 2026).

> **Result: it can be coded, but it failed its backtest on NSE stocks.** It lost 0.28R per trade after charges, over 690 trades, and lost in both halves of the period. Don't trade it.
>
> Several rules are drawn by eye in the video, so this tests one fixed interpretation, on stocks instead of crypto.

## Backtest result

Run once on 27 December 2026: 50 stocks a month, December 2023 to May 2026. The settings below were fixed before the run. R is the amount risked on a trade.

| Period | Trades | Average per trade | Result after charges |
|---|---|---|---|
| All | 690 | -0.28R (+/- 0.12) | Rs -70,955 |
| Dec 2023 to Feb 2025 | 366 | -0.29R (+/- 0.17) | Rs -40,229 |
| Mar 2025 to May 2026 | 324 | -0.27R (+/- 0.16) | Rs -30,727 |

Charges were Rs 51,971. Kite and VM costs of about Rs 30,000 are not included.

- **There was no edge to begin with.** With no charges and no slippage, the average is 0.00R. Lower costs alone would not make it profitable.
- **The big wins were rare.** 15 trades reached the target, 309 closed at breakeven, 284 hit the stop and 82 closed at the end of the day.
- **The account limits are not the cause.** All 1,340 orders that would have filled average -0.25R.

A separate script checked all 690 trades against the raw candles: fills, exits, charges and limits. It found no errors. The held-back months (June to November 2026) were not used.

## The strategy

The video trades SOLUSDT, a crypto perpetual, around the New York open. Shorts are described here; longs are the mirror image.

| Step | Rule | Video |
|---|---|---|
| 1. Range (15 min) | Find who is in control. A close below the last higher low is a change of character (ChoCH). A later close below the next swing low is a break of structure (BOS), which confirms sellers. Mark the untouched fair value gaps (FVGs): three candles where the first and third wicks don't overlap. | 3:46-11:00 |
| 2. Change (1 min) | Wait for a ChoCH in the same direction, made by a strong candle that leaves an FVG. | 11:00-13:50 |
| 3. Execution (1 min) | Price must also break the "liquidity inflection level", drawn as a sloping trend line. Place a limit order at the FVG midpoint, or slightly before it. | 13:50-15:47 |
| Stop | Slightly beyond the trend line. | 15:47 |
| Target | Start at 4 times the risk (4R), then aim for the midpoint of the next 15-minute FVG. | 15:28, 17:23 |
| Breakeven | Move the stop to entry only after a new BOS in the trade's direction. | 16:43, 22:06 |
| Skip | High-impact news, weak closes through the level, sideways chop. | 21:01 |

## Can each part be coded?

| Part | Codable? | What has to be decided |
|---|---|---|
| Swings, BOS, ChoCH | Yes | How many candles make a swing. The video never says. |
| Fair value gaps | Yes | The smallest gap that counts. Without one, one-tick gaps pass. |
| "High impact" candle | Yes | A number. The check uses 1.5 times the average range of the previous 20 candles. |
| Entry, 4R target, breakeven | Yes | How long the limit order stays open. |
| Trend line | Partly | Which two swings to join. The video picks them by eye, and at 16:17-16:35 accepts two different placements. |
| 15-minute direction | Partly | Whether it is compulsory. At 24:41-25:06 he takes a trade without full confirmation. |
| 15-minute target | Partly | Which gap to aim for. The on-screen rule says the one "that makes sense". |
| Closing early, partial exits | No | He calls this discretionary (23:16). Code needs a fixed rule instead. |
| Inevitrade Pro Plus | No | A private indicator. He describes it as an advanced RSI, so a normal RSI is the nearest substitute. The entry rules don't need it. |
| News filter | Needs data | A list of event times. |

**Changes for NSE:** use 09:15 instead of the New York open, close everything before the market closes, and ignore the false gaps that overnight jumps create.

## What the feasibility check found

`feasibility_check.py` codes the setup rules and runs them on 50 stocks a month for 6 sample months between February 2024 and March 2026: 6,200 stock-days. It counts setups and measures stops and costs. It does not calculate profit, and it does not open the held-back months (June to November 2026).

**The rules work as code.** Setups never changed when later candles were removed (300 of 300 stock-months), so they don't look ahead.

**The result depends on the interpretation.** Changing only the one-minute swing size gives largely different trades:

| Swing size (candles each side) | Setups per stock per day | Shared with size 3 |
|---|---|---|
| 2 | 2.6 | 59% |
| 3 | 2.1 | - |
| 5 | 1.5 | 46% |
| 8 | 1.0 | 22% |

**Costs are the main problem.** The two solana trades we could read had stops 0.33-0.39% from entry. On NSE stocks the typical stop is much closer, so Zerodha charges and slippage take a large share of the risk:

| Stop | Typical distance | Cost of a losing trade, on top of the 1R loss |
|---|---|---|
| Beyond the trend line, as in the video | 0.11% | 1.00R |
| Beyond the last swing | 0.19% | 0.59R |
| Trend line, only stops of 0.3% or more | - | 0.27R |

With a 4R target, a trade needs to win 20% of the time to break even before costs. With costs, that rises to about 38% at a 0.11% stop and about 27% at a 0.3% stop.

Requiring a stop of at least 0.3% and a 15-minute gap at 4R or more leaves about 3 setups a day across all 50 stocks. That is enough to test. These are setups, not trades: some limit orders would never fill.

These figures use the costs in `../nse-intraday/config.toml` and its limits of Rs 500 risk and Rs 1,00,000 per position.

## Backtest settings

Fixed on 27 December 2026, before the first run:

| Setting | Value |
|---|---|
| Swing size | 2 candles on 15 minutes, 3 on 1 minute |
| Direction | Must match the 15-minute trend |
| Stop | 5% beyond the trend line, and at least 0.3% from entry |
| Target | Nearest untouched 15-minute gap at 4R or more; otherwise no trade |
| Limit order | Filled only if price trades through it; cancelled after 30 minutes |
| Breakeven | After a new one-minute BOS |
| Gap | No minimum size, but its middle candle must be 1.5 times the average range |
| Hours | Setups from 09:20 to 14:30; everything closed at 15:10 |
| Account | One order or position at a time, at most 2 trades a day, with the risk limits in `../nse-intraday/config.toml` |
| Unclear candles | If a candle touches both the stop and the target, the stop counts |
| Slippage | 0.03% on stops and timed exits; none on limit entries and targets |
| News | No filter, because we have no event list |
| Pass mark | At least 100 trades, and a profit after costs overall and in both halves of December 2023 to May 2026 |

The video's claimed profits come from crypto and can't be checked from here.

## Files

| File | What it does |
|---|---|
| `rules.py` | Finds the setups: swings, BOS, ChoCH, gaps and the trend line |
| `rce_backtest.py` | Simulates orders and trades, and prints the report |
| `feasibility_check.py` | Counts setups and measures stops and costs |
| `test_rce.py` | Tests on made-up candles |

Candles, the shortlist, position sizing and charges come from `../nse-intraday`.

## Run it

From this folder, in PowerShell. The backtest and the check take about a minute each:

```powershell
..\nse-intraday\.venv\Scripts\python.exe -m unittest test_rce
```

```powershell
..\nse-intraday\.venv\Scripts\python.exe rce_backtest.py
```

```powershell
..\nse-intraday\.venv\Scripts\python.exe feasibility_check.py
```

The backtest saves every trade in `data\trades.csv`, which git ignores. Changing the settings to get a better result on the same months would make the test meaningless.

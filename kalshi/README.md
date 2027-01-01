# Kalshi BTC 15-minute paper trader (`kalshi/`)

Tools for testing strategies on Kalshi's "Bitcoin up or down in 15 minutes" markets (series `KXBTC15M`) **without real money**.

- **`kalshi_backtest.py`** replays strategies against real, already-settled 15-minute windows (Kalshi's public price history plus Coinbase BTC prices) and tells you whether any of them would have made money after fees, and whether the result is real or just luck.
- **`kalshi_paper.py`** paper-trades live markets and shows a dashboard at http://localhost:8765.

No Kalshi account, API key or installs needed. Both scripts use plain Python 3.9+ and nothing else.

## Quick start

**Windows:** double-click a launcher.

| File | What it does |
| --- | --- |
| `1 - Run backtest.bat` | Downloads the last 14 days of settled markets and opens a report in your browser |
| `2 - Start paper trader.bat` | Starts live paper trading and opens the dashboard. Leave the window open |

If Python is missing, the launcher opens python.org. Use the **standalone installer** and check **"Add python.exe to PATH"**.

**Mac / Linux:**

```bash
cd kalshi
python3 kalshi_backtest.py --days 14     # backtest
python3 kalshi_paper.py                  # paper trader -> http://localhost:8765
```

## Strategies

**Paper trader** (`kalshi_paper.py`) runs two side by side:

- `fav1m`: with about 1 minute left, buys whichever side the market favors.
- `coinflip`: picks a random side once per window. This is the baseline. If a strategy can't beat it, it has no edge.

**Backtester** (`kalshi_backtest.py`) tests 11 variants: coin flip, buy the favorite at 10/5/2/1 minutes left, heavy favorites at 90-97¢, and a volatility model at several edge thresholds. Add your own in the `STRATEGIES` list.

Settings such as contracts per trade, fees, slippage and trade windows are at the top of each script.

## Results so far

| Test | Sample | Result |
| --- | --- | --- |
| Backtest, Nov 23 – Dec 7 2026 | 1,328 windows | No strategy showed a reliable profit after fees. Best was "favorite @ 1 min left" at +0.15¢/contract, well within luck |
| Paper trade, model vs coin flip, Dec 7 2026 | ~30 trades each | Model lost $43.86, coin flip lost $33.53 |

Fees are the hurdle: the taker fee is `ceil(0.07 × contracts × price × (1 − price))`, about 1.75¢ per contract at 50¢.

## Reading the results

Every strategy gets a **95% range** for profit per contract:

- Range entirely **above 0**: looks like a real edge (so far).
- Range entirely **below 0**: loses money.
- Range **crosses 0**: can't tell. It could be luck.

Wait for **at least 100 settled trades** before drawing conclusions. If you test many strategies, one will look good by chance, so re-check any winner on a different date range.

## Notes

- Paper fills assume you always get the quoted ask (plus 1¢ slippage in the backtest). Real fills are worse.
- Local data (`*.db`) and reports stay on your own computer and are not committed (see `kalshi/.gitignore`).
- Unlike the Alpaca bots in this repo, this folder needs no API keys or `secrets.env`.
- This is for research only and is not financial advice.

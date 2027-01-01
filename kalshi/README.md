# Kalshi crypto 15-minute paper trader (`kalshi/`)

Tools for testing strategies on Kalshi's "up or down in 15 minutes" crypto markets **without real money**. It covers five coins: BTC, ETH, XRP, SOL and DOGE (series `KXBTC15M`, `KXETH15M`, `KXXRP15M`, `KXSOL15M`, `KXDOGE15M`).

Five coins give about 5× the trades per day. Crypto coins tend to move together, though, so that's less than 5× the independent evidence. Both tools break results down by coin, and a strategy that works on most coins is more believable than one that works on only one.

- **`kalshi_backtest.py`** replays strategies against real, already-settled 15-minute windows (Kalshi's public price history plus Coinbase BTC prices) and tells you whether any of them would have made money after fees, and whether the result is real or just luck.
- **`kalshi_paper.py`** paper-trades live markets and shows a dashboard at http://localhost:8765.

No Kalshi account, API key or installs needed. Both scripts use plain Python 3.9+ and nothing else.

## Quick start

**Windows:** double-click a launcher.

| File | What it does |
| --- | --- |
| `1 - Run backtest.bat` | Downloads the last 14 days of settled markets for all 5 coins and opens a report in your browser. The first run takes roughly 10–20 minutes; later runs use the cache |
| `2 - Start paper trader.bat` | Starts live paper trading and opens the dashboard. Leave the window open |

If Python is missing, the launcher opens python.org. Use the **standalone installer** and check **"Add python.exe to PATH"**.

**Mac / Linux:**

```bash
cd kalshi
python3 kalshi_backtest.py --days 14     # backtest, all 5 coins
python3 kalshi_backtest.py --coins BTC,ETH   # just some coins
python3 kalshi_paper.py                  # paper trader -> http://localhost:8765
```

## Strategies

**Paper trader** (`kalshi_paper.py`) runs three side by side:

- `fav1m`: with about 1 minute left, buys whichever side the market favors, paying the ask plus the taker fee.
- `fav1m_maker`: the same idea as a **resting limit order**. With 1–2 minutes left it bids 1¢ under the favorite's ask, and it counts as filled only if the ask later drops **below** that bid. Maker fills pay no fee on KXBTC15M. The dashboard also shows whether filled bids win less often than unfilled ones would have. That's "adverse selection": the market only fills you when you're about to be wrong.
- `coinflip`: picks a random side once per window. This is the baseline. If a strategy can't beat it, it has no edge.

**Backtester** (`kalshi_backtest.py`) tests 14 variants: coin flip, buy the favorite at 10/5/2/1 minutes left, heavy favorites at 90-97¢, **maker (resting bid) versions** of the favorite strategies, and a volatility model at several edge thresholds. Add your own in the `STRATEGIES` list.

It also runs a **walk-forward check**: it splits the data into an older and a newer half, picks the best strategy on the older half only, and reports how that pick did on the newer half. Trust the newer-half number. The older-half number is where the strategy was chosen, so it's flattered by luck.

To drop a coin, comment out its line in `COINS` at the top of either script. Settings such as contracts per trade, fees, slippage and trade windows are at the top of each script.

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

- Taker fills assume you always get the quoted ask (plus 1¢ slippage in the backtest). Real fills are worse.
- Maker fills are simulated conservatively (the price must trade *through* your bid), but they still ignore your place in the queue. Treat a maker result as an upper bound until it's confirmed with small real orders.
- Local data (`*.db`) and reports stay on your own computer and are not committed (see `kalshi/.gitignore`).
- Unlike the Alpaca bots in this repo, this folder needs no API keys or `secrets.env`.
- This is for research only and is not financial advice.

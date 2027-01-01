#!/usr/bin/env python3
"""
Kalshi crypto 15-minute BACKTESTER
==================================
Downloads real, already-settled 15-minute up/down markets for BTC, ETH, XRP,
SOL and DOGE (minute-by-minute Yes bid/ask from Kalshi's public API) plus each
coin's minute prices (Coinbase), then replays a set of strategies against them
with Kalshi's real fees.

It answers one question: "Would any of these have made money, and is the
result real or just luck?"

Two honesty checks are built in:
  * Maker strategies rest a bid 1c under the ask and count as filled only if
    the ask later trades THROUGH that price (touching it isn't enough).
  * Walk-forward: every strategy is also scored separately on the older and
    newer half of the data. The best strategy is picked on the older half and
    judged only on the newer half, which it was never chosen on.

Run:    python kalshi_backtest.py              (last 14 days, default)
        python kalshi_backtest.py --days 30
        python kalshi_backtest.py --coins BTC,ETH   (just some coins)
Output: a report in your terminal + backtest_report.html (opens in browser)

First run downloads data (a few minutes - roughly 1 request per window).
Everything is cached in kalshi_backtest_cache.db, so re-runs are instant and
extending --days only downloads what's new.

Only needs Python 3.9+ - no installs. No Kalshi account or API key.
"""

import argparse, json, math, random, sqlite3, sys, time, urllib.request, urllib.error
import webbrowser, os, threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

# Kalshi 15-minute series and the Coinbase product used for each coin's spot price
COINS = {
    "BTC":  {"series": "KXBTC15M",  "product": "BTC-USD"},
    "ETH":  {"series": "KXETH15M",  "product": "ETH-USD"},
    "XRP":  {"series": "KXXRP15M",  "product": "XRP-USD"},
    "SOL":  {"series": "KXSOL15M",  "product": "SOL-USD"},
    "DOGE": {"series": "KXDOGE15M", "product": "DOGE-USD"},
}
SERIES_TO_COIN = {c["series"]: k for k, c in COINS.items()}
SERIES     = "KXBTC15M"
KALSHI     = "https://api.elections.kalshi.com/trade-api/v2"
COINBASE   = "https://api.exchange.coinbase.com/products/{product}/candles"
CONTRACTS  = 10       # per simulated order (fees are rounded up per order)
FEE_RATE   = 0.07     # Kalshi taker fee: ceil(0.07 * C * P * (1 - P)) to the cent
SLIPPAGE   = 0.01     # assume you pay 1 cent worse than the quoted ask
REQ_GAP    = 0.12     # seconds between listing requests
WORKERS    = 6        # markets downloaded at once
MAX_RPS    = 10       # overall cap on Kalshi requests per second (their basic limit is 20)

cache = sqlite3.connect("kalshi_backtest_cache.db")
cache.executescript("""
CREATE TABLE IF NOT EXISTS markets(ticker TEXT PRIMARY KEY, close_ts REAL, js TEXT);
CREATE TABLE IF NOT EXISTS candles(ticker TEXT PRIMARY KEY, js TEXT);
CREATE TABLE IF NOT EXISTS btc(ts INTEGER PRIMARY KEY, close REAL);
CREATE TABLE IF NOT EXISTS spot(product TEXT, ts INTEGER, close REAL, PRIMARY KEY(product, ts));
""")
# carry over BTC prices cached by older versions
cache.execute("INSERT OR IGNORE INTO spot SELECT 'BTC-USD', ts, close FROM btc")
cache.commit()


def coin_of(ticker):
    return SERIES_TO_COIN.get(ticker.split("-")[0], ticker.split("-")[0])


# ------------------------------ helpers ------------------------------------
def get_json(url, timeout=20, tries=4):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "kalshi-backtest/1.0",
                                                       "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 429:                       # rate limited -> back off
                time.sleep(2 * (i + 1)); continue
            if e.code in (400, 404):
                return None
            if i == tries - 1: raise
        except Exception:
            if i == tries - 1: raise
            time.sleep(1 + i)
    return None


def iso_to_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def num(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def fee(price, contracts=CONTRACTS):
    return math.ceil(FEE_RATE * contracts * price * (1 - price) * 100 - 1e-9) / 100


def progress(msg):
    sys.stdout.write("\r" + msg.ljust(78)); sys.stdout.flush()


# ------------------------------ download ------------------------------------
def fetch_market_list(series, start_ts):
    """Settled markets from both the live API and the historical archive."""
    found = 0
    for base in (f"{KALSHI}/markets?series_ticker={series}&status=settled&limit=1000",
                 f"{KALSHI}/historical/markets?series_ticker={series}&limit=1000"):
        cursor, pages = "", 0
        while pages < 80:
            j = get_json(base + (f"&cursor={cursor}" if cursor else ""))
            time.sleep(REQ_GAP)
            if not j: break
            ms = j.get("markets", [])
            older = 0
            for m in ms:
                if not m.get("close_time"): continue
                ct = iso_to_ts(m["close_time"])
                if ct < start_ts:
                    older += 1; continue
                if (m.get("result") or "").lower() not in ("yes", "no"): continue
                cache.execute("INSERT OR REPLACE INTO markets VALUES(?,?,?)",
                              (m["ticker"], ct, json.dumps(m)))
                found += 1
            cache.commit()
            pages += 1
            progress(f"Listing settled {series} markets... {found} found")
            cursor = j.get("cursor") or ""
            if not cursor or not ms or older == len(ms):   # past our date range
                break
    print()
    if found == 0:
        print(f"   (no settled {series} markets found - skipping that coin)")


_rate_lock = threading.Lock()
_next_slot = [0.0]


def _throttle():
    """Keep all download threads together under MAX_RPS requests per second."""
    with _rate_lock:
        now = time.time()
        wait = _next_slot[0] - now
        _next_slot[0] = max(now, _next_slot[0]) + 1.0 / MAX_RPS
    if wait > 0:
        time.sleep(wait)


def fetch_candles(ticker, open_ts, close_ts):
    series = ticker.split("-")[0]
    q = f"start_ts={int(open_ts)}&end_ts={int(close_ts)}&period_interval=1"
    for url in (f"{KALSHI}/series/{series}/markets/{ticker}/candlesticks?{q}",
                f"{KALSHI}/historical/markets/{ticker}/candlesticks?{q}"):
        _throttle()
        j = get_json(url)
        if j and j.get("candlesticks"):
            return j["candlesticks"]
    return []


def fetch_spot(product, start_ts, end_ts):
    have = {r[0] for r in cache.execute("SELECT ts FROM spot WHERE product=? AND ts BETWEEN ? AND ?",
                                        (product, start_ts, end_ts))}
    t, end_ts = int(start_ts // 60 * 60), int(end_ts)
    chunks = []
    while t < end_ts:
        e = min(t + 300 * 60, int(end_ts))
        need = sum(1 for x in range(t, e, 60) if x not in have)
        if need > 5: chunks.append((t, e))
        t = e
    for i, (a, b) in enumerate(chunks):
        progress(f"Downloading {product} minute prices... {i+1}/{len(chunks)}")
        s = datetime.fromtimestamp(a, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        e = datetime.fromtimestamp(b, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = get_json(f"{COINBASE.format(product=product)}?granularity=60&start={s}&end={e}") or []
        # Coinbase rows: [start_time, low, high, open, close, volume]
        cache.executemany("INSERT OR REPLACE INTO spot VALUES(?,?,?)",
                          [(product, int(r[0]) + 60, float(r[4])) for r in rows])  # key = candle END
        cache.commit()
        time.sleep(0.35)
    if chunks: print()


def download(days, coins):
    end_ts = time.time()
    start_ts = end_ts - days * 86400
    for coin in coins:
        fetch_market_list(COINS[coin]["series"], start_ts)
    prefixes = tuple(COINS[c]["series"] + "-" for c in coins)
    rows = [r for r in cache.execute("SELECT ticker, close_ts, js FROM markets WHERE close_ts >= ? "
                                     "ORDER BY close_ts", (start_ts,)).fetchall()
            if r[0].startswith(prefixes)]
    have = {r[0] for r in cache.execute("SELECT ticker FROM candles")}
    todo = [r for r in rows if r[0] not in have]
    if todo:
        print(f"Downloading minute prices for {len(todo)} markets "
              f"(roughly {max(1, round(len(todo) / MAX_RPS / 60))} min the first time; cached after that)")

    def job(row):
        tk, ct, js = row
        m = json.loads(js)
        ot = iso_to_ts(m["open_time"]) if m.get("open_time") else ct - 900
        try:
            return tk, fetch_candles(tk, ot - 60, ct)
        except Exception:
            return tk, None                      # leave it uncached; a re-run retries it

    done = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for fut in as_completed([ex.submit(job, r) for r in todo]):
            tk, cs = fut.result()
            done += 1
            if cs is not None:
                cache.execute("INSERT OR REPLACE INTO candles VALUES(?,?)", (tk, json.dumps(cs)))
            if done % 25 == 0:
                cache.commit()
            progress(f"Downloading market prices... {done}/{len(todo)}  {tk}")
    cache.commit()
    if todo: print()
    for coin in coins:
        fetch_spot(COINS[coin]["product"], start_ts - 3600, end_ts)
    return start_ts


# ------------------------------ build windows -------------------------------
def ohlc_field(c, key, field):
    v = c.get(key) or {}
    x = num(v.get(f"{field}_dollars"))
    if x is None and v.get(field) is not None:
        x = num(v.get(field)) / 100
    return x


def ohlc_close(c, key):
    v = c.get(key) or {}
    x = num(v.get("close_dollars"))
    if x is None and v.get("close") is not None:      # old cent format fallback
        x = num(v.get("close")) / 100
    return x


def load_windows(start_ts, coins=tuple(COINS)):
    spots = {c: dict(cache.execute("SELECT ts, close FROM spot WHERE product=?", (COINS[c]["product"],)))
             for c in coins}
    out = []
    for tk, ct, js, cjs in cache.execute(
            "SELECT m.ticker, m.close_ts, m.js, c.js FROM markets m JOIN candles c "
            "USING(ticker) WHERE m.close_ts >= ? ORDER BY m.close_ts", (start_ts,)):
        coin = coin_of(tk)
        if coin not in spots: continue
        btc = spots[coin]                      # this coin's minute prices (name kept from v1)
        m, cs = json.loads(js), json.loads(cjs)
        if not cs: continue
        strike = num(m.get("floor_strike")) or num(m.get("functional_strike"))
        res = (m.get("result") or "").lower()
        by_t = {int(c["end_period_ts"]): c for c in cs}
        ct = int(ct)
        mins, yb, ya = [], None, None
        for left in range(14, 0, -1):               # 14 min left ... 1 min left
            t = ct - left * 60
            c = by_t.get(t)
            if c:                                   # forward-fill quiet minutes
                yb = ohlc_close(c, "yes_bid") if ohlc_close(c, "yes_bid") is not None else yb
                ya = ohlc_close(c, "yes_ask") if ohlc_close(c, "yes_ask") is not None else ya
            # trailing 30-min realized vol, per second
            rets = [math.log(btc[t - 60*k] / btc[t - 60*(k+1)]) for k in range(30)
                    if btc.get(t - 60*k) and btc.get(t - 60*(k+1))]
            sig = math.sqrt(sum(r*r for r in rets) / (60 * len(rets))) if len(rets) >= 10 else None
            # this minute's extremes (for maker fills): lowest YES ask, highest YES bid
            ya_lo = ohlc_field(c, "yes_ask", "low") if c else None
            yb_hi = ohlc_field(c, "yes_bid", "high") if c else None
            mins.append({"left": left, "t": t, "yes_bid": yb, "yes_ask": ya,
                         "no_ask": (1 - yb) if yb is not None else None,
                         "no_bid": (1 - ya) if ya is not None else None,
                         "ya_lo": ya_lo, "yb_hi": yb_hi,
                         "btc": btc.get(t), "sigma": sig})
        # final minute (0 left) extremes too, so a bid can still fill in the last minute
        c = by_t.get(ct)
        mins.append({"left": 0, "t": ct, "yes_bid": yb, "yes_ask": ya,
                     "no_ask": (1 - yb) if yb is not None else None,
                     "no_bid": (1 - ya) if ya is not None else None,
                     "ya_lo": ohlc_field(c, "yes_ask", "low") if c else None,
                     "yb_hi": ohlc_field(c, "yes_bid", "high") if c else None,
                     "btc": btc.get(ct), "sigma": None})
        out.append({"ticker": tk, "coin": coin, "close_ts": ct, "strike": strike, "result": res, "mins": mins})
    return out


# ------------------------------ model ---------------------------------------
def p_yes(row, strike):
    if not (row["btc"] and strike and row["sigma"]): return None
    t_eff = max(row["left"] * 60 - 40, 1)
    z = math.log(row["btc"] / strike) / (row["sigma"] * math.sqrt(t_eff))
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def tradable(p):
    return p is not None and 0.02 <= p <= 0.98


# ------------------------------ strategies ----------------------------------
# Each returns (side, quoted_ask, minutes_left, model_p) or None. One trade per window.
def s_coinflip(entry):
    def f(w, rng):
        r = next((r for r in w["mins"] if r["left"] == entry), None)
        if not r or not (tradable(r["yes_ask"]) and tradable(r["no_ask"])): return None
        side = rng.choice(["yes", "no"])
        return side, r[f"{side}_ask"], entry, None
    return f


def s_favorite(entry, lo=0.0, hi=1.0):
    def f(w, rng):
        r = next((r for r in w["mins"] if r["left"] == entry), None)
        if not r or not (tradable(r["yes_ask"]) and tradable(r["no_ask"])): return None
        side = "yes" if r["yes_ask"] >= r["no_ask"] else "no"   # pricier side = favorite
        price = r[f"{side}_ask"]
        if not (lo <= price <= hi): return None
        return side, price, entry, None
    return f


def s_maker_favorite(entry, lo=0.0, hi=1.0, improve=0.01):
    """Rest a bid for the favorite `improve` under its ask (never below its bid).
    Filled only if, in a LATER minute, the favorite's ask trades below our bid.
    For a NO bid at q, that means the YES bid rose above 1 - q."""
    def f(w, rng):
        rows = w["mins"]
        i = next((k for k, r in enumerate(rows) if r["left"] == entry), None)
        if i is None: return None
        r = rows[i]
        if not (tradable(r["yes_ask"]) and tradable(r["no_ask"])) or r["yes_bid"] is None: return None
        side = "yes" if r["yes_ask"] >= r["no_ask"] else "no"
        ask, bid = (r["yes_ask"], r["yes_bid"]) if side == "yes" else (r["no_ask"], r["no_bid"])
        limit = round(max(bid, ask - improve), 2)
        if not (lo <= limit <= hi): return None
        filled = False
        for later in rows[i + 1:]:
            if side == "yes" and later["ya_lo"] is not None and later["ya_lo"] < limit - 1e-9:
                filled = True; break
            if side == "no" and later["yb_hi"] is not None and later["yb_hi"] > 1 - limit + 1e-9:
                filled = True; break
        return {"maker": True, "side": side, "price": limit, "filled": filled, "left": entry}
    return f


def s_model(edge, lo_left, hi_left):
    def f(w, rng):
        for r in w["mins"]:
            if not (lo_left <= r["left"] <= hi_left): continue
            p = p_yes(r, w["strike"])
            if p is None: continue
            best = None
            for side, q, a in (("yes", p, r["yes_ask"]), ("no", 1 - p, r["no_ask"])):
                if not tradable(a): continue
                e = q - (a + SLIPPAGE) - fee(a + SLIPPAGE) / CONTRACTS
                if e >= edge and (best is None or e > best[0]): best = (e, side, a)
            if best: return best[1], best[2], r["left"], p
        return None
    return f


STRATEGIES = [
    ("Coin flip @ 10 min left (baseline)",        s_coinflip(10)),
    ("Buy favorite @ 10 min left",                 s_favorite(10)),
    ("Buy favorite @ 5 min left",                  s_favorite(5)),
    ("Buy favorite @ 2 min left",                  s_favorite(2)),
    ("Buy heavy favorite 90-97c @ 2 min left",     s_favorite(2, 0.90, 0.97)),
    ("Buy favorite @ 1 min left",                  s_favorite(1)),
    ("MAKER: favorite bid 1c under ask @ 2 min",   s_maker_favorite(2)),
    ("MAKER: favorite bid 1c under ask @ 1 min",   s_maker_favorite(1)),
    ("MAKER: heavy fav 90-97c bid @ 2 min",        s_maker_favorite(2, 0.90, 0.97)),
    ("Model, 3c edge, 5-12 min left",              s_model(0.03, 5, 12)),
    ("Model, 5c edge, 5-12 min left",              s_model(0.05, 5, 12)),
    ("Model, 8c edge, 5-12 min left",              s_model(0.08, 5, 12)),
    ("Model, 5c edge, 2-5 min left",               s_model(0.05, 2, 5)),
    ("Model, 10c edge, any time",                  s_model(0.10, 1, 14)),
]


# ------------------------------ simulate + stats ----------------------------
def run(windows, seed=7):
    rng = random.Random(seed)
    results = []
    for name, strat in STRATEGIES:
        trades, orders = [], []
        for w in windows:
            if w["result"] not in ("yes", "no"): continue
            got = strat(w, rng)
            if not got: continue
            if isinstance(got, dict):                       # maker order
                win = got["side"] == w["result"]
                orders.append({"filled": got["filled"], "win": win})
                if got["filled"]:
                    pnl = (CONTRACTS if win else 0) - CONTRACTS * got["price"]   # no fee
                    trades.append({"t": w["close_ts"], "side": got["side"], "price": got["price"],
                                   "fee": 0.0, "win": win, "pnl": pnl, "left": got["left"], "p": None,
                                   "coin": w["coin"]})
                continue
            side, ask, left, p = got
            price = min(ask + SLIPPAGE, 0.99)
            f = fee(price)
            pnl = (CONTRACTS if side == w["result"] else 0) - CONTRACTS * price - f
            trades.append({"t": w["close_ts"], "side": side, "price": price, "fee": f,
                           "win": side == w["result"], "pnl": pnl, "left": left, "p": p,
                           "coin": w["coin"]})
        s = summarize(name, trades)
        s["by_coin"] = {}
        for c in sorted({t["coin"] for t in trades}):
            ct_ = [t for t in trades if t["coin"] == c]
            s["by_coin"][c] = {"n": len(ct_), "per": sum(t["pnl"] for t in ct_) / len(ct_) / CONTRACTS * 100}
        if orders:
            f_ = [o for o in orders if o["filled"]]; u_ = [o for o in orders if not o["filled"]]
            s["maker"] = {"placed": len(orders), "fill_rate": len(f_) / len(orders),
                          "win_filled": sum(o["win"] for o in f_) / len(f_) if f_ else None,
                          "win_unfilled": sum(o["win"] for o in u_) / len(u_) if u_ else None}
        results.append(s)
    return results


def walk_forward(windows):
    """Split by time. Pick the best strategy on the OLDER half (30+ trades),
    then report how it did on the NEWER half, which it wasn't picked on."""
    if len(windows) < 60:
        return None
    mid = len(windows) // 2
    old, new = run(windows[:mid]), run(windows[mid:])
    cands = [s for s in old if s["n"] >= 30]
    if not cands:
        return None
    best = max(cands, key=lambda s: s["per"])
    best_new = next(s for s in new if s["name"] == best["name"])
    split_ts = windows[mid]["close_ts"]
    return {"split_ts": split_ts, "old": old, "new": new, "best": best["name"],
            "best_old": best, "best_new": best_new}


def summarize(name, trades):
    n = len(trades)
    s = {"name": name, "n": n, "trades": trades}
    if n == 0:
        s.update(verdict="no trades", pnl=0, per=0, lo=0, hi=0, win=None, price=None, fees=0, curve=[])
        return s
    per = [t["pnl"] / CONTRACTS * 100 for t in trades]       # cents per contract
    mean = sum(per) / n
    sd = math.sqrt(sum((x - mean) ** 2 for x in per) / (n - 1)) if n > 1 else 0
    half = 1.96 * sd / math.sqrt(n) if n > 1 else float("inf")
    lo, hi = mean - half, mean + half
    if n < 30:            verdict = "too few trades"
    elif lo > 0:          verdict = "REAL EDGE (so far)"
    elif hi < 0:          verdict = "LOSES MONEY"
    else:                 verdict = "can't tell - could be luck"
    eq, curve = 0.0, []
    for t in trades:
        eq += t["pnl"]; curve.append([t["t"], round(eq, 2)])
    s.update(pnl=round(sum(t["pnl"] for t in trades), 2), per=mean, lo=lo, hi=hi,
             win=sum(t["win"] for t in trades) / n,
             price=sum(t["price"] for t in trades) / n,
             fees=round(sum(t["fee"] for t in trades), 2), verdict=verdict, curve=curve)
    return s


def brier(windows, left=5):
    rows = []
    for w in windows:
        r = next((r for r in w["mins"] if r["left"] == left), None)
        if not r or r["yes_bid"] is None or r["yes_ask"] is None: continue
        p = p_yes(r, w["strike"])
        if p is None: continue
        y = 1.0 if w["result"] == "yes" else 0.0
        rows.append(((((r["yes_bid"] + r["yes_ask"]) / 2) - y) ** 2, (p - y) ** 2))
    if not rows: return None
    return {"n": len(rows), "market": sum(a for a, _ in rows) / len(rows),
            "model": sum(b for _, b in rows) / len(rows)}


# ------------------------------ report --------------------------------------
def print_report(res, b, windows, days):
    counts = {}
    for w in windows: counts[w["coin"]] = counts.get(w["coin"], 0) + 1
    print(f"\nBacktest: {len(windows)} settled 15-min windows over ~{days} days "
          f"({', '.join(f'{c} {n}' for c, n in counts.items())})")
    print(f"Assumes {CONTRACTS} contracts/order, {SLIPPAGE*100:.0f}c slippage, Kalshi taker fees, "
          f"every order fills.\n")
    print(f"{'Strategy':44s} {'Trades':>6s} {'Win%':>6s} {'AvgPx':>6s} {'c/contract':>11s} "
          f"{'95% range':>15s} {'Total $':>9s}  Verdict")
    for s in res:
        if not s["n"]:
            print(f"{s['name']:44s} {0:6d}"); continue
        print(f"{s['name']:44s} {s['n']:6d} {s['win']*100:5.1f}% {s['price']*100:5.1f}c "
              f"{s['per']:+10.2f}c  {s['lo']:+6.2f}..{s['hi']:+6.2f}c {s['pnl']:+9.2f}  {s['verdict']}")
    makers = [s for s in res if s.get("maker")]
    if makers:
        print("\nMaker orders (resting bids; fill = ask traded THROUGH the bid; no fee):")
        for s in makers:
            m = s["maker"]
            print(f"   {s['name']:44s} {m['placed']:5d} bids  {pct(m['fill_rate']):>6s} filled   "
                  f"filled won {pct(m['win_filled']):>6s}  vs unfilled {pct(m['win_unfilled']):>6s}"
                  + ("   <- adverse selection" if m['win_filled'] is not None and m['win_unfilled'] is not None
                     and m['win_filled'] < m['win_unfilled'] else ""))
    coins = sorted({c for s in res for c in s.get("by_coin", {})}, key=lambda c: list(COINS).index(c) if c in COINS else 99)
    if len(coins) > 1:
        print("\nBy coin (cents per contract, trades):")
        print(f"{'Strategy':44s} " + " ".join(f"{c:>13s}" for c in coins))
        for s in res:
            bc = s.get("by_coin", {})
            print(f"{s['name']:44s} " + " ".join(
                f"{bc[c]['per']:+7.2f}c {bc[c]['n']:>4d}" if c in bc else f"{'--':>13s}" for c in coins))
        print("(Coins move together, so don't treat 5 coins as 5x the evidence. A strategy that")
        print(" only works on one coin is more likely luck than one that works on most of them.)")
    if b:
        print(f"\nPrediction quality at 5 min left (Brier, lower=better, {b['n']} windows): "
              f"market {b['market']:.4f} vs model {b['model']:.4f}")
    print("\n'95% range' = where the true profit per contract probably lies. If it straddles 0,")
    print("the result is indistinguishable from luck. Only a range fully above 0 suggests an edge.")


def print_walk_forward(wf):
    if not wf:
        print("\nWalk-forward: not enough data (needs 60+ windows and a strategy with 30+ trades per half).")
        return
    d = datetime.fromtimestamp(wf["split_ts"]).strftime("%b %d %H:%M")
    print(f"\nWALK-FORWARD (older half vs newer half, split at {d}):")
    print(f"{'Strategy':44s} {'older c/ct':>11s} {'newer c/ct':>11s}")
    for o, n in zip(wf["old"], wf["new"]):
        mark = "  <- picked on older half" if o["name"] == wf["best"] else ""
        print(f"{o['name']:44s} {o['per']:+10.2f}c {n['per']:+10.2f}c{mark}")
    bn = wf["best_new"]
    print(f"\nPicked on older half: {wf['best']} ({wf['best_old']['per']:+.2f}c/contract).")
    print(f"On the newer half it made {bn['per']:+.2f}c/contract over {bn['n']} trades "
          f"(95% range {bn['lo']:+.2f} to {bn['hi']:+.2f}c) -> {bn['verdict']}")
    print("Only the newer-half number is an honest estimate; the older half is where it was chosen.")


def pct(v):
    return "" if v is None else f"{v*100:.1f}%"


def cents(v):
    return "" if v is None else f"{v*100:.1f}c"


def html_report(res, b, windows, days, wf=None, path="backtest_report.html"):
    rows = "".join(
        f"<tr><td>{s['name']}</td><td>{s['n']}</td>"
        f"<td>{pct(s['win'])}</td><td>{cents(s['price'])}</td>"
        f"<td class='{'g' if s['per']>0 else 'r'}'>{s['per']:+.2f}c</td>"
        f"<td>{s['lo']:+.2f} to {s['hi']:+.2f}c</td>"
        f"<td class='{'g' if s['pnl']>0 else 'r'}'>${s['pnl']:+,.2f}</td><td>${s['fees']:,.2f}</td>"
        f"<td class='v {'g' if 'REAL' in s['verdict'] else 'r' if 'LOSES' in s['verdict'] else ''}'>{s['verdict']}</td></tr>"
        for s in res)
    data = json.dumps([{"name": s["name"], "curve": s["curve"], "lo": s["lo"], "hi": s["hi"],
                        "per": s["per"], "n": s["n"]} for s in res])
    span = ""
    if windows:
        f = lambda t: datetime.fromtimestamp(t).strftime("%b %d %H:%M")
        span = f"{f(windows[0]['close_ts'])} to {f(windows[-1]['close_ts'])}"
    bt = (f"Market price: <b>{b['market']:.4f}</b> &nbsp; Model: <b>{b['model']:.4f}</b> "
          f"({b['n']} windows) - <span class='{'g' if b['model']<b['market'] else 'r'}'>"
          f"{'model predicts better' if b['model']<b['market'] else 'the market predicts better than the model'}</span>") if b else "n/a"
    if wf:
        bn = wf["best_new"]
        wrows = "".join(
            f"<tr><td>{o['name']}{' <b>(picked)</b>' if o['name'] == wf['best'] else ''}</td>"
            f"<td class='{'g' if o['per']>0 else 'r'}'>{o['per']:+.2f}c</td>"
            f"<td class='{'g' if n['per']>0 else 'r'}'>{n['per']:+.2f}c</td></tr>"
            for o, n in zip(wf["old"], wf["new"]))
        wf_html = (f"<p>Best on the <b>older half</b>: <b>{wf['best']}</b> ({wf['best_old']['per']:+.2f}c/contract). "
                   f"On the <b>newer half</b>, which it was never picked on: "
                   f"<b class='{'g' if bn['lo']>0 else 'r' if bn['hi']<0 else ''}'>{bn['per']:+.2f}c/contract</b> "
                   f"over {bn['n']} trades (95% range {bn['lo']:+.2f} to {bn['hi']:+.2f}c): {bn['verdict']}.</p>"
                   f"<table><tr><th>Strategy</th><th>Older half</th><th>Newer half</th></tr>{wrows}</table>")
    else:
        wf_html = "<p class='dim'>Not enough data for a walk-forward split (needs 60+ windows).</p>"
    mk = [s for s in res if s.get("maker")]
    mk_html = "".join(
        f"<tr><td>{s['name']}</td><td>{s['maker']['placed']}</td><td>{pct(s['maker']['fill_rate'])}</td>"
        f"<td>{pct(s['maker']['win_filled'])}</td><td>{pct(s['maker']['win_unfilled'])}</td>"
        f"<td class='v {'r' if s['maker']['win_filled'] is not None and s['maker']['win_unfilled'] is not None and s['maker']['win_filled'] < s['maker']['win_unfilled'] else 'g'}'>"
        f"{'adverse selection: fills lose more' if s['maker']['win_filled'] is not None and s['maker']['win_unfilled'] is not None and s['maker']['win_filled'] < s['maker']['win_unfilled'] else 'no adverse selection seen'}</td></tr>"
        for s in mk)
    bc_coins = sorted({c for s in res for c in s.get("by_coin", {})},
                      key=lambda c: list(COINS).index(c) if c in COINS else 99)
    bc_html = ("<table><tr><th>Strategy</th>" + "".join(f"<th>{c}</th>" for c in bc_coins) + "</tr>" +
               "".join("<tr><td>" + s["name"] + "</td>" + "".join(
                   (f"<td class='{'g' if s['by_coin'][c]['per'] > 0 else 'r'}'>{s['by_coin'][c]['per']:+.2f}c"
                    f"<br><span class='dim'>{s['by_coin'][c]['n']} trades</span></td>")
                   if c in s.get("by_coin", {}) else "<td>--</td>" for c in bc_coins) + "</tr>" for s in res)
               + "</table>") if len(bc_coins) > 1 else "<p class='dim'>Only one coin in this run.</p>"
    best = max(res, key=lambda s: s["per"] if s["n"] >= 30 else -1e9)
    any_edge = any("REAL" in s["verdict"] for s in res)
    headline = ("At least one strategy shows a statistically real edge in this sample. Re-run on a "
                "different period (--days) and paper-trade it live before believing it - test many "
                "strategies and one will look good by chance."
                if any_edge else
                "No strategy shows a reliable edge after fees in this sample. The best one "
                f"(<b>{best['name']}</b>, {best['per']:+.2f}c per contract) is within the range luck produces.")
    html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kalshi crypto 15m backtest</title><style>
:root{{--bg:#0b0f14;--card:#121821;--line:#1f2a37;--txt:#d6e2ee;--dim:#7d8fa3;--g:#2fd38a;--r:#ff5c6c}}
body{{margin:0;background:var(--bg);color:var(--txt);font:14px/1.5 ui-monospace,Consolas,monospace}}
.wrap{{max-width:1150px;margin:0 auto;padding:20px}}h1{{font-size:16px;letter-spacing:.08em}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin:14px 0}}
.k{{color:var(--dim);font-size:11px;text-transform:uppercase;letter-spacing:.08em;margin-bottom:8px}}
table{{width:100%;border-collapse:collapse;font-size:12px}}td,th{{padding:7px 8px;border-bottom:1px solid var(--line);text-align:right}}
th{{color:var(--dim);font-weight:normal}}td:first-child,th:first-child{{text-align:left}}.v{{text-align:left}}
.g{{color:var(--g)}}.r{{color:var(--r)}}.dim{{color:var(--dim)}}canvas{{width:100%;display:block}}
</style></head><body><div class="wrap">
<h1>KALSHI // CRYPTO 15-MIN // BACKTEST</h1>
<div class="dim">{len(windows)} settled windows, {span}. {CONTRACTS} contracts per order, {SLIPPAGE*100:.0f}c slippage,
Kalshi taker fees, assumes every order fills (real fills are worse).</div>
<div class="card"><div class="k">Bottom line</div>{headline}</div>
<div class="card"><div class="k">Profit per contract, with 95% range (green line = break-even)</div><canvas id="ci"></canvas>
<div class="dim">Each bar is where the true profit per contract probably lies. A bar crossing the line = could be luck.</div></div>
<div class="card"><div class="k">Results</div><table><tr><th>Strategy</th><th>Trades</th><th>Win %</th><th>Avg price</th>
<th>Per contract</th><th>95% range</th><th>Total</th><th>Fees</th><th class="v">Verdict</th></tr>{rows}</table></div>
<div class="card"><div class="k">By coin: profit per contract</div>{bc_html}
<div class="dim">Coins move together, so this isn't 5x the evidence. A strategy that works on most coins is more believable than one that works on just one.</div></div>
<div class="card"><div class="k">Walk-forward check: pick on older data, judge on newer data</div>{wf_html}</div>
<div class="card"><div class="k">Maker orders: how often resting bids fill, and whether fills are the bad ones</div>
<table><tr><th>Strategy</th><th>Bids</th><th>Filled</th><th>Filled won</th><th>Unfilled would have won</th><th class="v">Read</th></tr>{mk_html}</table>
<div class="dim">A bid counts as filled only if the ask later trades <i>through</i> it. If filled bids win less often than unfilled ones, the market is only giving you fills when you're wrong.</div></div>
<div class="card"><div class="k">Cumulative P&amp;L - baseline vs best 3 strategies</div><canvas id="eq" style="height:260px"></canvas><div id="leg" class="dim"></div></div>
<div class="card"><div class="k">Who predicts better at 5 min left? (Brier score, lower = better)</div>{bt}</div>
</div><script>
const D={data};const cols=['#7d8fa3','#4ea8ff','#f5c451','#c38bff'];
function cv(id,h){{const c=document.getElementById(id),d=window.devicePixelRatio||1,W=c.clientWidth;c.style.height=h+'px';
 c.width=W*d;c.height=h*d;const g=c.getContext('2d');g.scale(d,d);g.font='11px ui-monospace,Consolas,monospace';return [g,W,h]}}
(function(){{const S=D.filter(s=>s.n>0),[g,W,H]=cv('ci',S.length*26+30);const L=330,R=20;
 let lo=Math.min(...S.map(s=>s.lo),-1),hi=Math.max(...S.map(s=>s.hi),1);const X=v=>L+(v-lo)/(hi-lo)*(W-L-R);
 g.strokeStyle='#2fd38a';g.beginPath();g.moveTo(X(0),0);g.lineTo(X(0),H-18);g.stroke();
 g.fillStyle='#7d8fa3';[lo,0,hi].forEach(v=>g.fillText((v>0?'+':'')+v.toFixed(1)+'c',X(v)-14,H-4));
 S.forEach((s,i)=>{{const y=14+i*26;g.fillStyle='#d6e2ee';g.fillText(s.name.slice(0,44),4,y+4);
  const col=s.n<30?'#4b5a6b':s.lo>0?'#2fd38a':s.hi<0?'#ff5c6c':'#f5c451';g.strokeStyle=col;g.lineWidth=3;
  g.beginPath();g.moveTo(X(Math.max(s.lo,lo)),y);g.lineTo(X(Math.min(s.hi,hi)),y);g.stroke();
  g.fillStyle=col;g.beginPath();g.arc(X(s.per),y,4,0,7);g.fill();g.lineWidth=1}});}})();
(function(){{const base=D[0],rest=D.slice(1).filter(s=>s.n>=30).sort((a,b)=>b.per-a.per).slice(0,3),S=[base,...rest];
 const [g,W,H]=cv('eq',260),pts=S.flatMap(s=>s.curve);if(!pts.length)return;
 const x0=Math.min(...pts.map(p=>p[0])),x1=Math.max(...pts.map(p=>p[0]));let y0=Math.min(0,...pts.map(p=>p[1])),y1=Math.max(0,...pts.map(p=>p[1]));
 const L=60,R=10,T=8,B=20,X=x=>L+(x-x0)/(x1-x0||1)*(W-L-R),Y=y=>T+(1-(y-y0)/(y1-y0||1))*(H-T-B);
 g.strokeStyle='#1f2a37';g.fillStyle='#7d8fa3';for(let i=0;i<=4;i++){{const y=y0+(y1-y0)*i/4;g.beginPath();g.moveTo(L,Y(y));g.lineTo(W-R,Y(y));g.stroke();g.fillText('$'+Math.round(y),4,Y(y)+4)}}
 g.setLineDash([4,4]);g.strokeStyle='#2fd38a';g.beginPath();g.moveTo(L,Y(0));g.lineTo(W-R,Y(0));g.stroke();g.setLineDash([]);
 S.forEach((s,i)=>{{g.strokeStyle=cols[i];g.lineWidth=2;g.beginPath();s.curve.forEach((p,j)=>j?g.lineTo(X(p[0]),Y(p[1])):g.moveTo(X(p[0]),Y(p[1])));g.stroke()}});
 document.getElementById('leg').innerHTML=S.map((s,i)=>`<span style="color:${{cols[i]}}">&#9632; ${{s.name}}</span>`).join(' &nbsp; ');}})();
</script></body></html>"""
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(html)
    return path


# ------------------------------ main ----------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Backtest Kalshi crypto 15-min strategies")
    ap.add_argument("--days", type=int, default=14, help="how many days back to test (default 14)")
    ap.add_argument("--coins", default=",".join(COINS),
                    help=f"comma-separated coins to test (default {','.join(COINS)})")
    ap.add_argument("--offline", action="store_true", help="use cached data only, no downloads")
    ap.add_argument("--no-open", action="store_true", help="don't open the report in a browser")
    a = ap.parse_args()
    coins = [c.strip().upper() for c in a.coins.split(",") if c.strip().upper() in COINS]
    if not coins:
        print(f"No known coins in --coins. Choose from {', '.join(COINS)}."); return
    start = time.time() - a.days * 86400
    if not a.offline:
        start = download(a.days, coins)
    windows = load_windows(start, coins)
    if not windows:
        print("No settled windows with price data found. Check your internet connection, "
              "or paste the output above to Claude.")
        return
    res = run(windows)
    b = brier(windows)
    wf = walk_forward(windows)
    print_report(res, b, windows, a.days)
    print_walk_forward(wf)
    path = html_report(res, b, windows, a.days, wf)
    print(f"\nReport saved: {os.path.abspath(path)}")
    if not a.no_open:
        webbrowser.open("file://" + os.path.abspath(path))


if __name__ == "__main__":
    main()

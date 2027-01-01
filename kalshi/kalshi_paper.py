#!/usr/bin/env python3
"""
Kalshi crypto 15-minute paper trader
====================================
Records Kalshi's "up or down in 15 min" markets for BTC, ETH, XRP, SOL and DOGE
(series KXBTC15M, KXETH15M, ...) plus each coin's live price, and PAPER-trades
three strategies on every coin so you can see whether there is any real edge
after fees. Five coins = about 5x the trades per day (coins move together, so
it's less than 5x the independent evidence).  NO REAL MONEY. No Kalshi account or API key needed.

  * fav1m    - with about 1 minute left in each 15-minute window, buys whichever
               side the market favors (the pricier one). In the Dec 2026
               backtest this was the only strategy that didn't lose money
               (+0.15c/contract over 340 trades - too small to call real yet).
  * fav1m_maker - same idea, but as a RESTING limit order ("maker"): with
               1-2 minutes left it bids 1c under the favorite's ask and only
               counts as filled if the market later trades THROUGH that price.
               Maker fills pay no fee on this series. It also tracks whether
               filled orders win less often than unfilled ones (adverse
               selection), which is what sank this idea in other people's tests.
  * coinflip - picks Yes or No at random once per market.  This is the
               "do nothing smart" baseline.  If "fav1m" can't beat it, there's
               no edge.

Run:   python kalshi_paper.py
Open:  http://localhost:8765
Stop:  Ctrl+C   (data is kept in kalshi_paper.db; re-running resumes)

Only needs Python 3.9+ - no installs.
"""

import json, math, random, sqlite3, threading, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ----------------------------- settings ------------------------------------
POLL_SECONDS    = 5        # how often to record a snapshot
CONTRACTS       = 10       # paper contracts per trade (each pays $1 if right)
EDGE            = 0.05     # model must beat ask+fee by 5 cents to trade
TRADE_WINDOW    = (90, 600)  # coin flip trades with 1.5 to 10 minutes left
FAV_WINDOW      = (40, 75)   # fav1m buys the favorite with ~1 minute left
MAKER_WINDOW    = (60, 120)  # fav1m_maker places its resting bid with 1-2 minutes left
MAKER_IMPROVE   = 0.01       # bid this far under the ask (never below the best bid)
START_BANKROLL  = 500.0    # pretend starting balance for the equity curve
FEE_RATE        = 0.07     # Kalshi taker fee: ceil(0.07 * C * P * (1-P))
PORT            = 8765
DB_FILE         = "kalshi_paper.db"
# Kalshi 15-minute up/down series, and where to read each coin's spot price.
# Comment out a line to stop trading that coin.
COINS = {
    "BTC":  {"series": "KXBTC15M",  "coinbase": "BTC-USD",  "kraken": "XBTUSD", "bitstamp": "btcusd"},
    "ETH":  {"series": "KXETH15M",  "coinbase": "ETH-USD",  "kraken": "ETHUSD", "bitstamp": "ethusd"},
    "XRP":  {"series": "KXXRP15M",  "coinbase": "XRP-USD",  "kraken": "XRPUSD", "bitstamp": "xrpusd"},
    "SOL":  {"series": "KXSOL15M",  "coinbase": "SOL-USD",  "kraken": "SOLUSD", "bitstamp": "solusd"},
    "DOGE": {"series": "KXDOGE15M", "coinbase": "DOGE-USD", "kraken": "XDGUSD", "bitstamp": "dogeusd"},
}
SERIES_TO_COIN = {c["series"]: k for k, c in COINS.items()}
SERIES          = "KXBTC15M"   # the coin shown in the dashboard's live header
KALSHI          = "https://api.elections.kalshi.com/trade-api/v2"
# ---------------------------------------------------------------------------

lock = threading.Lock()
db = sqlite3.connect(DB_FILE, check_same_thread=False)
db.executescript("""
CREATE TABLE IF NOT EXISTS snapshots(ts REAL, ticker TEXT, secs_left REAL,
  btc REAL, feeds INT, strike REAL, yes_bid REAL, yes_ask REAL,
  no_bid REAL, no_ask REAL, model_p REAL);
CREATE TABLE IF NOT EXISTS markets(ticker TEXT PRIMARY KEY, close_ts REAL,
  strike REAL, result TEXT, mkt_p5 REAL, model_p5 REAL);
CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY, strategy TEXT,
  ticker TEXT, side TEXT, contracts INT, price REAL, fee REAL, opened_ts REAL,
  model_p REAL, btc REAL, strike REAL, close_ts REAL, result TEXT,
  pnl REAL, settled_ts REAL);
CREATE TABLE IF NOT EXISTS maker_orders(ticker TEXT PRIMARY KEY, side TEXT,
  limit_px REAL, placed_ts REAL, close_ts REAL, filled_ts REAL, result TEXT);
CREATE INDEX IF NOT EXISTS snap_ts ON snapshots(ts);
""")
db.commit()


def get_json(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": "kalshi-paper/1.0",
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def iso_to_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def kalshi_fee(contracts, price):
    return math.ceil(FEE_RATE * contracts * price * (1 - price) * 100 - 1e-9) / 100


# --------------------------- spot price feeds ------------------------------
def spot_price(coin):
    c = COINS[coin]
    feeds = [
        (f"https://api.exchange.coinbase.com/products/{c['coinbase']}/ticker", lambda j: j["price"]),
        (f"https://api.kraken.com/0/public/Ticker?pair={c['kraken']}",
         lambda j: list(j["result"].values())[0]["c"][0]),
        (f"https://www.bitstamp.net/api/v2/ticker/{c['bitstamp']}/", lambda j: j["last"]),
    ]
    prices = []
    for url, pick in feeds:
        try:
            prices.append(float(pick(get_json(url, timeout=4))))
        except Exception:
            pass
    if not prices:
        return None, 0
    prices.sort()
    return prices[len(prices) // 2], len(prices)   # median of what answered


def coin_of(ticker):
    return SERIES_TO_COIN.get(ticker.split("-")[0], ticker.split("-")[0])


# ------------------------------ Kalshi -------------------------------------
def dollars(m, name):
    """Kalshi now sends prices as dollar strings (yes_ask_dollars); fall back to
    the older cent fields just in case."""
    v = m.get(f"{name}_dollars")
    if v not in (None, ""):
        return float(v)
    v = m.get(name)
    return float(v) / 100 if v not in (None, "") else None


def current_market(series=SERIES):
    j = get_json(f"{KALSHI}/markets?series_ticker={series}&status=open&limit=20")
    now = time.time()
    live = [m for m in j.get("markets", []) if iso_to_ts(m["close_time"]) > now]
    if not live:
        return None
    m = min(live, key=lambda m: iso_to_ts(m["close_time"]))
    strike = m.get("floor_strike")
    if strike in (None, ""):
        strike = m.get("functional_strike") or m.get("cap_strike")
    return {
        "ticker": m["ticker"],
        "close_ts": iso_to_ts(m["close_time"]),
        "strike": float(strike) if strike not in (None, "") else None,
        "yes_bid": dollars(m, "yes_bid"), "yes_ask": dollars(m, "yes_ask"),
        "no_bid": dollars(m, "no_bid"), "no_ask": dollars(m, "no_ask"),
    }


def market_result(ticker):
    m = get_json(f"{KALSHI}/markets/{ticker}").get("market", {})
    r = (m.get("result") or "").lower()
    return r if r in ("yes", "no") else None


# ------------------------------- model -------------------------------------
def norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def vol_per_sec(series=SERIES):
    """Realized volatility of this coin from the last 30 min of our own snapshots."""
    rows = db.execute("SELECT ts, btc FROM snapshots WHERE ts > ? AND btc IS NOT NULL "
                      "AND ticker LIKE ? ORDER BY ts", (time.time() - 1800, series + "-%")).fetchall()
    ss = dt = 0.0
    for (t0, p0), (t1, p1) in zip(rows, rows[1:]):
        if 0 < t1 - t0 < 60 and p0 and p1:
            ss += math.log(p1 / p0) ** 2
            dt += t1 - t0
    if dt < 300:              # not enough history yet -> sensible default
        return 0.5 / math.sqrt(365 * 24 * 3600)   # ~50% annualized
    return max(math.sqrt(ss / dt), 0.2 / math.sqrt(365 * 24 * 3600))


def model_prob_yes(btc, strike, secs_left, series=SERIES):
    """P(final 60s average >= strike). Averaging the last minute removes about
    2/3 of that minute's variance, so effective time is (T - 40s)."""
    if not (btc and strike) or secs_left <= 0:
        return None
    t_eff = max(secs_left - 40, 1)
    sigma = vol_per_sec(series) * math.sqrt(t_eff)
    return norm_cdf(math.log(btc / strike) / sigma)


# ------------------------------ trading ------------------------------------
def has_trade(strategy, ticker):
    return db.execute("SELECT 1 FROM trades WHERE strategy=? AND ticker=?",
                      (strategy, ticker)).fetchone() is not None


def open_trade(strategy, mk, side, price, p, btc):
    fee = kalshi_fee(CONTRACTS, price)
    db.execute("INSERT INTO trades(strategy,ticker,side,contracts,price,fee,opened_ts,"
               "model_p,btc,strike,close_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
               (strategy, mk["ticker"], side, CONTRACTS, price, fee, time.time(),
                p, btc, mk["strike"], mk["close_ts"]))
    print(f"   >> PAPER {strategy:8s} BUY {CONTRACTS} {side.upper():3s} @ "
          f"{price*100:.0f}c  fee ${fee:.2f}  model={p if p is None else round(p,3)}")


def maybe_trade(mk, btc, p, secs_left):
    if mk["strike"] is None:
        return
    ya, na = mk["yes_ask"], mk["no_ask"]
    ok = lambda a: a is not None and 0.03 <= a <= 0.97

    # fav1m: buy the market favorite with about a minute left
    lo, hi = FAV_WINDOW
    if lo <= secs_left <= hi and ok(ya) and ok(na) and not has_trade("fav1m", mk["ticker"]):
        side = "yes" if ya >= na else "no"
        open_trade("fav1m", mk, side, ya if side == "yes" else na, p, btc)

    # fav1m_maker: rest a bid for the favorite 1c under its ask
    lo, hi = MAKER_WINDOW
    if lo <= secs_left <= hi and ok(ya) and ok(na) and mk["yes_bid"] is not None \
            and mk["no_bid"] is not None and not db.execute(
            "SELECT 1 FROM maker_orders WHERE ticker=?", (mk["ticker"],)).fetchone():
        side = "yes" if ya >= na else "no"
        ask, bid = (ya, mk["yes_bid"]) if side == "yes" else (na, mk["no_bid"])
        limit = round(max(bid, ask - MAKER_IMPROVE), 2)
        db.execute("INSERT INTO maker_orders(ticker,side,limit_px,placed_ts,close_ts) "
                   "VALUES(?,?,?,?,?)", (mk["ticker"], side, limit, time.time(), mk["close_ts"]))
        print(f"   .. PAPER fav1m_maker RESTS bid {CONTRACTS} {side.upper()} @ {limit*100:.0f}c "
              f"(ask {ask*100:.0f}c)")

    # coin-flip baseline (one per market, first chance it gets)
    lo, hi = TRADE_WINDOW
    if lo <= secs_left <= hi and ok(ya) and ok(na) and not has_trade("coinflip", mk["ticker"]):
        side = random.choice(["yes", "no"])
        open_trade("coinflip", mk, side, ya if side == "yes" else na, p, btc)


def check_maker_fills(mk, p, btc):
    """A resting bid only fills once someone sells THROUGH it: the ask for our
    side drops below our limit. Touching the price isn't enough (we'd be in a
    queue behind other bids). Fills pay no fee on this series."""
    if time.time() >= mk["close_ts"]:
        return
    o = db.execute("SELECT side, limit_px FROM maker_orders WHERE ticker=? AND filled_ts IS NULL",
                   (mk["ticker"],)).fetchone()
    if not o:
        return
    side, limit = o
    ask = mk["yes_ask"] if side == "yes" else mk["no_ask"]
    if ask is not None and ask < limit - 1e-9:
        db.execute("UPDATE maker_orders SET filled_ts=? WHERE ticker=?", (time.time(), mk["ticker"]))
        db.execute("INSERT INTO trades(strategy,ticker,side,contracts,price,fee,opened_ts,"
                   "model_p,btc,strike,close_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   ("fav1m_maker", mk["ticker"], side, CONTRACTS, limit, 0.0, time.time(),
                    p, btc, mk["strike"], mk["close_ts"]))
        print(f"   >> PAPER fav1m_maker FILLED {CONTRACTS} {side.upper()} @ {limit*100:.0f}c  "
              f"(ask traded through to {ask*100:.0f}c)  fee $0.00")


def settle():
    now = time.time()
    pending = db.execute("SELECT ticker FROM markets WHERE result IS NULL AND close_ts < ?",
                         (now - 20,)).fetchall()
    for (ticker,) in pending[:5]:
        try:
            res = market_result(ticker)
        except Exception:
            continue
        if not res:
            continue
        db.execute("UPDATE markets SET result=? WHERE ticker=?", (res, ticker))
        db.execute("UPDATE maker_orders SET result=? WHERE ticker=?", (res, ticker))
        for tid, side, c, price, fee in db.execute(
                "SELECT id,side,contracts,price,fee FROM trades WHERE ticker=? "
                "AND result IS NULL", (ticker,)).fetchall():
            pnl = (c if side == res else 0) - c * price - fee
            db.execute("UPDATE trades SET result=?, pnl=?, settled_ts=? WHERE id=?",
                       (res, round(pnl, 2), now, tid))
            print(f"   == settled {ticker} -> {res.upper()}  trade #{tid} "
                  f"{side.upper()} pnl ${pnl:+.2f}")


# ------------------------------- loop --------------------------------------
def fetch_coin(coin):
    """Network part for one coin (runs in parallel): spot price + current market."""
    try:
        spot, n = spot_price(coin)
        mk = current_market(COINS[coin]["series"])
        return coin, spot, n, mk, None
    except Exception as e:
        return coin, None, 0, None, e


def record_once():
    with ThreadPoolExecutor(max_workers=len(COINS)) as ex:
        results = list(ex.map(fetch_coin, COINS))
    lines = []
    with lock:
        for coin, spot, n, mk, err in results:
            if err or not mk:
                lines.append(f"{coin}: {'error ' + str(err)[:40] if err else 'no open market'}")
                continue
            secs_left = mk["close_ts"] - time.time()
            p = model_prob_yes(spot, mk["strike"], secs_left, COINS[coin]["series"])
            db.execute("INSERT INTO snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (time.time(), mk["ticker"], secs_left, spot, n, mk["strike"],
                        mk["yes_bid"], mk["yes_ask"], mk["no_bid"], mk["no_ask"], p))
            db.execute("INSERT OR IGNORE INTO markets(ticker,close_ts,strike) VALUES(?,?,?)",
                       (mk["ticker"], mk["close_ts"], mk["strike"]))
            if mk["strike"] is not None:
                db.execute("UPDATE markets SET strike=? WHERE ticker=?", (mk["strike"], mk["ticker"]))
            if 290 <= secs_left <= 310 and p is not None and mk["yes_bid"] and mk["yes_ask"]:
                db.execute("UPDATE markets SET mkt_p5=?, model_p5=? WHERE ticker=? AND mkt_p5 IS NULL",
                           ((mk["yes_bid"] + mk["yes_ask"]) / 2, p, mk["ticker"]))
            check_maker_fills(mk, p, spot)
            maybe_trade(mk, spot, p, secs_left)
            f = lambda v: "--" if v is None else f"{v*100:.0f}c"
            lines.append(f"{coin} {f(mk['yes_bid'])}/{f(mk['yes_ask'])}")
            left = secs_left
        settle()
        db.commit()
    print(f"{time.strftime('%H:%M:%S')}  " + " | ".join(lines) +
          (f" | {left/60:.1f}m left" if 'left' in locals() else ""))


def loop():
    while True:
        try:
            record_once()
        except Exception as e:
            print(f"{time.strftime('%H:%M:%S')}  error: {e}")
        time.sleep(POLL_SECONDS)


# ----------------------------- dashboard -----------------------------------
def state():
    with lock:
        last = db.execute("SELECT * FROM snapshots WHERE ticker LIKE ? ORDER BY ts DESC LIMIT 1",
                          (SERIES + "-%",)).fetchone()
        cols = [d[0] for d in db.execute("SELECT * FROM snapshots LIMIT 0").description]
        live = dict(zip(cols, last)) if last else None
        btc_series = db.execute("SELECT ts, btc FROM snapshots WHERE ts > ? AND btc IS NOT NULL "
                                "AND ticker LIKE ? ORDER BY ts", (time.time() - 3600, SERIES + "-%")).fetchall()
        tcols = [d[0] for d in db.execute("SELECT * FROM trades LIMIT 0").description]
        trades = [dict(zip(tcols, r)) for r in
                  db.execute("SELECT * FROM trades ORDER BY opened_ts").fetchall()]
        mk = db.execute("SELECT result, mkt_p5, model_p5 FROM markets WHERE result IS NOT NULL "
                        "AND mkt_p5 IS NOT NULL").fetchall()
        first = db.execute("SELECT MIN(ts) FROM snapshots").fetchone()[0]
        n_snap = db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
        n_mk = db.execute("SELECT COUNT(*) FROM markets WHERE result IS NOT NULL").fetchone()[0]
        mo = db.execute("SELECT side, filled_ts, result FROM maker_orders WHERE result IS NOT NULL").fetchall()

    stats = {}
    for s in ("fav1m", "fav1m_maker", "coinflip"):
        tr = [t for t in trades if t["strategy"] == s]
        done = [t for t in tr if t["pnl"] is not None]
        wins = sum(1 for t in done if t["side"] == t["result"])
        eq, curve = START_BANKROLL, []
        for t in sorted(done, key=lambda t: t["settled_ts"]):
            eq += t["pnl"]
            curve.append([t["settled_ts"], round(eq, 2)])
        per = [t["pnl"] / t["contracts"] * 100 for t in done]     # cents per contract
        ci = None
        if len(per) > 1:
            m = sum(per) / len(per)
            sd = math.sqrt(sum((x - m) ** 2 for x in per) / (len(per) - 1))
            h = 1.96 * sd / math.sqrt(len(per))
            ci = {"mean": m, "lo": m - h, "hi": m + h,
                  "verdict": ("too few trades" if len(per) < 30 else
                              "REAL EDGE (so far)" if m - h > 0 else
                              "LOSES MONEY" if m + h < 0 else "can't tell - could be luck")}
        stats[s] = {"ci": ci, "trades": len(tr), "settled": len(done), "open": len(tr) - len(done),
                    "wins": wins, "win_rate": wins / len(done) if done else None,
                    "pnl": round(sum(t["pnl"] for t in done), 2),
                    "fees": round(sum(t["fee"] for t in tr), 2),
                    "staked": round(sum(t["contracts"] * t["price"] for t in tr), 2),
                    "curve": curve}
    # maker fill quality: do filled orders win less often than unfilled ones?
    filled = [r for r in mo if r[1] is not None]
    unfilled = [r for r in mo if r[1] is None]
    wr = lambda rows: (sum(1 for sd, _, res in rows if sd == res) / len(rows)) if rows else None
    stats["fav1m_maker"]["maker"] = {"placed": len(mo), "filled": len(filled),
                                     "fill_rate": len(filled) / len(mo) if mo else None,
                                     "win_filled": wr(filled), "win_unfilled": wr(unfilled)}
    # per-coin breakdown of settled trades
    by_coin = {}
    for t in trades:
        if t["pnl"] is None: continue
        d = by_coin.setdefault(t["strategy"], {}).setdefault(coin_of(t["ticker"]), {"n": 0, "pnl": 0.0, "wins": 0})
        d["n"] += 1; d["pnl"] = round(d["pnl"] + t["pnl"], 2); d["wins"] += t["side"] == t["result"]
    brier = None
    if mk:
        y = lambda r: 1.0 if r == "yes" else 0.0
        brier = {"n": len(mk),
                 "market": sum((p - y(r)) ** 2 for r, p, _ in mk) / len(mk),
                 "model": sum((q - y(r)) ** 2 for r, _, q in mk) / len(mk)}
    return {"now": time.time(), "live": live, "btc": btc_series, "stats": stats,
            "trades": trades[-40:][::-1], "brier": brier, "by_coin": by_coin, "coins": list(COINS), "since": first,
            "n_snap": n_snap, "n_markets": n_mk,
            "settings": {"contracts": CONTRACTS, "edge": EDGE, "bankroll": START_BANKROLL}}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/api/state"):
            body, ctype = json.dumps(state()).encode(), "application/json"
        else:
            body, ctype = DASHBOARD.encode(), "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


DASHBOARD = r"""<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kalshi crypto 15m - Paper Trader</title>
<style>
:root{--bg:#0b0f14;--card:#121821;--line:#1f2a37;--txt:#d6e2ee;--dim:#7d8fa3;
--g:#2fd38a;--r:#ff5c6c;--b:#4ea8ff;--y:#f5c451}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);
font:14px/1.4 ui-monospace,SFMono-Regular,Consolas,monospace}
header{padding:14px 20px;border-bottom:1px solid var(--line);display:flex;
justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px}
h1{font-size:15px;margin:0;letter-spacing:.08em}.tag{color:var(--y);font-size:12px}
main{padding:16px 20px;display:grid;gap:14px;grid-template-columns:repeat(12,1fr)}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px}
.k{color:var(--dim);font-size:11px;text-transform:uppercase;letter-spacing:.08em}
.v{font-size:22px;margin-top:4px}.s{color:var(--dim);font-size:12px;margin-top:2px}
.g{color:var(--g)}.r{color:var(--r)}.c3{grid-column:span 3}.c4{grid-column:span 4}
.c6{grid-column:span 6}.c8{grid-column:span 8}.c12{grid-column:span 12}
@media(max-width:900px){.c3,.c4,.c6,.c8{grid-column:span 12}}
table{width:100%;border-collapse:collapse;font-size:12px}
td,th{padding:6px 8px;border-bottom:1px solid var(--line);text-align:right}
th{color:var(--dim);font-weight:normal}td:first-child,th:first-child{text-align:left}
.bar{height:8px;background:var(--line);border-radius:4px;overflow:hidden;margin-top:8px}
.bar>div{height:100%;background:var(--b)}
.verdict{font-size:13px;line-height:1.6}
</style></head><body>
<header><h1>KALSHI // CRYPTO 15-MIN // PAPER TRADER</h1>
<span class="tag">PAPER ONLY - NO REAL MONEY</span><span id="since" class="s"></span></header>
<main>
 <div class="card c3"><div class="k">BTC (median of feeds) - header shows BTC; all coins trade</div><div class="v" id="btc">--</div><div class="s" id="feeds"></div></div>
 <div class="card c3"><div class="k">Target / market</div><div class="v" id="strike">--</div><div class="s" id="ticker"></div></div>
 <div class="card c3"><div class="k">Yes bid / ask - model</div><div class="v" id="yes">--</div><div class="s" id="model"></div></div>
 <div class="card c3"><div class="k">Time left</div><div class="v" id="left">--</div><div class="bar"><div id="leftbar" style="width:0"></div></div></div>

 <div class="card c8"><div class="k">BTC price - last hour (dashed = current target)</div><canvas id="px" style="width:100%;height:220px"></canvas></div>
 <div class="card c4"><div class="k">Verdict so far</div><div class="verdict" id="verdict" style="margin-top:8px">Collecting data...</div></div>

 <div class="card c4" id="st-fav1m"></div>
 <div class="card c4" id="st-fav1m_maker"></div>
 <div class="card c4" id="st-coinflip"></div>

 <div class="card c12"><div class="k">By coin: settled trades, win rate and P&amp;L per strategy</div>
 <table id="bycoin"><thead></thead><tbody></tbody></table></div>

 <div class="card c8"><div class="k">Paper bankroll (settled trades)</div><canvas id="eq" style="width:100%;height:220px"></canvas><div class="s"><span style="color:#4ea8ff">&#9632; 1-min favorite</span> &nbsp; <span style="color:#2fd38a">&#9632; maker</span> &nbsp; <span style="color:#ff5c6c">&#9632; coin flip</span> &nbsp; <span style="color:#7d8fa3">- - starting bankroll</span></div></div>
 <div class="card c4"><div class="k">Who predicts better? (at 5 min left)</div><div id="brier" style="margin-top:8px" class="verdict">Needs a few settled markets.</div></div>

 <div class="card c12"><div class="k">Recent paper trades</div>
 <table id="tr"><thead><tr><th>Opened</th><th>Strategy</th><th>Market</th><th>Side</th><th>Price</th><th>Fee</th><th>Model</th><th>Result</th><th>P&amp;L</th></tr></thead><tbody></tbody></table></div>
</main>
<script>
const $=id=>document.getElementById(id), usd=v=>(v<0?'-':'')+'$'+Math.abs(v).toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2});
const c=v=>v==null?'--':Math.round(v*100)+'c', pct=v=>v==null?'--':(v*100).toFixed(1)+'%';
const t=ts=>new Date(ts*1000).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'});
function draw(cv,series,hlines,fmtX,fmtY){
 const dpr=window.devicePixelRatio||1,W=cv.clientWidth,H=cv.clientHeight;
 cv.width=W*dpr;cv.height=H*dpr;const g=cv.getContext('2d');g.scale(dpr,dpr);g.clearRect(0,0,W,H);
 const pts=series.flatMap(s=>s.data);if(!pts.length){g.fillStyle='#7d8fa3';g.fillText('waiting for data...',10,20);return}
 let x0=Math.min(...pts.map(p=>p[0])),x1=Math.max(...pts.map(p=>p[0]));
 let ys=pts.map(p=>p[1]).concat(hlines.map(h=>h.y).filter(v=>v!=null));
 let y0=Math.min(...ys),y1=Math.max(...ys);if(y1==y0){y0-=1;y1+=1}const pad=(y1-y0)*.08;y0-=pad;y1+=pad;if(x1==x0)x1=x0+1;
 const L=70,R=10,T=8,B=22,X=x=>L+(x-x0)/(x1-x0)*(W-L-R),Y=y=>T+(1-(y-y0)/(y1-y0))*(H-T-B);
 g.font='11px ui-monospace,Consolas,monospace';g.strokeStyle='#1f2a37';g.fillStyle='#7d8fa3';g.lineWidth=1;
 for(let i=0;i<=4;i++){const y=y0+(y1-y0)*i/4;g.beginPath();g.moveTo(L,Y(y));g.lineTo(W-R,Y(y));g.stroke();g.fillText(fmtY(y),4,Y(y)+4)}
 for(let i=0;i<=4;i++){const x=x0+(x1-x0)*i/4;g.fillText(fmtX(x),Math.min(X(x)-18,W-50),H-6)}
 hlines.forEach(h=>{if(h.y==null)return;g.setLineDash([5,4]);g.strokeStyle=h.color;g.beginPath();g.moveTo(L,Y(h.y));g.lineTo(W-R,Y(h.y));g.stroke();g.setLineDash([])});
 series.forEach(s=>{if(!s.data.length)return;g.strokeStyle=s.color;g.lineWidth=2;g.beginPath();
  s.data.forEach((p,i)=>i?g.lineTo(X(p[0]),Y(p[1])):g.moveTo(X(p[0]),Y(p[1])));g.stroke();
  if(s.data.length==1){g.fillStyle=s.color;g.fillRect(X(s.data[0][0])-2,Y(s.data[0][1])-2,4,4)}});
}
const k$=v=>'$'+Math.round(v).toLocaleString();
function stat(name,label,s,bank){
 const cls=s.pnl>=0?'g':'r';
 return `<div class="k">${label}</div>
 <div class="v ${cls}">${usd(s.pnl)}</div>
 <div class="s">${s.settled} settled - ${s.open} open - win rate ${pct(s.win_rate)} - fees paid ${usd(s.fees)} - staked ${usd(s.staked)}</div>
 <div class="s">bankroll ${usd(bank+s.pnl)} (started ${usd(bank)})</div>${luck(s.ci)}`;}
function luck(ci){
 if(!ci) return '<div class="s" style="margin-top:10px">Real or luck? needs settled trades.</div>';
 const lo=Math.min(ci.lo,-20),hi=Math.max(ci.hi,20),X=v=>((v-lo)/(hi-lo)*100).toFixed(1)+'%';
 const col=ci.verdict.startsWith('too')?'#7d8fa3':ci.lo>0?'#2fd38a':ci.hi<0?'#ff5c6c':'#f5c451';
 return `<div class="k" style="margin-top:12px">Real or luck? profit per contract, 95% range</div>
 <div style="position:relative;height:18px;margin:6px 0">
  <div style="position:absolute;left:${X(0)};top:0;bottom:0;width:1px;background:#2fd38a"></div>
  <div style="position:absolute;left:${X(ci.lo)};width:calc(${X(ci.hi)} - ${X(ci.lo)});top:7px;height:4px;background:${col};border-radius:2px"></div>
  <div style="position:absolute;left:calc(${X(ci.mean)} - 5px);top:4px;width:10px;height:10px;border-radius:5px;background:${col}"></div></div>
 <div class="s">${ci.mean>=0?'+':''}${ci.mean.toFixed(2)}c per contract (range ${ci.lo.toFixed(1)} to ${ci.hi.toFixed(1)}c) - <b style="color:${col}">${ci.verdict}</b></div>`;}

async function tick_(){
 let d; try{d=await (await fetch('/api/state')).json()}catch(e){return}
 const L=d.live;
 if(L){
  $('btc').textContent=L.btc?usd(L.btc):'--'; $('feeds').textContent=(L.feeds||0)+'/3 feeds answering';
  $('strike').textContent=L.strike?usd(L.strike):'not set yet'; $('ticker').textContent=L.ticker;
  $('yes').textContent=c(L.yes_bid)+' / '+c(L.yes_ask);
  $('model').textContent='model says '+pct(L.model_p)+' chance of YES';
  const left=Math.max(0,L.secs_left-(d.now-L.ts));
  $('left').textContent=Math.floor(left/60)+'m '+String(Math.floor(left%60)).padStart(2,'0')+'s';
  $('leftbar').style.width=Math.max(0,Math.min(100,100-left/9))+'%';
  if(d.now-L.ts>60){$('left').textContent='recorder idle';}
 }
 $('since').textContent=d.since?`recording since ${new Date(d.since*1000).toLocaleString()} - ${d.n_snap} snapshots - ${d.n_markets} markets settled`:'';
 draw($('px'),[{data:d.btc,color:'#2fd38a'}],[{y:L&&L.strike,color:'#f5c451'}],t,k$);
 const b=d.settings.bankroll;
 $('st-fav1m').innerHTML=stat('fav1m','1-MIN FAVORITE (pays the ask + fee)',d.stats.fav1m,b);
 const M=d.stats.fav1m_maker, mk=M.maker||{};
 $('st-fav1m_maker').innerHTML=stat('fav1m_maker','MAKER FAVORITE (resting bid, no fee)',M,b)+
  `<div class="s" style="margin-top:8px">Bids placed ${mk.placed||0} - filled ${pct(mk.fill_rate)}<br>Filled bids won ${pct(mk.win_filled)} vs unfilled would have won ${pct(mk.win_unfilled)}${(mk.win_filled!=null&&mk.win_unfilled!=null&&mk.win_filled<mk.win_unfilled)?' <b style="color:#ff5c6c">(adverse selection)</b>':''}</div>`;
 $('st-coinflip').innerHTML=stat('coinflip','Baseline: COIN FLIP (random side, every market)',d.stats.coinflip,b);
 draw($('eq'),[{data:d.stats.fav1m.curve,color:'#4ea8ff'},{data:d.stats.fav1m_maker.curve,color:'#2fd38a'},{data:d.stats.coinflip.curve,color:'#ff5c6c'}],[{y:b,color:'#7d8fa3'}],t,k$);
 if(d.brier){const B=d.brier, better=B.model<B.market;
  $('brier').innerHTML=`Brier score over ${B.n} markets (lower = better):<br>Market price: <b>${B.market.toFixed(4)}</b><br>Model: <b>${B.model.toFixed(4)}</b><br><span class="${better?'g':'r'}">${better?'Model is ahead of the market so far.':'The market is a better predictor than the model.'}</span>`;}
 const m=d.stats.fav1m,f=d.stats.coinflip;
 let v='';
 if(m.settled<30) v=`Only ${m.settled} favorite trades settled. You need <b>at least 100</b> before the result means much - short runs are mostly luck.`;
 else v=`1-min favorite: ${usd(m.pnl)} over ${m.settled} trades (${pct(m.win_rate)} wins). Coin flip: ${usd(f.pnl)}. `+(m.pnl>0&&m.pnl>f.pnl?'<span class="g">Positive so far - keep running it for weeks before trusting it.</span>':'<span class="r">No edge shown. Real money would most likely do the same or worse (slippage, partial fills).</span>');
 v+=`<br><br>Fees so far: ${usd(m.fees+f.fees)} - this is the hurdle every strategy has to clear.`;
 $('verdict').innerHTML=v;
 {const C=d.coins||[],S=[['fav1m','1-min favorite'],['fav1m_maker','Maker favorite'],['coinflip','Coin flip']];
  $('bycoin').querySelector('thead').innerHTML='<tr><th>Strategy</th>'+C.map(c=>`<th>${c}</th>`).join('')+'<th>All</th></tr>';
  $('bycoin').querySelector('tbody').innerHTML=S.map(([k,l])=>{const row=(d.by_coin||{})[k]||{};let N=0,P=0;
   const cells=C.map(c=>{const x=row[c];if(!x)return '<td>--</td>';N+=x.n;P+=x.pnl;
    return `<td class="${x.pnl>=0?'g':'r'}">${usd(x.pnl)}<br><span class="s">${x.n} trades - ${Math.round(100*x.wins/x.n)}% won</span></td>`}).join('');
   return `<tr><td>${l}</td>${cells}<td class="${P>=0?'g':'r'}">${N?usd(P):'--'}<br><span class="s">${N} trades</span></td></tr>`}).join('');}
 $('tr').querySelector('tbody').innerHTML=d.trades.map(x=>`<tr><td>${t(x.opened_ts)}</td><td>${x.strategy}</td><td>${x.ticker}</td><td>${x.side.toUpperCase()}</td><td>${c(x.price)}</td><td>${usd(x.fee)}</td><td>${pct(x.model_p)}</td><td>${x.result?x.result.toUpperCase():'open'}</td><td class="${x.pnl==null?'':x.pnl>=0?'g':'r'}">${x.pnl==null?'--':usd(x.pnl)}</td></tr>`).join('');
}
tick_(); setInterval(tick_,3000);
</script></body></html>"""


if __name__ == "__main__":
    print(f"Kalshi 15-min paper trader ({', '.join(COINS)}) - dashboard at http://localhost:{PORT}  (Ctrl+C to stop)")
    threading.Thread(target=loop, daemon=True).start()
    try:
        ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        print("\nstopped - data saved in", DB_FILE)

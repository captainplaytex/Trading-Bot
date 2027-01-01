#!/usr/bin/env python3
"""Live view of the crypto paper bot in your browser. Read only: it cannot place orders.

  python crypto_dashboard.py          # your paper account, refreshes every 30 seconds
  python crypto_dashboard.py --demo   # made-up data, to preview the layout

Keep it in the same folder as live_bot.py. Ctrl+C to stop.
"""
import argparse
import csv
import json
import math
import random
import statistics
import time
import webbrowser
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import live_bot as bot
import trade_tracker as trk

PORT = 8766
FAST, SLOW = bot.FAST, bot.SLOW
CACHE = {}

PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Crypto paper bot live</title>
<style>
:root{--bg:#fcfcfb;--ink:#0b0b0b;--muted:#60605c;--grid:#e6e6e2;--up:#2a78d6;--dn:#e34948;--f:#eb6834;--s:#4a3aa7}
@media(prefers-color-scheme:dark){:root{--bg:#1a1a19;--ink:#fff;--muted:#b4b3ac;--grid:#353533;--up:#3987e5;--dn:#e66767;--f:#d95926;--s:#9085e9}}
body{background:var(--bg);color:var(--ink);font:14px system-ui,sans-serif;max-width:1100px;margin:auto;padding:16px}
svg{width:100%;height:auto;display:block}text{fill:var(--muted);font-size:11px}
button{font:inherit;background:none;color:var(--ink);border:1px solid var(--grid);border-radius:6px;padding:4px 12px;margin-right:6px}
button.on{border-color:var(--up)}pre{font-size:12px;overflow-x:auto;color:var(--muted)}.m{color:var(--muted)}
table{border-collapse:collapse;font-variant-numeric:tabular-nums}td,th{padding:4px 14px 4px 0;border-bottom:1px solid var(--grid);text-align:right}
b.k{display:inline-block;width:14px;height:3px;margin:0 6px 3px 12px}
</style>
<h2>Crypto paper bot <span class="m" id="time"></span></h2><p id="status"></p>
<h3>Account total</h3><div style="font-size:30px;font-weight:600" id="total"></div><div id="eq"></div>
<h3>Profit and loss</h3><p id="pnl"></p>
<h3>Open positions</h3><div style="overflow-x:auto"><table id="open"></table></div>
<h3>Working orders</h3><div style="overflow-x:auto"><table id="orders"></table></div>
<h3>Closed bot trades</h3><div style="overflow-x:auto"><table id="closed"></table></div>
<h3>Trade tracker: open positions</h3><div style="overflow-x:auto"><table id="tk_open"></table></div>
<h3>Trade tracker: closed trades</h3><div style="overflow-x:auto"><table id="tk_closed"></table></div>
<h3>Chart: price with 20/50-day moving averages</h3>
<div id="chart"></div><div class="m" id="tip">Hover or tap a candle</div>
<h3>Bot log</h3><pre id="log"></pre>
<script>
let D=null;const $=id=>document.getElementById(id),W=1100,H=460,L=8,R=62;
function draw(){
 if(!D)return;const b=D.daily;if(!b.length){$('chart').textContent='No price data yet';return}
 const vals=b.flatMap(c=>[c.h,c.l,c.c,c.f,c.s]).filter(v=>v!==undefined);
 const lo=Math.min(...vals),hi=Math.max(...vals),pad=(hi-lo)*.08||1,step=(W-L-R)/b.length;
 const y=v=>10+(H-40)*(hi+pad-v)/(hi-lo+2*pad),x=i=>L+step*(i+.5);let s='';
 for(let i=0;i<5;i++){const v=lo+(hi-lo)*i/4;s+=`<line x1="${L}" x2="${W-R}" y1="${y(v)}" y2="${y(v)}" stroke="var(--grid)"/><text x="${W-R+6}" y="${y(v)+4}">${v.toFixed(2)}</text>`}
 b.forEach((c,i)=>{const col=c.c>=c.o?'var(--up)':'var(--dn)';
  s+=`<line x1="${x(i)}" x2="${x(i)}" y1="${y(c.h)}" y2="${y(c.l)}" stroke="${col}"/><rect x="${x(i)-step*.35}" width="${step*.7}" y="${y(Math.max(c.o,c.c))}" height="${Math.max(1,Math.abs(y(c.o)-y(c.c)))}" fill="${col}"/>`;
  if(c.sig)s+=`<text x="${x(i)}" y="${c.sig=='buy'?y(c.l)+16:y(c.h)-6}" text-anchor="middle" style="font-size:15px;fill:var(--ink)">${c.sig=='buy'?'▲':'▼'}</text>`});
 for(const [k,col] of [['f','var(--f)'],['s','var(--s)']]){const p=b.map((c,i)=>c[k]?x(i)+','+y(c[k]):'').filter(v=>v).join(' ');if(p)s+=`<polyline points="${p}" fill="none" stroke="${col}" stroke-width="2"/>`}
 s+=`<text x="${L}" y="${H-6}">${b[0].t}</text><text x="${W-R}" y="${H-6}" text-anchor="end">${b[b.length-1].t}</text>`;
 $('chart').innerHTML=`<svg viewBox="0 0 ${W} ${H}">${s}</svg>`;
 const svg=$('chart').firstChild;svg.onpointermove=svg.onpointerdown=e=>{const r=svg.getBoundingClientRect(),
  c=b[Math.max(0,Math.min(b.length-1,Math.floor(((e.clientX-r.left)*W/r.width-L)/step)))];
  $('tip').textContent=`${c.t}  O ${c.o.toFixed(2)}  H ${c.h.toFixed(2)}  L ${c.l.toFixed(2)}  C ${c.c.toFixed(2)}${c.sig?'  |  '+c.sig:''}`}}
function table(id,heads,rows,empty){
 const t=$(id);t.replaceChildren();
 if(!rows.length){t.insertRow().insertCell().textContent=empty;return}
 [heads,...rows].forEach((r,i)=>{const tr=t.insertRow();r.forEach(v=>{const c=document.createElement(i?'td':'th');c.textContent=v;tr.append(c)})})}
function trades(){
 const $$=v=>(v<0?'-$':'+$')+Math.abs(v).toFixed(2);
 $('pnl').textContent=`Today ${$$(D.today)}  |  Closed bot trades ${$$(D.closed)}`+(D.win===null?'':`  |  Win rate ${D.win}% of ${D.closed.length}`);
 table('open',['Symbol','Qty','Avg price','Now','Value','Open P&L'],D.positions.map(x=>[x.symbol,x.qty,x.avg.toFixed(2),x.now.toFixed(2),x.value.toFixed(2),$$(x.pl)]),'No open positions');
 table('orders',['Order','Status','Qty','Side'],D.orders.map(x=>[x.name,x.status,x.qty,x.side]),'No working orders');
 table('closed',['Time','Symbol','Action','Reason','Price','Equity'],D.closed.slice().reverse().map(x=>[x.time,x.symbol,x.action,x.reason,x.price,x.equity]),'No closed trades yet')}
function account(){
 const h=D.history,money=v=>'$'+v.toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2});
 const first=h.length?h[0][1]:D.equity,ch=D.equity-first;
 $('total').textContent=money(D.equity)+(h.length?`  (${ch<0?'-':'+'}${money(Math.abs(ch))} since ${h[0][0]})`:'');
 if(h.length<2){$('eq').innerHTML='<div class="m">The history chart appears after two days of account data</div>';return}
 const v=h.map(a=>a[1]),Hh=160,lo=Math.min(...v),hi=Math.max(...v,lo+1),x=i=>L+(W-L-R)*i/(h.length-1),y=a=>10+(Hh-32)*(hi-a)/(hi-lo);
 $('eq').innerHTML=`<svg viewBox="0 0 ${W} ${Hh}">`+[lo,hi].map(a=>`<line x1="${L}" x2="${W-R}" y1="${y(a)}" y2="${y(a)}" stroke="var(--grid)"/><text x="${W-R+6}" y="${y(a)+4}">${Math.round(a)}</text>`).join('')
  +`<polyline fill="none" stroke="var(--up)" stroke-width="2" points="${v.map((a,i)=>x(i)+','+y(a)).join(' ')}"/>`
  +h.map((a,i)=>`<circle cx="${x(i)}" cy="${y(a[1])}" r="6" fill="transparent"><title>${a[0]}: ${money(a[1])}</title></circle>`).join('')
  +`<text x="${L}" y="${Hh-4}">${h[0][0]}</text><text x="${W-R}" y="${Hh-4}" text-anchor="end">${h[h.length-1][0]}</text></svg>`}
async function load(){
 try{const j=await(await fetch('/data')).json();if(j.error)throw new Error(j.error);D=j;
  $('time').textContent='updated '+new Date().toLocaleTimeString();$('status').textContent=D.status;$('log').textContent=D.log||'No log yet';draw();trades();tracker_tables();account()}
 catch(e){$('status').textContent='Could not update: '+e.message+' (chart may be out of date)'}}
function tracker_tables(){
 const tk=D.tracker||{},$$=v=>(v<0?'-$':'+$')+Math.abs(Number(v||0)).toFixed(2),f=n=>'$'+Number(n||0).toFixed(2);
 table('tk_open',['Opened','Symbol','Type','Qty','Entry','Now','Unrealized'],
  (tk.open||[]).map(t=>[t.opened,t.symbol,t.kind,t.qty,f(t.entry_price),f(t.price),$$(t.unrealized_pnl)]),
  'No open positions tracked');
 table('tk_closed',['Opened','Closed','Symbol','Type','Qty','Entry','Exit','Realized'],
  (tk.closed||[]).map(t=>[t.opened,t.closed,t.symbol,t.kind,t.qty,f(t.entry_price),f(t.exit_price),$$(t.realized_pnl)]),
  'No closed trades tracked');
}
load();setInterval(load,30000);
</script>"""


def pages(url, params, key):
    """Paginate an Alpaca API endpoint, yielding pages."""
    params = dict(params)
    while True:
        page = bot.api("GET", url, params)
        yield page.get(key) or {}
        if not page.get("next_page_token"):
            return
        params["page_token"] = page["next_page_token"]


def bars_for_symbol(symbol, days):
    """Fetch daily bars for a crypto symbol from Alpaca."""
    params = {"symbols": symbol, "timeframe": "1Day", "limit": 10000,
              "start": str(date.today() - timedelta(days=days))}
    out = []
    for page in pages(bot.DATA_URL + "/bars", params, "bars"):
        for b in page.get(symbol, []):
            out.append(b)
    return out


def add_signals(bars):
    """Add 20/50 MAs and buy/sell signal markers to daily bars."""
    closes = [float(b["c"]) for b in bars]
    for i, b in enumerate(bars):
        if i + 1 < SLOW:
            continue
        b["f"] = round(statistics.fmean(closes[i + 1 - FAST:i + 1]), 2)
        b["s"] = round(statistics.fmean(closes[i + 1 - SLOW:i + 1]), 2)
        b["o"] = float(b["o"]); b["h"] = float(b["h"]); b["l"] = float(b["l"]); b["c"] = float(b["c"])
        trend = "buy" if b["f"] > b["s"] else "sell"
        b["sig"] = trend
    return bars[-130:]


def mark_decisions(daily):
    """Attach past bot actions to chart days from decisions.csv."""
    path = bot.HERE / "decisions.csv"
    if not path.exists():
        return
    by_day = {c["t"][:10]: c for c in daily}
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            day = row["time_utc"][:10]
            c = by_day.get(day)
            if c:
                text = f"{row['action']} {row['symbol']} @ {row['price']}"
                c["sig"] = (c.get("sig", "") + " " + text).strip()


def closed_trades():
    """Read past decisions from decisions.csv."""
    path = bot.HERE / "decisions.csv"
    if not path.exists():
        return []
    done = []
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            done.append({
                "time": row["time_utc"][:16],
                "symbol": row["symbol"],
                "action": row["action"],
                "reason": row["reason"],
                "price": float(row["price"]),
                "equity": float(row["equity"]),
            })
    return done


def equity_history(current):
    """Daily account values from Alpaca, ending with the current value."""
    h = bot.api("GET", bot.TRADE_URL + "/v2/account/portfolio/history", {"period": "1A", "timeframe": "1D"})
    days = {str(date.fromtimestamp(t)): float(v) for t, v in zip(h.get("timestamp") or [], h.get("equity") or []) if v}
    days[str(date.today())] = current
    return sorted(days.items())


def _try(fn, default=None):
    """Call fn, return default on any error; also returns the error message."""
    try:
        return fn(), None
    except Exception as e:
        return default, str(e)


def _sleep(seconds=0.5):
    time.sleep(seconds)


def live_data():
    errors = []

    # Market data (best effort)
    daily, quotes = {}, {}
    raw, err = _try(lambda: bars_for_symbol(bot.SYMBOLS[0], 320))
    _sleep()
    if raw is not None:
        raw.sort(key=lambda b: b["t"])
        daily = add_signals(raw)
        mark_decisions(daily)
        q, err2 = _try(lambda: bot.api("GET", bot.DATA_URL + "/latest/quotes", {"symbols": ",".join(bot.SYMBOLS)})["quotes"])
        if q is not None:
            quotes = q
        elif err2:
            errors.append(f"Quotes: {err2}")
    elif err:
        errors.append(f"Bars: {err}")

    # Account (required)
    account, err = _try(lambda: bot.api("GET", bot.TRADE_URL + "/v2/account"))
    _sleep()
    if account is None:
        errors.append(f"Account: {err}")
        # Return what we can
        return {"daily": daily, "status": "Alpaca unauthorized — check keys", "log": "\n".join(errors),
                "positions": [], "orders": [], "closed": [], "equity": 0.0,
                "history": [], "pnl": {"today": 0.0, "closed": 0.0, "win": None}}

    equity = float(account["equity"])

    positions_raw, err = _try(lambda: bot.api("GET", bot.TRADE_URL + "/v2/positions"))
    _sleep()
    positions = []
    if positions_raw is not None:
        positions = [{"symbol": p["symbol"], "qty": float(p["qty"]), "avg": float(p["avg_entry_price"]),
                      "now": float(p.get("current_price") or 0), "value": float(p.get("market_value") or 0),
                      "pl": float(p.get("unrealized_pl") or 0)}
                     for p in positions_raw]
    elif err:
        errors.append(f"Positions: {err}")

    orders_raw, err = _try(lambda: bot.api("GET", bot.TRADE_URL + "/v2/orders", {"status": "open"}))
    orders = []
    if orders_raw is not None:
        orders = [{"name": o["symbol"], "status": o["status"], "qty": o.get("qty"), "side": o.get("side")}
                  for o in orders_raw]
    elif err:
        errors.append(f"Orders: {err}")

    closed = closed_trades()
    tracker_payload, t_err = _try(lambda: {"open": trk.open_trades(), "closed": trk.closed_trades(),
                                           "eod": trk.eod_recent(14)})
    if t_err:
        errors.append(f"Tracker: {t_err}")
        tracker_payload = {}
    today = equity - float(account.get("last_equity") or equity)

    log_file = bot.HERE / "bot.log"
    tail = "\n".join(log_file.read_text(errors="replace").splitlines()[-15:]) if log_file.exists() else ""
    if errors:
        tail = "\n".join(errors) + ("\n" + tail if tail else "")

    price_parts = []
    for s in bot.SYMBOLS:
        if quotes.get(s):
            price = float(quotes[s]["bp"])
            price_parts.append(f"{s}: ${price:,.2f}")
    status = (f"Paper equity ${equity:,.2f}  |  "
              f"{' | '.join(price_parts) if price_parts else 'market data unavailable'}")

    history, err = _try(lambda: equity_history(equity))
    if history is None:
        history = []
        if err:
            errors.append(f"History: {err}")

    return {"daily": daily, "status": status, "log": tail,
            "positions": positions, "orders": orders, "closed": closed,
            "equity": equity, "history": history,
            "pnl": {"today": today, "closed": sum(t["pl"] for t in closed) if closed else 0.0,
                    "win": round(100 * sum(t["pl"] > 0 for t in closed) / len(closed)) if closed else None},
            "tracker": tracker_payload}


def demo_data():
    rng = random.Random(4)
    price = 50000.0
    bars = []
    start = date(2026, 1, 1)
    for i in range(180):
        o = price
        price *= math.exp(rng.gauss(0.0005, 0.02))
        bars.append({"t": str(start + timedelta(days=i)), "o": round(o, 2), "h": round(price * 1.02, 2),
                     "l": round(price * 0.98, 2), "c": round(price, 2)})
    daily = add_signals(bars)
    daily[-10]["sig"] = "buy"
    daily[-5]["sig"] = "sell"
    positions = [{"symbol": "BTC/USD", "qty": "0.5", "avg": 48000.0, "now": 49270.87, "value": 24635.44, "pl": 635.44},
                 {"symbol": "ETH/USD", "qty": "2.0", "avg": 1600.0, "now": 1561.01, "value": 3122.02, "pl": -155.98}]
    closed = [{"time": "2026-12-01 10:00", "symbol": "BTC/USD", "action": "buy sent", "reason": "uptrend",
               "price": 47000.0, "equity": 100000.0},
              {"time": "2026-12-10 14:00", "symbol": "ETH/USD", "action": "sell sent", "reason": "trend ended",
               "price": 1650.0, "equity": 101200.0}]
    history = [[str(date(2026, 1, 1) + timedelta(days=i)), round(100000 + 300 * math.sin(i / 7) + i * 40, 2)]
               for i in range(60)]
    return {"equity": history[-1][1], "history": history, "positions": positions, "orders": [], "closed": closed,
            "pnl": {"today": 1250.0, "closed": 1200.0, "win": 60},
            "daily": daily, "status": "DEMO: made-up data, not your account", "log": "Demo log",
            "today": 1250.0}


class Handler(BaseHTTPRequestHandler):
    demo = False

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.headers.get("Host") not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
            return self.send_error(403)
        if self.path == "/":
            body, kind = PAGE.encode(), "text/html; charset=utf-8"
        elif self.path == "/data":
            try:
                if time.time() - CACHE.get("at", 0) > 25:
                    CACHE.update(data=demo_data() if self.demo else live_data(), at=time.time())
                payload = CACHE["data"]
            except Exception as e:
                payload = {"error": str(e)}
            body, kind = json.dumps(payload).encode(), "application/json"
        else:
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--demo", action="store_true")
    Handler.demo = p.parse_args().demo
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = f"http://127.0.0.1:{PORT}"
    print(f"Crypto dashboard at {url}  (Ctrl+C to stop)")
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
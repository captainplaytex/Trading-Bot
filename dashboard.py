#!/usr/bin/env python3
"""Options spread dashboard — 4 quadrants, one per symbol (SPY, QQQ, XLK, TLT).

  python dashboard.py          # live data from Alpaca paper account
  python dashboard.py --demo   # made-up data, to preview the layout

Read only: it cannot place orders.  Serves http://127.0.0.1:8765
"""
import argparse
import csv
import json
import math
import os
import random
import statistics
import time
import webbrowser
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import options_bot as bot
import trade_tracker as trk

PORT = 8765
SYMBOLS = bot.SYMBOLS  # ["SPY", "QQQ", "XLK", "TLT"]
CACHE = {}


# ---- Load secrets.env so the dashboard works standalone ----
def _load_secrets():
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "secrets.env")
    if not os.path.exists(env_path):
        return
    for line in open(env_path):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key and key not in os.environ:
            os.environ[key] = val.strip()


_load_secrets()


PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Options spread dashboard</title>
<style>
:root{--bg:#f7f7f5;--ink:#111;--muted:#666;--card:#ffffff;--up:#0e7c49;--dn:#b91c1c;--border:#ddd;--f:#c2410c}
@media(prefers-color-scheme:dark){:root{--bg:#161615;--ink:#eee;--muted:#aaa;--card:#1f1f1e;--up:#2ecc71;--dn:#e74c3c;--border:#333;--f:#e67e22}}
* {box-sizing:border-box}
body{font:15px system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:var(--ink);background:var(--bg);margin:0;padding:16px}
h1{margin:0 0 8px;font-size:20px}
.sub{color:var(--muted);font-size:13px;margin-bottom:16px}
#status{color:var(--muted);font-size:12px;margin-bottom:14px}
.grid{display:grid;grid-template-columns:repeat(2,1fr);gap:16px}
@media(max-width:760px){.grid{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:14px}
.card h2{margin:0 0 10px;font-size:15px;border-bottom:1px solid var(--border);padding-bottom:6px;display:flex;justify-content:space-between;align-items:center}
.card h2 .sym{font-size:13px;color:var(--muted);font-weight:normal}
.kpi{display:flex;gap:10px;margin-bottom:10px}
.kpi .v{flex:1;background:#f3f3f1;border-radius:6px;padding:8px 10px;font-size:12px}
.kpi .v b{display:block;font-size:15px}
.kpi .v .m{color:var(--muted);font-size:11px}
table{width:100%;border-collapse:collapse;font-size:12px;margin-top:8px}
th,td{padding:4px 6px;text-align:right;border-bottom:1px solid #eee}
th{text-align:left;color:var(--muted);font-size:11px}
tr:last-child td{border-bottom:none}
.up{color:var(--up)}.dn{color:var(--dn)}.neu{color:var(--muted)}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
.empty{color:var(--muted);font-style:italic;font-size:12px;padding:8px 0}
.btn{background:var(--ink);color:#fff;border:none;border-radius:6px;padding:6px 12px;cursor:pointer;font-size:12px}
.btn:hover{opacity:.9}
#chart{height:140px;margin-top:8px}
</style>
</head><body>
<h1>Options spread dashboard</h1>
<div class="sub">Paper trading &bull; 4-quadrant view &bull; Updates every 30 seconds</div>
<div id="status">Loading&hellip;</div>
<div class="grid" id="grid"></div>
<script>
const $$=v=>{const n=Number(v||0);return n<0?'-$'+(-n).toFixed(2):'+$'+n.toFixed(2)};
const f=n=>'$'+Number(n||0).toFixed(2);
const cls=n=>{const v=Number(n||0);return v>0?'up':v<0?'dn':'neu'};

function kpi(label,value,sub,cls){
  return `<div class="v"><div class="${cls||'neu'} mono">${value}</div><div class="m">${label}</div>${sub?`<div class="m" style="margin-top:2px">${sub}</div>`:''}</div>`;
}

async function load(){
  try{
    const res=await fetch('/data');
    const D=await res.json();
    document.getElementById('status').textContent='Updated '+new Date().toLocaleTimeString()+' &bull; '+D.status;
    const grid=document.getElementById('grid');
    grid.innerHTML='';
    for(const sym of D.symbols){
      const q=D.quadrants[sym]||{};
      const openPnl=q.open_pnl??0;
      const closedPnl=q.closed_pnl??0;
      const total=openPnl+closedPnl;
      const cap=q.capital_required??0;
      const perCap=q.capital_per_contract??0;
      const on1k=q.contracts_on_1k??0;
      const pct=cap?((total/cap)*100).toFixed(1):'0.0';
      const win=q.win_rate??'n/a';
      const card=document.createElement('div');
      card.className='card';
      card.innerHTML=`
        <h2>${sym} <span class="sym">${q.strategy||'&mdash;'}</span></h2>
        <div class="kpi">
          ${kpi('Total P&L',$$(total),q.open_positions?'Open: '+$$(q.open_pnl)+' &bull; Closed: '+$$(q.closed_pnl):'',cls(total))}
          ${kpi('Capital req.',f(cap),'Return on capital: '+pct+'%',cls(total))}
          ${kpi('Per contract',f(perCap),'1 contract ties up this much',perCap?'up':'neu')}
          ${kpi('Capital needed',f(perCap),'account minimum to open 1',perCap?'up':'neu')}
          ${kpi('On $1,000',on1k+' x',on1k?'contracts you can open':'need more capital',on1k?'up':'neu')}
          ${kpi('Win rate',win,q.trades?' ('+q.trades+' trades)':'',win==='n/a'?'neu':(parseFloat(win)>=50?'up':'dn'))}
          ${kpi('Positions',q.open_count??0,'open',q.open_count? (q.open_pnl>0?'up':'dn'):'neu')}
        </div>
        <table>
          <thead><tr><th></th><th>Entry</th><th>Exit</th><th>Qty</th><th>Capital</th><th>Reason</th><th>Realized</th></tr></thead>
          <tbody>
            ${(q.closed||[]).slice().reverse().map(t=>`
              <tr>
                <td>${t.opened||'&mdash;'}</td>
                <td>${t.entry_price??'&mdash;'}</td>
                <td>${t.exit_price??'&mdash;'}</td>
                <td>${t.qty??'&mdash;'}</td>
                <td>${f(t.capital_required??0)}</td>
                <td class="neu mono" style="font-size:11px">${t.close_reason||'&mdash;'}</td>
                <td class="${cls(t.realized_pnl)}">${$$(t.realized_pnl??0)}</td>
              </tr>`).join('')||'<tr><td colspan="6" class="empty">No closed trades</td></tr>'}
          </tbody>
        </table>
        ${q.open?`<div style="margin-top:8px;font-size:12px">
          <span class="${cls(q.open_pnl)} mono">Open: $$${q.open_pnl}</span>
          &bull; entry ${q.open_entry??'&mdash;'} &bull; now ${q.open_now??'&mdash;'} &bull; qty ${q.open_qty??'&mdash;'}
        </div>`:'<div class="empty" style="margin-top:8px">No open position</div>'}
      `;
      grid.appendChild(card);
    }
  }catch(e){
    document.getElementById('status').textContent='Error: '+e.message;
  }
}
load();setInterval(load,30000);
</script>
</body></html>"""


# =====================================================================
# Data assembly
# =====================================================================

def quadrant(symbol):
    """Build one quadrant's data: open position + closed trades + P&L."""
    state_file = bot.state_file(symbol)
    state = bot.load_state(state_file)
    pos = state.get("position")

    # ---- Open position ----
    open_info = None
    open_pnl = 0.0
    if pos:
        try:
            snaps = bot.api("GET", bot.CHAIN_URL,
                            {"symbols": f"{pos['long']},{pos['short']}", "feed": "indicative"}).get("snapshots", {})
            lq = bot.quote(snaps.get(pos["long"]), datetime.now(timezone.utc))
            sq = bot.quote(snaps.get(pos["short"]), datetime.now(timezone.utc))
            if lq and sq:
                if symbol in bot.CREDIT_SYMBOLS:
                    # credit spread: cost to close = short leg value - long leg value (positive)
                    cost_to_close = (sum(sq) - sum(lq)) / 2
                    open_pnl = round((pos["credit"] - cost_to_close) * 100 * pos["qty"], 2)
                    open_info = {
                        "entry": pos["credit"], "now": cost_to_close, "qty": pos["qty"],
                        "open_pnl": open_pnl, "opened": pos.get("opened"),
                        "direction": pos["direction"], "expiry": pos.get("expiry"),
                        "credit": pos["credit"], "max_loss": pos["max_loss"]}
                else:
                    # debit spread: current value = long leg value - short leg value (positive)
                    mid = (sum(lq) - sum(sq)) / 2
                    open_pnl = round((mid - pos["debit"]) * 100 * pos["qty"], 2)
                    open_info = {
                        "entry": pos["debit"], "now": mid, "qty": pos["qty"],
                        "open_pnl": open_pnl, "opened": pos.get("opened"),
                        "direction": pos["direction"], "expiry": pos.get("expiry"),
                        "debit": pos["debit"], "width": pos["width"]}
        except Exception:
            pass  # quote fetch failure: show position without live mark

    # ---- Closed trades from tracker ----
    closed = []
    total_closed_pnl = 0.0
    total_capital = 0.0
    try:
        for t in trk.closed_trades():
            if t.get("symbol") != symbol:
                continue
            pnl = float(t.get("realized_pnl") or 0)
            cap = float(t.get("capital_required") or 0)
            closed.append({
                "opened": t.get("opened", ""),
                "exit_price": t.get("exit_price", ""),
                "entry_price": t.get("entry_price", ""),
                "qty": t.get("qty", ""),
                "capital_required": cap,
                "close_reason": t.get("close_reason", ""),
                "realized_pnl": pnl,
            })
            total_closed_pnl += pnl
            total_capital += cap
    except Exception:
        pass

    wins = [t for t in closed if t["realized_pnl"] > 0]
    win_rate = f"{round(100 * len(wins) / len(closed))}%" if closed else "n/a"

    # ---- Open position capital required ----
    open_capital = 0.0
    if pos:
        if symbol in bot.CREDIT_SYMBOLS:
            open_capital = round(pos.get("max_loss", 0) * 100 * pos.get("qty", 1), 2)
        else:
            open_capital = round(pos.get("debit", 0) * 100 * pos.get("qty", 1), 2)
    total_capital += open_capital

    return {
        "symbol": symbol,
        "strategy": "credit" if symbol in bot.CREDIT_SYMBOLS else "debit",
        "open": open_info,
        "open_pnl": open_pnl,
        "open_count": 1 if pos else 0,
        "open_entry": (open_info or {}).get("entry"),
        "open_now": (open_info or {}).get("now"),
        "open_qty": (open_info or {}).get("qty"),
        "closed": closed,
        "closed_pnl": round(total_closed_pnl, 2),
        "open_unrealized": round(open_pnl, 2),
        "capital_required": round(total_capital, 2),
        "capital_per_contract": round(open_capital / max(pos.get("qty", 1), 1), 2) if pos else 0.0,
        "contracts_on_1k": int(1000 // (open_capital / max(pos.get("qty", 1), 1))) if pos and open_capital > 0 else 0,
        "trades": len(closed),
        "win_rate": win_rate,
    }


def account_status():
    try:
        acct = bot.api("GET", bot.TRADE_URL + "/v2/account")
        is_open = bot.api("GET", bot.TRADE_URL + "/v2/clock")["is_open"]
        equity = float(acct["equity"])
        return f"Market {'open' if is_open else 'closed'}  |  Paper equity ${equity:,.2f}"
    except Exception as e:
        return f"Alpaca unavailable: {e}"


def live_data():
    quadrants = {s: quadrant(s) for s in SYMBOLS}
    return {"symbols": SYMBOLS, "quadrants": quadrants, "status": account_status()}


def demo_data():
    import datetime as dt
    base = dt.date.today() - timedelta(days=40)
    rows = []
    for i in range(6):
        d = base + timedelta(days=i * 7)
        rows.append({
            "opened": str(d), "exit_price": round(random.uniform(0.5, 3), 2),
            "entry_price": round(random.uniform(1, 4), 2), "qty": random.choice([1, 2]),
            "capital_required": round(random.uniform(300, 1200), 2),
            "realized_pnl": round(random.uniform(-200, 400), 2)})
    quads = {}
    for s in SYMBOLS:
        quads[s] = {
            "symbol": s, "strategy": "credit" if s in bot.CREDIT_SYMBOLS else "debit",
            "open": None, "open_pnl": round(random.uniform(-100, 300), 2),
            "open_count": random.choice([0, 1]), "open_entry": None, "open_now": None, "open_qty": None,
            "closed": rows, "closed_pnl": round(random.uniform(-500, 1500), 2),
            "open_unrealized": round(random.uniform(-100, 300), 2),
            "capital_required": round(random.uniform(1000, 3000), 2),
            "capital_per_contract": round(random.uniform(300, 900), 2),
            "contracts_on_1k": random.choice([0, 1, 2, 3]),
            "trades": len(rows), "win_rate": f"{random.randint(40, 80)}%"}
    return {"symbols": SYMBOLS, "quadrants": quads, "status": "DEMO: made-up data, not your account"}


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
                payload = demo_data() if self.demo else live_data()
            except Exception as e:
                payload = {"error": str(e), "symbols": SYMBOLS, "quadrants": {}}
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
    args = p.parse_args()
    Handler.demo = args.demo
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = f"http://127.0.0.1:{PORT}"
    print(f"Dashboard at {url}  (Ctrl+C to stop)")
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

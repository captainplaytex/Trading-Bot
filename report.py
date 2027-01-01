#!/usr/bin/env python3
"""Charts for the options backtest. Writes report.html and opens it in your browser.

  python report.py              # real SPY history (uses your Alpaca keys)
  python report.py --no-halt    # ignore the 20% drawdown halt
  python report.py --demo       # made-up prices

Needs options_backtest.py, options_bot.py and live_bot.py in the same folder.
"""
import argparse
import json
import math
import random
import webbrowser
from datetime import date, timedelta

import options_backtest as bt
import options_bot as bot

PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Spread backtest</title>
<style>
:root{--bg:#fcfcfb;--ink:#0b0b0b;--muted:#60605c;--grid:#e6e6e2;--a:#2a78d6;--b:#eb6834;--neg:#e34948}
@media(prefers-color-scheme:dark){:root{--bg:#1a1a19;--ink:#fff;--muted:#b4b3ac;--grid:#353533;--a:#3987e5;--b:#d95926;--neg:#e66767}}
body{background:var(--bg);color:var(--ink);font:15px system-ui,sans-serif;max-width:900px;margin:auto;padding:16px}
h1{font-size:22px}h2{font-size:16px;margin:28px 0 6px}p,.k{color:var(--muted)}
.tiles{display:flex;flex-wrap:wrap;gap:24px}.v{font-size:24px;font-weight:600}
svg{width:100%;height:auto;display:block}text{fill:var(--muted);font-size:12px}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}td,th{padding:4px 8px;border-bottom:1px solid var(--grid);text-align:right}
i{display:inline-block;width:14px;height:3px;margin:0 6px 3px 12px}.tip{min-height:20px;color:var(--muted)}
</style>
<h1>SPY debit spread backtest</h1><p id="note"></p><div class="k">Account total at end of test</div><div style="font-size:34px;font-weight:600" id="total"></div>
<p id="pnl"></p><div class="tiles" id="tiles"></div>
<h2>Account value</h2><div><i style="background:var(--a)"></i>Bot<i style="background:var(--b)"></i>SPY buy and hold</div>
<div id="eq"></div><h2>Drop from peak (bot)</h2><div id="dd"></div>
<h2>Closed-trade profit and loss by year</h2><div id="yr"></div>
<h2>Open trade at end of test</h2><div style="overflow-x:auto"><table id="op"></table></div>
<h2>Closed trades, newest first</h2><div style="overflow-x:auto"><table id="tr"></table></div>
<script>
const D=__DATA__,W=860,L=64,R=10,$=id=>document.getElementById(id);
const money=v=>(v<0?'-$':'$')+Math.abs(Math.round(v)).toLocaleString();
$('note').textContent=D.note;
$('tiles').innerHTML=D.tiles.map(t=>`<div><div class="k">${t[0]}</div><div class="v">${t[1]}</div></div>`).join('');
const grid=(y,lo,hi,f)=>[0,1,2,3,4].map(i=>{const v=lo+(hi-lo)*i/4;
 return `<line x1="${L}" x2="${W-R}" y1="${y(v)}" y2="${y(v)}" stroke="var(--grid)"/><text x="${L-8}" y="${y(v)+4}" text-anchor="end">${f(v)}</text>`}).join('');
function lines(id,series,H,fmt){
 const all=series.flatMap(s=>s.v),lo=Math.min(...all),hi=Math.max(...all,lo+1),n=D.dates.length;
 const x=i=>L+(W-L-R)*i/(n-1),y=v=>8+(H-32)*(hi-v)/(hi-lo);
 let s=grid(y,lo,hi,fmt)+series.map(q=>`<polyline fill="none" stroke="var(${q.c})" stroke-width="2" points="${q.v.map((v,i)=>x(i)+','+y(v)).join(' ')}"/>`).join('');
 s+=`<text x="${L}" y="${H-4}">${D.dates[0]}</text><text x="${W-R}" y="${H-4}" text-anchor="end">${D.dates[n-1]}</text><line class="c" y1="8" y2="${H-24}" stroke="var(--muted)" opacity="0"/>`;
 $(id).innerHTML=`<svg viewBox="0 0 ${W} ${H}">${s}</svg><div class="tip">Hover or tap for values</div>`;
 const svg=$(id).firstChild,c=svg.querySelector('.c'),tip=$(id).lastChild;
 svg.onpointermove=svg.onpointerdown=e=>{const r=svg.getBoundingClientRect();
  const i=Math.max(0,Math.min(n-1,Math.round(((e.clientX-r.left)*W/r.width-L)/(W-L-R)*(n-1))));
  c.setAttribute('x1',x(i));c.setAttribute('x2',x(i));c.setAttribute('opacity',1);
  tip.textContent=D.dates[i]+'   '+series.map(q=>q.n+' '+fmt(q.v[i])).join('   ')}}
lines('eq',[{n:'Bot',c:'--a',v:D.bot},{n:'SPY',c:'--b',v:D.spy}],300,money);
lines('dd',[{n:'Drop',c:'--a',v:D.dd}],180,v=>v.toFixed(0)+'%');
(()=>{const H=220,v=D.years.map(a=>a[1]),lo=Math.min(0,...v),hi=Math.max(0,...v,lo+1),y=a=>20+(H-60)*(hi-a)/(hi-lo),step=(W-L-R)/Math.max(v.length,1);
 $('yr').innerHTML=`<svg viewBox="0 0 ${W} ${H}">`+grid(y,lo,hi,money)+D.years.map(([k,a],i)=>{const w=Math.min(46,step-8),x=L+step*i+(step-w)/2;
 return `<rect x="${x}" y="${Math.min(y(a),y(0))}" width="${w}" height="${Math.abs(y(a)-y(0))}" rx="3" fill="var(${a<0?'--neg':'--a'})"><title>${k}: ${money(a)}</title></rect><text x="${x+w/2}" y="${H-4}" text-anchor="middle">${k}</text>`}).join('')+'</svg>'})();
const last=D.bot[D.bot.length-1],signed=v=>(v<0?'':'+')+money(v);
$('total').textContent=money(last)+'  ('+signed(last-5000)+' from $5,000)';
$('pnl').textContent='Closed trades '+signed(D.closed_pnl)+'  |  Open trade '+signed(D.open_pnl);
$('op').innerHTML=D.open.length?'<tr><th>entry</th><th>type</th><th>qty</th><th>debit</th><th>value</th><th>open P&L</th></tr>'+D.open.map(t=>`<tr><td>${t.entry}</td><td>${t.type}</td><td>${t.qty}</td><td>${t.debit}</td><td>${money(t.value)}</td><td>${signed(t.pnl)}</td></tr>`).join(''):'<tr><td>No open trade</td></tr>';
const cols=['entry','exit','type','qty','debit','exit_value','reason','pnl','total'];
$('tr').innerHTML='<tr>'+cols.map(c=>`<th>${c=='total'?'account total':c.replace('_',' ')}</th>`).join('')+'</tr>'+D.trades.slice().reverse().map(t=>'<tr>'+cols.map(c=>`<td>${c=='pnl'||c=='total'?money(t[c]):t[c]}</td>`).join('')+'</tr>').join('');
</script>"""


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--no-halt", action="store_true")
    p.add_argument("--demo", action="store_true")
    args = p.parse_args()
    if args.demo:
        rng, price, bars = random.Random(1), 400.0, []
        for i in range(1500):
            price *= math.exp(rng.gauss(0.0003, 0.011))
            bars.append((date(2019, 1, 1) + timedelta(days=i * 7 // 5), price))
    else:
        bars = bt.download()
    if len(bars) < 300:
        raise SystemExit(f"Only {len(bars)} days of data, not enough")

    still_open = []
    trades, curve, halted = bt.run(bars, halt=not args.no_halt, open_out=still_open)
    total, rows = 5000.0, []
    for t in trades:  # one position at a time, so this is the account value after each close
        total += t["pnl"]
        rows.append({**t, "total": round(total, 2)})
    s = bt.stats(trades, curve)
    start = bars[bot.SLOW][1]
    spy = [5000 * c / start for _, c in bars[bot.SLOW:]]
    peak, dd, years = 5000.0, [], {}
    for _, v in curve:
        peak = max(peak, v)
        dd.append(round((v / peak - 1) * 100, 2))
    for t in trades:
        years[t["exit"].year] = years.get(t["exit"].year, 0) + t["pnl"]
    note = ("MADE-UP PRICES. These results mean nothing. " if args.demo else "") + \
        "Real trading may differ a lot: option prices are estimated with Black-Scholes."
    if halted:
        note += f" The 20% drawdown halt hit on {halted}; no new trades after that."
    data = {"note": note, "dates": [str(d) for d, _ in curve], "bot": [round(v) for _, v in curve],
            "spy": [round(v) for v in spy], "dd": dd, "years": sorted(years.items()),
            "trades": [{**t, "entry": str(t["entry"]), "exit": str(t["exit"])} for t in rows],
            "open": [{**t, "entry": str(t["entry"])} for t in still_open],
            "closed_pnl": round(total - 5000, 2), "open_pnl": sum(t["pnl"] for t in still_open),
            "tiles": [["Total return", s["total return"]], ["SPY buy and hold", f"{spy[-1] / 5000 - 1:+.1%}"],
                      ["Max drawdown", s["max drawdown"]], ["Win rate", s["win rate"]],
                      ["Net per trade", s["average net per trade"]], ["Trades", s["trades"]]]}
    path = bot.HERE / "report.html"
    path.write_text(PAGE.replace("__DATA__", json.dumps(data)), encoding="utf-8")
    print(f"Saved {path}")
    webbrowser.open(path.as_uri())


if __name__ == "__main__":
    main()

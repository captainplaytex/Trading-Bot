#!/usr/bin/env python3
"""End-of-day price and per-trade P&L tracker shared by QQQ options bot.

  python trade_tracker.py --report   # readable summary of EOD prices and trade profits

Keeps (next to this script):

  eod_prices.csv      one closing price per symbol per day
  trade_registry.json open and closed trade register
  trade_days.csv      one P&L row per trade per day
"""
import csv
import json
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
EOD_FILE = HERE / "eod_prices.csv"
REGISTRY_FILE = HERE / "trade_registry.json"
DAYS_FILE = HERE / "trade_days.csv"

EOD_COLUMNS = ["date_utc", "symbol", "close"]
DAY_COLUMNS = ["date_utc", "trade_id", "symbol", "kind", "qty", "entry_date",
               "entry_price", "price", "unrealized_pnl", "realized_pnl", "status"]


def today_utc():
    return datetime.now(timezone.utc).date().isoformat()


def _read_csv(path, columns):
    if not path.exists():
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def record_eod(symbol, price):
    """Record today's close for `symbol` once per day (idempotent)."""
    try:
        price = float(price)
    except (TypeError, ValueError):
        return
    today = today_utc()
    for row in _read_csv(EOD_FILE, EOD_COLUMNS):
        if row["date_utc"] == today and row["symbol"] == symbol:
            return
    new = not EOD_FILE.exists()
    with open(EOD_FILE, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(EOD_COLUMNS)
        w.writerow([today, symbol, f"{price:.4f}"])


def _load_registry():
    if REGISTRY_FILE.exists():
        try:
            return json.loads(REGISTRY_FILE.read_text())
        except json.JSONDecodeError:
            return {}
    return {}


def _save_registry(reg):
    tmp = REGISTRY_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(reg, indent=2))
    tmp.replace(REGISTRY_FILE)


def track(eod=None, open_positions=None, closed_positions=None):
    """Record one cycle of tracking."""
    eod = eod or {}
    open_positions = open_positions or []
    closed_positions = closed_positions or []
    today = today_utc()

    for symbol, price in eod.items():
        record_eod(symbol, price)

    reg = _load_registry()
    rows = _read_csv(DAYS_FILE, DAY_COLUMNS)

    def pnl(trade, price):
        return round((float(price) - float(trade["entry_price"])) * float(trade["qty"])
                     * float(trade.get("mult") or 1), 2)

    def snapshot(trade, status):
        price = float(trade["price"]); entry = float(trade["entry_price"])
        return {
            "date_utc": today,
            "trade_id": trade["id"],
            "symbol": trade["symbol"],
            "kind": trade.get("kind", ""),
            "qty": trade["qty"],
            "entry_date": trade.get("opened", ""),
            "entry_price": f"{entry:.2f}",
            "price": f"{price:.2f}",
            "unrealized_pnl": f"{pnl(trade, price):+.2f}" if status == "open" else "",
            "realized_pnl": f"{pnl(trade, price):+.2f}" if status == "closed" else "",
            "status": status,
        }

    for t in open_positions:
        entry = reg.get(t["id"])
        if entry is None:
            reg[t["id"]] = {"symbol": t["symbol"], "kind": t.get("kind", ""),
                            "opened": t.get("opened", today), "qty": t["qty"],
                            "entry_price": t["entry_price"], "mult": t.get("mult", 1),
                            "status": "open", "closed": None, "exit_price": None,
                            "realized_pnl": None}
        else:
            entry.update(qty=t["qty"], entry_price=t["entry_price"], status="open",
                         closed=None, exit_price=None, realized_pnl=None)
        rows = [r for r in rows if not (r["date_utc"] == today and r["trade_id"] == t["id"])]
        rows.append(snapshot(t, "open"))

    for t in closed_positions:
        entry = reg.get(t["id"])
        realized = pnl(t, t["price"])
        if entry is None:
            reg[t["id"]] = {"symbol": t["symbol"], "kind": t.get("kind", ""),
                            "opened": t.get("opened", today), "qty": t["qty"],
                            "entry_price": t["entry_price"], "mult": t.get("mult", 1),
                            "status": "closed", "closed": today, "exit_price": t["price"],
                            "realized_pnl": realized}
            status = "closed"
        else:
            entry["realized_pnl"] = round((entry.get("realized_pnl") or 0.0) + realized, 2)
            remaining = int(entry["qty"]) - int(t["qty"])
            if remaining <= 0:
                entry["status"] = "closed"; entry["closed"] = today
                entry["exit_price"] = t["price"]; status = "closed"
            else:
                entry["qty"] = remaining
                entry["status"] = "open"; status = "open"
        rows = [r for r in rows if not (r["date_utc"] == today and r["trade_id"] == t["id"])]
        rows.append(snapshot(t, status))

    rows.sort(key=lambda r: (r["date_utc"], r["trade_id"]))
    _save_registry(reg)
    tmp = DAYS_FILE.with_suffix(".tmp")
    with open(tmp, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(DAY_COLUMNS)
        for r in rows:
            w.writerow([r[c] for c in DAY_COLUMNS])
    tmp.replace(DAYS_FILE)


def open_trades():
    reg = _load_registry()
    days = _read_csv(DAYS_FILE, DAY_COLUMNS)
    latest = {}
    for r in days:
        if r["status"] == "open":
            latest[r["trade_id"]] = r
    out = []
    for tid, entry in reg.items():
        if entry["status"] != "open":
            continue
        row = latest.get(tid, {})
        out.append({**entry, "id": tid, "price": row.get("price", ""),
                    "unrealized_pnl": row.get("unrealized_pnl", "")})
    return out


def closed_trades():
    return [{**e, "id": tid} for tid, e in _load_registry().items()
            if e["status"] == "closed"]


def eod_recent(n=30):
    return _read_csv(EOD_FILE, EOD_COLUMNS)[-n:]


def summary():
    closed = closed_trades()
    pnls = [float(e["realized_pnl"]) for e in closed if e.get("realized_pnl") is not None]
    wins = [p for p in pnls if p > 0]
    per_day = {}
    for row in _read_csv(DAYS_FILE, DAY_COLUMNS):
        d = row["date_utc"]
        u = float(row["unrealized_pnl"]) if row.get("unrealized_pnl") else 0.0
        r = float(row["realized_pnl"]) if row.get("realized_pnl") else 0.0
        agg = per_day.setdefault(d, {"unrealized": 0.0, "realized": 0.0})
        agg["unrealized"] += u; agg["realized"] += r
    return {"trades": len(closed), "wins": len(wins),
            "win_rate": round(100 * len(wins) / len(closed)) if closed else None,
            "realized_total": round(sum(pnls), 2) if pnls else 0.0,
            "open_unrealized": round(sum(float(t.get("unrealized_pnl") or 0)
                                         for t in open_trades()), 2),
            "per_day": dict(sorted(per_day.items()))}


if __name__ == "__main__":
    import sys
    if "--report" not in sys.argv:
        print("Usage: python trade_tracker.py --report")
        raise SystemExit
    s = summary()
    print("=== Trade tracker report (QQQ) ===")
    if s["win_rate"] is None:
        print(f"Closed trades: {s['trades']}  |  win rate: n/a")
    else:
        print(f"Closed trades: {s['trades']}  |  wins: {s['wins']}  |  win rate: {s['win_rate']}%")
    print(f"Realized P&L: ${s['realized_total']:,.2f}  |  Open unrealized: ${s['open_unrealized']:+,.2f}")
    print("\n-- Closed trades (newest first) --")
    for e in reversed(closed_trades()):
        print(f"  {e['closed']}  {e['symbol']:12} {e['kind']:16} qty {e['qty']:<4}"
              f"  entry {float(e['entry_price']):>9.2f}  exit {float(e['exit_price']):>9.2f}"
              f"  realized ${float(e['realized_pnl']):+,}")
    print("\n-- Open trades --")
    for e in open_trades():
        print(f"  opened {e['opened']}  {e['symbol']:12} {e['kind']:16} qty {e['qty']:<4}"
              f"  entry {float(e['entry_price']):>9.2f}  now {float(e['price'] or 0):>9.2f}"
              f"  unrealized ${float(e['unrealized_pnl'] or 0):+,}")
    print("\n-- End-of-day prices (last 14) --")
    for row in eod_recent(14):
        print(f"  {row['date_utc']}  {row['symbol']:10}  {row['close']}")
    print("\n-- Daily P&L (last 14) --")
    for d, v in list(s["per_day"].items())[-14:]:
        print(f"  {d}  realized ${v['realized']:+,.2f}  unrealized ${v['unrealized']:+,.2f}")

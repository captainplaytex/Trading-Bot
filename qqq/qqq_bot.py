#!/usr/bin/env python3
"""QQQ debit spread PAPER bot for Alpaca. Needs live_bot.py in parent folder.

  python qqq_bot.py --check      # test keys, data and spread selection, no orders
  python qqq_bot.py --dry-run    # run continuously, no orders
  python qqq_bot.py              # run continuously with paper orders

A file named STOP_QQQ.txt next to this script pauses ALL orders, including exits.
"""
import argparse
import csv
import json
import logging
import socket
import statistics
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# Allow importing from parent folder (live_bot for api/email/parse_time)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from live_bot import TRADE_URL, api, email, parse_time  # paper trading address only
import trade_tracker as trk  # local copy in qqq/ folder

# ---- Settings ----
UNDERLYING = "QQQ"
FAST, SLOW = 20, 50
DTE_MIN, DTE_TARGET, DTE_MAX = 35, 45, 60
DTE_EXIT = 14
LONG_DELTA, MIN_SHORT_DELTA = 0.60, 0.25
MAX_DEBIT_TO_WIDTH = 0.60
RISK_PER_TRADE = 0.10              # net premium as a share of equity
PROFIT_TARGET = 0.50               # share of MAXIMUM profit (width minus debit paid)
STOP_LOSS = 0.50                   # initial stop: share of debit paid
TRAIL_ARM_AT = 1.05                # arm trailing stop only when mid >= debit * this
TRAIL_PCT_START = 0.15             # trail 15% below peak mid when first armed
TRAIL_PCT_END = 0.08               # at double arm profit, trail only 8% below peak
TRAIL_TIGHTEN_AT = 2.0             # profit multiple where trail reaches TRAIL_PCT_END
TRAIL_FLOOR = 1.03                 # never trail below debit * this (fee cushion)
DRAWDOWN_HALT = 0.20               # no new entries this far below peak equity
MAX_SPREAD_PCT = 0.10              # per-leg bid/ask width as a share of mid
MIN_OPEN_INTEREST = 500
CHECK_SECONDS = 300

STOCK_URL = "https://data.alpaca.markets/v2/stocks/bars"
CHAIN_URL = "https://data.alpaca.markets/v1beta1/options/snapshots"

HERE = Path(__file__).resolve().parent
STATE_FILE, STOP_FILE = HERE / "qqq_state.json", HERE / "STOP_QQQ.txt"
log = logging.getLogger("qqq")


def pages(url, params, key):
    params = dict(params)
    while True:
        page = api("GET", url, params)
        yield page.get(key) or ([] if key == "option_contracts" else {})
        if not page.get("next_page_token"):
            return
        params["page_token"] = page["next_page_token"]


def load_state():
    base = {"position": None, "pending": None, "peak": 0, "entry_bar": "", "attempts": 0,
            "alerted": "", "last_day": ""}
    if STATE_FILE.exists():
        base.update(json.loads(STATE_FILE.read_text()))
    return base


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_FILE)


def record(*row):
    path = HERE / "qqq_decisions.csv"
    new = not path.exists()
    try:
        with open(path, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time_utc", "event", "reason", "long", "short", "qty", "net_price"])
            w.writerow([datetime.now(timezone.utc).isoformat(), *row])
    except OSError as e:
        log.warning("Could not write log: %s", e)


def alert(state, text):
    log.error(text)
    if state["alerted"] != text:
        state["alerted"] = text
        email("QQQ: needs attention", text)


def signal(today):
    """(direction, date of last completed bar). Direction is 'call', 'put' or None."""
    params = {"symbols": UNDERLYING, "timeframe": "1Day", "feed": "iex", "adjustment": "split",
              "start": str(today - timedelta(days=SLOW * 3)), "limit": 10000}
    bars = [b for page in pages(STOCK_URL, params, "bars") for b in page.get(UNDERLYING, [])]
    bars = [b for b in bars if b["t"][:10] < str(today)]  # completed days only
    if len(bars) < SLOW or (today - date.fromisoformat(bars[-1]["t"][:10])).days > 5:
        return None, "", 0
    closes = [float(b["c"]) for b in bars]
    fast, slow = statistics.fmean(closes[-FAST:]), statistics.fmean(closes[-SLOW:])
    direction = "call" if fast > slow else "put" if fast < slow else None
    return direction, bars[-1]["t"][:10], closes[-1]


def quote(snap, now):
    """(bid, ask) if the quote is usable, else None."""
    q = (snap or {}).get("latestQuote")
    if not q or now - parse_time(q["t"]) > timedelta(minutes=20):
        return None
    bid, ask = float(q["bp"]), float(q["ap"])
    return (bid, ask) if 0 < bid <= ask else None


def choose_spread(direction, price, budget, today, now):
    window = {"expiration_date_gte": str(today + timedelta(days=DTE_MIN)),
              "expiration_date_lte": str(today + timedelta(days=DTE_MAX)), "type": direction,
              "strike_price_gte": round(price * 0.85), "strike_price_lte": round(price * 1.15)}
    interest = {c["symbol"]: int(c.get("open_interest") or 0)
                for page in pages(TRADE_URL + "/v2/options/contracts",
                                  {**window, "underlying_symbols": UNDERLYING, "limit": 10000},
                                  "option_contracts")
                for c in page}
    chain = {}
    for page in pages(f"{CHAIN_URL}/{UNDERLYING}",
                      {**window, "feed": "indicative", "limit": 1000}, "snapshots"):
        chain.update(page)

    legs = []
    for symbol, snap in chain.items():
        q, delta = quote(snap, now), (snap.get("greeks") or {}).get("delta")
        if not q or delta is None or interest.get(symbol, 0) < MIN_OPEN_INTEREST:
            continue
        mid = sum(q) / 2
        if (q[1] - q[0]) / mid > MAX_SPREAD_PCT:
            continue
        raw = symbol[-15:]  # YYMMDD + C/P + strike * 1000
        expiry = datetime.strptime(raw[:6], "%y%m%d").date()
        legs.append({"symbol": symbol, "expiry": expiry, "strike": int(raw[7:]) / 1000,
                     "delta": abs(float(delta)), "mid": mid})

    # Try expiries closest to the target first
    for expiry in sorted({x["expiry"] for x in legs}, key=lambda d: abs((d - today).days - DTE_TARGET)):
        same = [x for x in legs if x["expiry"] == expiry]
        long = min(same, key=lambda x: abs(x["delta"] - LONG_DELTA))
        if abs(long["delta"] - LONG_DELTA) > 0.07:
            continue
        fits = []
        for short in same:
            width = (short["strike"] - long["strike"]) * (1 if direction == "call" else -1)
            debit = round(long["mid"] - short["mid"], 2)
            if (width > 0 and short["delta"] >= MIN_SHORT_DELTA and 0 < debit
                    and debit <= width * MAX_DEBIT_TO_WIDTH and debit * 100 <= budget):
                fits.append((width, short, debit))
        if fits:
            width, short, debit = max(fits, key=lambda f: f[0])  # widest that fits
            return {"long": long["symbol"], "short": short["symbol"], "expiry": str(expiry),
                    "direction": direction, "width": width, "debit": debit,
                    "qty": int(budget // (debit * 100))}
    return None


def submit(state, kind, spread, limit, reason):
    """Save the order ID first, then send, so a crash cannot duplicate the order."""
    buying = kind == "open"
    coid = f"qqq-{kind}-{int(time.time())}"
    state["pending"] = {"id": coid, "kind": kind, "spread": spread}
    save_state(state)
    api("POST", TRADE_URL + "/v2/orders", body={
        "order_class": "mleg", "qty": str(spread["qty"]), "type": "limit", "time_in_force": "day",
        "limit_price": f"{limit:.2f}", "client_order_id": coid,
        "legs": [
            {"symbol": spread["long"], "ratio_qty": "1", "side": "buy" if buying else "sell",
             "position_intent": "buy_to_open" if buying else "sell_to_close"},
            {"symbol": spread["short"], "ratio_qty": "1", "side": "sell" if buying else "buy",
             "position_intent": "sell_to_open" if buying else "buy_to_close"}]})
    record(kind + " sent", reason, spread["long"], spread["short"], spread["qty"], f"{limit:.2f}")
    log.info("Sent %s (%s) at %.2f", kind, reason, limit)


def resolve_pending(state):
    """Return True once no order is outstanding."""
    p = state["pending"]
    if not p:
        return True
    try:
        o = api("GET", TRADE_URL + "/v2/orders:by_client_order_id", {"client_order_id": p["id"]})
    except RuntimeError as e:
        if "Alpaca 404" not in str(e):
            raise
        state["pending"] = None
        return True
    if o["status"] not in ("filled", "canceled", "expired", "rejected"):
        try:
            api("DELETE", f"{TRADE_URL}/v2/orders/{o['id']}")
        except ValueError:
            pass
        return False
    filled, spread = int(float(o.get("filled_qty") or 0)), p["spread"]
    if filled:
        price = abs(float(o["filled_avg_price"]))
        record(p["kind"] + " filled", o["status"], spread["long"], spread["short"], filled, price)
        email(f"QQQ {p['kind']} filled", f"{spread['long']} / {spread['short']} x{filled} at {price:.2f}")
        today = datetime.now(timezone.utc).date().isoformat()
        trade = {"id": f"{spread['long']}/{spread['short']}", "symbol": UNDERLYING,
                 "kind": f"{spread['direction']} spread", "mult": 100}
        if p["kind"] == "open":
            state["position"] = {**spread, "qty": filled, "debit": price, "peak_mid": price,
                                 "stop_level": price * (1 - STOP_LOSS), "opened": today}
            trk.track(open_positions=[{**trade, "opened": today, "qty": filled,
                                       "entry_price": price, "price": price}])
        else:
            state["position"]["qty"] -= filled
            remaining = state["position"]["qty"]
            if remaining <= 0:
                trk.track(closed_positions=[{**trade, "qty": filled,
                                             "entry_price": spread["debit"],
                                             "opened": state["position"].get("opened", today),
                                             "price": price}])
                state["position"] = None
            else:
                trk.track(closed_positions=[{**trade, "qty": filled,
                                             "entry_price": spread["debit"],
                                             "opened": state["position"].get("opened", today),
                                             "price": price}])
    state["pending"] = None
    return True


def cycle(state, dry_run=False, now=None):
    now = now or datetime.now(timezone.utc)
    clock = api("GET", TRADE_URL + "/v2/clock")
    if not clock["is_open"]:
        return log.info("Market closed")
    today = date.fromisoformat(clock["timestamp"][:10])
    account = api("GET", TRADE_URL + "/v2/account")
    equity = float(account["equity"])
    if int(account.get("options_trading_level") or 0) < 3:
        return alert(state, "Account needs options level 3 for spreads")
    state["peak"] = max(state["peak"], equity)

    # Send the combined daily recap once per day (deduped via recap_sent_date.txt).
    if state.get("last_day") != str(today):
        state["last_day"] = str(today)
        if not dry_run and trk.recap_due():
            email("Daily recap", trk.daily_recap_text())
            trk.mark_recap_sent()

    if not dry_run and not resolve_pending(state):
        return save_state(state)

    held = {p["symbol"]: float(p["qty"]) for p in api("GET", TRADE_URL + "/v2/positions")}
    if UNDERLYING in held:
        return alert(state, f"{UNDERLYING} shares found (assignment or exercise?). Handle manually.")
    options = {s: q for s, q in held.items() if s.startswith(UNDERLYING) and len(s) > len(UNDERLYING)}
    pos = state["position"]
    expected = {pos["long"]: pos["qty"], pos["short"]: -pos["qty"]} if pos else {}
    if options != expected:
        return alert(state, f"Positions don't match the bot's records: {options} vs {expected}")

    direction, bar, price = signal(today)
    if price is not None:
        trk.record_eod("QQQ", price)  # latest completed daily close
    order = None
    if pos:
        snaps = api("GET", CHAIN_URL, {"symbols": f"{pos['long']},{pos['short']}",
                                       "feed": "indicative"}).get("snapshots", {})
        lq, sq = quote(snaps.get(pos["long"]), now), quote(snaps.get(pos["short"]), now)
        dte = (date.fromisoformat(pos["expiry"]) - today).days
        if not lq or not sq:
            alert(state, "No fresh quote for the open spread. Check it manually.")
            return save_state(state)
        mid = (sum(lq) - sum(sq)) / 2
        # Track the best mid seen since entry so the stop only ratchets up.
        pos["peak_mid"] = max(pos.get("peak_mid", 0.0), mid)
        # Daily mark of the open spread: unrealized P&L at today's mid.
        trk.track(open_positions=[{"id": f"{pos['long']}/{pos['short']}", "symbol": UNDERLYING,
                                   "kind": f"{pos['direction']} spread",
                                   "opened": pos.get("opened", bar), "qty": pos["qty"],
                                   "entry_price": pos["debit"], "price": mid, "mult": 100}])

        # Arm the trailing stop only after a minimum profit (covers fees).
        if (TRAIL_ARM_AT is not None and not pos.get("trail_armed")
                and mid >= pos["debit"] * TRAIL_ARM_AT):
            pos["trail_armed"] = True
            arm_stop = pos["debit"] * TRAIL_FLOOR if TRAIL_FLOOR is not None else pos["debit"] * (1 - STOP_LOSS)
            log.info("TRAILING STOP ARMED: %s spread paid %.2f, mid %.2f -> stop at %.2f (%.0f%% above debit)",
                     pos["direction"], pos["debit"], mid, arm_stop,
                     (TRAIL_FLOOR or (1 - STOP_LOSS)) * 100)

        if pos.get("trail_armed"):
            profit_mult = mid / pos["debit"]
            arm_mult = TRAIL_ARM_AT
            tighten_mult = arm_mult * TRAIL_TIGHTEN_AT
            if profit_mult >= tighten_mult:
                trail_pct = TRAIL_PCT_END
            elif profit_mult > arm_mult:
                frac = (profit_mult - arm_mult) / (tighten_mult - arm_mult)
                trail_pct = TRAIL_PCT_START - frac * (TRAIL_PCT_START - TRAIL_PCT_END)
            else:
                trail_pct = TRAIL_PCT_START
            trail_stop = pos["peak_mid"] * (1 - trail_pct)
            if TRAIL_FLOOR is not None:
                trail_stop = max(trail_stop, pos["debit"] * TRAIL_FLOOR)
            # Only ratchet up: never let the stop retreat on a pullback.
            stop_level = max(trail_stop, pos.get("stop_level", 0))
        else:
            stop_level = pos["debit"] * (1 - STOP_LOSS)

        # Notify when the stop level moves (ratchets up).
        prev_stop = pos.get("stop_level")
        if prev_stop is None or (stop_level - prev_stop) > 0.005:
            log.info("STOP LEVEL UPDATED: %s spread paid %.2f, mid %.2f, stop %.2f -> %.2f (%s)",
                     pos["direction"], pos["debit"], mid,
                     prev_stop if prev_stop else "none", stop_level,
                     "trailing" if pos.get("trail_armed") else "initial")
            pos["stop_level"] = stop_level
        reason = ("time exit" if dte <= DTE_EXIT else
                  "profit target" if mid >= pos["debit"] + (pos["width"] - pos["debit"]) * PROFIT_TARGET else
                  "stop loss" if mid <= stop_level else
                  "signal flip" if direction and direction != pos["direction"] else "")
        log.info("Holding %s spread: paid %.2f, now %.2f, %d DTE", pos["direction"], pos["debit"], mid, dte)
        if reason:
            natural = lq[0] - sq[1]
            credit = mid - (mid - natural) * min(state["attempts"] * 0.25, 1)
            order = ("close", pos, -max(round(credit, 2), 0.01), reason)
    elif equity <= state["peak"] * (1 - DRAWDOWN_HALT):
        alert(state, "Drawdown limit reached: no new entries")
    elif direction and state["entry_bar"] != bar:
        spread = choose_spread(direction, price, equity * RISK_PER_TRADE, today, now)
        if spread:
            order = ("open", spread, spread["debit"], f"{FAST}/{SLOW} signal")
        else:
            log.info("No %s spread passed the filters", direction)

    if order:
        kind, spread, limit, reason = order
        if STOP_FILE.exists():
            log.warning("STOP_QQQ.txt present, not sending %s", kind)
        elif dry_run:
            log.info("DRY RUN would %s %s / %s x%d at %.2f (%s)", kind, spread["long"],
                     spread["short"], spread["qty"], limit, reason)
        else:
            if kind == "open":
                state["entry_bar"] = bar
            else:
                state["attempts"] += 1
            submit(state, kind, spread, limit, reason)
    save_state(state)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--check", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    handlers = [logging.FileHandler(HERE / "qqq_bot.log")]
    if sys.stderr:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=handlers)
    lock = socket.socket()
    try:
        lock.bind(("127.0.0.1", 47655))
    except OSError:
        return log.error("The QQQ bot is already running")

    state = load_state()
    if args.check:
        global save_state, email
        save_state, email = lambda s: None, lambda *a: False
        cycle(state, dry_run=True)
        return log.info("Check finished (spread selection only runs while the market is open)")

    failures = 0
    while True:
        try:
            cycle(state, args.dry_run)
            failures = 0
        except Exception as e:
            failures += 1
            log.error("Check failed (%d in a row): %s", failures, e)
            if failures == 3:
                email("QQQ PROBLEM", f"Three checks failed. Latest error: {e}")
        time.sleep(CHECK_SECONDS)


if __name__ == "__main__":
    main()

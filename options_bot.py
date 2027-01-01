#!/usr/bin/env python3
"""Debit + credit spread PAPER bot for Alpaca. Needs live_bot.py in the same folder.

  python options_bot.py --check      # test keys, data and spread selection, no orders
  python options_bot.py --dry-run    # run continuously, no orders
  python options_bot.py              # run continuously with paper orders

A file named STOP.txt (SPY) or STOP_<symbol>.txt next to this script pauses ALL orders for that symbol.

SPY, QQQ   -> debit spreads (buy premium, directional)
IWM, DIA, XLK, TLT -> credit spreads (sell premium, theta)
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

from live_bot import TRADE_URL, api, email, parse_time  # paper trading address only
import trade_tracker as trk

# ---- Shared settings ----
UNDERLYING = "SPY"          # kept for dashboard compatibility (SPY chart/data)
SYMBOLS = ["SPY", "QQQ", "XLK", "TLT"]
DEBIT_SYMBOLS = ["SPY", "QQQ"]
CREDIT_SYMBOLS = ["XLK", "TLT"]  # only profitable credit symbols (2022–present backtest)

FAST, SLOW = 20, 50

# Debit spread settings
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

# Credit spread settings
CREDIT_DTE_MIN, CREDIT_DTE_TARGET, CREDIT_DTE_MAX = 35, 45, 60
CREDIT_DTE_EXIT = 14
CREDIT_SHORT_DELTA = 0.30          # sell option with ~30 delta
CREDIT_LONG_DELTA = 0.10           # buy protection with ~10 delta
CREDIT_SPREAD_WIDTH = 5.0          # $5 wide strikes
CREDIT_PROFIT_TARGET = 0.50        # close at 50% of credit received
CREDIT_STOP_MULT = 2.0             # stop if spread value reaches 2x credit
CREDIT_RISK_PER_TRADE = 0.10       # max loss per trade as share of equity

MAX_SPREAD_PCT = 0.10              # per-leg bid/ask width as a share of mid
MIN_OPEN_INTEREST = 500
CHECK_SECONDS = 300

STOCK_URL = "https://data.alpaca.markets/v2/stocks/bars"
CHAIN_URL = "https://data.alpaca.markets/v1beta1/options/snapshots"

HERE = Path(__file__).resolve().parent


def state_file(symbol):
    if symbol == "SPY":
        return HERE / "options_state.json"
    return HERE / f"options_state_{symbol.lower()}.json"


def stop_file(symbol):
    if symbol == "SPY":
        return HERE / "STOP.txt"
    return HERE / f"STOP_{symbol}.txt"


def decisions_file(symbol):
    if symbol == "SPY":
        return HERE / "options_decisions.csv"
    return HERE / f"options_decisions_{symbol.lower()}.csv"


def log_file(symbol):
    if symbol == "SPY":
        return HERE / "options_bot.log"
    return HERE / f"options_bot_{symbol.lower()}.log"


def pages(url, params, key):
    params = dict(params)
    while True:
        page = api("GET", url, params)
        yield page.get(key) or ([] if key == "option_contracts" else {})
        if not page.get("next_page_token"):
            return
        params["page_token"] = page["next_page_token"]


def load_state(state_file):
    base = {"position": None, "pending": None, "peak": 0, "entry_bar": "", "attempts": 0,
            "alerted": ""}
    if state_file.exists():
        base.update(json.loads(state_file.read_text()))
    return base


def save_state(state, state_file):
    tmp = state_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(state_file)


def record(symbol, *row):
    path = decisions_file(symbol)
    new = not path.exists()
    try:
        with open(path, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time_utc", "event", "reason", "long", "short", "qty", "net_price"])
            w.writerow([datetime.now(timezone.utc).isoformat(), *row])
    except OSError as e:
        logging.getLogger("options").warning("Could not write log: %s", e)


def alert(state, symbol, text):
    log = logging.getLogger("options")
    log.error(text)
    if state["alerted"] != text:  # email each problem once per symbol
        state["alerted"] = text
        email(f"OPTIONS {symbol}: needs attention", text)


def signal(symbol, today):
    """(direction, date of last completed bar). Direction is 'call', 'put' or None."""
    params = {"symbols": symbol, "timeframe": "1Day", "feed": "iex", "adjustment": "split",
              "start": str(today - timedelta(days=SLOW * 3)), "limit": 10000}
    bars = [b for page in pages(STOCK_URL, params, "bars") for b in page.get(symbol, [])]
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


# =====================================================================
# Debit spread (SPY, QQQ): buy OTM + sell further OTM, profit from direction
# =====================================================================

def choose_spread(direction, price, budget, today, now, symbol):
    window = {"expiration_date_gte": str(today + timedelta(days=DTE_MIN)),
              "expiration_date_lte": str(today + timedelta(days=DTE_MAX)), "type": direction,
              "strike_price_gte": round(price * 0.85), "strike_price_lte": round(price * 1.15)}
    interest = {c["symbol"]: int(c.get("open_interest") or 0)
                for page in pages(TRADE_URL + "/v2/options/contracts",
                                  {**window, "underlying_symbols": symbol, "limit": 10000},
                                  "option_contracts")
                for c in page}
    chain = {}
    for page in pages(f"{CHAIN_URL}/{symbol}",
                      {**window, "feed": "indicative", "limit": 1000}, "snapshots"):
        chain.update(page)

    legs = []
    for symbol_opt, snap in chain.items():
        q, delta = quote(snap, now), (snap.get("greeks") or {}).get("delta")
        if not q or delta is None or interest.get(symbol_opt, 0) < MIN_OPEN_INTEREST:
            continue
        mid = sum(q) / 2
        if (q[1] - q[0]) / mid > MAX_SPREAD_PCT:
            continue
        raw = symbol_opt[-15:]  # YYMMDD + C/P + strike * 1000
        expiry = datetime.strptime(raw[:6], "%y%m%d").date()
        legs.append({"symbol": symbol_opt, "expiry": expiry, "strike": int(raw[7:]) / 1000,
                     "delta": abs(float(delta)), "mid": mid})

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


# =====================================================================
# Credit spread (IWM, DIA, XLK, TLT): sell OTM + buy further OTM, profit from theta
# =====================================================================

def choose_credit_spread(direction, price, budget, today, now, symbol):
    """Sell OTM (~0.30 delta), buy further OTM (~0.10 delta) for a net credit."""
    window = {"expiration_date_gte": str(today + timedelta(days=CREDIT_DTE_MIN)),
              "expiration_date_lte": str(today + timedelta(days=CREDIT_DTE_MAX)), "type": direction,
              "strike_price_gte": round(price * 0.70), "strike_price_lte": round(price * 1.30)}
    interest = {c["symbol"]: int(c.get("open_interest") or 0)
                for page in pages(TRADE_URL + "/v2/options/contracts",
                                  {**window, "underlying_symbols": symbol, "limit": 10000},
                                  "option_contracts")
                for c in page}
    chain = {}
    for page in pages(f"{CHAIN_URL}/{symbol}",
                      {**window, "feed": "indicative", "limit": 1000}, "snapshots"):
        chain.update(page)

    legs = []
    for symbol_opt, snap in chain.items():
        q, delta = quote(snap, now), (snap.get("greeks") or {}).get("delta")
        if not q or delta is None or interest.get(symbol_opt, 0) < MIN_OPEN_INTEREST:
            continue
        mid = sum(q) / 2
        if (q[1] - q[0]) / mid > MAX_SPREAD_PCT:
            continue
        raw = symbol_opt[-15:]  # YYMMDD + C/P + strike * 1000
        expiry = datetime.strptime(raw[:6], "%y%m%d").date()
        legs.append({"symbol": symbol_opt, "expiry": expiry, "strike": int(raw[7:]) / 1000,
                     "delta": abs(float(delta)), "mid": mid})

    for expiry in sorted({x["expiry"] for x in legs}, key=lambda d: abs((d - today).days - CREDIT_DTE_TARGET)):
        same = [x for x in legs if x["expiry"] == expiry]
        if direction == "put":
            # Sell OTM put: delta ~ -0.30. Buy further OTM put: lower strike, delta ~ -0.10.
            short = min(same, key=lambda x: abs(x["delta"] - CREDIT_SHORT_DELTA))
            if abs(short["delta"] - CREDIT_SHORT_DELTA) > 0.07:
                continue
            long_candidates = [x for x in same if x["strike"] < short["strike"]
                               and abs(x["delta"]) <= CREDIT_LONG_DELTA + 0.03]
            if not long_candidates:
                continue
            long = min(long_candidates, key=lambda x: abs(abs(x["delta"]) - CREDIT_LONG_DELTA))
            width = short["strike"] - long["strike"]
        else:
            # Sell OTM call: delta ~ 0.30. Buy further OTM call: higher strike, delta ~ 0.10.
            short = min(same, key=lambda x: abs(x["delta"] - CREDIT_SHORT_DELTA))
            if abs(short["delta"] - CREDIT_SHORT_DELTA) > 0.07:
                continue
            long_candidates = [x for x in same if x["strike"] > short["strike"]
                               and abs(x["delta"]) <= CREDIT_LONG_DELTA + 0.03]
            if not long_candidates:
                continue
            long = min(long_candidates, key=lambda x: abs(x["delta"] - CREDIT_LONG_DELTA))
            width = long["strike"] - short["strike"]

        credit = round(short["mid"] - long["mid"], 2)
        max_loss = width - credit
        if credit <= 0 or max_loss <= 0 or width <= 0:
            continue
        if credit * 100 > budget * 2:  # sanity: don't oversize on huge credits
            continue

        qty = int(budget // (max_loss * 100))
        if qty < 1:
            qty = 1

        return {"long": long["symbol"], "short": short["symbol"], "expiry": str(expiry),
                "direction": direction, "width": width, "credit": credit,
                "max_loss": max_loss, "qty": qty}
    return None


# =====================================================================
# Order submission (shared, but legs differ by strategy)
# =====================================================================

def submit(state, kind, spread, limit, reason, symbol):
    """Save the order ID first, then send, so a crash cannot duplicate the order."""
    buying = kind == "open"
    coid = f"opt-{symbol.lower()}-{kind}-{int(time.time())}"
    state["pending"] = {"id": coid, "kind": kind, "spread": spread, "reason": reason}
    save_state(state, state_file(symbol))
    if symbol in CREDIT_SYMBOLS:
        # Credit spread: short leg is sold, long leg is bought (both to open).
        # Closing is the reverse: short leg bought back, long leg sold.
        legs = [
            {"symbol": spread["short"], "ratio_qty": "1",
             "side": "sell" if buying else "buy",
             "position_intent": "sell_to_open" if buying else "buy_to_close"},
            {"symbol": spread["long"], "ratio_qty": "1",
             "side": "buy" if buying else "sell",
             "position_intent": "buy_to_open" if buying else "sell_to_close"}]
    else:
        # Debit spread: long leg bought, short leg sold (both to open).
        legs = [
            {"symbol": spread["long"], "ratio_qty": "1", "side": "buy" if buying else "sell",
             "position_intent": "buy_to_open" if buying else "sell_to_close"},
            {"symbol": spread["short"], "ratio_qty": "1", "side": "sell" if buying else "buy",
             "position_intent": "sell_to_open" if buying else "buy_to_close"}]
    api("POST", TRADE_URL + "/v2/orders", body={
        "order_class": "mleg", "qty": str(spread["qty"]), "type": "limit", "time_in_force": "day",
        "limit_price": f"{limit:.2f}", "client_order_id": coid,
        "legs": legs})
    record(symbol, kind + " sent", reason, spread["long"], spread["short"], spread["qty"], f"{limit:.2f}")
    logging.getLogger("options").info("Sent %s (%s) at %.2f [%s]", kind, reason, limit, symbol)


def resolve_pending(state, symbol):
    """Return True once no order is outstanding."""
    p = state["pending"]
    if not p:
        return True
    try:
        o = api("GET", TRADE_URL + "/v2/orders:by_client_order_id", {"client_order_id": p["id"]})
    except RuntimeError as e:
        if "Alpaca 404" not in str(e):
            raise
        state["pending"] = None  # never reached Alpaca
        return True
    if o["status"] not in ("filled", "canceled", "expired", "rejected"):
        try:
            api("DELETE", f"{TRADE_URL}/v2/orders/{o['id']}")  # unfilled: cancel, then reprice
        except ValueError:
            pass  # success has an empty reply
        return False
    filled, spread = int(float(o.get("filled_qty") or 0)), p["spread"]
    if filled:
        price = abs(float(o["filled_avg_price"]))
        record(symbol, p["kind"] + " filled", o["status"], spread["long"], spread["short"], filled, price)
        email(f"OPTIONS {symbol} {p['kind']} filled", f"{spread['long']} / {spread['short']} x{filled} at {price:.2f}")
        today = datetime.now(timezone.utc).date().isoformat()
        trade = {"id": f"{spread['long']}/{spread['short']}", "symbol": symbol,
                 "kind": f"{spread['direction']} {'credit' if 'max_loss' in spread else 'debit'} spread",
                 "mult": 100}
        if p["kind"] == "open":
            base = {**spread, "qty": filled, "opened": today}
            if symbol in CREDIT_SYMBOLS:
                base.update({"credit": spread["credit"], "max_loss": spread["max_loss"],
                             "peak_credit": spread["credit"], "stop_credit": spread["credit"] * CREDIT_STOP_MULT})
                capital_required = round(spread["max_loss"] * 100 * filled, 2)
            else:
                base.update({"debit": price, "peak_mid": price,
                             "stop_level": price * (1 - STOP_LOSS)})
                capital_required = round(price * 100 * filled, 2)
            state["position"] = base
            trk.track(open_positions=[{**trade, "opened": today, "qty": filled,
                                       "entry_price": price, "price": price,
                                       "capital_required": capital_required}])
        else:
            entry_price = spread.get("debit", spread.get("credit", 0))
            if symbol in CREDIT_SYMBOLS:
                capital_required = round(spread.get("max_loss", 0) * 100 * filled, 2)
            else:
                capital_required = round(entry_price * 100 * filled, 2)
            state["position"]["qty"] -= filled
            remaining = state["position"]["qty"]
            if remaining <= 0:
                trk.track(closed_positions=[{**trade, "qty": filled,
                                             "entry_price": entry_price,
                                             "capital_required": capital_required,
                                             "opened": state["position"].get("opened", today),
                                             "price": price,
                                             "close_reason": p.get("reason", "")}])
                state["position"] = None
            else:
                trk.track(closed_positions=[{**trade, "qty": filled,
                                             "entry_price": entry_price,
                                             "capital_required": capital_required,
                                             "opened": state["position"].get("opened", today),
                                             "price": price,
                                             "close_reason": p.get("reason", "")}])
        state["attempts"] = 0
        state["alerted"] = ""
    state["pending"] = None
    return True


# =====================================================================
# Cycle: debit (SPY, QQQ) or credit (IWM, DIA, XLK, TLT)
# =====================================================================

def cycle(state, symbol, dry_run=False, now=None):
    now = now or datetime.now(timezone.utc)
    clock = api("GET", TRADE_URL + "/v2/clock")
    if not clock["is_open"]:
        return logging.getLogger("options").info("Market closed [%s]", symbol)
    today = date.fromisoformat(clock["timestamp"][:10])
    account = api("GET", TRADE_URL + "/v2/account")
    equity = float(account["equity"])
    if int(account.get("options_trading_level") or 0) < 3:
        return alert(state, symbol, "Account needs options level 3 for spreads")
    state["peak"] = max(state["peak"], equity)

    # Send the combined daily recap once per day (deduped with live_bot via recap_sent_date.txt).
    if state.get("last_day") != str(today):
        state["last_day"] = str(today)
        if not dry_run and trk.recap_due():
            email("Daily recap", trk.daily_recap_text())
            trk.mark_recap_sent()

    if not dry_run and not resolve_pending(state, symbol):
        return save_state(state, state_file(symbol))

    held = {p["symbol"]: float(p["qty"]) for p in api("GET", TRADE_URL + "/v2/positions")}
    if symbol in held:
        return alert(state, symbol, f"{symbol} shares found (assignment or exercise?). Handle manually.")
    options = {s: q for s, q in held.items() if s.startswith(symbol) and len(s) > len(symbol)}
    pos = state["position"]
    expected = {pos["long"]: pos["qty"], pos["short"]: -pos["qty"]} if pos else {}
    if options != expected:
        return alert(state, symbol, f"Positions don't match the bot's records: {options} vs {expected}")

    direction, bar, price = signal(symbol, today)
    if price is not None:
        trk.record_eod(symbol, price)  # latest completed daily close
    order = None

    if pos:
        snaps = api("GET", CHAIN_URL, {"symbols": f"{pos['long']},{pos['short']}",
                                       "feed": "indicative"}).get("snapshots", {})
        lq, sq = quote(snaps.get(pos["long"]), now), quote(snaps.get(pos["short"]), now)
        if not lq or not sq:
            alert(state, symbol, "No fresh quote for the open spread. Check it manually.")
            return save_state(state, state_file(symbol))

        if symbol in CREDIT_SYMBOLS:
            # ---- Credit spread management ----
            dte = (date.fromisoformat(pos["expiry"]) - today).days
            # cost to close = short leg value - long leg value (positive)
            cost_to_close = (sum(sq) - sum(lq)) / 2
            credit = pos["credit"]
            max_loss = pos["max_loss"]

            # Track the best (highest) credit seen since entry so the stop only ratchets up.
            pos["peak_credit"] = max(pos.get("peak_credit", credit), credit)

            # Daily mark of the open credit spread: unrealized P&L at today's mid.
            trk.track(open_positions=[{"id": f"{pos['long']}/{pos['short']}", "symbol": symbol,
                                       "kind": f"{pos['direction']} credit spread",
                                       "opened": pos.get("opened", bar), "qty": pos["qty"],
                                       "entry_price": credit, "price": cost_to_close, "mult": 100}])

            profit_target_val = credit * (1 - CREDIT_PROFIT_TARGET)
            stop_val = credit * CREDIT_STOP_MULT

            reason = ("time exit" if dte <= CREDIT_DTE_EXIT else
                      "profit target" if cost_to_close <= profit_target_val else
                      "stop loss" if cost_to_close >= stop_val else
                      "signal flip" if direction and direction != pos["direction"] else "")

            logging.getLogger("options").info("Holding %s credit spread: credit %.2f, now %.2f, %d DTE [%s]",
                         pos["direction"], credit, cost_to_close, dte, symbol)
            if reason:
                # Close: pay current spread value to buy it back.
                # Start at mid, concede toward natural on each retry.
                natural = sq[1] - lq[0]  # buy short at ask, sell long at bid
                debit_to_close = cost_to_close + (natural - cost_to_close) * min(state["attempts"] * 0.25, 1)
                order = ("close", pos, max(round(debit_to_close, 2), 0.01), reason)

        else:
            # ---- Debit spread management ----
            dte = (date.fromisoformat(pos["expiry"]) - today).days
            mid = (sum(lq) - sum(sq)) / 2
            # Track the best mid seen since entry so the stop only ratchets up.
            pos["peak_mid"] = max(pos.get("peak_mid", 0.0), mid)
            # Daily mark of the open spread: unrealized P&L at today's mid.
            trk.track(open_positions=[{"id": f"{pos['long']}/{pos['short']}", "symbol": symbol,
                                       "kind": f"{pos['direction']} spread",
                                       "opened": pos.get("opened", bar), "qty": pos["qty"],
                                       "entry_price": pos["debit"], "price": mid, "mult": 100}])

            # Arm the trailing stop only after a minimum profit (covers fees).
            if (TRAIL_ARM_AT is not None and not pos.get("trail_armed")
                    and mid >= pos["debit"] * TRAIL_ARM_AT):
                pos["trail_armed"] = True
                arm_stop = pos["debit"] * TRAIL_FLOOR if TRAIL_FLOOR is not None else pos["debit"] * (1 - STOP_LOSS)
                logging.getLogger("options").info("TRAILING STOP ARMED: %s spread paid %.2f, mid %.2f -> stop at %.2f (%.0f%% above debit) [%s]",
                     pos["direction"], pos["debit"], mid, arm_stop,
                     (TRAIL_FLOOR or (1 - STOP_LOSS)) * 100, symbol)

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
            if prev_stop is None or abs(stop_level - prev_stop) > 0.005:
                logging.getLogger("options").info("STOP LEVEL UPDATED: %s spread paid %.2f, mid %.2f, stop %.2f -> %.2f (%s) [%s]",
                     pos["direction"], pos["debit"], mid,
                     prev_stop if prev_stop else "none", stop_level,
                     "trailing" if pos.get("trail_armed") else "initial", symbol)
                pos["stop_level"] = stop_level
            reason = ("time exit" if dte <= DTE_EXIT else
                      "profit target" if mid >= pos["debit"] + (pos["width"] - pos["debit"]) * PROFIT_TARGET else
                      "stop loss" if mid <= stop_level else
                      "signal flip" if direction and direction != pos["direction"] else "")
            logging.getLogger("options").info("Holding %s spread: paid %.2f, now %.2f, %d DTE [%s]",
                         pos["direction"], pos["debit"], mid, dte, symbol)
            if reason:
                # Start at mid, then concede toward the natural price on each retry
                natural = lq[0] - sq[1]
                credit = mid - (mid - natural) * min(state["attempts"] * 0.25, 1)
                order = ("close", pos, -max(round(credit, 2), 0.01), reason)

    elif equity <= state["peak"] * (1 - DRAWDOWN_HALT):
        alert(state, symbol, "Drawdown limit reached: no new entries")
    elif direction and state["entry_bar"] != bar:
        if symbol in CREDIT_SYMBOLS:
            spread = choose_credit_spread(direction, price, equity * CREDIT_RISK_PER_TRADE,
                                          today, now, symbol)
        else:
            spread = choose_spread(direction, price, equity * RISK_PER_TRADE, today, now, symbol)
        if spread:
            order = ("open", spread, spread.get("debit", spread.get("credit", 0)),
                     f"{FAST}/{SLOW} signal")
        else:
            logging.getLogger("options").info("No %s spread passed the filters [%s]", direction, symbol)

    if order:
        kind, spread, limit, reason = order
        if stop_file(symbol).exists():
            logging.getLogger("options").warning("STOP file present, not sending %s [%s]", kind, symbol)
        elif dry_run:
            logging.getLogger("options").info("DRY RUN would %s %s / %s x%d at %.2f (%s) [%s]",
                     kind, spread["long"], spread["short"], spread["qty"], limit, reason, symbol)
        else:
            if kind == "open":
                state["entry_bar"] = bar  # one entry attempt per day per symbol
            else:
                state["attempts"] += 1
            submit(state, kind, spread, limit, reason, symbol)
    save_state(state, state_file(symbol))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--check", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    handlers = [logging.FileHandler(log_file("SPY"))]
    if sys.stderr:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=handlers)

    lock = socket.socket()
    try:
        lock.bind(("127.0.0.1", 47654))
    except OSError:
        return logging.getLogger("options").error("The options bot is already running")

    states = {s: load_state(state_file(s)) for s in SYMBOLS}

    if args.check:
        global save_state, email
        save_state = lambda s, f=None: None
        email = lambda *a: False
        for symbol in SYMBOLS:
            cycle(states[symbol], symbol, dry_run=True)
        return logging.getLogger("options").info("Check finished (spread selection only runs while the market is open)")

    failures = 0
    while True:
        try:
            clock = api("GET", TRADE_URL + "/v2/clock")
            if not clock["is_open"]:
                logging.getLogger("options").info("Market closed")
                time.sleep(CHECK_SECONDS)
                continue
            now = datetime.now(timezone.utc)
            for symbol in SYMBOLS:
                try:
                    cycle(states[symbol], symbol, args.dry_run, now=now)
                    failures = 0
                except Exception as e:
                    failures += 1
                    logging.getLogger("options").error("Check failed for %s (%d in a row): %s", symbol, failures, e)
                    if failures == 3:
                        email(f"OPTIONS {symbol} PROBLEM", f"Three checks failed. Latest error: {e}")
        except Exception as e:
            failures += 1
            logging.getLogger("options").error("Clock check failed (%d in a row): %s", failures, e)
            if failures == 3:
                email("OPTIONS PROBLEM", f"Three clock checks failed. Latest error: {e}")
        time.sleep(CHECK_SECONDS)


if __name__ == "__main__":
    main()

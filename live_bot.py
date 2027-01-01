#!/usr/bin/env python3
"""Live crypto PAPER trading bot for Alpaca. Standard library only.

  python live_bot.py --check        # test keys and data, send no orders
  python live_bot.py --test-email   # send one test email
  python live_bot.py --dry-run      # run continuously, send no orders
  python live_bot.py                # run continuously with paper orders

To pause all orders, create a file named STOP.txt next to this script.
While paused, the stop loss does not run either.
"""
import argparse
import csv
import json
import logging
import os
import smtplib
import socket
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
import trade_tracker as trk

# ---- Settings ----
SYMBOLS = ["BTC/USD", "ETH/USD"]
FAST, SLOW = 20, 50          # moving averages, in days
MAX_WEIGHT = 0.25            # share of the account per coin
STOP_LOSS = 0.15             # sell if price falls this far below average cost (initial stop before trailing arms)
TRAIL_ARM_AT = 1.05          # arm trailing stop only when price >= entry * this
TRAIL_PCT_START = 0.15       # trail 15% below peak when first armed
TRAIL_PCT_END = 0.08         # trail 8% below peak at double arm profit
TRAIL_TIGHTEN_AT = 2.0       # profit multiple where trail reaches TRAIL_PCT_END
TRAIL_FLOOR = 1.03           # never trail below entry * this (fee cushion)
LOSS_LIMIT = 0.05            # daily account drop that flags new buys
BLOCK_ON_LOSS_LIMIT = False  # False = flag only, True = also skip the buy
CHECK_SECONDS = 300          # how often to check

# Paper addresses only. This program has no live-money address.
TRADE_URL = "https://paper-api.alpaca.markets"
DATA_URL = "https://data.alpaca.markets/v1beta3/crypto/us"

HERE = Path(__file__).resolve().parent
STATE_FILE, STOP_FILE = HERE / "bot_state.json", HERE / "STOP.txt"
log = logging.getLogger("bot")

# Load secrets.env if present (keeps keys out of the source code)
env_file = HERE / "secrets.env"
if env_file.exists():
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def api(method, url, params=None, body=None):
    key, secret = os.environ.get("APCA_API_KEY_ID"), os.environ.get("APCA_API_SECRET_KEY")
    if not key or not secret:
        raise RuntimeError("Set APCA_API_KEY_ID and APCA_API_SECRET_KEY first")
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url, method=method, data=json.dumps(body).encode() if body else None,
        headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret,
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Alpaca {e.code}: {e.read().decode(errors='replace')[:300]}") from e


def email(subject, text):
    """Send an alert. Does nothing if email isn't set up; never crashes the bot."""
    user, password = os.environ.get("BOT_EMAIL"), os.environ.get("BOT_EMAIL_PASSWORD")
    if not user or not password:
        return False
    msg = EmailMessage()
    msg["From"], msg["To"] = user, os.environ.get("BOT_EMAIL_TO", user)
    msg["Subject"] = f"[paper bot] {subject}"
    msg.set_content(text)
    try:
        with smtplib.SMTP(os.environ.get("SMTP_HOST", "smtp.gmail.com"), 587, timeout=20) as s:
            s.starttls()
            s.login(user, password)
            s.send_message(msg)
        return True
    except Exception as e:
        log.warning("Email failed: %s", e)
        return False


def parse_time(text):
    # Alpaca can send nanoseconds, which older Python can't read, so keep whole seconds
    return datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def daily_closes(now):
    """Completed daily bars only: {symbol: [(start time, close), ...]}."""
    params = {"symbols": ",".join(SYMBOLS), "timeframe": "1Day", "limit": 10000,
              "start": (now - timedelta(days=SLOW * 3)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    out = {s: [] for s in SYMBOLS}
    while True:
        page = api("GET", DATA_URL + "/bars", params)
        for symbol, bars in (page.get("bars") or {}).items():
            out[symbol] += [(parse_time(b["t"]), float(b["c"])) for b in bars
                            if parse_time(b["t"]) + timedelta(days=1) <= now]
        if not page.get("next_page_token"):
            return {s: sorted(v) for s, v in out.items()}
        params["page_token"] = page["next_page_token"]


def record(row):
    path = HERE / "decisions.csv"
    new = not path.exists()
    try:
        with open(path, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time_utc", "symbol", "action", "reason", "price", "limit_flag", "equity"])
            w.writerow(row)
    except OSError as e:  # for example, the file is open in Excel
        log.warning("Could not write decisions.csv: %s", e)


def load_state():
    base = {"stopped": [], "last_buy": {}, "bar": "", "equity_at_bar": None, "limit_hit": False,
        "position_meta": {}}
    if STATE_FILE.exists():
        base.update(json.loads(STATE_FILE.read_text()))
    return base


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_FILE)


def cycle(state, dry_run=False, now=None):
    """One check: read the account and prices, then act on the rules."""
    now = now or datetime.now(timezone.utc)
    account = api("GET", TRADE_URL + "/v2/account")
    equity = float(account["equity"])
    cash = float(account.get("non_marginable_buying_power", account["cash"]))
    held = {p["symbol"].replace("/", ""): p for p in api("GET", TRADE_URL + "/v2/positions")}
    pending = {o["symbol"].replace("/", "")
               for o in api("GET", TRADE_URL + "/v2/orders", {"status": "open"})}
    history = daily_closes(now)
    quotes = api("GET", DATA_URL + "/latest/quotes", {"symbols": ",".join(SYMBOLS)})["quotes"]

    newest = max((h[-1][0] for h in history.values() if h), default=None)
    if newest and newest.isoformat() > state["bar"]:  # a new day has completed
        before = state["equity_at_bar"]
        state["limit_hit"] = bool(before) and equity / before - 1 <= -LOSS_LIMIT
        state["bar"], state["equity_at_bar"] = newest.isoformat(), equity
        log.info("Daily summary: Equity $%.2f, cash $%.2f", equity, cash)
        if not dry_run and trk.recap_due():
            email("Daily recap", trk.daily_recap_text())
            trk.mark_recap_sent()

    track_open, track_close, just_sold = [], [], set()
    for symbol in SYMBOLS:
        key, hist, quote = symbol.replace("/", ""), history[symbol], quotes.get(symbol)
        # Never act on missing or old data
        if len(hist) < SLOW or now - hist[-1][0] > timedelta(hours=50):
            log.warning("%s: daily history is short or stale, skipping", symbol)
            continue
        if not quote or now - parse_time(quote["t"]) > timedelta(minutes=10) or float(quote["bp"]) <= 0:
            log.warning("%s: live price is missing or stale, skipping", symbol)
            continue
        if key in pending:
            log.info("%s: an order is still open, waiting", symbol)
            continue

        price = float(quote["bp"])
        closes = [c for _, c in hist]
        uptrend = statistics.fmean(closes[-FAST:]) > statistics.fmean(closes[-SLOW:])
        if not uptrend and symbol in state["stopped"]:
            state["stopped"].remove(symbol)

        position, order, reason, flag = held.get(key), None, "", ""
        if position:
            track_open.append({"id": key, "symbol": symbol, "kind": "crypto",
                               "opened": (state["bar"] or "")[:10] or now.date().isoformat(),
                               "qty": float(position.get("qty_available", position["qty"])),
                               "entry_price": float(position["avg_entry_price"]), "price": price,
                               "mult": 1})
        # Ignore leftovers worth under $1
        if position and float(position["qty"]) * price >= 1:
            entry = float(position["avg_entry_price"])
            meta = state["position_meta"].get(key)
            if meta is None:
                meta = {"peak": price, "trail_armed": False, "stop_level": None,
                        "entry_price": entry}
                state["position_meta"][key] = meta
            meta["peak"] = max(meta.get("peak", price), price)

            # Arm the trailing stop only after a minimum profit (covers fees).
            if (TRAIL_ARM_AT is not None and not meta.get("trail_armed")
                    and price >= entry * TRAIL_ARM_AT):
                meta["trail_armed"] = True
                arm_stop = entry * TRAIL_FLOOR if TRAIL_FLOOR is not None else entry * (1 - STOP_LOSS)
                meta["stop_level"] = arm_stop
                log.info("TRAILING STOP ARMED: %s entry %.2f, price %.2f -> stop at %.2f (%.0f%% above entry)",
                         symbol, entry, price, arm_stop,
                         (TRAIL_FLOOR or (1 - STOP_LOSS)) * 100)

            if meta.get("trail_armed"):
                profit_mult = price / entry
                arm_mult = TRAIL_ARM_AT
                tighten_mult = arm_mult * TRAIL_TIGHTEN_AT
                if profit_mult >= tighten_mult:
                    trail_pct = TRAIL_PCT_END
                elif profit_mult > arm_mult:
                    frac = (profit_mult - arm_mult) / (tighten_mult - arm_mult)
                    trail_pct = TRAIL_PCT_START - frac * (TRAIL_PCT_START - TRAIL_PCT_END)
                else:
                    trail_pct = TRAIL_PCT_START
                trail_stop = meta["peak"] * (1 - trail_pct)
                if TRAIL_FLOOR is not None:
                    trail_stop = max(trail_stop, entry * TRAIL_FLOOR)
                stop_level = trail_stop
            else:
                stop_level = entry * (1 - STOP_LOSS)

            # Notify when the stop level moves (ratchets up).
            prev_stop = meta.get("stop_level")
            if prev_stop is None or abs(stop_level - prev_stop) > 0.005:
                log.info("STOP LEVEL UPDATED: %s entry %.2f, price %.2f, peak %.2f, stop %.2f -> %.2f (%s)",
                         symbol, entry, price, meta["peak"], prev_stop if prev_stop else "none",
                         stop_level, "trailing" if meta.get("trail_armed") else "initial")
                meta["stop_level"] = stop_level
            state["position_meta"][key] = meta

            if price <= stop_level:
                reason = "stop loss"
            elif not uptrend:
                reason = "trend ended"
            if reason:
                order = {"side": "sell", "qty": position.get("qty_available", position["qty"])}
        elif uptrend and symbol not in state["stopped"] and state["last_buy"].get(symbol) != state["bar"]:
            reason = "uptrend"
            flag = "WOULD BLOCK" if state["limit_hit"] else ""
            amount = min(equity * MAX_WEIGHT, cash * 0.99)  # leave room for price movement
            if flag and BLOCK_ON_LOSS_LIMIT:
                record([now.isoformat(), symbol, "buy skipped", reason, price, flag, equity])
                state["last_buy"][symbol] = state["bar"]
                continue
            if amount >= 10:
                order = {"side": "buy", "notional": f"{amount:.2f}"}

        if not order:
            log.info("%s: hold (price %.2f, trend %s)", symbol, price, "up" if uptrend else "down")
            continue
        action = order["side"]
        if STOP_FILE.exists():
            log.warning("%s: STOP.txt present, not sending %s", symbol, action)
            continue
        if dry_run:
            log.info("%s: DRY RUN would %s (%s) %s", symbol, action, reason, flag)
            continue

        if action == "buy":
            state["last_buy"][symbol] = state["bar"]  # saved first, so a crash can't double buy
            cash -= float(order["notional"])
        elif reason == "stop loss" and symbol not in state["stopped"]:
            state["stopped"].append(symbol)
        state["position_meta"].pop(key, None)  # position closed, drop its stop metadata
        save_state(state)
        order.update(symbol=symbol, type="market", time_in_force="ioc",
                     client_order_id=f"bot-{key}-{action}-{int(now.timestamp())}")
        api("POST", TRADE_URL + "/v2/orders", body=order)
        record([now.isoformat(), symbol, action + " sent", reason, price, flag, equity])
        opened = (state["bar"] or "")[:10] or now.date().isoformat()
        if action == "buy":
            trk.track(open_positions=[{"id": key, "symbol": symbol, "kind": "crypto",
                                       "opened": opened, "qty": float(order["notional"]) / price,
                                       "entry_price": price, "price": price, "mult": 1}])
        else:  # sell
            just_sold.add(key)
            trk.track(closed_positions=[{"id": key, "symbol": symbol, "kind": "crypto",
                                         "opened": opened, "qty": float(position["qty"]),
                                         "entry_price": float(position["avg_entry_price"]),
                                         "price": price, "mult": 1}])
        log.info("%s: sent %s (%s) %s", symbol, action, reason, flag)
        email(f"{action} {symbol} sent", f"Reason: {reason}\nPrice about ${price:,.2f}\n{flag}\n"
              "Check the Alpaca paper dashboard for the fill.")
    eod = {s: history[s][-1][1] for s in SYMBOLS if history.get(s)}
    for t in trk.open_trades():
        if t["symbol"].replace("/", "") not in held and t["id"] not in just_sold:
            quote = quotes.get(t["symbol"])
            price = float(quote["bp"]) if quote else float(t["entry_price"])
            track_close.append({"id": t["id"], "symbol": t["symbol"], "kind": t["kind"],
                                "opened": t["opened"], "qty": float(t["qty"]),
                                "entry_price": float(t["entry_price"]), "price": price,
                                "mult": 1})
    trk.track(eod=eod, open_positions=track_open, closed_positions=track_close)
    save_state(state)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--check", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--test-email", action="store_true")
    args = p.parse_args()

    handlers = [logging.FileHandler(HERE / "bot.log")]
    if sys.stderr:  # pythonw on Windows has no console
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=handlers)

    if args.test_email:
        log.info("Test email %s", "sent" if email("test", "Email alerts work.") else "NOT sent")
        return

    # Only one copy may run at a time, or orders could be doubled
    lock = socket.socket()
    try:
        lock.bind(("127.0.0.1", 47653))
    except OSError:
        log.error("The bot is already running")
        return

    state, failures = load_state(), 0
    if args.check:
        # A throwaway copy of the state, and nothing is saved or sent
        global save_state
        save_state = lambda s: None
        cycle(json.loads(json.dumps(state)), dry_run=True)
        log.info("Check finished")
        return

    log.info("Started (%s)", "dry run" if args.dry_run else "paper orders ON")
    while True:
        try:
            cycle(state, args.dry_run)
            if failures >= 3:
                email("recovered", "The bot is working again.")
            failures = 0
        except Exception as e:
            failures += 1
            log.error("Check failed (%d in a row): %s", failures, e)
            if failures == 3:
                email("PROBLEM", f"Three checks in a row failed. Latest error: {e}")
        time.sleep(CHECK_SECONDS)


if __name__ == "__main__":
    main()

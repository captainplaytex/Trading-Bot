#!/usr/bin/env python3
"""Credit spread backtest. Alternative to debit spreads.

Sells premium (theta works in your favor) instead of buying it.

  python credit_backtest.py --symbol IWM --no-halt
  python credit_backtest.py --symbol DIA --put-filter

Needs yfinance. Sends no orders.
"""
import argparse
import csv
import math
import statistics
from collections import defaultdict
from datetime import date, timedelta
from statistics import NormalDist

N = NormalDist().cdf
RATE = 0.04
MIN_VOL = 0.10

# Credit spread settings
DTE_MIN, DTE_TARGET, DTE_MAX = 35, 45, 60
DTE_EXIT = 14
SHORT_DELTA = 0.30   # sell option with ~30 delta
LONG_DELTA = 0.10    # buy protection with ~10 delta
SPREAD_WIDTH = 5.0   # $5 wide strikes
PROFIT_TARGET = 0.50  # close at 50% of credit
STOP_MULT = 2.0       # stop if spread value reaches 2x credit
RISK_PER_TRADE = 0.10 # max loss per trade as share of equity
DRAWDOWN_HALT = 0.20


def price_delta(kind, spot, strike, days, vol):
    """Black-Scholes value and delta."""
    t = max(days, 0.5) / 365
    d1 = (math.log(spot / strike) + (RATE + vol * vol / 2) * t) / (vol * math.sqrt(t))
    d2 = d1 - vol * math.sqrt(t)
    discounted = strike * math.exp(-RATE * t)
    if kind == "call":
        val = spot * N(d1) - discounted * N(d2)
        return val, N(d1)
    val = discounted * N(-d2) - spot * N(-d1)
    return val, -N(-d1)  # put delta is negative


def choose_credit(kind, spot, vol, budget):
    """Choose a credit spread: short OTM, long further OTM for protection.

    kind: 'call' (bearish) or 'put' (bullish)
    Returns dict with short, long, width, credit, max_loss, qty
    """
    strikes = [round(k, 0) for k in range(int(spot * 0.70), int(spot * 1.30) + 1)]
    legs = {}
    for k in strikes:
        val, delta = price_delta(kind, spot, k, DTE_TARGET, vol)
        legs[k] = (val, delta)

    if kind == "call":
        # Call delta is positive. Short OTM call: delta ~0.30
        short = min(legs, key=lambda k: abs(legs[k][1] - SHORT_DELTA))
        # Long call further OTM: higher strike, lower delta ~0.10
        long_candidates = [k for k in strikes if k > short and abs(legs[k][1]) <= LONG_DELTA + 0.02]
        if not long_candidates:
            return None
        long = min(long_candidates, key=lambda k: abs(legs[k][1] - LONG_DELTA))
        width = long - short
        credit = legs[short][0] - legs[long][0]
        max_loss = width - credit
    else:
        # Put delta is negative. Short OTM put: delta ~-0.30
        short = min(legs, key=lambda k: abs(legs[k][1] - (-SHORT_DELTA)))
        # Long put further OTM: lower strike, delta closer to 0 (~-0.10)
        long_candidates = [k for k in strikes if k < short and abs(legs[k][1]) <= LONG_DELTA + 0.02]
        if not long_candidates:
            return None
        long = min(long_candidates, key=lambda k: abs(legs[k][1] - (-LONG_DELTA)))
        width = short - long
        credit = legs[short][0] - legs[long][0]
        max_loss = width - credit

    if credit <= 0 or max_loss <= 0:
        return None

    qty = int(budget // (max_loss * 100))
    if qty < 1:
        qty = 1

    return {"short": short, "long": long, "width": width, "credit": credit,
            "max_loss": max_loss, "qty": qty, "kind": kind}


def spread_value(kind, short, long, spot, days, vol):
    """Current value of the credit spread (cost to buy it back)."""
    short_val, _ = price_delta(kind, spot, short, days, vol)
    long_val, _ = price_delta(kind, spot, long, days, vol)
    return short_val - long_val


def run(bars, vol_mult=1.15, cost=1.0, cash=5000.0, halt=True, open_out=None, put_filter=False):
    closes = [c for _, c in bars]
    pos, trades, curve, peak, halted = None, [], [], cash, None

    for i in range(50, len(bars)):
        day, spot = bars[i]
        returns = [math.log(closes[j] / closes[j - 1]) for j in range(i - 19, i + 1)]
        vol = max(statistics.stdev(returns) * math.sqrt(252) * vol_mult, MIN_VOL)
        fast = statistics.fmean(closes[i - 20:i])
        slow = statistics.fmean(closes[i - 50:i])
        bullish = fast > slow

        # Optional put filter: puts only below 200-day MA
        if put_filter and i >= 200:
            ma200 = statistics.fmean(closes[i - 200:i])
            if bullish and closes[i - 1] >= ma200:
                bullish = False

        if pos:
            left = (pos["expiry"] - day).days
            current_val = spread_value(pos["kind"], pos["short"], pos["long"], spot, left, vol)

            profit_target_val = pos["credit"] * (1 - PROFIT_TARGET)
            stop_val = pos["credit"] * STOP_MULT

            reason = ("time exit" if left <= DTE_EXIT else
                      "profit target" if current_val <= profit_target_val else
                      "stop loss" if current_val >= stop_val else
                      "signal flip" if (bullish and pos["kind"] == "call") or (not bullish and pos["kind"] == "put") else "")

            if reason:
                # Close: pay current_val to buy back.
                # P&L = credit received at open - cost to close now - costs
                pnl = (pos["credit"] - current_val) * 100 * pos["qty"] - cost * pos["qty"]
                cash -= current_val * 100 * pos["qty"]  # pay to close the spread
                trades.append({"entry": pos["day"], "exit": day, "type": pos["kind"],
                               "qty": pos["qty"], "credit": round(pos["credit"], 2),
                               "exit_value": round(current_val, 2), "reason": reason,
                               "pnl": round(pnl, 2),
                               "capital_required": round(pos["max_loss"] * 100 * pos["qty"], 2)})
                pos = None

        # Equity = cash (includes credit received at open) - current liability to close
        equity = cash
        if pos:
            liability = spread_value(pos["kind"], pos["short"], pos["long"], spot,
                                     (pos["expiry"] - day).days, vol) * 100 * pos["qty"]
            equity = cash - liability

        peak = max(peak, equity)
        stop_entries = halt and equity <= peak * (1 - DRAWDOWN_HALT)
        if stop_entries and not halted:
            halted = day

        if not pos and not (halt and halted):
            kind = "put" if bullish else "call"
            spread = choose_credit(kind, spot, vol, equity * RISK_PER_TRADE)
            if spread:
                # Receive credit upfront (cash increases). Liability = spread value.
                cash += spread["credit"] * 100 * spread["qty"]
                pos = {**spread, "day": day,
                       "expiry": day + timedelta(days=DTE_TARGET)}
                curve.append((day, equity))
                continue
        curve.append((day, equity))

    if pos and open_out is not None:
        left = (pos["expiry"] - bars[-1][0]).days
        val = spread_value(pos["kind"], pos["short"], pos["long"], bars[-1][1], left, vol)
        pnl = (pos["credit"] - val) * 100 * pos["qty"]
        open_out.append({"entry": pos["day"], "type": pos["kind"], "qty": pos["qty"],
                         "credit": round(pos["credit"], 2), "value": round(val, 2),
                         "pnl": round(pnl, 2),
                         "capital_required": round(pos["max_loss"] * 100 * pos["qty"], 2)})
    return trades, curve, halted


def stats(trades, curve, start=5000.0):
    peak, worst = start, 0.0
    for _, v in curve:
        peak = max(peak, v)
        worst = min(worst, v / peak - 1)
    wins = [t["pnl"] for t in trades if t["pnl"] > 0]
    losses = [t["pnl"] for t in trades if t["pnl"] <= 0]
    return {"trades": len(trades), "win rate": f"{len(wins) / len(trades):.0%}" if trades else "n/a",
            "average win": f"${statistics.fmean(wins):,.0f}" if wins else "n/a",
            "average loss": f"${statistics.fmean(losses):,.0f}" if losses else "n/a",
            "average net per trade": f"${statistics.fmean(t['pnl'] for t in trades):+,.0f}" if trades else "n/a",
            "final equity": f"${curve[-1][1]:,.0f}", "total return": f"{curve[-1][1] / start - 1:+.1%}",
            "max drawdown": f"{worst:.1%}"}


def download(symbol, start="2016-01-01"):
    import yfinance as yf
    ticker = yf.Ticker(symbol)
    hist = ticker.history(start=start, end=str(date.today() - timedelta(days=1)), interval="1d")
    out = []
    for ts, row in hist.iterrows():
        d = ts.date() if hasattr(ts, "date") else date.fromisoformat(str(ts)[:10])
        out.append((d, float(row["Close"])))
    return out


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--symbol", default="IWM")
    p.add_argument("--no-halt", action="store_true")
    p.add_argument("--cost", type=float, default=1.0)
    p.add_argument("--put-filter", action="store_true")
    p.add_argument("--start", default="2016-01-01", help="Start date YYYY-MM-DD")
    p.add_argument("--demo", action="store_true")
    args = p.parse_args()
    if args.demo:
        import random
        rng, price, bars = random.Random(1), 400.0, []
        for i in range(1500):
            price *= math.exp(rng.gauss(0.0003, 0.011))
            bars.append((date(2019, 1, 1) + timedelta(days=i * 7 // 5), price))
        print("DEMO MODE: made-up prices.")
    else:
        bars = download(args.symbol, start=args.start)
    if len(bars) < 300:
        raise SystemExit(f"Only {len(bars)} days of data")

    trades, curve, halted = run(bars, cost=args.cost, halt=not args.no_halt, put_filter=args.put_filter)
    print(f"\nSymbol: {args.symbol}   Put filter: {'ON' if args.put_filter else 'off'}")
    print(f"{curve[0][0]} to {curve[-1][0]}   (credit spreads, option prices estimated)\n")
    for key, val in stats(trades, curve).items():
        print(f"  {key:24}{val:>12}")
    spy_bh = bars[-1][1] / bars[50][1] - 1
    print(f"  {'Buy and hold':24}{spy_bh:>+12.1%}")
    if halted:
        print(f"\n  Drawdown halt hit on {halted}")

    for label, key in (("By year", lambda t: t["exit"].year), ("By type", lambda t: t["type"]),
                       ("By exit reason", lambda t: t["reason"])):
        groups = defaultdict(list)
        for t in trades:
            groups[key(t)].append(t["pnl"])
        print(f"\n{label}")
        for name, pnl in sorted(groups.items()):
            print(f"  {str(name):16}{len(pnl):>4} trades   ${sum(pnl):>+10,.0f}")

    for mult in (1.0, 1.15, 1.3):
        t, c, _ = run(bars, vol_mult=mult, cost=args.cost, halt=not args.no_halt, put_filter=args.put_filter)
        print(f"  implied vol = {mult:.2f} x: {stats(t, c)['total return']:>9}")

    if trades:
        fname = f"{args.symbol.lower()}_credit_trades_filtered.csv" if args.put_filter else f"{args.symbol.lower()}_credit_trades.csv"
        with open(fname, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(trades[0]))
            w.writeheader()
            w.writerows(trades)
        print(f"\nSaved {fname}")


if __name__ == "__main__":
    main()

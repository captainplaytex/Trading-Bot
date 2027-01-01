#!/usr/bin/env python3
"""Backtest of qqq_bot.py rules. Real QQQ prices, ESTIMATED option prices.

  python qqq_backtest.py              # downloads QQQ history with your Alpaca keys
  python qqq_backtest.py --no-halt    # ignore the 20% drawdown halt
  python qqq_backtest.py --demo       # made-up prices, for testing

Needs qqq_bot.py in the same folder. Sends no orders.
"""
import argparse
import csv
import math
import random
import statistics
from collections import defaultdict
from datetime import date, timedelta
from statistics import NormalDist

import qqq_bot as bot

N = NormalDist().cdf
RATE = 0.04          # assumed flat interest rate
MIN_VOL = 0.10


def price_delta(kind, spot, strike, days, vol):
    """Black-Scholes value and absolute delta, no dividends."""
    t = max(days, 0.5) / 365
    d1 = (math.log(spot / strike) + (RATE + vol * vol / 2) * t) / (vol * math.sqrt(t))
    d2 = d1 - vol * math.sqrt(t)
    discounted = strike * math.exp(-RATE * t)
    if kind == "call":
        return spot * N(d1) - discounted * N(d2), N(d1)
    return discounted * N(-d2) - spot * N(-d1), N(-d1)


def choose(kind, spot, vol, budget):
    """Same selection rules as the live bot, on $1 strikes."""
    legs = {k: price_delta(kind, spot, k, bot.DTE_TARGET, vol)
            for k in range(int(spot * 0.85), int(spot * 1.15) + 1)}
    long = min(legs, key=lambda k: abs(legs[k][1] - bot.LONG_DELTA))
    best = None
    for k, (value, delta) in legs.items():
        width = (k - long) if kind == "call" else (long - k)
        debit = legs[long][0] - value
        if (width > 0 and delta >= bot.MIN_SHORT_DELTA and 0 < debit
                and debit <= width * bot.MAX_DEBIT_TO_WIDTH and debit * 100 <= budget
                and (not best or width > best["width"])):
            best = {"long": long, "short": k, "width": width, "debit": debit}
    return best


def value_of(pos, spot, days, vol):
    return (price_delta(pos["kind"], spot, pos["long"], days, vol)[0]
            - price_delta(pos["kind"], spot, pos["short"], days, vol)[0])


def run(bars, vol_mult=1.15, cost=5.0, cash=5000.0, halt=True, open_out=None, put_filter=False):
    """bars = [(date, close)]. Signals use closes before today; fills use today's close.

    cost = dollars lost to slippage and fees per spread, each way.
    """
    closes = [c for _, c in bars]
    pos, trades, curve, peak, halted = None, [], [], cash, None
    for i in range(bot.SLOW, len(bars)):
        day, spot = bars[i]
        returns = [math.log(closes[j] / closes[j - 1]) for j in range(i - 19, i + 1)]
        vol = max(statistics.stdev(returns) * math.sqrt(252) * vol_mult, MIN_VOL)
        fast = statistics.fmean(closes[i - bot.FAST:i])
        slow = statistics.fmean(closes[i - bot.SLOW:i])
        kind = "call" if fast > slow else "put" if fast < slow else None

        if pos:
            left = (pos["expiry"] - day).days
            now = value_of(pos, spot, left, vol)
            pos["peak_value"] = max(pos.get("peak_value", now), now)

            if (bot.TRAIL_ARM_AT is not None and not pos.get("trail_armed")
                    and now >= pos["debit"] * bot.TRAIL_ARM_AT):
                pos["trail_armed"] = True

            if pos.get("trail_armed"):
                profit_mult = now / pos["debit"]
                arm_mult = bot.TRAIL_ARM_AT
                tighten_mult = arm_mult * bot.TRAIL_TIGHTEN_AT
                if profit_mult >= tighten_mult:
                    trail_pct = bot.TRAIL_PCT_END
                elif profit_mult > arm_mult:
                    frac = (profit_mult - arm_mult) / (tighten_mult - arm_mult)
                    trail_pct = bot.TRAIL_PCT_START - frac * (bot.TRAIL_PCT_START - bot.TRAIL_PCT_END)
                else:
                    trail_pct = bot.TRAIL_PCT_START
                trail_stop = pos["peak_value"] * (1 - trail_pct)
                if bot.TRAIL_FLOOR is not None:
                    trail_stop = max(trail_stop, pos["debit"] * bot.TRAIL_FLOOR)
                stop_level = trail_stop
            else:
                stop_level = pos["debit"] * (1 - bot.STOP_LOSS)

            reason = ("time exit" if left <= bot.DTE_EXIT else
                      "profit target" if now >= pos["debit"] + (pos["width"] - pos["debit"]) * bot.PROFIT_TARGET else
                      "stop loss" if now <= stop_level else
                      "signal flip" if kind and kind != pos["kind"] else "")
            if reason:
                proceeds = max(now, 0) * 100 * pos["qty"] - cost * pos["qty"]
                cash += proceeds
                trades.append({"entry": pos["day"], "exit": day, "type": pos["kind"], "qty": pos["qty"],
                               "debit": round(pos["debit"], 2), "exit_value": round(now, 2),
                               "reason": reason, "pnl": round(proceeds - pos["paid"], 2)})
                pos = None

        equity = cash + (value_of(pos, spot, (pos["expiry"] - day).days, vol) * 100 * pos["qty"] if pos else 0)
        peak = max(peak, equity)
        stop_entries = halt and equity <= peak * (1 - bot.DRAWDOWN_HALT)
        if stop_entries and not halted:
            halted = day
        blocked = put_filter and kind == "put" and (i < 200 or closes[i - 1] >= statistics.fmean(closes[i - 200:i]))
        if not pos and kind and not blocked and not (halt and halted) and i < len(bars) - 1:
            spread = choose(kind, spot, vol, equity * bot.RISK_PER_TRADE)
            if spread:
                qty = int(equity * bot.RISK_PER_TRADE // (spread["debit"] * 100))
                paid = qty * (spread["debit"] * 100 + cost)
                cash -= paid
                pos = {**spread, "kind": kind, "qty": qty, "paid": paid, "day": day,
                       "expiry": day + timedelta(days=bot.DTE_TARGET),
                       "peak_value": spread["debit"]}
                equity -= cost * qty
        curve.append((day, equity))
    if pos and open_out is not None:
        value = value_of(pos, bars[-1][1], (pos["expiry"] - bars[-1][0]).days, vol) * 100 * pos["qty"]
        open_out.append({"entry": pos["day"], "type": pos["kind"], "qty": pos["qty"], "debit": round(pos["debit"], 2),
                         "value": round(value, 2), "pnl": round(value - pos["paid"], 2)})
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


def download(symbol):
    """Download daily close prices from Yahoo Finance (no API key needed)."""
    import yfinance as yf
    ticker = yf.Ticker(symbol)
    hist = ticker.history(start="2016-01-01",
                          end=str(date.today() - timedelta(days=1)), interval="1d")
    out = []
    for ts, row in hist.iterrows():
        d = ts.date() if hasattr(ts, "date") else date.fromisoformat(str(ts)[:10])
        out.append((d, float(row["Close"])))
    return out


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--symbol", default=bot.UNDERLYING, help="symbol to backtest (default QQQ)")
    p.add_argument("--no-halt", action="store_true")
    p.add_argument("--cost", type=float, default=5.0, help="dollars per spread, each way")
    p.add_argument("--put-filter", action="store_true", help="puts only below the 200-day average")
    p.add_argument("--demo", action="store_true", help="made-up prices, for testing")
    args = p.parse_args()
    if args.demo:
        rng, price, bars = random.Random(1), 400.0, []
        for i in range(1500):
            price *= math.exp(rng.gauss(0.0003, 0.011))
            bars.append((date(2019, 1, 1) + timedelta(days=i * 7 // 5), price))
        print("DEMO MODE: made-up prices. These results mean nothing.")
    else:
        bars = download(args.symbol)
    if len(bars) < 300:
        raise SystemExit(f"Only {len(bars)} days of data, not enough")

    trades, curve, halted = run(bars, cost=args.cost, halt=not args.no_halt, put_filter=args.put_filter)
    print(f"\n200-day put filter: {'ON' if args.put_filter else 'off'}")
    print(f"\nSymbol: {args.symbol}   {curve[0][0]} to {curve[-1][0]}   (option prices are estimates)\n")
    for key, val in stats(trades, curve).items():
        print(f"  {key:24}{val:>12}")
    print(f"  {'QQQ buy and hold':24}{bars[-1][1] / bars[bot.SLOW][1] - 1:>+12.1%}")
    if halted:
        print(f"\n  20% drawdown halt hit on {halted}: no trades after that. Try --no-halt too.")

    for label, key in (("By year", lambda t: t["exit"].year), ("By type", lambda t: t["type"]),
                       ("By exit reason", lambda t: t["reason"])):
        groups = defaultdict(list)
        for t in trades:
            groups[key(t)].append(t["pnl"])
        print(f"\n{label}")
        for name, pnl in sorted(groups.items()):
            print(f"  {str(name):16}{len(pnl):>4} trades   ${sum(pnl):>+10,.0f}")

    print("\nHow much the answer depends on the option price assumption:")
    for mult in (1.0, 1.15, 1.3):
        t, c, _ = run(bars, vol_mult=mult, cost=args.cost, halt=not args.no_halt, put_filter=args.put_filter)
        print(f"  implied vol = {mult:.2f} x recent vol: {stats(t, c)['total return']:>9}")

    if trades:
        with open(bot.HERE / (f"{args.symbol.lower()}_backtest_trades_filtered.csv" if args.put_filter else f"{args.symbol.lower()}_backtest_trades.csv"), "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(trades[0]))
            w.writeheader()
            w.writerows(trades)
        print("\nSaved trades file")


if __name__ == "__main__":
    main()

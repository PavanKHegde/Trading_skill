"""Intraday rules: one decision a day, at 10:15, in stocks with unusual volume. Pure functions, long only, no I/O, no clock.

Buy    at 10:15, when the first hour (09:15-10:15) ends
         - above the highest price of the last 20 sessions, so nobody who bought lately is waiting to sell,
         - with at least 2x the volume the stock usually has by then,
         - in the top 30% of the hour's own range, so the buyers are still there.
Stop   half the usual daily range below the entry.   Target   entry + 2 x risk.   Out by 15:05.
Only in the NIFTY 100 and Midcap 150, and only in stocks that pass intraday_checks. Most days have no trade.

Why so few trades. Until 1 Jan 2027 this file bought every close above the first 15 minutes' high, all day long. Large
stocks fall a little between the open and the close (0.08% on average, in every full year from 2017 to 2026), and a trade
of 8,000 rupees costs 0.37% with slippage, so each weak trade loses. On the NIFTY 100 from 25 Nov to 31 Dec 2026, with a
capital of 40,000, the old rules made 441 trades and lost 17,427 rupees; these made 14 and lost 192.

What is known about these rules (hourly candles, 2025 and 2026, every signal, after charges): 155 trades in the NIFTY 100
and Midcap 150, 44% won, -0.01% each, so about break-even (NIFTY 100 -0.14%, Midcap 150 +0.09%). In the Smallcap 250,
which was kept apart to test them, they lost 0.27% a trade, so small companies get no signal. Over ten years a break of
the 20-day high did not by itself lead to a further rise that day. So they avoid bad trades and are not a proven way to
earn. Also tried and dropped: gaps up and down, strength against the NIFTY 50, oversold stocks, entries at 11:15, and
selling short. A stop of a whole daily range did about as well, but its worst loss was twice as large (4% against 2%).
"""
from __future__ import annotations

import datetime as dt
import math

from shared.india_constants import SLIPPAGE

from . import intraday_checks, rules

DECIDE_AT = dt.time(10, 15)
EXIT_AT = dt.time(15, 5)
HOUR_CANDLES = 12
HIGH_DAYS = 20
RANGE_DAYS = 14
VOLUME_DAYS, MIN_VOLUME_DAYS = 20, 10
VOLUME_TIMES = 2.0
TOP_PART = 0.7                      # the close must be above this part of the first hour's range
STOP_PART = 0.5                     # of the usual daily range
MAX_CHASE_R = 0.1                   # paying more than this above the entry uses up what the trade can earn
STOP_LIMIT_PCT = 0.5                # the stop order's limit price sits this far below its trigger
SLIP = SLIPPAGE["largecap"]         # the replay buys and sells this much worse than the exact price

# NSE price steps by share price (circular NSE/CMTR/67133, from 15 Apr 2025): (below, step).
PRICE_STEPS = ((250, 0.01), (1000, 0.05), (5000, 0.10), (10000, 0.50), (20000, 1.0), (math.inf, 5.0))


def price_step(price: float) -> float:
    """A step Groww will accept. NSE fixes each stock's step from an earlier month's price, so near a
    boundary the wider step is used: it is valid under both."""
    return next(step for below, step in PRICE_STEPS if price * 1.2 < below)


def to_step(price: float) -> float:
    """Rounded down to a price that can be entered in an order."""
    step = price_step(price)
    return rules.r2(math.floor(price / step + 1e-6) * step)


def levels(entry: float, move: float) -> dict:
    """`move` is the usual daily range. Every price is one that can be typed into an order."""
    entry = rules.r2(entry)
    stop = to_step(entry - STOP_PART * move)
    risk = rules.r2(entry - stop)
    return {"entry": entry, "stop": stop, "risk": risk, "target": to_step(entry + rules.TARGET_R * risk),
            "max_price": to_step(entry + MAX_CHASE_R * risk)}


def stop_order(stop: float) -> dict:
    """Stop-loss order for Groww. The limit keeps a sudden spike from selling at any price at all."""
    return {"trigger": to_step(stop), "limit": to_step(stop * (1 - STOP_LIMIT_PCT / 100))}


def setup(daily: list[dict] | None) -> dict | None:
    """What can be known the evening before: {"level": highest price of 20 sessions, "move": usual daily range}."""
    if not daily or len(daily) < HIGH_DAYS:
        return None
    last = daily[-RANGE_DAYS:]
    return {"level": max(b["high"] for b in daily[-HIGH_DAYS:]),
            "move": rules.r2(sum(b["high"] - b["low"] for b in last) / len(last))}


def first_hour(candles: list[dict]) -> dict | None:
    """09:15-10:15 from the day's completed 5-minute candles, or None when it is not complete."""
    hour = [c for c in candles if c["t"].time() < DECIDE_AT]
    if len(hour) < HOUR_CANDLES:
        return None
    # Yahoo gives the first candle's volume on the day itself, and zero on later days, so it is never counted.
    return {"t": hour[-1]["t"] + rules.CANDLE, "close": hour[-1]["close"], "high": max(c["high"] for c in hour),
            "low": min(c["low"] for c in hour), "volume": sum(c["volume"] for c in hour[1:])}


def hour_volumes(candles: list[dict]) -> dict[dt.date, float]:
    """{day: volume of its first hour} for every day with a complete one."""
    days: dict[dt.date, list[dict]] = {}
    for c in candles:
        if c["t"].time() < DECIDE_AT:
            days.setdefault(c["t"].date(), []).append(c)
    return {d: hour["volume"] for d, bars in days.items() if (hour := first_hour(bars))}


def usual_volume(volumes: dict[dt.date, float], day: dt.date) -> float | None:
    past = [volumes[d] for d in sorted(volumes) if d < day][-VOLUME_DAYS:]
    return sum(past) / len(past) if len(past) >= MIN_VOLUME_DAYS and sum(past) else None


def scan(candles: list[dict], usual: float | None, daily: list[dict] | None) -> dict:
    """{"level", "move", "hour", "times": volume against the usual, "entry": {"t", "price"} or None, "problem"}."""
    plan, hour = setup(daily) or {"level": None, "move": None}, first_hour(candles)
    out = {**plan, "hour": hour, "times": hour["volume"] / usual if hour and usual else None, "entry": None,
           "problem": None}
    if not hour or plan["level"] is None:
        return out
    height = hour["high"] - hour["low"]
    if hour["close"] <= plan["level"]:
        out["problem"] = "the price was not above its highest price of 20 days"
    elif out["times"] is None:
        out["problem"] = "its usual volume is not known"
    elif out["times"] < VOLUME_TIMES:
        out["problem"] = f"only {out['times']:.1f} times the usual volume had traded, and it needs {VOLUME_TIMES:.0f} times"
    elif height <= 0 or (hour["close"] - hour["low"]) / height <= TOP_PART:
        out["problem"] = "the price had already fallen back from the morning's high"
    else:
        out["entry"] = {"t": hour["t"], "price": hour["close"]}
    return out


def day_exit(candles: list[dict], stop: float, target: float | None) -> dict | None:
    """First exit on one day, from the candles after the entry: stop, target, or the price at 15:05.

    The last candle can still be forming, so a target it touches only counts once a later one exists.
    """
    for i, c in enumerate(candles):
        if c["t"].time() >= EXIT_AT:
            return {"t": c["t"], "price": rules.r2(c["open"]), "reason": rules.TIME}
        hit = rules.candle_exit(c, stop, target, complete=i + 1 < len(candles))
        if hit:
            return {**hit, "t": c["t"]}
    return None


def past_trades(candles: list[dict], daily: list[dict], dates: list[dt.date] | None, config: dict) -> dict:
    """These rules and checks over past days, after charges and SLIP: {"trades": [...], "sessions": days}."""
    days: dict[dt.date, list[dict]] = {}
    for c in candles:
        days.setdefault(c["t"].date(), []).append(c)
    trades, sessions, volumes = [], 0, hour_volumes(candles)
    for day in sorted(days):
        bars, usual = days[day], usual_volume(volumes, day)
        if bars[-1]["t"].time() < EXIT_AT or usual is None:    # still running, cut short, or nothing to compare with
            continue
        sessions += 1
        before = [b for b in daily if b["date"] < day]
        found = scan(bars, usual, before)
        if not found["entry"] or intraday_checks.failed(
                intraday_checks.for_day(day, before, bars[0]["open"], dates, config)):
            continue
        p = levels(found["entry"]["price"], found["move"])
        qty = rules.quantity(p["entry"], p["stop"], config)
        out = day_exit([c for c in bars if c["t"] >= found["entry"]["t"]], p["stop"], p["target"])
        if qty and out:
            r = rules.result(p["entry"] * (1 + SLIP), out["price"] * (1 - SLIP), qty, p["stop"], day, day)
            trades.append({"t": found["entry"]["t"], "out": out["t"], "net": r["net"], "price": out["price"]})
    return {"trades": trades, "sessions": sessions}


def total(trades: list[dict]) -> dict:
    return {"trades": len(trades), "wins": sum(t["net"] > 0 for t in trades),
            "net": rules.r2(sum(t["net"] for t in trades))}


def within_daily_limits(trades: list[dict], config: dict) -> list[dict]:
    """The trades of all stocks that the daily trade count and loss limit would have let through."""
    most, limit = daily_limits(config)
    taken: list[dict] = []
    for t in sorted(trades, key=lambda x: x["t"]):
        today = [x for x in taken if x["t"].date() == t["t"].date()]
        lost = sum(x["net"] for x in today if x["out"] <= t["t"])
        if len(today) < most and lost > -limit:
            taken.append(t)
    return taken


def daily_limits(config: dict) -> tuple[int, float]:
    """(most trades a day, most rupees to lose in a day) from trader/config.json."""
    return (int(config["max_orders_per_day"]),
            rules.r2(float(config["capital_inr"]) * config["daily_loss_limit_pct"] / 100))

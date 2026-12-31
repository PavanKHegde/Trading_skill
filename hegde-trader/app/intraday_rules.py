"""Intraday rules: breakout above the first 15 minutes. Pure functions, long only, no I/O, no clock.

Buy    the first completed 5-minute candle, between 09:30 and 14:30, that
         - closes above the buy level when the candle before it did not,
         - closes above the day's average price (VWAP),
         - trades at least 1.5x the average volume of the day's earlier candles,
         - closes no further above the 09:15-09:30 high than half the 09:15-09:30 range (else it ran too far).
Level  the 09:15-09:30 high, or higher if the trade would otherwise risk more than it can earn after charges.
Stop   the middle of the 09:15-09:30 range.   Target   entry + 2 x risk.   Out by 15:05.
One signal per stock per day, and only in stocks that pass intraday_checks.
"""
from __future__ import annotations

import datetime as dt
import math

from shared.india_constants import SLIPPAGE

from . import intraday_checks, rules

RANGE_END = dt.time(9, 30)
ENTRY_END = dt.time(14, 30)
EXIT_AT = dt.time(15, 5)
RANGE_CANDLES = 3
VOLUME_TIMES = 1.5
MAX_BEYOND = 0.5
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


def opening_range(candles: list[dict]) -> dict | None:
    """High, low and middle of 09:15-09:30, from the day's completed 5-minute candles."""
    first = candles[:RANGE_CANDLES]
    if len(first) < RANGE_CANDLES or [c["t"].time() for c in first] != [dt.time(9, 15), dt.time(9, 20), dt.time(9, 25)]:
        return None
    high, low = max(c["high"] for c in first), min(c["low"] for c in first)
    return {"high": high, "low": low, "middle": rules.r2((high + low) / 2)}


def levels(entry: float, stop: float) -> dict:
    """Every price is one that can be typed into an order."""
    entry, stop = rules.r2(entry), to_step(stop)
    risk = rules.r2(entry - stop)
    return {"entry": entry, "stop": stop, "risk": risk, "target": to_step(entry + rules.TARGET_R * risk),
            "max_price": to_step(entry + rules.MAX_CHASE_R * risk)}


def stop_order(stop: float) -> dict:
    """Stop-loss order for Groww. The limit keeps a sudden spike from selling at any price at all."""
    return {"trigger": to_step(stop), "limit": to_step(stop * (1 - STOP_LIMIT_PCT / 100))}


def worth_it(p: dict, qty: int) -> bool:
    """After charges, the target must earn at least as much as the stop loses."""
    day = dt.date.min
    win, loss = (rules.result(p["entry"], p[k], qty, p["stop"], day, day)["net"] for k in ("target", "stop"))
    return win >= -loss


def buy_level(box: dict, config: dict) -> float | None:
    """Lowest price a candle must close above; None when no allowed breakout is worth its charges."""
    step = price_step(box["high"])

    def good(n: int) -> bool:
        p = levels(box["high"] + n * step, box["middle"])
        qty = rules.quantity(p["entry"], p["stop"], config)
        return qty == 0 or worth_it(p, qty)            # nothing affordable: said elsewhere

    low, high = 0, math.floor(MAX_BEYOND * (box["high"] - box["low"]) / step + 1e-6)
    if good(low):
        return box["high"]
    if not good(high):
        return None
    while high - low > 1:                              # a dearer entry has a wider stop, so good() turns once
        middle = (low + high) // 2
        low, high = (low, middle) if good(middle) else (middle, high)
    return rules.r2(box["high"] + high * step)


def scan(candles: list[dict], config: dict) -> dict:
    """{"range", "level", "entry": breakout or None, "problem": why the latest crossing did not count}."""
    box = opening_range(candles)
    out = {"range": box, "level": buy_level(box, config) if box else None, "entry": None, "problem": None}
    if out["level"] is None:
        return out
    level, money, volume = out["level"], 0.0, 0.0
    for i, c in enumerate(candles):
        earlier = volume / i if i else 0.0
        money += (c["high"] + c["low"] + c["close"]) / 3 * c["volume"]
        volume += c["volume"]
        end = c["t"] + rules.CANDLE
        if i < RANGE_CANDLES or end.time() > ENTRY_END:
            continue
        if not c["close"] > level >= candles[i - 1]["close"]:
            continue
        if not volume or c["close"] <= money / volume:
            out["problem"] = "the price was below the day's average"
        elif not earlier or c["volume"] < VOLUME_TIMES * earlier:
            out["problem"] = "too few shares traded on the breakout"
        elif c["close"] - box["high"] > MAX_BEYOND * (box["high"] - box["low"]):
            out["problem"] = "the price had already run too far"
        else:
            out["entry"] = {"t": end, "price": c["close"]}
            return out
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
    trades, sessions = [], 0
    for day in sorted(days):
        bars = days[day]
        if bars[-1]["t"].time() < EXIT_AT:           # a day still running, or cut short
            continue
        sessions += 1
        before = [b for b in daily if b["date"] < day]
        if intraday_checks.failed(intraday_checks.for_day(day, before, bars[0]["open"], dates, config)):
            continue
        found = scan(bars, config)
        if not found["entry"]:
            continue
        p = levels(found["entry"]["price"], found["range"]["middle"])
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

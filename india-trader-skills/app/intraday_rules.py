"""Intraday rules: breakout above the first 15 minutes. Pure functions, long only, no I/O, no clock.

Buy    the first completed 5-minute candle, between 09:30 and 14:30, that
         - closes above the 09:15-09:30 high when the candle before it did not,
         - closes above the day's average price (VWAP),
         - trades at least 1.5x the average volume of the day's earlier candles,
         - closes no further above the high than half the 09:15-09:30 range (else it ran too far).
Stop   the middle of the 09:15-09:30 range.   Target   entry + 2 x risk.   Out by 15:05.
One signal per stock per day.
"""
from __future__ import annotations

import datetime as dt

from . import rules

RANGE_END = dt.time(9, 30)
ENTRY_END = dt.time(14, 30)
EXIT_AT = dt.time(15, 5)
RANGE_CANDLES = 3
VOLUME_TIMES = 1.5
MAX_BEYOND = 0.5


def opening_range(candles: list[dict]) -> dict | None:
    """High, low and middle of 09:15-09:30, from the day's completed 5-minute candles."""
    first = candles[:RANGE_CANDLES]
    if len(first) < RANGE_CANDLES or [c["t"].time() for c in first] != [dt.time(9, 15), dt.time(9, 20), dt.time(9, 25)]:
        return None
    high, low = max(c["high"] for c in first), min(c["low"] for c in first)
    return {"high": high, "low": low, "middle": rules.r2((high + low) / 2)}


def scan(candles: list[dict]) -> dict:
    """{"range", "entry": breakout or None, "problem": why the latest crossing did not count}."""
    box = opening_range(candles)
    out = {"range": box, "entry": None, "problem": None}
    if not box:
        return out
    money = volume = 0.0
    for i, c in enumerate(candles):
        earlier = volume / i if i else 0.0
        money += (c["high"] + c["low"] + c["close"]) / 3 * c["volume"]
        volume += c["volume"]
        end = c["t"] + rules.CANDLE
        if i < RANGE_CANDLES or end.time() > ENTRY_END:
            continue
        if not c["close"] > box["high"] >= candles[i - 1]["close"]:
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


def levels(entry: float, stop: float) -> dict:
    entry, stop = rules.r2(entry), rules.r2(stop)
    risk = rules.r2(entry - stop)
    return {"entry": entry, "stop": stop, "risk": risk, "target": rules.r2(entry + rules.TARGET_R * risk),
            "max_price": rules.r2(entry + rules.MAX_CHASE_R * risk)}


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


def replay(candles: list[dict], config: dict) -> dict:
    """These rules over past days of 5-minute candles, after charges."""
    days: dict[dt.date, list[dict]] = {}
    for c in candles:
        days.setdefault(c["t"].date(), []).append(c)
    nets, sessions = [], 0
    for day in sorted(days):
        bars = days[day]
        if bars[-1]["t"].time() < EXIT_AT:           # a day still running, or cut short
            continue
        sessions += 1
        found = scan(bars)
        if not found["entry"]:
            continue
        p = levels(found["entry"]["price"], found["range"]["middle"])
        qty = rules.quantity(p["entry"], p["stop"], config)
        out = day_exit([c for c in bars if c["t"] >= found["entry"]["t"]], p["stop"], p["target"])
        if qty and out:
            nets.append(rules.result(p["entry"], out["price"], qty, p["stop"], day, day)["net"])
    return {"trades": len(nets), "wins": sum(n > 0 for n in nets), "net": rules.r2(sum(nets)), "sessions": sessions}

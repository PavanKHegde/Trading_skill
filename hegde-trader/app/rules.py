"""The Live Signals rules: pure functions, no I/O, no clock.

Long only, swing only. Indicators use completed daily candles; 5-minute candles only time events.
Daily candles: {"date": date, open, high, low, close, volume}.
5-minute candles: {"t": IST datetime of the candle's start, open, high, low, close, volume}.
"""
from __future__ import annotations

import datetime as dt
import math

from shared import charges_calc, indicators
from shared.india_constants import IST, MARKET_CLOSE, MARKET_OPEN
from shared.market_calendar import calendar_known, next_trading_day

EMA_FAST, EMA_SLOW, ATR_PERIOD, LEVEL_DAYS = 20, 50, 14, 20
MIN_DAILY = 100            # enough history for EMA50 to settle
STOP_ATR = 1.5
MISSED_ATR = 0.5
TARGET_R = 2.0
MAX_CHASE_R = 0.25
HOLD_DAYS = 15
CANDLE = dt.timedelta(minutes=5)

STOP, TARGET, TIME = "Stop-loss reached", "Target reached", "Time limit reached"


def r2(x: float) -> float:
    return round(x + 1e-9, 2)


# ------------------------------------------------------------------ setup from daily candles
def setup(daily: list[dict]) -> dict:
    """Trend, buy level and ATR from completed daily candles (the last one is the latest completed)."""
    if len(daily) < MIN_DAILY:
        return {"ok": False, "reason": f"Only {len(daily)} days of price history; {MIN_DAILY} needed"}
    closes = [b["close"] for b in daily]
    fast, slow = indicators.ema(closes, EMA_FAST)[-1], indicators.ema(closes, EMA_SLOW)[-1]
    out = {"ok": True, "last_close": closes[-1], "ema20": r2(fast), "ema50": r2(slow),
           "atr": indicators.atr(daily, ATR_PERIOD)[-1],
           "level": max(b["high"] for b in daily[-LEVEL_DAYS:]), "as_of": daily[-1]["date"]}
    why = []
    if not closes[-1] > slow:
        why.append("the last close is not above its 50-day average")
    if not fast > slow:
        why.append("the 20-day average is not above the 50-day average")
    if why:
        out.update(ok=False, reason="No uptrend: " + " and ".join(why))
    return out


def levels(entry: float, atr: float) -> dict:
    """Stop, target and the highest price worth paying, all fixed by the entry price."""
    entry = r2(entry)
    stop = r2(entry - STOP_ATR * atr)
    risk = r2(entry - stop)
    return {"entry": entry, "stop": stop, "risk": risk, "target": r2(entry + TARGET_R * risk),
            "max_price": r2(entry + MAX_CHASE_R * risk)}


def quantity(entry: float, stop: float, config: dict) -> int:
    """min(risk amount / risk per share, max position / entry), rounded down."""
    capital = float(config["capital_inr"])
    if entry <= stop:
        return 0
    by_risk = capital * config["max_risk_pct_per_trade"] / 100 / (entry - stop)
    by_size = capital * config["max_position_pct"] / 100 / entry
    return max(0, math.floor(min(by_risk, by_size) + 1e-9))


def segment(buy_day: dt.date, sell_day: dt.date) -> str:
    """Shares bought and sold on one day never reach the demat account: charged as intraday."""
    return "intraday" if buy_day == sell_day else "delivery"


def result(buy: float, sell: float, qty: int, stop: float, buy_day: dt.date, sell_day: dt.date) -> dict:
    """Profit or loss after Groww charges, in rupees and as a multiple of the planned risk (R)."""
    c = charges_calc.calculate(segment(buy_day, sell_day), buy, sell, qty)
    risk = (buy - stop) * qty
    return {"gross": r2(c["gross_pnl"]), "charges": r2(c["total_charges"]), "net": r2(c["net_pnl"]),
            "r": round(c["net_pnl"] / risk, 2) if risk > 0 else None}


def max_loss(entry: float, stop: float, qty: int, segment: str = "delivery") -> dict:
    """Rupees lost if the stop fills at its price, after charges. A gap can lose more."""
    if qty <= 0:
        return {"price": 0.0, "charges": 0.0, "total": 0.0}
    c = charges_calc.calculate(segment, entry, stop, qty)
    return {"price": r2(-c["gross_pnl"]), "charges": r2(c["total_charges"]), "total": r2(-c["net_pnl"])}


def exit_by(entry_day: dt.date) -> tuple[dt.date, bool]:
    """(15th trading day after entry, whether NSE's holiday list covers every year in between)."""
    d = entry_day
    for _ in range(HOLD_DAYS):
        d = next_trading_day(d)
    return d, calendar_known(entry_day.year) and calendar_known(d.year)


def plan(level: float, atr: float, day: dt.date, config: dict) -> dict:
    """What a purchase exactly at the buy level on `day` would look like."""
    p = levels(level, atr)
    until, confirmed = exit_by(day)
    qty = quantity(p["entry"], p["stop"], config)
    return {**p, "level": r2(level), "qty": qty, "max_loss": max_loss(p["entry"], p["stop"], qty),
            "exit_by": until, "exit_by_confirmed": confirmed, "skip_above": r2(level + MISSED_ATR * atr)}


# ------------------------------------------------------------------ events inside a day
def find_entry(candles: list[dict], level: float, atr: float) -> dict | None:
    """First candle whose high reaches the level: {"t", "price", "missed"}; None if none did."""
    for c in candles:
        if c["high"] >= level:
            price = max(level, c["open"])
            return {"t": c["t"], "price": price, "missed": price > level + MISSED_ATR * atr}
    return None


def candle_exit(c: dict, stop: float, target: float | None, complete: bool = True) -> dict | None:
    """Stop before target when one candle touches both; a candle that opens below the stop exits there.

    A candle still forming can yet fall to the stop, so its target only counts once it is complete.
    """
    if c["open"] <= stop:
        return {"price": r2(c["open"]), "reason": STOP}
    if c["low"] <= stop:
        return {"price": stop, "reason": STOP}
    if target is not None and complete and c["high"] >= target:
        return {"price": target, "reason": TARGET}
    return None


def five_from_one(ones: list[dict]) -> list[dict]:
    """1-minute candles joined into 5-minute ones; the last can still be forming."""
    out: list[dict] = []
    for c in ones:
        t = c["t"].replace(minute=c["t"].minute - c["t"].minute % 5)
        if out and out[-1]["t"] == t:
            last = out[-1]
            last.update(high=max(last["high"], c["high"]), low=min(last["low"], c["low"]), close=c["close"],
                        volume=last["volume"] + c["volume"])
        else:
            out.append({**c, "t": t})
    return out


def day_from_five(candles: list[dict]) -> dict:
    """One finished day's 5-minute candles as a daily one. Its close is the last trade, not the official close."""
    return {"date": candles[0]["t"].date(), "open": candles[0]["open"], "high": max(c["high"] for c in candles),
            "low": min(c["low"] for c in candles), "close": candles[-1]["close"],
            "volume": sum(c["volume"] for c in candles)}


def is_complete(c: dict, candles: list[dict], now: dt.datetime, max_delay: dt.timedelta) -> bool:
    """A candle is finished when a later one exists, or when even delayed data must cover its end."""
    return candles[-1]["t"] > c["t"] or now >= c["t"] + CANDLE + max_delay


def in_session(t: dt.datetime) -> bool:
    return MARKET_OPEN <= t.astimezone(IST).time() < MARKET_CLOSE


# ------------------------------------------------------------------ replay for the Past record column
def replay(daily: list[dict], config: dict) -> dict:
    """The same rules over past daily candles, after charges.

    Daily candles cannot show the order of events inside a day, so a day that touches the stop
    always counts as the stop, including the entry day. That makes this record slightly harsh.
    """
    closes = [b["close"] for b in daily]
    fast, slow = indicators.ema(closes, EMA_FAST), indicators.ema(closes, EMA_SLOW)
    atr = indicators.atr(daily, ATR_PERIOD)
    rs: list[float] = []
    i = MIN_DAILY
    while i < len(daily):
        y = i - 1                                    # indicators end the day before entry
        level = max(b["high"] for b in daily[i - LEVEL_DAYS:i])
        trend = closes[y] > slow[y] and fast[y] > slow[y]
        hit = find_entry([{**daily[i], "t": None}], level, atr[y]) if trend else None
        if not hit or hit["missed"]:
            i += 1
            continue
        p = levels(hit["price"], atr[y])
        qty = quantity(p["entry"], p["stop"], config)
        done = None
        for j in range(i, min(i + HOLD_DAYS + 1, len(daily))):
            bar = daily[j]
            # On the entry day the open may be before the entry, so only its low can hit the stop.
            bar = {**bar, "open": max(bar["open"], p["entry"])} if j == i else bar
            done = candle_exit(bar, p["stop"], p["target"])
            if not done and j == i + HOLD_DAYS:
                done = {"price": r2(bar["close"]), "reason": TIME}
            if done:
                res = result(p["entry"], done["price"], max(qty, 1), p["stop"],
                             daily[i]["date"], daily[j]["date"])
                rs.append(res["r"])
                break
        if not done:                                 # still open at the end of the data
            break
        i = j + 1
    return {"trades": len(rs), "wins": sum(r > 0 for r in rs),
            "avg_r": round(sum(rs) / len(rs), 2) if rs else None,
            "from": daily[min(MIN_DAILY, len(daily) - 1)]["date"] if daily else None}

"""What to look at in one stock before an intraday trade. Pure functions, no I/O, no clock.

Each factor is {"group", "name", "ok", "text"}: ok is True (in favour), False (against) or None (not known).
Only completed candles count. The entry and the exits come from intraday_rules; these factors only inform.

Why they do not decide: on 650 breakouts in the NIFTY 100 (9 Nov to 31 Dec 2026, after charges, chosen on the first 60% of
the days and checked on the rest) none of them turned the average into a profit, and trades with 9 or 10 of 10 in favour
did no better than the others. So the page shows no score. Left out because they pointed the wrong way: an earlier high
between the entry and the target, and how much of the usual daily move was already used.
"""
from __future__ import annotations

from shared import indicators
from shared.charges_calc import inr
from shared.india_constants import MARKET_OPEN

from . import rules
from .intraday_rules import MIN_VOLUME_DAYS, VOLUME_DAYS, VOLUME_TIMES, setup

MARKET, BIGGER, TODAY = "The market", "The bigger picture", "Today"
RSI_LOW, RSI_HIGH = 50, 70
# The entry and exit rules, as described in intraday_rules. "average" is % per trade after charges.
TESTED = {"trades": 155, "won_pct": 44, "average": -0.01, "years": "2025 and 2026"}


def _factor(group: str, name: str, ok: bool | None, text: str) -> dict:
    return {"group": group, "name": name, "ok": ok, "text": text}


def _pct(x: float) -> str:
    return f"{abs(x) * 100:.{1 if abs(x) >= 0.001 else 2}f}%"


def average_price(candles: list[dict]) -> float | None:
    """The day's average price weighted by volume (VWAP)."""
    volume = sum(c["volume"] for c in candles)
    money = sum((c["high"] + c["low"] + c["close"]) / 3 * c["volume"] for c in candles)
    return money / volume if volume else None


def _change(candles: list[dict], daily: list[dict] | None) -> float | None:
    """From the last close to the newest completed candle."""
    return candles[-1]["close"] / daily[-1]["close"] - 1 if candles and daily else None


def market(index: list[dict], index_daily: list[dict] | None) -> dict:
    change = _change(index, index_daily)
    if change is None:
        return _factor(MARKET, "NIFTY 50", None, "No price from today yet")
    return _factor(MARKET, "NIFTY 50", change > 0, f"{'Up' if change > 0 else 'Down'} {_pct(change)} on the last close")


def strength(candles: list[dict], daily: list[dict] | None, index: list[dict], index_daily: list[dict] | None) -> dict:
    own, other = _change(candles, daily), _change(index, index_daily)
    if own is None or other is None:
        return _factor(MARKET, "Against the NIFTY 50", None, "Not known yet")
    gap = own - other
    return _factor(MARKET, "Against the NIFTY 50", gap > 0,
                   f"The stock is {_pct(gap)} {'stronger' if gap > 0 else 'weaker'} than the NIFTY 50 today")


def swings(vix: list[dict] | None, now: float | None) -> dict:
    name, closes = "India VIX", [b["close"] for b in vix or []][-20:]
    if len(closes) < 20:
        return _factor(MARKET, name, None, "Not known")
    level, usual = now or closes[-1], sum(closes) / len(closes)
    return _factor(MARKET, name, level < usual, f"{level:.1f}, {'below' if level < usual else 'above'} its 20-day average "
                   f"of {usual:.1f}. {'Calm market' if level < usual else 'Larger and faster swings than usual'}")


def trend(daily: list[dict] | None) -> dict:
    name, closes = "Daily trend", [b["close"] for b in daily or []]
    fast, slow = (indicators.ema(closes, n)[-1] if closes else None for n in (rules.EMA_FAST, rules.EMA_SLOW))
    if slow is None:
        return _factor(BIGGER, name, None, "Not enough daily prices")
    up = closes[-1] > fast > slow
    return _factor(BIGGER, name, up, "Up: the last close is above its 20-day average, and that is above the 50-day one" if up
                   else f"Not up: the last close is {'above' if closes[-1] > fast else 'below'} its 20-day average, which is "
                        f"{'above' if fast > slow else 'below'} the 50-day one")


def high(daily: list[dict] | None, now: float | None) -> dict:
    """The level that the entry rule uses, so this is the first thing to look at."""
    name, plan, now = "20-day high", setup(daily), now or (daily[-1]["close"] if daily else None)
    if not plan or not now:
        return _factor(BIGGER, name, None, "Not enough daily prices")
    gap = now / plan["level"] - 1
    return _factor(BIGGER, name, gap > 0, f"The price is {_pct(gap)} {'above' if gap > 0 else 'below'} {inr(plan['level'])}")


def _average(candles: list[dict]) -> dict:
    vwap = average_price(candles)
    if vwap is None:
        return _factor(TODAY, "Day's average price (VWAP)", None, "No volume yet")
    over = candles[-1]["close"] > vwap
    return _factor(TODAY, "Day's average price (VWAP)", over, f"The price is {'above' if over else 'below'} {inr(vwap)}")


def _volume(candles: list[dict], five: list[dict]) -> dict:
    """Shares traded so far, against the same minutes of the days that the entry rule uses, so at 10:15 both say the
    same. The first candle is left out: Yahoo gives its volume today, and zero for earlier days."""
    name, day, until = "Volume so far", candles[-1]["t"].date(), candles[-1]["t"].time()
    days: dict = {}
    for c in five:
        if c["t"].date() < day and MARKET_OPEN < c["t"].time() <= until:
            days[c["t"].date()] = days.get(c["t"].date(), 0.0) + c["volume"]
    past = [days[d] for d in sorted(days)[-VOLUME_DAYS:]]
    if len(past) < MIN_VOLUME_DAYS or not sum(past):
        return _factor(TODAY, name, None, "Too few earlier days to compare with")
    times = sum(c["volume"] for c in candles[1:]) / (sum(past) / len(past))
    return _factor(TODAY, name, times >= VOLUME_TIMES,
                   f"{times:.1f} times the usual by this time (good from {VOLUME_TIMES:.0f} times)")


def _indicators(closes: list[float]) -> list[dict]:
    fast, slow = indicators.ema(closes, 9)[-1], indicators.ema(closes, 21)[-1]
    push, rsi = indicators.macd(closes)["histogram"][-1], indicators.rsi(closes, 14)[-1]
    short = _factor(TODAY, "5-minute trend", None, "Not enough candles") if slow is None else _factor(
        TODAY, "5-minute trend", fast > slow,
        f"{'Up' if fast > slow else 'Down'}: the 9-candle average is {'above' if fast > slow else 'below'} the 21-candle one")
    macd = _factor(TODAY, "Momentum (MACD)", None, "Not enough candles") if push is None else _factor(
        TODAY, "Momentum (MACD)", push > 0, "Buyers are gaining" if push > 0 else "Buyers are losing strength")
    if rsi is None:
        return [short, macd, _factor(TODAY, "RSI", None, "Not enough candles")]
    say = "weak" if rsi < RSI_LOW else "it has already risen fast" if rsi > RSI_HIGH else "strong, but not stretched"
    return [short, macd, _factor(TODAY, "RSI", RSI_LOW <= rsi <= RSI_HIGH, f"{rsi:.0f}: {say}")]


def everything(candles: list[dict], five: list[dict], daily: list[dict] | None, index: list[dict],
               index_daily: list[dict] | None, vix: list[dict] | None, vix_now: float | None) -> list[dict]:
    """Every factor for one stock. `candles` and `index` are the day's completed 5-minute candles, `five` all of the
    stock's. Without any candle from the day, only the bigger picture can be told."""
    out = [swings(vix, vix_now), high(daily, candles[-1]["close"] if candles else None), trend(daily)]
    if not candles:
        return out
    last = candles[-1]["t"]
    index = [c for c in index if c["t"] <= last]                                 # the same moment for both
    closes = [c["close"] for c in five if c["t"] <= last]
    return [market(index, index_daily), strength(candles, daily, index, index_daily), *out,
            _average(candles), _volume(candles, five), *_indicators(closes)]


def prices(candles: list[dict], daily: list[dict] | None) -> list[dict]:
    """Prices other traders watch too: [{"name", "value"}]."""
    out = []
    if candles:
        out += [("Today's high", max(c["high"] for c in candles)), ("Today's low", min(c["low"] for c in candles)),
                ("Day's average price", average_price(candles))]
    if daily:
        out += [("Last session's high", daily[-1]["high"]), ("Last session's low", daily[-1]["low"]),
                ("Last close", daily[-1]["close"]), ("Highest in 20 days", max(b["high"] for b in daily[-20:])),
                ("Usual daily move", indicators.atr(daily, rules.ATR_PERIOD)[-1])]
    return [{"name": n, "value": rules.r2(v)} for n, v in out if v is not None]

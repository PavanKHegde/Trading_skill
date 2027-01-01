"""Short-term rules: hold the strongest large stocks for up to two months. Pure functions, long only, no I/O.

Rank    NIFTY 100 stocks by three things together:
          price   6- and 12-month gains, leaving out the latest month and dividing each by the stock's own ups and
                  downs, the way NSE builds its momentum indices,
          profit  growth of profit per share in the last results on the same quarter a year earlier (counts double),
          beat    how far those results were above the analysts' estimate.
Buy     from the 10 best, if profit per share grew, the results did not miss the estimate by 5% or more, the last
        close is above its 50-day average and that is above the 200-day one, and the price is within 1 ATR of the
        last close. At most 5 stocks at a time and 2 from one industry.
        Nothing new while the NIFTY 50 is below its 200-day average, or in a stock sold in the last month.
Stop    3 x ATR(14) below the entry.   Target  entry + 4 x risk.   Out at the close of the 42nd trading day, or as soon
        as new results come out weak: profit per share down on a year ago, or 5% or more below the estimate.

Chosen on 2017-2021 prices and results, then checked on 2022-2026. There, five years made about 2,400 rupees on 40,000
from price alone, 6,400 with profits and 9,200 when also selling on weak results (average of six start dates). That
is still behind the NIFTY 50. The limit of 2 per industry is a caution: it made the worst fall smaller.

Tried and left out: volume, MACD and nearness to the one-year high did worse on 2017-2021. Staying out in the days
before results, RSI of 50 or more and buying only in the stronger industries did better there but not on 2022-2026.
(Six start dates favoured the industry rule on 2022-2026 as well; over 83 one-year stretches it was better in only 27.)
"""
from __future__ import annotations

import bisect
import datetime as dt
import math

from shared import indicators
from shared.market_calendar import calendar_known, next_trading_day

from . import rules
from .intraday_rules import to_step

MONTH, HALF, YEAR = 21, 126, 252             # trading days
TOP, PLACES, PER_INDUSTRY = 10, 5, 2
STOP_ATR, TARGET_R, HOLD_DAYS, REST_DAYS = 3.0, 4.0, 42, 21
MAX_GAP_ATR = 1.0
INDEX = "NIFTY"                              # the NIFTY 50
REPORT_KEPT = 130                            # days after which old results say nothing any more
MISS = -0.05                                 # results this far below the estimate are a disappointment
WEAK = "Weak results"
SLIP = 0.001                                 # the replay buys and sells this much worse than the exact price


def facts(daily: list[dict]) -> list[dict | None]:
    """For each day, what ranking and levels need from the candles up to that day. None: under a year of prices."""
    closes = [b["close"] for b in daily]
    moves = [0.0] + [math.log(b / a) for a, b in zip(closes, closes[1:])]
    s50, s200, atr = indicators.sma(closes, 50), indicators.sma(closes, 200), indicators.atr(daily, 14)
    out: list[dict | None] = []
    total = squares = 0.0
    for i, m in enumerate(moves):
        total, squares = total + m, squares + m * m
        if i < YEAR:
            out.append(None)
            continue
        gone = moves[i - YEAR]
        total, squares = total - gone, squares - gone * gone
        spread = math.sqrt(max(squares - total * total / YEAR, 0.0) / (YEAR - 1) * YEAR)
        c, month_ago = closes[i], closes[i - MONTH]
        out.append(None if spread < 1e-6 else {
            "close": c, "atr": atr[i], "sma50": s50[i], "sma200": s200[i],
            "six": (month_ago / closes[i - HALF] - 1) / spread, "year": (month_ago / closes[i - YEAR] - 1) / spread,
            "gain6": c / closes[i - HALF] - 1, "gain12": c / closes[i - YEAR] - 1})
    return out


def _scaled(values: list[float]) -> list[float]:
    """How many standard deviations each value is from the average."""
    mean = sum(values) / len(values)
    sd = math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))
    return [(v - mean) / sd if sd else 0.0 for v in values]


def results(reports: list[dict]) -> list[dict]:
    """Published results, oldest first, each with its growth on a year earlier and its distance from the estimate."""
    out = []
    done = [r for r in reports if r["reported"] is not None]
    for i, r in enumerate(done):
        year_ago = [x for x in done[:i] if 330 <= (r["date"] - x["date"]).days <= 400]
        before = min(year_ago, key=lambda x: abs((r["date"] - x["date"]).days - 365))["reported"] if year_ago else None
        guess = r["estimate"]
        out.append({**r, "before": before, "growth": (r["reported"] - before) / abs(before) if before else None,
                    "beat": (r["reported"] - guess) / abs(guess) if guess else None})
    return out


def latest(done: list[dict], day: dt.date) -> dict | None:
    """The last results known on `day`. Results often come after the close, so they count from the next day."""
    i = bisect.bisect_left(done, day, key=lambda r: r["date"]) - 1
    return done[i] if i >= 0 and (day - done[i]["date"]).days <= REPORT_KEPT else None


def rank(today: dict[str, dict], last: dict[str, dict | None]) -> list[str]:
    """Symbols, best first. A company whose results are not known counts as neither growing nor shrinking."""
    if not today:
        return []
    names = sorted(today)

    def result(key: str, top: float) -> list[float]:
        found = [(last.get(s) or {}).get(key) for s in names]
        return _scaled([max(-1.0, min(top, v)) if v is not None else 0.0 for v in found])

    parts = zip(_scaled([today[s]["six"] for s in names]), _scaled([today[s]["year"] for s in names]),
                result("growth", 2.0), result("beat", 1.0))
    score = {s: six + year + 2 * growth + beat for s, (six, year, growth, beat) in zip(names, parts)}
    return sorted(names, key=lambda s: -score[s])


def strong_industries(today: dict[str, dict], industry: dict[str, str]) -> set[str]:
    """The stronger half of the industries, by the average 6-month gain of their stocks."""
    gains: dict[str, list[float]] = {}
    for s in sorted(today):
        gains.setdefault(industry.get(s, ""), []).append(today[s]["gain6"])
    order = sorted(gains, key=lambda name: -sum(gains[name]) / len(gains[name]))
    return set(order[:(len(order) + 1) // 2])


def weak_results(last: dict | None) -> str | None:
    if last and last["growth"] is not None and last["growth"] <= 0:
        return "Profit fell on a year ago in the last results"
    if last and last["beat"] is not None and last["beat"] <= MISS:
        return "The last results were well below what analysts expected"
    return None


def index_up(fact: dict) -> bool:
    return fact["close"] > fact["sma200"]


def no_uptrend(fact: dict) -> str | None:
    if not fact["close"] > fact["sma50"]:
        return "No uptrend: the last close is not above its 50-day average"
    if not fact["sma50"] > fact["sma200"]:
        return "No uptrend: the 50-day average is not above the 200-day average"
    return None


def moved_too_far(price: float, fact: dict) -> bool:
    return abs(price - fact["close"]) > MAX_GAP_ATR * fact["atr"]


def levels(entry: float, atr: float) -> dict:
    """All fixed by the entry price. Every price is one that can be typed into an order."""
    entry, stop = rules.r2(entry), to_step(entry - STOP_ATR * atr)
    risk = rules.r2(entry - stop)
    return {"entry": entry, "stop": stop, "risk": risk, "target": target(entry, risk),
            "max_price": to_step(entry + rules.MAX_CHASE_R * risk)}


def target(entry: float, risk: float) -> float:
    return to_step(entry + TARGET_R * risk)


def days_later(day: dt.date, days: int) -> tuple[dt.date, bool]:
    """(that many trading days after `day`, whether NSE's holiday list covers every year in between)."""
    d = day
    for _ in range(days):
        d = next_trading_day(d)
    return d, calendar_known(day.year) and calendar_known(d.year)


# ------------------------------------------------------------------ replay
def weak_since(last: dict | None, bought: dt.date) -> str | None:
    """Why to sell a stock bought on `bought`, if its latest results came out since then and were weak."""
    return weak_results(last) if last and last["date"] >= bought else None


def replay(daily: dict[str, list[dict]], every: dict[str, dict], index: list[dict], industry: dict[str, str],
           published: dict[str, list[dict]], config: dict) -> dict | None:
    """The same rules over past daily candles, buying at the open, after charges and slippage.

    `every` holds {symbol: {date: fact}} and must include INDEX; `published` holds {symbol: results()}.
    A day that touches both the stop and the target counts as the stop. The stocks are today's NIFTY 100, which
    flatters the past: companies that did badly and left the list are missing.
    """
    days = [b["date"] for b in index]
    closes = {b["date"]: b["close"] for b in index}
    first = next((i for i, d in enumerate(days) if every[INDEX].get(d)), None)
    if first is None or first + 1 >= len(days):
        return None
    bars = {s: {b["date"]: b for b in rows} for s, rows in daily.items()}
    held: dict[str, dict] = {}
    left: dict[str, int] = {}
    trades: list[dict] = []
    net = peak = fall = 0.0
    for i in range(first + 1, len(days)):
        day, before = days[i], days[i - 1]
        up = every[INDEX].get(before)
        if len(held) < PLACES and up and index_up(up):
            known = {s: f for s in bars if (f := every[s].get(before))}
            last = {s: latest(published.get(s, []), day) for s in known}
            for s in rank(known, last)[:TOP]:
                f, bar = known[s], bars[s].get(day)
                if (len(held) >= PLACES or s in held or not bar or no_uptrend(f) or weak_results(last[s])
                        or i - left.get(s, -99) <= REST_DAYS
                        or moved_too_far(bar["open"], f)
                        or sum(industry[h] == industry[s] for h in held) >= PER_INDUSTRY):
                    continue
                p = levels(bar["open"] * (1 + SLIP), f["atr"])
                if qty := rules.quantity(p["entry"], p["stop"], config):
                    held[s] = {**p, "qty": qty, "i": i, "day": day}
        open_profit = 0.0
        for s, t in list(held.items()):
            bar = bars[s].get(day)
            if not bar:
                continue
            if i > t["i"] and weak_since(latest(published.get(s, []), day), t["day"]):
                done = {"price": bar["open"], "reason": WEAK}
            else:
                done = rules.candle_exit(bar, t["stop"], t["target"])
            if not done and i - t["i"] >= HOLD_DAYS:
                done = {"price": bar["close"], "reason": rules.TIME}
            if not done:
                open_profit += (bar["close"] - t["entry"]) * t["qty"]
                continue
            res = rules.result(t["entry"], rules.r2(done["price"] * (1 - SLIP)), t["qty"], t["stop"], t["day"], day)
            trades.append({"symbol": s, "bought": t["day"], "sold": day, "days": i - t["i"],
                           "reason": done["reason"], **res})
            net += res["net"]
            del held[s]
            left[s] = i
        peak = max(peak, net + open_profit)
        fall = max(fall, peak - net - open_profit)
    start, end = days[first], days[-1]
    return {"trades": len(trades), "wins": sum(t["net"] > 0 for t in trades), "net": rules.r2(net),
            "charges": rules.r2(sum(t["charges"] for t in trades)), "worst_fall": rules.r2(fall),
            "from": days[first + 1], "to": end, "index_pct": round((closes[end] / closes[start] - 1) * 100, 1),
            "list": trades}

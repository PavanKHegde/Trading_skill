"""Invented stocks on a clock of their own, so every kind of row can be seen at any hour.

Nothing here is a real price. Prices are generated from fixed seeds. The first day follows a script
written in ATRs around each stock's buy level; later days wander at random.
"""
from __future__ import annotations

import datetime as dt
import functools
import random

from shared.india_constants import IST, MARKET_CLOSE, MARKET_OPEN
from shared.market_calendar import is_trading_day, next_trading_day, now_ist, on_or_before_trading_day, \
    previous_trading_day

from .. import rules
from . import Provider

START = dt.time(10, 41)
DELAY = dt.timedelta(minutes=8)          # pretend the feed is late, like the real one
HISTORY = 420
SLOTS = 75                               # 5-minute candles in a session

# symbol: (seed, last price roughly, trend, {day: [(minutes after open, ATRs above the buy level), ...]})
STOCKS = {
    "DEMOSTEEL": (11, 640, 1, {0: [(0, -.5), (65, -.12), (75, .1), (110, .15), (150, -.6), (200, -1.7), (375, -1.6)]}),
    "DEMOBANK": (12, 1180, 1, {0: [(0, -.4), (95, -.1), (105, .15), (200, .3), (375, .8)],
                               1: [(0, .9), (120, 2.2), (200, 3.3), (375, 3.0)]}),
    "DEMOPHARMA": (13, 910, 1, {0: [(0, -.3), (10, -.06), (15, .1), (60, .7), (375, .9)]}),
    "DEMOCEMENT": (14, 1750, 1, {0: [(0, -.2), (5, -.05), (10, .1), (40, -.4), (65, -1.8), (375, -1.5)]}),
    "DEMOPOWER": (15, 415, 1, {0: [(0, -.6), (120, -.4), (240, -.7), (375, -.5)]}),
    "DEMOTELECOM": (16, 1520, 1, {0: [(0, -.7), (220, -.15), (230, .1), (375, .4)]}),
    "DEMOAUTO": (17, 2300, 1, {0: [(0, .8), (100, 1.1), (375, .9)]}),
    "DEMOTEXTILE": (18, 280, 1, {0: [(0, -.5), (375, -.4)]}),
    "DEMOFOODS": (19, 760, -1, {0: [(0, -3.5), (375, -3.8)]}),
    "DEMOJEWEL": (20, 120000, 1, {0: [(0, -.6), (375, -.5)]}),
}
FROZEN = {"DEMOTEXTILE": dt.time(9, 40)}     # this stock's feed gets stuck on day one


@functools.lru_cache(maxsize=None)
def _history(symbol: str) -> tuple:
    """Undated (open, high, low, close, volume) days that end in the state the script needs."""
    seed, price, trend, _ = STOCKS[symbol]
    for attempt in range(500):
        rng = random.Random(seed * 1000 + attempt)
        rows, px = [], 100.0
        for _ in range(HISTORY):
            o = px * (1 + rng.gauss(0, .003))
            c = o * (1 + trend * .0011 + rng.gauss(0, .011))
            hi, lo = max(o, c) * (1 + abs(rng.gauss(0, .005))), min(o, c) * (1 - abs(rng.gauss(0, .005)))
            rows.append((o, hi, lo, c, float(rng.randint(200_000, 900_000))))
            px = c
        k = price / px
        rows = tuple((*(round(v * k, 2) for v in r[:4]), r[4]) for r in rows)
        s = rules.setup([_bar(dt.date.min, r) for r in rows])
        gap = (s["level"] - s["last_close"]) / s["atr"]
        if (trend < 0 and not s["ok"]) or (trend > 0 and s["ok"] and .3 < gap < 1.2):
            return rows
    raise RuntimeError(f"no demo history fits {symbol}")


def _bar(day: dt.date, r: tuple) -> dict:
    return {"date": day, "open": r[0], "high": r[1], "low": r[2], "close": r[3], "volume": r[4]}


@functools.lru_cache(maxsize=None)
def _day_path(symbol: str, day_no: int) -> tuple[float, ...]:
    """SLOTS + 1 prices: the path through day number `day_no`."""
    setup = rules.setup([_bar(dt.date.min, r) for r in _history(symbol)])
    level, atr = setup["level"], setup["atr"]
    rng = random.Random(f"{symbol}-{day_no}")
    script = STOCKS[symbol][3].get(day_no)
    if script:
        out = []
        for i in range(SLOTS + 1):
            m = i * 5
            (m0, k0), (m1, k1) = next((a, b) for a, b in zip(script, script[1:]) if a[0] <= m <= b[0])
            out.append(level + atr * (k0 + (k1 - k0) * (m - m0) / (m1 - m0) + rng.uniform(-.015, .015)))
        return tuple(out)
    px = _day_path(symbol, day_no - 1)[-1]
    out = [px + atr * rng.gauss(0, .15)]
    for _ in range(SLOTS):
        out.append(max(level * .5, out[-1] + atr * rng.gauss(.003, .07)))
    return tuple(out)


class DemoProvider(Provider):
    name = "demo"
    label = "Invented demo prices"
    intraday_off = "Intraday works with real prices only. Start the app with DATA_PROVIDER=yahoo."
    demo = True
    symbols = tuple(STOCKS)

    def __init__(self, real_now=now_ist):
        self._real_now = real_now
        self.restart()

    # ---------------------------------------------------------------- the demo clock
    def restart(self) -> None:
        self.first_day = on_or_before_trading_day(self._real_now().date())
        self._offset = dt.datetime.combine(self.first_day, START, IST) - self._real_now()

    def save(self) -> str:
        return f"{self.first_day.isoformat()}|{self._offset.total_seconds()}"

    def load(self, saved: str) -> None:
        day, seconds = saved.split("|")
        self.first_day, self._offset = dt.date.fromisoformat(day), dt.timedelta(seconds=float(seconds))

    def now(self) -> dt.datetime:
        return self._real_now() + self._offset

    def jump(self, to: str) -> None:
        now = self.now()
        if to == "15min":
            target = now + dt.timedelta(minutes=15)
        elif to == "evening":
            day = now.date()
            if not is_trading_day(day) or now.time() >= dt.time(15, 50):
                day = next_trading_day(day)
            target = dt.datetime.combine(day, dt.time(15, 50), IST)
        elif to == "next_day":
            target = dt.datetime.combine(next_trading_day(now.date()), START, IST)
        else:
            raise ValueError("unknown demo step")
        self._offset += target - now

    # ---------------------------------------------------------------- prices
    def _days(self) -> list[dt.date]:
        days, day, today = [], self.first_day, self.now().date()
        while day <= today:
            days.append(day)
            day = next_trading_day(day)
        return days

    def _candles(self, symbol: str, day_no: int, day: dt.date) -> list[dict]:
        path, rng = _day_path(symbol, day_no), random.Random(f"{symbol}-{day_no}-wick")
        start, latest = dt.datetime.combine(day, MARKET_OPEN, IST), self.now() - DELAY
        out = []
        for i in range(SLOTS):
            t = start + i * rules.CANDLE
            stuck = day_no == 0 and symbol in FROZEN and t.time() > FROZEN[symbol]
            if t + rules.CANDLE > latest or t.time() >= MARKET_CLOSE or stuck:
                break
            o, c = path[i], path[i + 1]
            wick = abs(o) * .0004 * rng.random()
            out.append({"t": t, "open": round(o, 2), "high": round(max(o, c) + wick, 2),
                        "low": round(min(o, c) - wick, 2), "close": round(c, 2),
                        "volume": float(rng.randint(2_000, 12_000))})
        return out

    def daily(self, symbols, years=2):
        out = {}
        for s in symbols:
            if s not in STOCKS:
                continue
            day, bars = previous_trading_day(self.first_day), []
            for r in reversed(_history(s)):
                bars.append(_bar(day, r))
                day = previous_trading_day(day)
            bars.reverse()
            for n, d in enumerate(self._days()):
                cs = self._candles(s, n, d)
                if cs:
                    bars.append({"date": d, "open": cs[0]["open"], "high": max(c["high"] for c in cs),
                                 "low": min(c["low"] for c in cs), "close": cs[-1]["close"],
                                 "volume": sum(c["volume"] for c in cs)})
            out[s] = bars
        return out, {s: "Not a demo stock" for s in symbols if s not in out}

    def five_minute(self, symbols, days=5):
        window = list(enumerate(self._days()))[-days:]
        out = {s: [c for n, d in window for c in self._candles(s, n, d)] for s in symbols if s in STOCKS}
        return out, {s: "Not a demo stock" for s in symbols if s not in out}

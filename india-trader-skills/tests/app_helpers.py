"""A price provider the tests control completely: its clock, its candles and its failures."""
from __future__ import annotations

import datetime as dt

from app import rules
from app.engine import Engine
from app.intraday import IntradayEngine
from app.providers import Provider, ProviderError
from app.store import Store
from shared.india_constants import IST
from shared.market_calendar import next_trading_day, previous_trading_day
from shared.workspace import home, write_json

DAY = dt.date(2026, 12, 10)                      # Thursday, a trading day
CFG = {"capital_inr": 40000, "max_risk_pct_per_trade": 1.0, "max_position_pct": 20.0}


def at(hhmm: str, day: dt.date = DAY) -> dt.datetime:
    return dt.datetime.combine(day, dt.time.fromisoformat(hhmm), IST)


def uptrend(last_day: dt.date, n: int = 150, close: float = 1000.0) -> list[dict]:
    """Steady climb ending at `close`; every day spans 10 rupees, so ATR(14) is 10 and the level close + 5."""
    out, day = [], last_day
    for i in range(n):
        c = close - i * 1.0
        out.append({"date": day, "open": c - 1, "high": c + 5, "low": c - 5, "close": c, "volume": 1000.0})
        day = previous_trading_day(day)
    return out[::-1]


def candle(hhmm: str, o, h=None, lo=None, c=None, day: dt.date = DAY) -> dict:
    c = o if c is None else c
    return {"t": at(hhmm, day), "open": o, "high": max(o, c) if h is None else h,
            "low": min(o, c) if lo is None else lo, "close": c, "volume": 1.0}


class FakeProvider(Provider):
    name, label = "yahoo", "Fake"
    intraday_off = "off"

    def __init__(self, now):
        self.time, self.daily_data, self.five, self.ones, self.fail = now, {}, {}, {}, None
        self.errors, self.calls, self.results, self.quotes = {}, [], None, None

    def now(self):
        return self.time

    def daily(self, symbols):
        self.calls.append(("daily", tuple(symbols)))
        if self.fail:
            raise self.fail
        return {s: self.daily_data[s] for s in symbols if s in self.daily_data}, {}

    def five_minute(self, symbols, days=5):
        self.calls.append(("five", tuple(symbols), days))
        if self.fail:
            raise self.fail
        got = {s: [c for c in self.five.get(s, []) if c["t"] <= self.time] for s in symbols}
        return {s: c for s, c in got.items() if c}, {s: e for s, e in self.errors.items() if s in symbols}

    def results_dates(self, symbols):
        self.calls.append(("results", tuple(symbols)))
        if self.results is None:
            raise ProviderError("Yahoo request failed")
        return {s: d for s, d in self.results.items() if s in symbols}, {}

    def quote(self, symbol):
        self.calls.append(("quote", symbol))
        if self.quotes is None:
            raise ProviderError("Yahoo request failed")
        return self.quotes.get(symbol)

    def one_minute(self, symbols):
        """Today's candles from `ones` if a test sets them, else the 5-minute ones as they are."""
        self.calls.append(("one", tuple(symbols)))
        if self.fail:
            raise self.fail
        got = {s: [c for c in self.ones.get(s) or self.five.get(s, []) if c["t"] <= self.time] for s in symbols}
        got = {s: [c for c in cs if c["t"].date() == cs[-1]["t"].date()] for s, cs in got.items() if cs}
        return got, {s: e for s, e in self.errors.items() if s in symbols}


class Rig:
    """An engine on a fake provider, with a hand-moved monotonic clock."""
    with_intraday = False

    def __init__(self, now=None, store=None, symbols=("TCS",)):
        from app import settings
        settings.save_watchlist(list(symbols))
        write_json(home() / "config.json", CFG)
        self.provider = FakeProvider(now or at("10:10"))
        for s in symbols:
            self.provider.daily_data[s] = uptrend(previous_trading_day(DAY))
        self.store = store or Store(":memory:", "yahoo")
        self.clock = 0.0
        self.engine = Engine(self.provider, self.store, clock=lambda: self.clock)
        self.day_store = Store(":memory:", "yahoo")
        self.intraday = IntradayEngine(self.engine, self.day_store) if self.with_intraday else None

    def to(self, now: dt.datetime):
        self.provider.time = now
        self.clock += 121
        self.engine.refresh()
        return self

    def row(self, symbol="TCS") -> dict:
        return next(r for r in self.engine.state()["rows"] if r["symbol"] == symbol)


class DayRig(Rig):
    with_intraday = True

    def __init__(self, now=None, store=None, symbols=("TCS",)):
        super().__init__(now, store, symbols)
        for days in self.provider.daily_data.values():       # 500 crore a day, moving about 2%
            for b in days:
                b.update(volume=5e6, low=b["close"] - 15)
        self.provider.results = {s: [DAY + dt.timedelta(days=30)] for s in symbols}
        self.provider.quotes = {s: {"bid": 1005.9, "ask": 1006.0} for s in symbols}

    def row(self, symbol="TCS") -> dict:
        return next(r for r in self.engine.state()["intraday"]["rows"] if r["symbol"] == symbol)


LEVEL, ATR = 1005.0, 10.0
PLAN = rules.levels(LEVEL, ATR)                  # entry 1005, stop 990, target 1035, max price 1008.75


def after(days: int, start: dt.date = DAY) -> dt.date:
    for _ in range(days):
        start = next_trading_day(start)
    return start

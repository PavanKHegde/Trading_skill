"""A price provider the tests control completely: its clock, its candles and its failures."""
from __future__ import annotations

import datetime as dt
from xml.sax.saxutils import escape

from app import rules
from app.engine import Engine
from app.intraday import IntradayEngine
from app.providers import Provider, ProviderError
from app.shortterm import ShortTermEngine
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


NO_FIGURES = {**dict.fromkeys(("sales_growth", "margin", "roe", "debt", "cash", "pe", "forward_pe", "insiders",
                               "institutions", "target", "analysts", "ex_dividend", "year_eps", "year_eps_before",
                               "next_eps", "raised", "cut", "sales_next", "quarter", "quarter_after", "shares")),
              "currency": "INR", "quarters_currency": "INR",
              "calls": [], "quarters": [], "insider_trades": []}
REPORTED, NEXT_REPORT = dt.date(2026, 10, 20), dt.date(2027, 1, 20)


def quarters(growth: float = 0.1, beat: float = 0.0, reported: dt.date = REPORTED, coming=NEXT_REPORT) -> list[dict]:
    """Three years of quarterly results, each `growth` above the year before and `beat` above the estimate."""
    out = []
    for i in range(12):
        eps = 10 * (1 + growth) ** (-(i // 4)) if growth > -1 else 10
        out.append({"date": reported - dt.timedelta(days=91 * i), "reported": eps, "estimate": eps / (1 + beat)})
    return [*out[::-1], *([{"date": coming, "reported": None, "estimate": 11.0}] if coming else [])]


class Feeds:
    """The feeds as a test sets them: {url: [item]}. A feed that is not set is empty; an exception is raised."""

    def __init__(self):
        self.items, self.asked = {}, []

    def __call__(self, url: str) -> bytes:
        self.asked.append(url)
        found = self.items.get(url, [])
        if isinstance(found, Exception):
            raise found
        return b"<rss><channel>" + "".join(found).encode() + b"</channel></rss>"


def item(title: str, link: str, when: str, text: str = "") -> str:
    tags = {"title": title, "link": link, "pubDate": when, "description": text}
    return "<item>" + "".join(f"<{k}>{escape(v)}</{k}>" for k, v in tags.items()) + "</item>"


class FakeProvider(Provider):
    name, label = "yahoo", "Fake"
    intraday_off = "off"

    def __init__(self, now):
        self.time, self.daily_data, self.five, self.ones, self.fail = now, {}, {}, {}, None
        self.errors, self.calls, self.results, self.quotes = {}, [], None, None
        self.reports, self.figures, self.names = None, {}, {}

    def now(self):
        return self.time

    def daily(self, symbols, years=2):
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

    def earnings(self, symbols):
        self.calls.append(("earnings", tuple(symbols)))
        if self.reports is None:
            raise ProviderError("Yahoo request failed")
        return {s: r for s, r in self.reports.items() if s in symbols}, {}

    def company(self, symbol, name):
        self.calls.append(("company", symbol))
        if symbol not in self.figures:
            raise ProviderError("Yahoo request failed")
        return {**NO_FIGURES, **self.figures[symbol]}

    def find(self, text):
        self.calls.append(("find", text))
        if self.names is None:
            raise ProviderError("Yahoo request failed")
        return {s: n for s, n in self.names.items() if text.lower() in n.lower()}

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
        self.feeds = Feeds()
        self.intraday = IntradayEngine(self.engine, self.day_store, self.feeds) if self.with_intraday else None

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


def climb(last_day: dt.date, yearly: float, close: float = 1000.0, n: int = 300) -> list[dict]:
    """A year and more of candles that end at `close`; each day spans 2%, so ATR(14) is about 2% of the price."""
    out, day = [], last_day
    for i in range(n):
        c = round(close * (1 + yearly) ** (-i / 252) * (1.002 if i % 2 else 1), 2)
        out.append({"date": day, "open": c, "high": round(c * 1.01, 2), "low": round(c * 0.99, 2), "close": c,
                    "volume": 1e6})
        day = previous_trading_day(day)
    return out[::-1]


class ShortRig(Rig):
    """Eight stocks, AAA the strongest, two to an industry; prices arrive as flat candles through `price()`."""
    STOCKS = {s: (f"{s} Company", f"Industry {i // 2}") for i, s in enumerate(
        ("AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG", "HHH"))}

    def __init__(self, now=None, stocks=None, with_intraday=False, short_store=None):
        self.with_intraday = with_intraday
        super().__init__(now or at("09:00"))
        self.stocks = stocks or self.STOCKS
        last = previous_trading_day(DAY)
        for i, s in enumerate(self.stocks):
            self.provider.daily_data[s] = climb(last, 0.9 - 0.1 * i)
        self.provider.daily_data["NIFTY"] = climb(last, 0.1, 25000.0)
        self.provider.results = {}
        self.provider.reports = {s: quarters() for s in self.stocks}
        self.provider.figures = {s: {} for s in self.stocks}
        self.short_store = short_store or Store(":memory:", "yahoo")
        self.short = ShortTermEngine(self.engine, self.short_store, self.stocks, self.feeds)

    def price(self, now: dt.datetime, value: float = 1000.0, **own):
        """One more candle for every stock at `now`, then a refresh: `value`, or its own price by name."""
        for s in self.stocks:
            v = own.get(s, value)
            c = v if isinstance(v, dict) else {"open": v, "high": v, "low": v, "close": v}
            self.provider.five.setdefault(s, []).append({"t": now, "volume": 1.0, **c})
        self.provider.time = now
        self.clock += 601
        self.short.refresh()
        self.clock += 60                                 # a new list of stocks gets its prices a minute later
        self.short.refresh()
        return self

    def close_day(self, day: dt.date, value: float = 1000.0):
        """The completed daily candle of `day` for every stock and the index."""
        for s, rows in self.provider.daily_data.items():
            c = rows[-1]["close"] if s in ("NIFTY", "TCS") else value
            rows.append({"date": day, "open": c, "high": c * 1.01, "low": c * 0.99, "close": c, "volume": 1e6})

    def rows(self) -> dict[str, dict]:
        return {r["symbol"]: r for r in self.short.view()["rows"]}

    def row(self, symbol="AAA") -> dict:
        return self.rows()[symbol]


LEVEL, ATR = 1005.0, 10.0
PLAN = rules.levels(LEVEL, ATR)                  # entry 1005, stop 990, target 1035, max price 1008.75


def after(days: int, start: dt.date = DAY) -> dt.date:
    for _ in range(days):
        start = next_trading_day(start)
    return start

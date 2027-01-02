"""Yahoo Finance through yfinance. Unofficial, no key, and prices can be delayed."""
from __future__ import annotations

import datetime as dt
import logging
import math
import threading
from concurrent.futures import ThreadPoolExecutor

from shared import symbols as sym
from shared.india_constants import IST
from shared.market_calendar import now_ist

from ..rules import in_session
from . import Provider, ProviderError, RateLimited

HISTORY_DAYS = 55        # Yahoo keeps about 60 calendar days of 5-minute candles
THREADS = 8
REPORTS = 40             # past and coming quarters: about 9 years
QUOTE_AGE = 120          # seconds; an older quote says nothing about the gap now


class _LogCatcher(logging.Handler):
    """yfinance.download reports per-symbol failures only through its logger."""

    def __init__(self):
        super().__init__(level=logging.ERROR)
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(record.getMessage())

    def text_for(self, ticker: str) -> str | None:
        for line in self.lines:
            if ticker in line:
                return line.split("]:", 1)[-1].strip()[:200]
        return None


def _rate_limited(text: str) -> bool:
    low = text.lower()
    return "ratelimit" in low or "too many requests" in low or "429" in low


def _rows(frame, ticker: str) -> list[tuple]:
    """(timestamp, open, high, low, close, volume) for one ticker, incomplete rows dropped."""
    if frame is None or ticker not in frame.columns.get_level_values(0):
        return []
    out = []
    for ts, r in frame[ticker].iterrows():
        vals = [float(r[k]) for k in ("Open", "High", "Low", "Close")]
        if any(math.isnan(v) or v <= 0 for v in vals) or vals[1] < vals[2]:
            continue
        vol = float(r["Volume"])
        out.append((ts, *(round(v, 2) for v in vals), 0.0 if math.isnan(vol) else vol))
    return out


def _candle(row: tuple) -> dict:
    return dict(zip(("open", "high", "low", "close", "volume"), row[1:]))


def _candles(rows: list[tuple], minutes: int) -> list[dict]:
    """Candles on a grid of `minutes`. Live, Yahoo can stamp the forming candle with its last trade
    time (10:03:27) or send it as a second row, so rows of one slot are merged under its start."""
    out: list[dict] = []
    for r in rows:
        t = r[0].to_pydatetime().astimezone(IST)
        c = {"t": t.replace(minute=t.minute - t.minute % minutes, second=0, microsecond=0), **_candle(r)}
        if out and out[-1]["t"] == c["t"]:
            last = out[-1]
            last.update(high=max(last["high"], c["high"]), low=min(last["low"], c["low"]), close=c["close"],
                        volume=max(last["volume"], c["volume"]))
        elif in_session(c["t"]):
            out.append(c)
    return out


def _ticker(symbol: str):
    try:
        import yfinance
    except ImportError as e:
        raise ProviderError("yfinance is not installed (pip install -r requirements.txt)") from e
    return yfinance.Ticker(sym.to_yahoo(symbol))


def _news(name: str) -> list[dict]:
    import yfinance
    return yfinance.Search(name, news_count=12, max_results=1).news


def _find(text: str) -> list[dict]:
    import yfinance
    return yfinance.Search(text, max_results=12, news_count=0).quotes


def _known(value) -> float | None:
    """Yahoo marks missing figures as None, NaN, infinity or text."""
    try:
        return float(value) if math.isfinite(float(value)) else None
    except (TypeError, ValueError):
        return None


def _quarters(frame) -> list[dict]:
    """The company's quarterly reports, newest first, None where Yahoo has a gap. EBITDA is before one-off items."""
    if frame is None or frame.empty:
        return []
    out = []
    for end in sorted(frame.columns, reverse=True):
        row = lambda name: _known(frame.loc[name, end]) if name in frame.index else None
        out.append({"end": end.date(), "sales": row("Total Revenue"), "profit": row("Net Income"),
                    "eps": row("Diluted EPS"), "ebitda": row("Normalized EBITDA")})
    sales = sorted(q["sales"] for q in out if q["sales"])
    for q in out:                                              # seen live: one quarter a hundred times too large
        if q["sales"] and q["sales"] > 10 * sales[len(sales) // 2]:
            q["sales"] = None
    return [q for q in out if any(q[k] is not None for k in ("sales", "profit", "eps"))]


def _currency(declared: str, reports: list[dict], forecast: float | None) -> str:
    """The currency of the quarterly reports. Yahoo says dollars for Infosys, which is right, and for HCL
    Technologies, whose reports it gives in rupees. Sales forecasts are always in rupees, so their size tells."""
    sales = next((q["sales"] for q in reports if q["sales"]), None)
    return "INR" if sales and forecast and sales > forecast / 10 else declared


def _insiders(frame) -> list[dict]:
    """Trades that insiders and large holders reported. Yahoo gives amounts in dollars, so only shares are kept."""
    out = []
    for r in [] if frame is None else frame.to_dict("records"):
        shares, when, text = _known(r.get("Shares")), r.get("Start Date"), str(r.get("Text") or "")
        if shares and hasattr(when, "date"):
            out.append({"date": when.date(), "who": str(r.get("Insider") or ""), "shares": shares,
                        "position": str(r.get("Position") or ""), "kind": text.split(" at price")[0].strip()})
    return out


class YahooProvider(Provider):
    name = "yahoo"
    label = "Yahoo Finance (unofficial, can be delayed)"
    intraday_off = None                    # checked live 31 Dec 2026: 1-minute prices were seconds old

    def __init__(self, download=None, ticker=_ticker, news=_news, find=_find):
        self._download_fn, self._ticker, self._news, self._find = download, ticker, news, find
        self._lock = threading.Lock()          # the log catcher and yfinance's cache are not shared

    def now(self) -> dt.datetime:
        return now_ist()

    def _batch(self, symbols: list[str], **kw) -> tuple[dict[str, list[tuple]], dict[str, str]]:
        if not symbols:
            return {}, {}
        fn = self._download_fn
        if fn is None:
            try:
                import yfinance
            except ImportError as e:
                raise ProviderError("yfinance is not installed (pip install -r requirements.txt)") from e
            fn = yfinance.download
        tickers = {s: sym.to_yahoo(s) for s in symbols}
        good, errors = self._ask(fn, tickers, THREADS, **kw)
        # Parallel downloads can collide in yfinance's own cache file. Ask once more for just those.
        locked = {s: tickers[s] for s, e in errors.items() if "database is locked" in e}
        if locked:
            more, still = self._ask(fn, locked, False, **kw)
            good.update(more)
            errors = {**{s: e for s, e in errors.items() if s not in locked}, **still}
        if not good:
            raise ProviderError(f"Yahoo returned no prices. {next(iter(errors.values()))}")
        return good, errors

    def _ask(self, fn, tickers: dict[str, str], threads, **kw) -> tuple[dict, dict]:
        logger, catcher = logging.getLogger("yfinance"), _LogCatcher()
        with self._lock:
            propagate, logger.propagate = logger.propagate, False
            logger.addHandler(catcher)
            try:
                frame = fn(list(tickers.values()), auto_adjust=False, group_by="ticker", progress=False,
                           threads=threads, **kw)
            except Exception as e:  # noqa: BLE001 - any failure becomes a message on screen
                kind = RateLimited if _rate_limited(f"{type(e).__name__} {e}") else ProviderError
                raise kind(f"Yahoo request failed: {type(e).__name__}: {str(e)[:200]}") from e
            finally:
                logger.removeHandler(catcher)
                logger.propagate = propagate
        rows = {s: _rows(frame, t) for s, t in tickers.items()}
        good = {s: r for s, r in rows.items() if r}
        errors = {s: catcher.text_for(tickers[s]) or f"Yahoo returned no prices for {tickers[s]}"
                  for s in rows if s not in good}
        if any(_rate_limited(line) for line in catcher.lines):
            raise RateLimited("Yahoo is limiting requests (error 429).")
        return good, errors

    def daily(self, symbols, years=2):
        rows, errors = self._batch(symbols, period=f"{years}y", interval="1d")
        return {s: [{"date": r[0].date(), **_candle(r)} for r in rs] for s, rs in rows.items()}, errors

    def five_minute(self, symbols, days=5):
        # Yahoo refuses long 5-minute periods such as "59d", but accepts a start date inside its window.
        start = self.now().date() - dt.timedelta(days=min(days, HISTORY_DAYS))
        span = {"period": "5d"} if days <= 5 else {"start": start.isoformat()}
        rows, errors = self._batch(symbols, interval="5m", **span)
        return {s: _candles(rs, 5) for s, rs in rows.items()}, errors

    def one_minute(self, symbols):
        rows, errors = self._batch(symbols, period="1d", interval="1m")
        return {s: _candles(rs, 1) for s, rs in rows.items()}, errors

    def _about(self, symbol: str, read):
        return self._safely(lambda: read(self._ticker(symbol)))

    @staticmethod
    def _safely(work):
        try:
            return work()
        except ProviderError:
            raise
        except Exception as e:  # noqa: BLE001 - any failure becomes a message on screen
            kind = RateLimited if _rate_limited(f"{type(e).__name__} {e}") else ProviderError
            raise kind(f"Yahoo request failed: {type(e).__name__}: {str(e)[:200]}") from e

    def results_dates(self, symbols):
        def one(symbol):
            try:
                frame = self._about(symbol, lambda t: t.get_earnings_dates(limit=8))
            except RateLimited:
                raise
            except ProviderError as e:
                return symbol, None, str(e)
            # Yahoo gives New York times; results after the Indian close can fall on another date there.
            dates = [] if frame is None else sorted({t.tz_convert(IST).date() for t in frame.index})
            return symbol, dates, None if dates else "Yahoo has no results dates"

        with ThreadPoolExecutor(4) as pool:
            found = list(pool.map(one, symbols))
        return {s: d for s, d, _ in found if d}, {s: e for s, _, e in found if e}

    def earnings(self, symbols):
        def one(symbol):
            try:
                frame = self._about(symbol, lambda t: t.get_earnings_dates(limit=REPORTS))
            except RateLimited:
                raise
            except ProviderError as e:
                return symbol, None, str(e)
            rows = {} if frame is None else {
                t.tz_convert(IST).date(): (_known(r["EPS Estimate"]), _known(r["Reported EPS"]))
                for t, r in frame.iterrows()}
            out = [{"date": d, "estimate": e, "reported": r} for d, (e, r) in sorted(rows.items())]
            return symbol, out, None if out else "Yahoo has no results for this company"

        with ThreadPoolExecutor(6) as pool:
            found = list(pool.map(one, symbols))
        return {s: rows for s, rows, _ in found if rows}, {s: e for s, _, e in found if e}

    def company(self, symbol, name):
        def read(t):
            info, trend, changes, sales = t.info or {}, t.eps_trend, t.eps_revisions, t.revenue_estimate
            profit = t.earnings_estimate
            cell = lambda frame, row, col: _known(frame.loc[row, col]) if row in getattr(frame, "index", ()) and \
                col in frame.columns else None
            get = lambda key: _known(info.get(key))
            goes_ex, debt = get("exDividendDate"), get("debtToEquity")
            quarter = lambda row: {
                "eps": cell(profit, row, "avg"), "eps_ago": cell(profit, row, "yearAgoEps"),
                "eps_analysts": cell(profit, row, "numberOfAnalysts"), "sales": cell(sales, row, "growth"),
                "sales_analysts": cell(sales, row, "numberOfAnalysts"),
                "sales_avg": cell(sales, row, "avg"), "sales_ago": cell(sales, row, "yearAgoRevenue")}
            reports, currency = _quarters(t.quarterly_income_stmt), info.get("financialCurrency") or "INR"
            return {
                "sales_growth": get("revenueGrowth"), "margin": get("profitMargins"), "roe": get("returnOnEquity"),
                "debt": None if debt is None else debt / 100, "cash": get("operatingCashflow"),
                "pe": get("trailingPE"), "forward_pe": get("forwardPE"), "insiders": get("heldPercentInsiders"),
                "institutions": get("heldPercentInstitutions"), "target": get("targetMeanPrice"),
                "analysts": get("numberOfAnalystOpinions"),
                "ex_dividend": None if goes_ex is None else dt.datetime.fromtimestamp(goes_ex, dt.timezone.utc).date(),
                "year_eps": cell(trend, "0y", "current"), "year_eps_before": cell(trend, "0y", "90daysAgo"),
                "next_eps": cell(trend, "+1y", "current"), "raised": cell(changes, "0y", "upLast30days"),
                "cut": cell(changes, "0y", "downLast30days"), "sales_next": cell(sales, "+1y", "growth"),
                "quarter": quarter("0q"), "quarter_after": quarter("+1q"), "shares": get("sharesOutstanding"),
                "currency": currency, "quarters": reports,
                "quarters_currency": _currency(currency, reports, cell(sales, "0q", "avg")),
                "insider_trades": _insiders(t.insider_transactions)}

        return {**self._about(symbol, read), "calls": self._about(symbol, lambda t: self._search(name, t.ticker))}

    def _search(self, name: str, ticker: str) -> list[dict]:
        """Yahoo's news that it links to this company; mostly summaries of results calls."""
        out, own = [], {ticker, ticker.replace(".NS", ".BO")}
        for n in self._news(name):
            if own & set(n.get("relatedTickers") or []):
                out.append({"title": str(n.get("title", "")), "link": str(n.get("link", "")),
                            "source": str(n.get("publisher", "Yahoo")),
                            "time": dt.datetime.fromtimestamp(n["providerPublishTime"], IST)})
        return out

    def find(self, text):
        out = {}
        for q in self._safely(lambda: self._find(text)) or []:
            ticker, name = str(q.get("symbol") or ""), q.get("longname") or q.get("shortname")
            if ticker.endswith(".NS") and q.get("quoteType") == "EQUITY" and name:
                try:
                    out[sym.parse(ticker)[0]] = str(name)
                except sym.SymbolError:
                    continue
        return out

    def quote(self, symbol):
        info = self._about(symbol, lambda t: t.info) or {}
        bid, ask = info.get("bid"), info.get("ask")
        seen = info.get("regularMarketTime")
        if not bid or not ask or not seen or abs(self.now().timestamp() - seen) > QUOTE_AGE:
            return None
        return {"bid": float(bid), "ask": float(ask)}

"""What the Short term tab knows about each company besides its price: results, figures, filings and news.

Results decide which stocks are ranked and bought (short_rules). Everything else here could not be tested on past
prices, so it informs: only a serious exchange filing, or results whose figures are still missing, stops a purchase.
"""
from __future__ import annotations

import datetime as dt

from shared.workspace import home, read_json, write_json

from . import feeds
from . import short_rules as sr
from .providers import Provider, ProviderError, RateLimited

CHECK_AT = (dt.time(8, 30), dt.time(16, 30))  # results are asked for again before the market opens and after it closes
RETRY = 1800                                 # seconds before a failed or partial request is tried again
FEEDS_EVERY = 3600
RESULTS_TRUSTED = 7                          # days without a successful check before the list stops
FIGURES_KEPT = 7
KEEP_DAYS, KEEP_ITEMS = 100, 40              # of filings and headlines
SERIOUS_DAYS = 30
WAIT_FOR_FIGURES = 7                         # days after a results date
MAX_DEBT = 1.5                               # times the owners' money; the agent skills use the same limit
MAX_FORECAST = 0.40                          # above this, Yahoo has probably mixed two sets of accounts
FINANCE = "Financial Services"


def _day(d: dt.date) -> str:
    return f"{d.day} {d:%b %Y}"


def _pct(x: float) -> str:
    return f"{abs(x) * 100:.0f}%"


def _check(name: str, ok: bool | None, text: str) -> dict:
    return {"name": name, "ok": ok, "text": text}


class CompanyDesk:
    """Collects and keeps the data. Readers see finished dictionaries, which are replaced and never changed."""

    def __init__(self, provider: Provider, stocks: dict[str, tuple[str, str]], clock, get=feeds._get):
        self.provider, self.stocks, self._clock, self._get = provider, stocks, clock, get
        self.reports: dict[str, list[dict]] = {}
        self.results: dict[str, list[dict]] = {}
        self.checked: dt.datetime | None = None                # when all results were last asked for
        self.figures: dict[str, dict] = {}
        self.filings: dict[str, list[dict]] = {}
        self.news: dict[str, list[dict]] = {}
        self.since: dt.date | None = None                      # filings have been collected from this day
        self.errors: dict[str, str] = {}
        self._tried: dict[str, float] = {}
        self._load()

    # ================================================================ collecting
    def _due(self, what: str, every: float) -> bool:
        return self._clock() - self._tried.get(what, float("-inf")) >= every

    def update_results(self, now: dt.datetime) -> bool:
        """All companies twice a day, so the first signal knows last night's results. True when they arrived."""
        marks = [dt.datetime.combine(now.date() - dt.timedelta(days=back), t, now.tzinfo)
                 for back in (0, 1) for t in CHECK_AT]
        if (self.checked and self.checked >= max(m for m in marks if m <= now)) or not self._due("results", RETRY):
            return False
        self._tried["results"] = self._clock()
        try:
            found, _ = self.provider.earnings(list(self.stocks))
        except ProviderError as e:
            self.errors["results"] = str(e)
            return False
        if len(found) < len(self.stocks) / 2:
            self.errors["results"] = "Yahoo gave results for too few companies"
            return False
        self.errors.pop("results", None)
        self.reports = {**self.reports, **found}
        self.results = {s: sr.results(r) for s, r in self.reports.items()}
        self.checked = now
        self._tried.pop("results")                             # the wait is for failures only
        self._save()
        return True

    def update_figures(self, now: dt.datetime, symbols: list[str]) -> None:
        """The companies on screen, once a day each."""
        missing = [s for s in symbols if s in self.stocks and self.figures.get(s, {}).get("on") != now.date()]
        due, found = [s for s in missing if self._due(f"figures {s}", RETRY)], {}
        if due or not missing:
            self.errors.pop("figures", None)
        self._tried.update({f"figures {s}": self._clock() for s in due})
        for s in due:
            try:
                found[s] = {**self.provider.company(s, self.stocks[s][0]), "on": now.date()}
            except RateLimited:
                self.errors["figures"] = "Yahoo is limiting requests"
                break
            except ProviderError as e:
                self.errors["figures"] = f"{s}: {e}"
        if found:
            self.figures = {**self.figures, **found}
            for s in found:
                self._tried.pop(f"figures {s}")
            self._save()

    def update_feeds(self, now: dt.datetime) -> None:
        """Filings and headlines, once an hour, added to those already kept."""
        if not self._due("feeds", FEEDS_EVERY):
            return
        self._tried["feeds"] = self._clock()
        self.errors.pop("feeds", None)
        problems = []
        try:
            self.filings = self._merge(self.filings, feeds.filings(self.stocks, self._get), now)
            self.since = self.since or now.date()
        except feeds.FeedError as e:
            problems.append(str(e))
        found, silent = feeds.headlines(self.stocks, self._get)
        self.news = self._merge(self.news, found, now)
        if problems + silent:
            self.errors["feeds"] = "; ".join(problems + silent)
        write_json(self._path("news"), {"since": self.since, "filings": self.filings, "news": self.news})

    @staticmethod
    def _merge(old: dict, new: dict, now: dt.datetime) -> dict:
        out, oldest = {}, now - dt.timedelta(days=KEEP_DAYS)
        for s in {*old, *new}:
            by_link = {i["link"]: i for i in [*old.get(s, []), *new.get(s, [])] if i["time"] >= oldest}
            out[s] = sorted(by_link.values(), key=lambda i: i["time"], reverse=True)[:KEEP_ITEMS]
        return out

    # ================================================================ files
    def _path(self, what: str):
        return home() / "cache" / f"live_signals_company_{what}.json"

    def _save(self) -> None:
        write_json(self._path(self.provider.name), {"checked": self.checked, "reports": self.reports,
                                                    "figures": self.figures})

    def _load(self) -> None:
        day, time = dt.date.fromisoformat, dt.datetime.fromisoformat
        try:
            doc = read_json(self._path(self.provider.name), {})
            if doc:
                self.reports = {s: [{**r, "date": day(r["date"])} for r in rows] for s, rows in doc["reports"].items()}
                self.results = {s: sr.results(r) for s, r in self.reports.items()}
                self.figures = {s: {**f, "on": day(f["on"]), "ex_dividend": f["ex_dividend"] and day(f["ex_dividend"]),
                                    "calls": [{**c, "time": time(c["time"])} for c in f["calls"]]}
                                for s, f in doc["figures"].items()}
                self.checked = time(doc["checked"]) if doc["checked"] else None
        except (ValueError, KeyError, TypeError, AttributeError):       # unreadable: ask again
            self.reports, self.results, self.figures, self.checked = {}, {}, {}, None
        try:
            doc = read_json(self._path("news"), {})
            if doc:
                items = lambda kept: {s: [{**i, "time": time(i["time"])} for i in rows] for s, rows in kept.items()}
                self.filings, self.news = items(doc["filings"]), items(doc["news"])
                self.since = day(doc["since"]) if doc["since"] else None
        except (ValueError, KeyError, TypeError, AttributeError):
            self.filings, self.news, self.since = {}, {}, None

    # ================================================================ reading
    def ready(self, day: dt.date) -> bool:
        return self.checked is not None and (day - self.checked.date()).days <= RESULTS_TRUSTED

    def last(self, symbol: str, day: dt.date) -> dict | None:
        return sr.latest(self.results.get(symbol, []), day)

    def next_date(self, symbol: str, today: dt.date) -> dt.date | None:
        coming = (r["date"] for r in self.reports.get(symbol, []) if r["reported"] is None and r["date"] >= today)
        return next(coming, None)

    def _missing_figures(self, symbol: str, day: dt.date) -> dt.date | None:
        """Results that should be out by now but have no figures yet."""
        return next((r["date"] for r in self.reports.get(symbol, []) if r["reported"] is None
                     and 0 < (day - r["date"]).days <= WAIT_FOR_FIGURES), None)

    def _serious(self, symbol: str, day: dt.date) -> dict | None:
        return next((f for f in self.filings.get(symbol, []) if f["serious"]
                     and (day - f["time"].date()).days <= SERIOUS_DAYS), None)

    def stops(self, symbol: str, day: dt.date) -> str | None:
        """Why this company should not be bought on `day`, or None."""
        if why := sr.weak_results(self.last(symbol, day)):
            return why
        if due := self._missing_figures(symbol, day):
            return f"Results were due on {_day(due)}, and their figures have not arrived yet"
        if filing := self._serious(symbol, day):
            return f"Serious exchange filing on {_day(filing['time'].date())}: {filing['title'][:120]}"
        return None

    def checks(self, symbol: str, day: dt.date, price: float | None) -> list[dict]:
        """Everything worth a look before buying: ok is True, False (look at this first) or None (not known)."""
        last, fig = self.last(symbol, day), self.figures.get(symbol, {})
        fig = fig if fig and (day - fig["on"]).days <= FIGURES_KEPT else {}
        bank = self.stocks.get(symbol, ("", ""))[1] == FINANCE
        out = [self._profit(last), self._beat(last), self._next(symbol, day), self._sales(fig), self._forecast(fig),
               self._growth_ahead(fig), self._target(fig, price)]
        if not bank:                                           # a lender borrows and lends for a living
            out += [self._debt(fig), self._cash(fig)]
        return [*out, self._filing(symbol, day)]

    @staticmethod
    def _profit(last: dict | None) -> dict:
        name = "Profit growth"
        if not last or last["growth"] is None:
            return _check(name, None, "No results to compare with a year ago")
        when = f"in the results of {_day(last['date'])}"
        if last["before"] < 0:
            change = "better than the loss a year ago" if last["growth"] > 0 else "a bigger loss than a year ago"
            return _check(name, last["growth"] > 0, f"Profit per share ₹{last['reported']:,.2f} {when}, {change}")
        way = "up" if last["growth"] > 0 else "down"
        return _check(name, last["growth"] > 0,
                      f"Profit per share ₹{last['reported']:,.2f} {when}, {way} {_pct(last['growth'])} on a year ago")

    @staticmethod
    def _beat(last: dict | None) -> dict:
        name = "Against expectations"
        if not last or last["beat"] is None:
            return _check(name, None, "No analysts' estimate to compare with")
        way = f"{_pct(last['beat'])} {'above' if last['beat'] > 0 else 'below'}"
        if abs(last["beat"]) < 0.005:
            way = "in line with"
        return _check(name, last["beat"] > sr.MISS, f"The last results were {way} the analysts' estimate")

    def _next(self, symbol: str, day: dt.date) -> dict:
        name = "Next results"
        if due := self._missing_figures(symbol, day):
            return _check(name, False, f"Due on {_day(due)}, but the figures have not arrived yet")
        date = self.next_date(symbol, day)
        if not date:
            return _check(name, None, "Date not known")
        soon = date <= sr.days_later(day, 5)[0]
        return _check(name, not soon, f"Expected on {_day(date)}" + (
            ". That is within 5 trading days, so buying now is partly a bet on them" if soon else ""))

    @staticmethod
    def _sales(fig: dict) -> dict:
        v = fig.get("sales_growth")
        if v is None:
            return _check("Sales growth", None, "Not known")
        return _check("Sales growth", v > 0,
                      f"Sales {'up' if v > 0 else 'down'} {_pct(v)} on a year ago in the last quarter")

    @staticmethod
    def _forecast(fig: dict) -> dict:
        name, now, before = "Analysts' forecasts", fig.get("year_eps"), fig.get("year_eps_before")
        if not now or not before or before < 0:
            return _check(name, None, "No forecast to compare with 3 months ago")
        change = now / before - 1
        text = f"This year's profit forecast was {'raised' if change > 0 else 'cut'} {_pct(change)} in 3 months"
        if abs(change) < 0.005:
            text = "This year's profit forecast has not changed in 3 months"
        if fig.get("raised") is not None and fig.get("cut") is not None:
            text += f". In the last 30 days, {fig['raised']:.0f} analysts raised it and {fig['cut']:.0f} cut it"
        return _check(name, change > -0.02, text)

    @staticmethod
    def _growth_ahead(fig: dict) -> dict:
        name, now, ahead = "Expected growth", fig.get("year_eps"), fig.get("next_eps")
        if not now or not ahead or now < 0:
            return _check(name, None, "No forecast for next year")
        change = ahead / now - 1
        if change > MAX_FORECAST:
            return _check(name, None, f"Yahoo shows +{_pct(change)} profit next year, which is too high to rely on")
        return _check(name, change > 0,
                      f"Analysts expect profit to {'grow' if change > 0 else 'fall'} {_pct(change)} next year")

    @staticmethod
    def _target(fig: dict, price: float | None) -> dict:
        name, target = "Analysts' price target", fig.get("target")
        if not target or not price:
            return _check(name, None, "Not known")
        gap, who = target / price - 1, f" ({fig['analysts']:.0f} analysts)" if fig.get("analysts") else ""
        return _check(name, gap > 0,
                      f"Average ₹{target:,.0f}, {_pct(gap)} {'above' if gap > 0 else 'below'} the price{who}")

    @staticmethod
    def _debt(fig: dict) -> dict:
        v = fig.get("debt")
        if v is None:
            return _check("Debt", None, "Not known")
        return _check("Debt", v <= MAX_DEBT, f"{v:.1f} times the owners' money (caution above {MAX_DEBT})")

    @staticmethod
    def _cash(fig: dict) -> dict:
        v = fig.get("cash")
        if v is None:
            return _check("Cash from the business", None, "Not known")
        return _check("Cash from the business", v > 0,
                      f"₹{abs(v) / 1e7:,.0f} crore {'came in' if v > 0 else 'went out'} over the last year")

    def _filing(self, symbol: str, day: dt.date) -> dict:
        name = "Exchange filings"
        if found := self._serious(symbol, day):
            return _check(name, False, f"Look at this first: {found['title'][:160]}")
        if not self.since:
            return _check(name, None, "Not read yet")
        recent = (day - self.since).days <= SERIOUS_DAYS
        return _check(name, True, f"No warning seen since {_day(self.since)}, when the app began reading them" if recent
                      else f"No warning seen in the last {SERIOUS_DAYS} days")

    def details(self, symbol: str, day: dt.date, price: float | None) -> dict:
        """The full picture for one stock's page."""
        fig, news = self.figures.get(symbol, {}), self.news.get(symbol, [])
        named = feeds.name_patterns({symbol: self.stocks.get(symbol, (symbol, ""))})[symbol]
        calls = [{**c, "link": link} for c in fig.get("calls", []) if (link := feeds.safe_link(c["link"]))
                 and named.search(c["title"]) and feeds.PLANS.search(c["title"])]
        talk = sorted([*calls, *(n for n in news if n["plans"])], key=lambda n: n["time"], reverse=True)
        code = symbol.replace("&", "%26")
        others = tuple(f"{s}: " for s in self.stocks if s != symbol)
        return {
            "symbol": symbol, "checks": self.checks(symbol, day, price), "on": fig.get("on"),
            "results": self.results.get(symbol, [])[-6:][::-1],
            "figures": {k: fig.get(k) for k in ("pe", "forward_pe", "margin", "roe", "insiders", "institutions")},
            "ex_dividend": fig["ex_dividend"] if fig.get("ex_dividend") and fig["ex_dividend"] >= day else None,
            "filings": self.filings.get(symbol, [])[:10], "since": self.since,
            "talk": talk[:8], "news": [n for n in news if not n["plans"]][:6],
            "problems": [e for e in self.errors.values() if not e.startswith(others)],
            "links": [{"title": "Screener: 10 years of figures, shareholding and results-call transcripts",
                       "link": f"https://www.screener.in/company/{code}/"},
                      {"title": "NSE: all filings and announcements",
                       "link": f"https://www.nseindia.com/get-quotes/equity?symbol={code}"}]}

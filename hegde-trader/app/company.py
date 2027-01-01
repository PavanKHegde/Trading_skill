"""What the Short term tab knows about each company besides its price: results, figures, filings and news.

Results decide which stocks are ranked and bought (short_rules). Everything else here could not be tested on past
prices, so it informs (company_checks). A purchase is stopped only by a serious exchange filing, by results whose
figures are still missing, and by a quarterly report that shows lower profit than the results list claims. A serious
filing also stops a signal that is already open, and asks the owner of a stock to read it.
"""
from __future__ import annotations

import datetime as dt

from shared.workspace import home, read_json, write_json

from . import company_checks as cc
from . import feeds
from . import short_rules as sr
from .company_checks import check, day_text
from .providers import Provider, ProviderError, RateLimited

CHECK_AT = (dt.time(8, 30), dt.time(16, 30))  # results are asked for again before the market opens and after it closes
RETRY = 1800                                 # seconds before a failed or partial request is tried again
FEEDS_EVERY = 3600
RESULTS_TRUSTED = 7                          # days without a successful check before the list stops
FIGURES_KEPT = 7
KEEP_DAYS, KEEP_ITEMS = 100, 40              # of filings and headlines
SERIOUS_DAYS = 30
NEWS_DAYS = 7                                # how old the newest headline in the table can be
WAIT_FOR_FIGURES = 7                         # days after a results date
FINANCE = "Financial Services"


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

    def update_figures(self, now: dt.datetime, symbols: list[str]) -> bool:
        """The companies on screen, once a day each. True when something new arrived."""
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
        return bool(found)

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
        found, silent = feeds.notices(self.stocks, self._get)
        self.filings = self._merge(self.filings, found, now)
        problems += silent
        found, silent = feeds.headlines(self.stocks, self._get)
        self.news = self._merge(self.news, found, now)
        if problems + silent:
            self.errors["feeds"] = "; ".join(problems + silent)
        write_json(self._path("news"), {"since": self.since, "filings": self.filings, "news": self.news})

    @staticmethod
    def _merge(old: dict, new: dict, now: dt.datetime) -> dict:
        out, oldest = {}, now - dt.timedelta(days=KEEP_DAYS)
        for s in {*old, *new}:
            by_link = {(i["link"], i["title"]): i for i in [*old.get(s, []), *new.get(s, [])] if i["time"] >= oldest}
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
                                    "calls": [{**c, "time": time(c["time"])} for c in f["calls"]],
                                    "quarters": [{**q, "end": day(q["end"])} for q in f["quarters"]],
                                    "insider_trades": [{**t, "date": day(t["date"])} for t in f["insider_trades"]]}
                                for s, f in doc["figures"].items()}
                self.checked = time(doc["checked"]) if doc["checked"] else None
        except (ValueError, KeyError, TypeError, AttributeError):       # unreadable: ask again
            self.reports, self.results, self.figures, self.checked = {}, {}, {}, None
        try:
            doc = read_json(self._path("news"), {})
            if doc:
                dated = lambda i: {"day": day(i["day"])} if i.get("day") else {}
                items = lambda kept: {s: [{**i, "time": time(i["time"]), **dated(i)} for i in rows]
                                      for s, rows in kept.items()}
                self.filings, self.news = items(doc["filings"]), items(doc["news"])
                self.since = day(doc["since"]) if doc["since"] else None
        except (ValueError, KeyError, TypeError, AttributeError):
            self.filings, self.news, self.since = {}, {}, None

    # ================================================================ reading
    def ready(self, day: dt.date) -> bool:
        return self.checked is not None and (day - self.checked.date()).days <= RESULTS_TRUSTED

    def last(self, symbol: str, day: dt.date) -> dict | None:
        return sr.latest(self.results.get(symbol, []), day)

    def _official(self, symbol: str, today: dt.date) -> dt.date | None:
        """The day of a coming board meeting about results, as the company announced it."""
        return min((f["day"] for f in self.filings.get(symbol, []) if f.get("kind") == feeds.MEETING
                    and f["day"] and f["day"] >= today and "result" in f["title"].lower()), default=None)

    def next_date(self, symbol: str, today: dt.date) -> dt.date | None:
        if official := self._official(symbol, today):
            return official
        coming = (r["date"] for r in self.reports.get(symbol, []) if r["reported"] is None and r["date"] >= today)
        return next(coming, None)

    def _missing_figures(self, symbol: str, day: dt.date) -> dt.date | None:
        """Results that should be out by now but have no figures yet."""
        return next((r["date"] for r in self.reports.get(symbol, []) if r["reported"] is None
                     and 0 < (day - r["date"]).days <= WAIT_FOR_FIGURES), None)

    def serious(self, symbol: str, day: dt.date) -> dict | None:
        """The newest serious filing since 30 days before `day`: the day of a purchase, or of looking."""
        return next((f for f in self.filings.get(symbol, []) if f["serious"]
                     and (day - f["time"].date()).days <= SERIOUS_DAYS), None)

    @staticmethod
    def serious_text(filing: dict) -> str:
        return f"Serious exchange filing on {day_text(filing['time'].date())}: {filing['title'][:120]}"

    def latest(self, symbol: str, now: dt.datetime) -> dict | None:
        """The newest headline or filing of the last days, for the table, which already names a serious filing."""
        filed = (f for f in self.filings.get(symbol, []) if not f["serious"]
                 and f.get("kind") not in (feeds.MEETING, feeds.TALK))
        found = [*self.news.get(symbol, []), *filed]
        newest = max(found, key=lambda i: i["time"], default=None)
        if not newest or now - newest["time"] > dt.timedelta(days=NEWS_DAYS):
            return None
        return {k: newest[k] for k in ("title", "link", "source", "time")}

    def _figures(self, symbol: str, day: dt.date) -> dict:
        found = self.figures.get(symbol)
        return found if found and (day - found["on"]).days <= FIGURES_KEPT else {}

    def stops(self, symbol: str, day: dt.date) -> str | None:
        """Why this company should not be bought on `day`, or None."""
        if why := sr.weak_results(self.last(symbol, day)):
            return why
        if due := self._missing_figures(symbol, day):
            return f"Results were due on {day_text(due)}, and their figures have not arrived yet"
        if filing := self.serious(symbol, day):
            return self.serious_text(filing)
        if not (fig := self._figures(symbol, day)):
            return "Waiting for its quarterly report from Yahoo"
        report = cc.report_growth(self.last(symbol, day), fig)
        if report and report["growth"] <= 0:
            return f"Its quarterly report for {report['end']:%b %Y} shows lower profit than a year ago"
        return None

    def checks(self, symbol: str, day: dt.date, price: float | None) -> list[dict]:
        """Everything worth a look before buying: ok is True, False (look at this first) or None (not known)."""
        last, fig = self.last(symbol, day), self._figures(symbol, day)
        out = [cc.profit(last), cc.report(cc.report_growth(last, fig)), cc.beat(last), self._next(symbol, day),
               cc.next_quarter(fig), cc.sales(fig), cc.forecast(fig), cc.growth_ahead(fig), cc.target(fig, price)]
        if not self._lender(symbol):
            out += [cc.ebitda(fig), cc.debt(fig), cc.cash(fig)]
        return [*out, cc.insiders(fig, day, price), self._pledges(symbol, day), self._filing(symbol, day)]

    def _lender(self, symbol: str) -> bool:
        """Borrowing and interest are a lender's business, so debt, cash flow and EBITDA say little about it."""
        return self.stocks.get(symbol, ("", ""))[1] == FINANCE

    def _next(self, symbol: str, day: dt.date) -> dict:
        name = "Next results"
        if due := self._missing_figures(symbol, day):
            return check(name, False, f"Due on {day_text(due)}, but the figures have not arrived yet")
        date = self.next_date(symbol, day)
        if not date:
            return check(name, None, "Date not known")
        soon = date <= sr.days_later(day, 5)[0]
        sure = "Announced for" if self._official(symbol, day) else "Expected on"
        return check(name, not soon, f"{sure} {day_text(date)}" + (
            ". That is within 5 trading days, so buying now is partly a bet on them" if soon else ""))

    def _pledges(self, symbol: str, day: dt.date) -> dict:
        name = "Promoter pledges"
        found = next((f for f in self.filings.get(symbol, []) if f.get("kind") == feeds.PLEDGE
                      and (day - f["time"].date()).days <= SERIOUS_DAYS), None)
        if found:
            return check(name, False, f"A change was reported on {day_text(found['time'].date())}. "
                                      "Open the filing to see whether shares were pledged or released")
        if not self.since:
            return check(name, None, "Not read yet")
        return check(name, True, f"No change seen {self._reading(day)}")

    def _reading(self, day: dt.date) -> str:
        """How far back the filings go, up to the days that count."""
        return (f"since {day_text(self.since)}, when the app began reading them"
                if (day - self.since).days <= SERIOUS_DAYS else f"in the last {SERIOUS_DAYS} days")

    def _filing(self, symbol: str, day: dt.date) -> dict:
        name = "Exchange filings"
        if found := self.serious(symbol, day):
            return check(name, False, f"Look at this first: {found['title'][:160]}")
        if not self.since:
            return check(name, None, "Not read yet")
        return check(name, True, f"No warning seen {self._reading(day)}")

    def details(self, symbol: str, day: dt.date) -> dict:
        """Everything else for one stock's page."""
        fig, news = self.figures.get(symbol, {}), self.news.get(symbol, [])
        named = feeds.name_patterns({symbol: self.stocks.get(symbol, (symbol, ""))})[symbol]
        calls = [{**c, "link": link} for c in fig.get("calls", []) if (link := feeds.safe_link(c["link"]))
                 and named.search(c["title"]) and feeds.PLANS.search(c["title"])]
        filed, lender = self.filings.get(symbol, []), self._lender(symbol)
        newest = lambda found: sorted(found, key=lambda n: n["time"], reverse=True)
        deals = newest([*(n for n in news if feeds.DEALS.search(n["title"])),
                        *(f for f in filed if f.get("kind") == feeds.DEAL)])
        talk = newest([*calls, *(n for n in news if n["plans"] and n not in deals)])
        official = [f for f in filed if f.get("kind") in (feeds.MEETING, feeds.TALK)]
        code = symbol.replace("&", "%26")
        others = tuple(f"{s}: " for s in self.stocks if s != symbol)
        return {
            "symbol": symbol, "on": fig.get("on"),
            "results": self.results.get(symbol, [])[-6:][::-1],
            "figures": {k: fig.get(k) for k in ("pe", "forward_pe", "margin", "roe", "insiders", "institutions")},
            "ex_dividend": fig["ex_dividend"] if fig.get("ex_dividend") and fig["ex_dividend"] >= day else None,
            "quarters": [{**q, "ebitda": None if lender else q.get("ebitda")} for q in (fig.get("quarters") or [])[:6]],
            "unit": cc.unit(fig.get("quarters_currency")), "lender": lender, "coming": cc.coming(fig),
            "deals": deals[:8],
            "deals_link": {"title": "NSE’s own list of block and bulk deals",
                           "link": "https://www.nseindia.com/report-detail/display-bulk-and-block-deals"},
            "insiders": cc.insider_trades(fig, day)[:8],
            "meetings": official[:8], "since": self.since,
            "filings": [f for f in filed if f not in official and f not in deals][:10],
            "talk": talk[:8], "news": [n for n in news if not n["plans"] and n not in deals][:6],
            "problems": [e for e in self.errors.values() if not e.startswith(others)],
            "links": [{"title": "Screener: 10 years of figures, shareholding and results-call transcripts",
                       "link": f"https://www.screener.in/company/{code}/"},
                      {"title": "NSE: all filings and announcements",
                       "link": f"https://www.nseindia.com/get-quotes/equity?symbol={code}"},
                      {"title": "NSE: insider trades reported by all companies",
                       "link": "https://www.nseindia.com/companies-listing/corporate-filings-insider-trading"}]}

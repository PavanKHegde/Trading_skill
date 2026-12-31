"""Company results, figures, filings and news on the Short term screen."""
import datetime as dt

import pytest

from app import feeds, rules
from app import short_rules as sr
from app.company import FEEDS_EVERY
from app.engine import BUY, EXIT, NO_TRADE, SELL, UserError
from app.providers import ProviderError, RateLimited
from app.shortterm import ShortTermEngine
from app.store import Store
from shared.market_calendar import previous_trading_day
from tests.app_helpers import CFG, DAY, REPORTED, ShortRig, after, at, climb, item, quarters

LAST = previous_trading_day(DAY)
NSE = "https://nsearchives.nseindia.com/corporate/{}_1.pdf"


def rig_with(now="09:35", **reports) -> ShortRig:
    rig = ShortRig()
    rig.provider.reports.update(reports)
    return rig.price(at(now))


def check(rig, name, symbol="AAA") -> dict:
    return next(c for c in rig.short.company(symbol)["checks"] if c["name"] == name)


def filing(symbol, text, when="09-Dec-2026 19:00:00") -> str:
    return item("X", NSE.format(symbol), when, f"X has informed the Exchange about {text}|SUBJECT: Updates")


# ------------------------------------------------------------------ rules
def test_growth_compares_with_the_same_quarter_a_year_earlier():
    done = sr.results(quarters(0.25, beat=0.1))
    assert [r["growth"] for r in done[:4]] == [None] * 4 and len(done) == 12          # the coming one is not a result
    assert done[-1]["growth"] == pytest.approx(0.25) and done[-1]["beat"] == pytest.approx(0.1)
    loss = sr.results([{"date": dt.date(2025, 10, 20), "reported": -4.0, "estimate": None},
                       {"date": dt.date(2026, 10, 20), "reported": 2.0, "estimate": 0.0}])[-1]
    assert loss["growth"] == pytest.approx(1.5) and loss["beat"] is None


def test_results_count_from_the_next_day_and_not_for_ever():
    done = sr.results(quarters())
    assert sr.latest(done, REPORTED)["date"] < REPORTED
    assert sr.latest(done, REPORTED + dt.timedelta(days=1))["date"] == REPORTED
    assert sr.latest(done, REPORTED + dt.timedelta(days=sr.REPORT_KEPT + 1)) is None and sr.latest([], DAY) is None


def test_profit_growth_counts_more_than_price():
    today = {s: sr.facts(climb(LAST, g))[-1] for s, g in (("PRICE", 0.6), ("PROFIT", 0.5), ("PLAIN", 0.2))}
    last = {"PRICE": {"growth": 0.05, "beat": 0.0}, "PROFIT": {"growth": 0.9, "beat": 0.1}, "PLAIN": None}
    assert sr.rank(today, last)[0] == "PROFIT" and sr.rank(today, {})[0] == "PRICE"


@pytest.mark.parametrize("growth, beat, weak", [(0.1, 0.0, False), (0.0, 0.0, True), (-0.1, 0.2, True),
                                                (0.1, -0.05, True), (0.1, -0.04, False), (None, None, False)])
def test_weak_results(growth, beat, weak):
    assert bool(sr.weak_results({"growth": growth, "beat": beat})) is weak and sr.weak_results(None) is None


def test_replay_buys_and_sells_by_results(monkeypatch):
    rows, index = climb(LAST, 0.5), climb(LAST, 0.1, 25000.0)
    facts = {s: {b["date"]: f for b, f in zip(r, sr.facts(r)) if f} for s, r in {"AAA": rows, sr.INDEX: index}.items()}
    run = lambda reports: sr.replay({"AAA": rows}, facts, index, {"AAA": "Banks"}, {"AAA": sr.results(reports)}, CFG)
    good = quarters(reported=rows[250]["date"], coming=None)
    out = rows[265]["date"]
    bad = {"date": out, "reported": 1.0, "estimate": 9.0}
    first = run([*good, bad])["list"][0]
    assert (first["bought"], first["sold"], first["reason"]) == (rows[253]["date"], rows[266]["date"], sr.WEAK)
    assert run(good)["list"][0]["reason"] != sr.WEAK
    assert run(quarters(-0.2, reported=rows[250]["date"], coming=None))["trades"] == 0


# ------------------------------------------------------------------ choosing and selling
def test_a_company_with_falling_profit_is_not_bought():
    rig = rig_with(AAA=quarters(-0.2), BBB=quarters(0.1, beat=-0.1), HHH=quarters(0.8))
    rows = rig.rows()
    assert rows["HHH"]["rank"] == 1 and rows["HHH"]["action"] == BUY and rows["HHH"]["growth"] == pytest.approx(0.8)
    assert rows["AAA"]["action"] == NO_TRADE and "Profit fell on a year ago" in rows["AAA"]["reason"]
    assert rows["BBB"]["action"] == NO_TRADE and "well below what analysts expected" in rows["BBB"]["reason"]


def test_results_without_figures_yet_stop_a_purchase():
    rig = rig_with(AAA=quarters(coming=LAST))
    assert rig.row()["action"] == NO_TRADE
    assert "their figures have not arrived yet" in rig.row()["reason"]
    assert check(rig, "Next results")["ok"] is False


def test_a_serious_filing_stops_a_purchase():
    rig = ShortRig()
    rig.feeds.items[feeds.FILINGS] = [filing("AAA", "resignation of the statutory auditor"),
                                      filing("BBB", "a new order")]
    rig.price(at("09:20")).price(at("09:35"))
    assert rig.row()["action"] == NO_TRADE and "Serious exchange filing on 9 Dec 2026" in rig.row()["reason"]
    assert rig.row("BBB")["action"] == BUY
    assert check(rig, "Exchange filings")["ok"] is False and check(rig, "Exchange filings", "BBB")["ok"] is True


def test_weak_new_results_end_the_signal_and_my_trade():
    rig = rig_with()
    for s in ("AAA", "BBB"):
        rig.short.bought(s, 1000, 5, at("09:36"), signal_id=rig.row(s)["signal_id"], save=True)
    rig.provider.reports = {s: quarters(-0.3 if s == "AAA" else 0.1, reported=DAY) for s in rig.stocks}
    rig.price(at("16:35"))
    assert rig.row()["action"] != SELL                           # they count from the next day
    rig.close_day(DAY)
    rig.price(at("09:20", after(1)), 990.0)
    row = rig.row()
    assert row["action"] == SELL and row["exit_reason"] == sr.WEAK
    assert "Profit fell on a year ago" in row["reason"] and "cancel the stop-loss order" in row["reason"]
    assert rig.short.view()["alerts"][0]["kind"] == "SELL" and rig.row("BBB")["action"] != SELL
    signal = next(s for s in rig.short_store.signals() if s["symbol"] == "AAA")
    assert (signal["status"], signal["exit_reason"], signal["exit_price"]) == ("CLOSED", sr.WEAK, 990)


def test_a_signal_without_a_trade_also_ends_on_weak_results():
    rig = rig_with()
    rig.provider.reports["AAA"] = quarters(-0.3, reported=DAY)
    rig.close_day(DAY)
    rig.price(at("09:35", after(1)))
    assert rig.row()["action"] == EXIT and rig.row()["exit_reason"] == sr.WEAK
    assert rig.rows()["FFF"]["action"] != BUY                    # its place is free on the next day


def test_the_stop_loss_comes_before_weak_results():
    rig = rig_with()
    rig.provider.reports["AAA"] = quarters(-0.3, reported=DAY)
    rig.close_day(DAY)
    rig.price(at("09:35", after(1)), AAA=900.0)
    assert rig.row()["exit_reason"] == rules.STOP


# ------------------------------------------------------------------ collecting
def test_results_are_asked_for_before_the_market_opens_and_after_it_closes():
    rig = rig_with("09:20")
    asked = lambda: [c[0] for c in rig.provider.calls].count("earnings")
    assert asked() == 1
    rig.price(at("11:00")).price(at("16:20"))
    assert asked() == 1
    rig.price(at("16:35"))
    assert asked() == 2
    rig.price(at("07:00", after(1)))
    assert asked() == 2
    rig.price(at("08:35", after(1)))
    assert asked() == 3


def test_no_list_without_results_and_the_error_is_shown():
    rig = ShortRig()
    good, rig.provider.reports = rig.provider.reports, None
    view = rig.price(at("09:35")).short.view()
    assert view["ready"] is False and view["waiting"] == "results" and view["rows"] == []
    assert view["company_error"] == "Yahoo request failed" and rig.short_store.signals() == []
    rig.provider.reports = {"AAA": good["AAA"]}                  # far too few
    rig.clock += 1800
    assert "too few companies" in rig.price(at("10:10")).short.view()["company_error"]
    rig.provider.reports = good
    rig.clock += 1800
    view = rig.price(at("10:45")).short.view()
    assert view["ready"] and view["company_error"] is None and view["replay"]


def test_old_results_are_used_for_a_week_only():
    rig = rig_with()
    rig.provider.reports = None
    assert rig.short.desk.ready(DAY + dt.timedelta(days=7)) and not rig.short.desk.ready(DAY + dt.timedelta(days=8))
    rig.close_day(DAY)
    view = rig.price(at("09:35", after(1))).short.view()
    assert view["ready"] and "Yahoo request failed" in view["company_error"]


def test_figures_only_for_stocks_on_screen_once_a_day():
    rig = rig_with("09:20")
    asked = lambda: sorted(c[1] for c in rig.provider.calls if c[0] == "company")
    assert asked() == sorted(rig.stocks)
    rig.price(at("11:00"))
    assert asked() == sorted(rig.stocks)
    del rig.provider.figures["AAA"]
    rig.close_day(DAY)
    rig.price(at("09:20", after(1)))
    assert "AAA: Yahoo request failed" in rig.short.view()["company_error"] and len(asked()) == 2 * len(rig.stocks)
    rig.provider.figures["AAA"] = {}
    rig.clock += 1800
    rig.price(at("11:00", after(1)))
    assert rig.short.view()["company_error"] is None and len(asked()) == 2 * len(rig.stocks) + 1


def test_everything_is_kept_after_a_restart_and_old_news_is_dropped():
    rig = ShortRig()
    link = "https://www.livemint.com/companies/a.html"
    rig.stocks = {**rig.stocks, "TCS": ("Tata Consultancy Services", "IT")}
    rig.provider.reports["TCS"], rig.provider.figures["TCS"] = quarters(), {"ex_dividend": dt.date(2026, 12, 20)}
    rig.provider.daily_data["TCS"] = climb(LAST, 1.0)
    rig.feeds.items[feeds.NEWS["Mint"][0]] = [item("TCS wins an order", link, "Wed, 09 Dec 2026 04:00:00 GMT")]
    rig.short = ShortTermEngine(rig.engine, Store(":memory:", "yahoo"), rig.stocks, rig.feeds)
    rig.price(at("09:35"))
    rig.feeds.items.clear()                                      # the newspaper has dropped the article
    rig.clock += FEEDS_EVERY
    rig.price(at("11:00"))
    again = ShortTermEngine(rig.engine, rig.short.store, rig.stocks, rig.feeds)
    found = again.company("TCS")
    assert found == rig.short.company("TCS") and found["ex_dividend"] == dt.date(2026, 12, 20)
    assert [t["title"] for t in found["talk"]] == ["TCS wins an order"] and again.desk.checked == at("09:35")
    old = again.desk._merge(again.desk.news, {}, at("09:35", DAY + dt.timedelta(days=120)))
    assert old["TCS"] == []


def test_unreadable_files_are_asked_for_again():
    rig = rig_with()
    for what in ("yahoo", "news"):
        rig.short.desk._path(what).write_text('{"checked": 5, "reports": {"AAA": [{}]}, "filings": 1}')
    desk = ShortTermEngine(rig.engine, rig.short.store, rig.stocks, rig.feeds).desk
    assert desk.checked is None and desk.reports == {} and desk.filings == {}


def test_a_silent_feed_is_shown_but_does_not_stop_signals():
    rig = ShortRig()
    rig.feeds.items[feeds.FILINGS] = feeds.FeedError("nsearchives.nseindia.com did not answer: TimeoutError")
    rig.price(at("09:35"))
    assert "did not answer" in rig.short.view()["company_error"] and rig.row()["action"] == BUY
    assert check(rig, "Exchange filings")["ok"] is None


# ------------------------------------------------------------------ the company check
FULL = {"sales_growth": 0.12, "debt": 0.4, "cash": 5e10, "target": 1200.0, "analysts": 30.0, "year_eps": 44.0,
        "year_eps_before": 40.0, "next_eps": 50.0, "raised": 6.0, "cut": 1.0}


@pytest.mark.parametrize("name, change, ok, text", [
    ("Sales growth", {}, True, "Sales up 12%"), ("Sales growth", {"sales_growth": -0.03}, False, "Sales down 3%"),
    ("Analysts' forecasts", {}, True, "raised 10% in 3 months. In the last 30 days, 6 analysts raised it and 1 cut it"),
    ("Analysts' forecasts", {"year_eps": 36.0}, False, "cut 10%"),
    ("Analysts' forecasts", {"year_eps_before": 0.0}, None, "No forecast"),
    ("Expected growth", {}, True, "grow 14% next year"), ("Expected growth", {"next_eps": 40.0}, False, "fall 9%"),
    ("Expected growth", {"next_eps": 90.0}, None, "too high to rely on"),
    ("Analysts' price target", {}, True, "Average ₹1,200, 20% above the price (30 analysts)"),
    ("Analysts' price target", {"target": 900.0}, False, "10% below"),
    ("Debt", {}, True, "0.4 times"), ("Debt", {"debt": 2.0}, False, "2.0 times"),
    ("Debt", {"debt": None}, None, "Not known"),
    ("Cash from the business", {}, True, "₹5,000 crore came in"),
    ("Cash from the business", {"cash": -1e9}, False, "₹100 crore went out")])
def test_company_check(name, change, ok, text):
    rig = ShortRig()
    rig.provider.figures["AAA"] = {**FULL, **change}
    found = check(rig.price(at("09:35")), name)
    assert found["ok"] is ok and text in found["text"]


def test_results_checks_and_counts():
    rig = ShortRig()
    rig.provider.figures["AAA"] = FULL
    rig.provider.reports["AAA"] = quarters(0.2, beat=0.05, coming=dt.date(2026, 12, 15))
    rig.price(at("09:35"))
    assert "₹10.00 in the results of 20 Oct 2026, up 20%" in check(rig, "Profit growth")["text"]
    assert "5% above the analysts' estimate" in check(rig, "Against expectations")["text"]
    soon = check(rig, "Next results")
    assert soon["ok"] is False and "within 5 trading days" in soon["text"]
    assert rig.row()["checks"] == {"good": 9, "look": 1, "unknown": 0} and rig.row()["action"] == BUY


def test_a_stock_shows_its_own_data_problems_only():
    rig = ShortRig()
    del rig.provider.figures["AAA"]
    rig.price(at("09:35"))
    assert rig.short.company("AAA")["problems"] == ["AAA: Yahoo request failed"]
    assert rig.short.company("BBB")["problems"] == []
    assert "in line with the analysts' estimate" in check(rig, "Against expectations")["text"]


def test_a_bank_is_not_judged_by_debt_or_cash():
    rig = ShortRig(stocks={s: (n, "Financial Services" if s == "AAA" else i)
                           for s, (n, i) in ShortRig.STOCKS.items()}).price(at("09:35"))
    names = {c["name"] for c in rig.short.company("AAA")["checks"]}
    assert not names & {"Debt", "Cash from the business"} and "Debt" in {
        c["name"] for c in rig.short.company("BBB")["checks"]}


def test_details_hold_results_links_and_only_safe_addresses():
    rig = ShortRig()
    call = {"title": "AAA Company (NSE:AAA) Q2 Earnings Call Highlights", "source": "GuruFocus", "time": at("09:00")}
    link = "https://finance.yahoo.com/news/a.html"
    rig.provider.figures["AAA"] = {"calls": [
        {**call, "link": link}, {**call, "link": "javascript:alert(1)"},
        {**call, "link": link, "title": "AAA doubters"},
        {**call, "link": link, "title": "Results of the steel market"}]}
    found = rig.price(at("09:35")).short.company("AAA")
    assert [c["link"] for c in found["talk"]] == [link]
    assert len(found["results"]) == 6 and found["results"][0]["date"] == REPORTED
    assert all(x["link"].startswith("https://www.") for x in found["links"])
    with pytest.raises(UserError, match="not on the short-term list"):
        rig.short.company("ZZZ")


def test_rate_limit_stops_asking_for_figures():
    rig = ShortRig()

    def refuse(symbol, name):
        rig.provider.calls.append(("company", symbol))
        raise RateLimited("429")
    rig.provider.company = refuse
    rig.price(at("09:35"))
    assert [c[0] for c in rig.provider.calls].count("company") == 1
    assert "limiting requests" in rig.short.view()["company_error"] and rig.row()["action"] == BUY


def test_a_provider_without_company_data_says_so():
    from app.providers import Provider
    for ask in (lambda p: Provider.earnings(p, ["TCS"]), lambda p: Provider.company(p, "TCS", "Tata")):
        with pytest.raises(ProviderError):
            ask(ShortRig().provider)

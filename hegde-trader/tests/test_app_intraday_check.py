"""Checking one stock by name on the Intraday tab: who it is, when to buy and sell it, and what speaks for it."""
import datetime as dt

import pytest

from app import feeds
from app import intraday_factors as fa
from app import intraday_rules as ir
from app import rules
from app.engine import BUY, MISSED, NO_TRADE, SELL, STALE, WAIT, UserError
from app.intraday import MAX_CHECKED, IntradayEngine
from app.providers import Provider, ProviderError
from shared.market_calendar import previous_trading_day
from tests.app_helpers import DAY, DayRig, Rig, after, at, item, uptrend
from tests.test_app_intraday import CLOSES, MORNING, NEXT, PAST, SIGNAL, bar, earlier, first_hour

YESTERDAY = previous_trading_day(DAY)


def rig_with(symbol="NEWCO", name="Newco Industries Limited", now="09:31", candles=None, large=True) -> DayRig:
    """The watchlist has TCS only; `symbol` trades like the example with a signal, and is `large` enough for one."""
    rig = DayRig()
    if large:
        rig.intraday._companies[symbol] = "Newco Industries"
    rig.provider.names = {symbol: name}
    rig.provider.five["TCS"] = rig.provider.five[symbol] = list(candles or SIGNAL)
    rig.provider.daily_data[symbol] = [dict(b) for b in rig.provider.daily_data["TCS"]]
    for s, close in (("NIFTY", 25000.0), ("INDIAVIX", 14.0)):
        rig.provider.daily_data[s] = uptrend(YESTERDAY, close=close)
    rig.provider.five["NIFTY"] = [bar(c["t"].strftime("%H:%M"), *[25000 + 10 * i] * 4, 0) for i, c in enumerate(MORNING)]
    rig.provider.results[symbol] = [DAY + dt.timedelta(days=30)]
    rig.provider.quotes[symbol] = {"bid": 1005.9, "ask": 1006.0}
    return rig.to(at(now))


def serious(name="Newco Industries Limited", when="10-Dec-2026 08:50:00") -> str:
    return item(name, "https://nsearchives.nseindia.com/corporate/NEWCO_1.pdf", when,
                "Newco Industries Limited has informed the Exchange regarding default in payment of interest on its loan")


# ------------------------------------------------------------------ which stock
def test_names_as_people_type_them():
    rig = rig_with(large=False)
    find = lambda text: list(rig.intraday._find(text))
    assert find("tata steel") == ["TATASTEEL"] and find(" infy ") == ["INFY"] and find("zomato") == ["ETERNAL"]
    assert find("newco") == ["NEWCO"] and rig.intraday._find("newco") == {"NEWCO": "Newco Industries"}
    assert {"HDFCBANK", "HDFCLIFE", "HDFCAMC"} <= set(find("HDFC"))                     # several fit: I choose
    assert find("SBI Life") == ["SBILIFE"] and find("suzlon") == ["SUZLON"]            # a mid-sized company
    for bad, why in (("", "Type a stock name"), ("nosuchname", "No NSE stock found"), ("500325.BO", "Only NSE")):
        with pytest.raises(UserError, match=why):
            rig.intraday.check(bad)
    rig.provider.names = None                                                          # the name search is down
    assert find("airtel") == ["BHARTIARTL"]
    with pytest.raises(UserError, match="Could not look up"):
        rig.intraday.check("newco")


def test_several_companies_are_offered_and_none_is_followed():
    rig = rig_with()
    choices = rig.intraday.check("tata motors")["choices"]
    assert {c["symbol"] for c in choices} == {"TMPV", "TMCV"} and rig.intraday._checked(DAY) == {}


def test_checking_again_keeps_the_name_and_the_first_time():
    rig = rig_with(large=False)
    rig.intraday.check("newco")
    first = rig.intraday._checked(DAY)["NEWCO"]
    assert first["name"] == "Newco Industries"
    rig.to(at("09:50")).intraday.check("NEWCO")                                        # now by its symbol
    assert rig.intraday._checked(DAY)["NEWCO"] == first
    rig.engine.set_watchlist(["TCS", "OWNCO"])                                         # on the list, but not in any search
    assert rig.intraday._find("ownco") == {"OWNCO": "OWNCO"}


def test_a_stock_without_prices_is_not_followed_and_does_not_stop_the_others():
    rig = rig_with()
    rig.provider.names["GONE"] = "Gone Limited"
    with pytest.raises(UserError, match="no prices for GONE"):
        rig.intraday.check("gone")
    assert rig.intraday._checked(DAY) == {} and rig.to(at("09:33")).engine.state()["error"] is None


# ------------------------------------------------------------------ when to buy and when to sell
def test_waiting_then_buy_then_sell():
    rig = rig_with()
    assert rig.intraday.check("newco") == {"symbol": "NEWCO"}                          # prices arrive with the answer
    a = rig.intraday.analysis("NEWCO")
    assert a["action"] == WAIT and "Decide at 10:15, not before" in a["buy"] and "above ₹1,005.00" in a["buy"] and a["name"] == "Newco Industries"
    assert [x["name"] for x in a["exits"]] == ["Target", "Stop-loss", "15:05", "Break-even"]
    assert a["exits"][1]["price"] == 995 and "trigger ₹995.00" in a["exits"][1]["text"]

    a = rig.to(at("10:15")).intraday.analysis("NEWCO")
    assert a["action"] == BUY and a["title"] == "Buy now" and "at ₹1,007.00 or less" in a["buy"] and "10:25" in a["buy"]
    target, even = a["exits"][0]["price"], a["exits"][3]["price"]
    assert target == 1026 and rules.result(1006, even, 7, 996, DAY, DAY)["net"] == pytest.approx(0, abs=0.05)
    assert [x["title"] for x in rig.day_store.alerts() if x["symbol"] == "NEWCO"] == ["BUY SIGNAL: NEWCO"]

    signal = rig.row("NEWCO")["signal_id"]
    rig.intraday.bought("NEWCO", 1006.5, 7, at("10:15"), signal_id=signal, save=True)
    assert rig.intraday.analysis("NEWCO")["title"] == "You own it. Keep holding"
    rig.provider.five["NEWCO"] = [*SIGNAL, bar("10:20", 1005, 1005, 994, 995)]
    a = rig.to(at("10:21")).intraday.analysis("NEWCO")
    assert a["action"] == SELL and a["title"] == "Sell now in Groww" and a["buy"] is None


def test_a_signal_from_before_the_check_is_missed_and_not_recorded():
    rig = rig_with(now="11:00", candles=[*SIGNAL, bar("10:59", 1006, 1006, 1006, 1006)])
    rig.intraday.check("NEWCO")
    a = rig.intraday.analysis("NEWCO")
    assert a["action"] == MISSED and "passed every test at 10:15, at ₹1,006.00, before you checked it" in a["reason"]
    assert a["buy"] is None and a["exits"] == []
    assert [s["symbol"] for s in rig.day_store.signals()] == ["TCS"]                   # the watchlist is as before
    rig.intraday.check("TCS")
    assert rig.intraday.analysis("TCS")["title"] == "Do not buy now"


def test_no_trade_gives_no_entry():
    rig = rig_with()
    rig.provider.results["NEWCO"] = [DAY]
    rig.intraday.check("newco")
    a = rig.intraday.analysis("NEWCO")
    assert a["action"] == NO_TRADE and a["title"] == "Do not buy" and a["exits"] == [] and "results" in a["reason"]


def test_a_small_company_can_be_looked_up_but_gets_no_entry():
    rig = rig_with(large=False)
    rig.intraday.check("newco")
    a = rig.to(at("10:15")).intraday.analysis("NEWCO")
    assert a["action"] == NO_TRADE and "Not in the NIFTY 100 or Midcap 150" in a["reason"]
    assert a["buy"] is None and a["exits"] == [] and a["factors"] and a["prices"]
    assert [s["symbol"] for s in rig.day_store.signals()] == ["TCS"]


def test_only_the_intraday_tab_changes():
    rig = rig_with()
    before = [r["symbol"] for r in rig.engine.state()["rows"]]
    rig.intraday.check("newco")
    state = rig.to(at("10:15")).engine.state()
    assert [r["symbol"] for r in state["rows"]] == before == ["TCS"] and rig.engine.watchlist() == ["TCS"]
    assert {r["symbol"] for r in state["intraday"]["rows"]} == {"TCS", "NEWCO"}
    assert state["intraday"]["checked"] == [{"symbol": "NEWCO", "name": "Newco Industries"}]
    assert all(s["symbol"] != "NEWCO" for s in rig.store.signals())
    with pytest.raises(UserError, match="Only the Intraday tab"):
        rig.engine.check("newco")


# ------------------------------------------------------------------ how long it is followed
def test_followed_until_the_session_ends():
    rig = rig_with()
    rig.intraday.check("newco")
    again = IntradayEngine(rig.engine, rig.day_store, rig.feeds)                       # the app was started again
    assert "NEWCO" in again._symbols()
    rig.provider.time = at("16:00")
    assert "NEWCO" in rig.intraday._symbols()
    rig.provider.time = at("09:00", after(1))
    assert "NEWCO" not in rig.intraday._symbols() and "NIFTY" not in rig.intraday.also_needed()
    with pytest.raises(UserError, match="Check this stock first"):
        rig.intraday.analysis("NEWCO")


def test_an_evening_check_is_for_the_next_session():
    rig = rig_with(now="16:20", candles=[*PAST, *first_hour(CLOSES), NEXT, bar("15:25", 1003, 1003, 1003, 1003)])
    rig.intraday.check("newco")
    a = rig.intraday.analysis("NEWCO")
    assert a["day"] == after(1) and a["action"] == WAIT and "above ₹1,006.50" in a["buy"] and "at 10:15 on 11 Dec 2026" in a["reason"]
    assert {f["group"] for f in a["factors"]} == {fa.MARKET, fa.BIGGER}                # nothing from a day that is over
    rig.provider.time = at("10:00", after(1))
    assert "NEWCO" in rig.intraday._symbols()


def test_stop_following_and_the_limit():
    rig = rig_with()
    rig.intraday.check("newco")
    rig.intraday.uncheck("NEWCO")
    assert "NEWCO" not in rig.intraday._symbols() and "NEWCO" not in rig.intraday._news
    for i in range(MAX_CHECKED):
        rig.provider.names[f"CO{i}"], rig.provider.daily_data[f"CO{i}"] = f"Number{i} Limited", uptrend(YESTERDAY)
        rig.intraday.check(f"number{i}")
    with pytest.raises(UserError, match="Remove one first"):
        rig.intraday.check("newco")


def test_asking_again_does_not_break_a_wait_after_error_429():
    rig = rig_with(large=False)
    rig.engine._backoff, rig.engine._next_try = 120, rig.clock + 120
    rig.provider.calls.clear()
    rig.intraday.check("newco")
    assert [c[0] for c in rig.provider.calls] == ["find", "daily"]


# ------------------------------------------------------------------ news
def test_a_serious_filing_stops_the_signal():
    rig = rig_with()
    rig.feeds.items[feeds.FILINGS] = [serious()]
    rig.intraday.check("newco")
    a = rig.to(at("10:15")).intraday.analysis("NEWCO")
    assert a["action"] == NO_TRADE and "Read this first" in a["reason"] and a["news"][0]["serious"]
    assert all(s["symbol"] != "NEWCO" for s in rig.day_store.signals())
    assert rig.row("TCS")["action"] == BUY and "Exchange filings" not in [c["name"] for c in rig.row("TCS")["checks"]]


def test_old_filings_and_silent_feeds_do_not_stop_it():
    rig = rig_with()
    rig.feeds.items[feeds.FILINGS] = [serious(when="07-Dec-2026 18:00:00")]
    rig.intraday.check("newco")
    assert rig.to(at("10:15")).intraday.analysis("NEWCO")["action"] == BUY
    rig = rig_with()
    rig.feeds.items[feeds.FILINGS] = feeds.FeedError("NSE did not answer")
    rig.intraday.check("newco")
    a = rig.intraday.analysis("NEWCO")
    filing = next(c for c in a["checks"] if c["name"] == "Exchange filings")
    assert filing["ok"] is None and "NSE did not answer" in a["problems"]


def test_news_is_read_twice_an_hour():
    rig = rig_with()
    rig.intraday.check("newco")
    asked = len(rig.feeds.asked)
    rig.intraday._read_news(at("09:55"))
    assert len(rig.feeds.asked) == asked
    rig.intraday._read_news(at("10:02"))
    assert len(rig.feeds.asked) == 2 * asked


# ------------------------------------------------------------------ a daily candle that Yahoo left out
def test_five_minute_prices_stand_in_for_a_missing_daily_candle():
    def without_yesterday(bars):
        rig = rig_with(candles=[*PAST[:-12], *bars, *MORNING, NEXT])
        for s in ("TCS", "NEWCO"):
            rig.provider.daily_data[s] = [b for b in uptrend(YESTERDAY) if b["date"] < YESTERDAY]
            for b in rig.provider.daily_data[s]:
                b.update(volume=5e6, low=b["close"] - 15)
        rig.engine._daily.clear(), rig.engine._daily_key.clear()
        return rig.to(at("09:31"))

    day = [bar("09:15", 995, 1001, 990, 1000, 5, YESTERDAY), bar("15:25", 1000, 1006, 999, 1001, 7, YESTERDAY)]
    rig = without_yesterday(day)
    last = rig.intraday._daily_before("TCS", DAY)[-1]
    assert last == {"date": YESTERDAY, "open": 995, "high": 1006, "low": 990, "close": 1001, "volume": 12}
    assert rig.row()["action"] == WAIT and Rig.row(rig)["action"] == STALE                # swing waits for Yahoo
    assert without_yesterday(day[:1]).row()["action"] == NO_TRADE                        # that day is not complete


# ------------------------------------------------------------------ the factors
def factor(name, **kw):
    given = {"candles": MORNING, "five": MORNING, "daily": uptrend(YESTERDAY), "index": [], "index_daily": None,
             "vix": None, "vix_now": None, **kw}
    return next(f for f in fa.everything(**given) if f["name"] == name)


def test_market_factors_compare_the_same_moment():
    index, daily = [bar("09:15", 100, 100, 100, 100), bar("10:10", 101, 101, 101, 101), bar("10:15", 90, 90, 90, 90)], \
        uptrend(YESTERDAY, close=100.0)
    assert factor("NIFTY 50", index=index, index_daily=daily)["text"] == "Up 1.0% on the last close"   # not 10:15
    weak = factor("Against the NIFTY 50", index=index, index_daily=daily)
    assert weak["ok"] is False and "0.4% weaker" in weak["text"]
    assert factor("NIFTY 50")["ok"] is None and factor("Against the NIFTY 50")["ok"] is None
    vix = [{"close": 14.0}] * 20
    assert factor("India VIX", vix=vix, vix_now=12.0)["ok"] and factor("India VIX", vix=vix, vix_now=16.0)["ok"] is False


def test_the_20_day_high_is_the_entry_level():
    above, below = factor("20-day high"), factor("20-day high", candles=MORNING[:3])
    assert above["ok"] is True and "0.10% above ₹1,005.00" in above["text"]
    assert below["ok"] is False and "0.5% below ₹1,005.00" in below["text"]
    assert "0.5% below" in factor("20-day high", candles=[])["text"]                   # before the open: the last close
    assert factor("20-day high", daily=None)["ok"] is None


def test_bigger_picture():
    assert factor("Daily trend")["ok"] is True
    falling = [{**b, "close": 2000 - b["close"]} for b in uptrend(YESTERDAY)]
    assert factor("Daily trend", daily=falling)["ok"] is False and factor("Daily trend", daily=None)["ok"] is None


def test_todays_factors():
    assert factor("Day's average price (VWAP)")["ok"] is True
    assert factor("Day's average price (VWAP)", candles=[{**c, "volume": 0.0} for c in MORNING])["ok"] is None
    many = [{**c, "volume": 9e9 if c is MORNING[0] else 1000.0} for c in MORNING]      # the first candle is left out
    assert "1.0 times" in factor("Volume so far", candles=many, five=[*PAST, *many])["text"]
    assert factor("Volume so far")["ok"] is None
    assert factor("Volume so far", candles=many, five=[*PAST, *many])["ok"] is False    # the rule needs twice the usual
    busy = [{**c, "volume": 2000.0} for c in MORNING]
    assert factor("Volume so far", candles=busy, five=[*PAST, *busy])["ok"] is True
    assert factor("RSI")["ok"] is None and factor("Momentum (MACD)")["ok"] is None
    rising = [bar(f"{9 + (15 + 5 * i) // 60:02}:{(15 + 5 * i) % 60:02}", *[1000 + i * i / 10] * 4) for i in range(60)]
    long = {"candles": rising, "five": rising}
    assert factor("5-minute trend", **long)["ok"] and factor("Momentum (MACD)", **long)["ok"]
    assert factor("RSI", **long)["ok"] is False and "risen fast" in factor("RSI", **long)["text"]


@pytest.mark.parametrize("volume", [1990.0, 2000.0])
def test_the_volume_factor_and_the_entry_rule_agree(volume):
    """Busy weeks before quiet ones: an average of fewer days would say something else than the rule."""
    five = [{**c, "volume": 1500.0 if i < 120 else 500.0} for i, c in enumerate(earlier(20))]
    hour = first_hour(CLOSES, volume)
    found = ir.scan(hour, ir.usual_volume(ir.hour_volumes(five), DAY), uptrend(YESTERDAY))
    assert factor("Volume so far", candles=hour, five=[*five, *hour])["ok"] is bool(found["entry"]) is (volume == 2000)


def test_factors_never_read_later_candles():
    later = bar("10:15", 500, 500, 500, 500, 9e9)
    args = (uptrend(YESTERDAY), [], None, None, None)
    assert fa.everything(MORNING, [*MORNING, later], *args) == fa.everything(MORNING, MORNING, *args)


def test_prices_to_know():
    by = {p["name"]: p["value"] for p in fa.prices(MORNING, uptrend(YESTERDAY))}
    assert by["Today's high"] == 1006.5 and by["Last close"] == 1000 and by["Highest in 20 days"] == 1005
    assert fa.prices([], None) == []


def test_a_provider_without_a_name_search_says_so():
    with pytest.raises(ProviderError, match="cannot look up"):
        Provider.find(Rig().provider, "x")

"""The Short term screen: how it chooses stocks, its own signals and trades, and that it leaves the others alone."""
import datetime as dt

import pytest

from app import rules
from app import short_rules as sr
from app.engine import BUY, EXIT, HOLD, NO_TRADE, SELL, STALE, WAIT, UserError
from app.nifty100 import STOCKS
from app.providers import ProviderError, RateLimited
from app.shortterm import ShortTermEngine
from app.store import Store
from shared import symbols as sym
from shared.market_calendar import previous_trading_day
from tests.app_helpers import CFG, DAY, ShortRig, after, at, candle, climb, quarters

LAST = previous_trading_day(DAY)
FIVE = ["AAA", "BBB", "CCC", "DDD", "EEE"]
A, B = (sr.levels(1000, sr.facts(climb(LAST, g))[-1]["atr"]) for g in (0.9, 0.8))       # AAA and BBB, bought at 1000


def picked(**prices) -> ShortRig:
    return ShortRig().price(at("09:35"), **prices)


def owned(symbol="AAA") -> ShortRig:
    rig = picked()
    rig.short.bought(symbol, 1000, 6, at("09:36"), signal_id=rig.row(symbol)["signal_id"], save=True)
    return rig


# ------------------------------------------------------------------ rules
def test_facts_need_a_year_and_leave_out_the_latest_month():
    rows = climb(LAST, 0.5)
    found = sr.facts(rows)
    assert found[251] is None and found[252]
    jump = rows[:-5] + [{**b, "close": b["close"] * 1.3} for b in rows[-5:]]
    spread = lambda f: f["six"] / f["year"]                      # the same spread divides both, so it cancels out
    assert spread(sr.facts(jump)[-1]) == pytest.approx(spread(found[-1]))
    assert sr.facts([{**b, "close": 100, "high": 100, "low": 100} for b in rows])[-1] is None


def test_strongest_first_and_wild_swings_count_against_a_stock():
    calm, weak = climb(LAST, 0.5), climb(LAST, 0.1)
    wild = [{**b, "close": b["close"] * (1.03 if i % 2 else 1)} for i, b in enumerate(calm)]
    today = {s: sr.facts(r)[-1] for s, r in {"WILD": wild, "WEAK": weak, "CALM": calm}.items()}
    assert sr.rank(today, {})[0] == "CALM" and sr.rank({}, {}) == []


def test_levels_are_prices_an_order_accepts():
    p = sr.levels(1003.33, 20.0)
    assert p == {"entry": 1003.33, "stop": 943.3, "risk": 60.03, "target": 1243.4, "max_price": 1018.3}


def test_todays_list_holds_100_valid_symbols_with_an_industry():
    assert len(STOCKS) == 100 and sr.INDEX not in STOCKS and sym.to_yahoo(sr.INDEX) == "^NSEI"
    assert all(sym.parse(s) == (s, "NSE") and name and industry for s, (name, industry) in STOCKS.items())


# ------------------------------------------------------------------ choosing stocks
def test_buys_the_five_strongest_after_0930():
    rig = ShortRig().price(at("09:20"))
    assert {r["action"] for r in rig.rows().values()} == {WAIT} and rig.short_store.signals() == []
    assert "after 09:30 today" in rig.row()["reason"] and rig.row()["stop"] == A["stop"]
    rig.price(at("09:35"))
    assert [s for s, r in rig.rows().items() if r["action"] == BUY] == FIVE
    assert "Next in line. All 5 places" in rig.row("FFF")["reason"]
    row = rig.row()
    assert (row["rank"], row["name"], row["entry"], row["qty"]) == (1, "AAA Company", 1000, 6)
    assert row["card"]["max_price"] == A["max_price"] and row["exit_by"] == after(42)
    assert row["stop_order"]["trigger"] == row["stop"] and row["cost"] == 6000
    assert [a["title"] for a in rig.short.view()["alerts"]] == [f"BUY SIGNAL: {s}" for s in FIVE[::-1]]


def test_at_most_two_from_one_industry():
    stocks = {s: (n, "Banks" if s in "AAABBBCCC" else i) for s, (n, i) in ShortRig.STOCKS.items()}
    rows = ShortRig(stocks=stocks).price(at("09:35")).rows()
    assert rows["CCC"]["action"] == WAIT and "Already 2 stocks from Banks" in rows["CCC"]["reason"]
    assert rows["FFF"]["action"] == BUY


def test_strong_industries_are_the_better_half_by_average_gain():
    today = {s: {"gain6": g} for s, g in (("A1", 0.5), ("A2", 0.1), ("B1", 0.4), ("C1", 0.2), ("D1", -0.1))}
    industry = {"A1": "A", "A2": "A", "B1": "B", "C1": "C", "D1": "D"}
    assert sr.strong_industries(today, industry) == {"A", "B"} and sr.strong_industries({}, industry) == set()
    assert sr.strong_industries({s: today[s] for s in ("A1", "B1", "C1")}, industry) == {"A", "B"}


def test_a_weak_industry_is_shown_but_does_not_stop_a_purchase():
    rig = picked()
    found = {s: rig.short.company(s)["checks"][-1] for s in ("AAA", "EEE")}
    assert found["AAA"] == {"name": "Industry strength", "ok": True,
                            "text": "Industry 0 is in the stronger half of industries over the last 6 months"}
    assert found["EEE"]["ok"] is False and "weaker half" in found["EEE"]["text"]
    assert rig.row("EEE")["action"] == BUY and rig.row("EEE")["checks"]["look"] == 1


def test_reasons_not_to_buy():
    rig = ShortRig()
    data = rig.provider.daily_data
    data["AAA"] = climb(LAST, 0.9, 9000.0)
    data["BBB"][-1] = {**data["BBB"][-1], "close": 700.0, "low": 700.0}
    rig.price(at("09:35"), AAA=9000.0, BBB=700.0, CCC=1040.0)
    rows = rig.rows()
    assert rows["AAA"]["reason"] == "Too expensive for your limits"
    assert rows["BBB"]["reason"].startswith("No uptrend") and "moved too far" in rows["CCC"]["reason"]
    assert {rows[s]["action"] for s in ("AAA", "BBB", "CCC")} == {NO_TRADE}
    assert [s for s, r in rows.items() if r["action"] == BUY] == ["DDD", "EEE", "FFF", "GGG", "HHH"]


def test_nothing_new_while_the_index_is_weak():
    rig = ShortRig()
    rig.provider.daily_data["NIFTY"] = climb(LAST, -0.2, 25000.0)
    view = rig.price(at("09:35")).short.view()
    assert view["index_up"] is False and rig.short_store.signals() == []
    assert {r["action"] for r in view["rows"]} == {NO_TRADE}


def test_old_prices_and_late_hours_open_nothing():
    rig = ShortRig().price(at("09:35"))
    assert len(rig.short_store.signals()) == 5
    rig = ShortRig().to(at("09:35"))
    rig.short.refresh()                                          # no candle yet today
    assert rig.short_store.signals() == [] and rig.row()["action"] == STALE
    rig = ShortRig().price(at("15:05"))
    assert rig.short_store.signals() == [] and "No new buys after 15:00" in rig.row()["reason"]


def test_a_signal_can_be_bought_for_three_days_below_its_highest_price():
    rig = picked().price(at("10:00"), AAA=A["max_price"] + 0.1)
    assert rig.row()["action"] == HOLD and "the highest price to pay" in rig.row()["reason"]
    rig.price(at("10:00", after(2)))
    assert rig.row()["action"] == BUY and rig.short_store.signals()[0]["entry"] == 1000
    rig.price(at("10:00", after(3)))
    assert rig.row()["action"] == HOLD and "could be bought until 14 Dec 2026" in rig.row()["reason"]
    rig.provider.time = at("10:25", after(3))
    assert rig.row()["action"] == STALE


# ------------------------------------------------------------------ exits
def test_a_freed_place_is_used_the_next_day_and_the_stock_then_rests():
    rig = picked().price(at("11:00"), AAA=930.0)
    row = rig.row()
    assert row["action"] == EXIT and row["exit_reason"] == rules.STOP and row["exit_price"] == 930
    assert rig.rows()["FFF"]["action"] == WAIT and len(rig.short_store.signals()) == 5
    rig.close_day(DAY)
    rig.price(at("09:35", after(1)))
    assert rig.rows()["FFF"]["action"] == BUY
    assert "No new one until after" in rig.row()["reason"]
    assert sr.days_later(DAY, 21)[0] == after(21)


def test_target_and_time_limit():
    rig = picked().price(at("11:00"), AAA=1250.0)
    rig.price(at("11:10"), AAA=1250.0)                          # the candle is finished once another follows
    assert rig.row()["exit_reason"] == rules.TARGET and rig.row()["exit_price"] == A["target"]
    last = after(42)
    for n in range(42):
        rig.close_day(after(n))
    rig.price(at("15:25", last))
    assert rig.row("BBB")["action"] == HOLD
    rig.close_day(last, 1010.0)
    rig.price(at("16:20", last), 1010.0)
    done = rig.row("BBB")
    assert (done["action"], done["exit_reason"], done["exit_price"]) == (EXIT, rules.TIME, 1010)


def test_my_trade_gets_its_own_target_and_a_sell_alert():
    rig = owned()
    out = rig.short.bought("BBB", 1010, 5, at("09:36"), signal_id=rig.row("BBB")["signal_id"])
    assert out["stop"] == B["stop"] and out["target"] == sr.target(1010, 1010 - B["stop"]) > B["target"]
    assert out["stop_order"]["trigger"] == B["stop"] > out["stop_order"]["limit"]
    assert rig.row()["action"] == HOLD and "Keep the stop-loss at" in rig.row()["reason"]
    rig.price(at("11:00"), AAA=938.0)
    assert rig.row()["action"] == SELL and rig.short.view()["alerts"][0]["kind"] == "SELL"
    rig.short.sold(1, 938, at("11:00"))
    assert rig.short.view()["trades"]["summary"]["count"] == 1


def test_my_time_limit_alert_comes_while_i_can_still_sell():
    rig = owned()
    for n in range(42):
        rig.close_day(after(n))
    rig.price(at("09:20", after(42)))
    assert rig.row()["action"] == SELL and "Sell before 15:30 today" in rig.row()["reason"]


def test_a_purchase_needs_a_short_term_signal():
    with pytest.raises(UserError, match="no short-term signal"):
        picked().short.bought("AAA", 1000, 1, at("09:36"))


def test_restart_keeps_signals_and_shows_results_dates(tmp_path):
    rig = ShortRig(short_store=Store(tmp_path / "s.db", "yahoo"))
    rig.provider.reports["BBB"] = quarters(coming=None)
    rig.price(at("09:35"))
    again = ShortTermEngine(rig.engine, Store(tmp_path / "s.db", "yahoo"), rig.stocks, rig.feeds)
    rows = {r["symbol"]: r for r in again.view()["rows"]}
    assert rows["AAA"]["entry"] == 1000 and rows["AAA"]["results"] == dt.date(2027, 1, 20)
    assert rows["BBB"]["results"] is None


# ------------------------------------------------------------------ prices
def test_all_stocks_once_then_only_those_on_screen():
    rig = ShortRig().price(at("09:35"))
    calls = rig.provider.calls
    assert calls[0] == ("earnings", tuple(rig.stocks)) and calls[1] == ("daily", ("NIFTY", *rig.stocks))
    assert [c[0] for c in calls].count("daily") == 1
    rig.clock += 299
    assert rig.short.refresh() is False                          # prices at most every 5 minutes
    rig.price(at("09:46"))
    assert [c[0] for c in calls].count("daily") == 1
    assert calls[-1][0] == "five" and set(calls[-1][1]) == set(rig.stocks)


def test_opening_the_app_late_shows_the_new_list_within_a_minute():
    rig = picked()
    rig.close_day(DAY)
    rig.provider.five = {s: [{**c[-1], "t": at("10:00", after(1))}] for s, c in rig.provider.five.items()}
    rig.provider.time = at("10:02", after(1))
    rig.clock += 60000
    rig.short.refresh()
    rig.clock += 60
    assert rig.short.refresh() and rig.row("HHH")["price"]["stale"] is False


def test_a_few_missing_stocks_are_named_and_many_stop_the_list(monkeypatch):
    rig = ShortRig()
    del rig.provider.daily_data["AAA"]
    view = rig.price(at("09:35")).short.view()
    assert view["missing"] == ["AAA"] and view["ready"] and len(rig.short_store.signals()) == 5
    monkeypatch.setattr("app.shortterm.MAX_MISSING", 0)
    rig = ShortRig()
    del rig.provider.daily_data["AAA"]
    view = rig.price(at("09:35")).short.view()
    assert not view["ready"] and view["rows"] == [] and rig.short_store.signals() == []


def test_yesterdays_ranking_is_never_used_for_tomorrow():
    rig = picked()
    rig.price(at("15:50"))                                       # today's completed candle has not arrived
    assert rig.short.view()["ready"] is False
    rig.close_day(DAY)
    rig.price(at("16:20"))
    assert rig.short.view()["ready"] and rig.short.view()["day"] == after(1)


# ------------------------------------------------------------------ the other screens stay as they are
def test_other_screens_do_not_change():
    alone, beside = ShortRig(with_intraday=True), ShortRig(with_intraday=True)
    beside.price(at("09:35"))
    beside.provider.calls.clear()
    alone.engine.short = None
    states = []
    for rig in (alone, beside):
        rig.provider.five.clear()
        rig.clock = 1000.0
        rig.to(at("10:10"))
        states.append((rig.engine.state(), rig.provider.calls))
    assert states[0] == states[1]


def test_short_term_failure_stays_on_its_own_screen():
    rig = ShortRig()
    rig.provider.fail = ProviderError("Yahoo returned no prices")
    rig.price(at("09:35"))
    view = rig.short.view()
    assert view["error"] == "Yahoo returned no prices" and not view["loading"]
    assert rig.engine.state()["error"] is None


def test_waits_when_yahoo_told_the_app_to_slow_down():
    rig = ShortRig()
    rig.provider.fail = RateLimited("429")
    rig.to(at("09:35"))
    rig.provider.fail = None
    rig.provider.calls.clear()
    assert rig.short.refresh() is False and rig.provider.calls == []


def test_every_screen_counts_the_same_capital():
    rig = owned()
    rig.short.bought("BBB", 1000, 33, at("09:36"), signal_id=rig.row("BBB")["signal_id"], save=True)
    assert "more than your capital" in rig.row("CCC")["card"]["warning"]
    rig.provider.five["TCS"] = [candle("10:05", 1000)]
    rig.to(at("10:10"))
    swing = next(r for r in rig.engine.state()["rows"] if r["symbol"] == "TCS")
    assert "more than your capital" in swing["card"]["warning"]


# ------------------------------------------------------------------ replay
def test_replay_follows_the_rules_and_subtracts_charges(monkeypatch):
    monkeypatch.setattr(sr, "SLIP", 0.0)
    rows, index = climb(LAST, 0.5), climb(LAST, 0.1, 25000.0)
    bought = rows[253]
    crash = 260
    rows[crash] = {**rows[crash], "open": 500.0, "low": 490.0, "high": 505.0, "close": 500.0}
    facts = {s: {b["date"]: f for b, f in zip(r, sr.facts(r)) if f} for s, r in {"AAA": rows, sr.INDEX: index}.items()}
    out = sr.replay({"AAA": rows}, facts, index, {"AAA": "Banks"}, {}, CFG)
    trade = out["list"][0]
    assert (trade["bought"], trade["sold"], trade["reason"]) == (bought["date"], rows[crash]["date"], rules.STOP)
    assert trade["net"] < 0 and trade["net"] == rules.result(
        bought["open"], 500.0, rules.quantity(bought["open"], sr.levels(bought["open"], facts["AAA"][rows[252]["date"]]
                                                                        ["atr"])["stop"], CFG), 1.0,
        trade["bought"], trade["sold"])["net"]
    assert out["trades"] == len(out["list"]) and out["worst_fall"] >= -trade["net"]
    assert sr.replay({"AAA": rows}, facts, index[:200], {"AAA": "Banks"}, {}, CFG) is None


def test_replay_figures_reach_the_screen():
    found = picked().short.view()["replay"]
    assert set(found) == {"trades", "wins", "net", "charges", "worst_fall", "from", "to", "index_pct"}

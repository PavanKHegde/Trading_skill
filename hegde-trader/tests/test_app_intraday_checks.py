"""Intraday safety checks, valid order prices, daily limits and the stop-loss reminder."""
import datetime as dt

import pytest

from app import intraday_checks as checks
from app import intraday_rules as ir
from app import rules
from app.engine import BUY, HOLD, NO_TRADE, SELL, Engine, UserError
from app.intraday import IntradayEngine
from app.store import Store
from tests import app_helpers
from tests.app_helpers import DAY, DayRig, Rig, after, at
from tests.test_app_intraday import CFG, SIGNAL, bar, decided, owned


# ------------------------------------------------------------------ prices an order accepts
@pytest.mark.parametrize("price, stepped", [
    (187.236, 187.23), (836.73, 836.7), (700.98, 700.95), (1219.35, 1219.3), (4187.55, 4187.5), (12345.6, 12345)])
def test_prices_can_be_typed_into_an_order(price, stepped):
    assert ir.to_step(price) == stepped


def test_stop_order_and_levels_use_valid_steps():
    assert ir.stop_order(1219.3) == {"trigger": 1219.3, "limit": 1213.2}
    p = ir.levels(1223.5, 8.3)
    assert (p["stop"], p["target"], p["max_price"]) == (1219.3, 1231.9, 1223.9)


def test_the_most_i_can_lose_stays_within_the_risk_limit():
    for entry, move in ((187.3, 9.1), (1006, 20), (4215, 200), (7990, 390)):
        p = ir.levels(entry, move)
        qty = rules.quantity(p["entry"], p["stop"], CFG)
        assert qty and qty * p["entry"] <= 8000 and qty * p["risk"] <= 400
        assert p["entry"] < p["max_price"] < p["target"]


# ------------------------------------------------------------------ safety checks
def daily(volume=5e6, move=20.0, close=1000.0):
    return [{**b, "volume": volume, "high": b["close"] + move / 2, "low": b["close"] - move / 2}
            for b in app_helpers.uptrend(DAY - dt.timedelta(days=1), close=close)]


@pytest.mark.parametrize("change, first_open, dates, failing", [
    ({}, 1000, [after(20)], None), ({}, 1029, None, None),
    ({"volume": 9e5}, 1000, [], "Trading volume"), ({"move": 8}, 1000, [], "Usual daily move"),
    ({"move": 60}, 1000, [], "Usual daily move"), ({}, 1031, [], "Opening gap"), ({}, 969, [], "Opening gap"),
    ({}, 1000, [DAY], "Company results"), ({}, 1000, [DAY - dt.timedelta(days=1)], "Company results"),
    ({}, 1000, [DAY - dt.timedelta(days=2)], None)])
def test_each_safety_check(change, first_open, dates, failing):
    bad = checks.failed(checks.for_day(DAY, daily(**change), first_open, dates, CFG))
    assert (bad and bad["name"]) == failing


def test_checks_say_when_something_is_not_known():
    by_name = {c["name"]: c["ok"] for c in checks.for_day(dt.date(2027, 4, 1), daily(), None, None, CFG)}
    assert by_name["Company results"] is None and by_name["Big event"] is None
    assert checks.failed(checks.for_day(DAY, None, None, [], CFG))["name"] == "Trading volume"  # never assumed fine
    assert checks.event_day(dt.date(2027, 2, 5))["ok"] is False and "not yet confirmed" in \
        checks.event_day(dt.date(2027, 2, 1))["text"]


@pytest.mark.parametrize("quote, ok", [({"bid": 1000, "ask": 1000.9}, True), ({"bid": 1000, "ask": 1002}, False),
                                       ({"bid": 1000.1, "ask": 1000}, True), (None, None)])
def test_buy_sell_gap(quote, ok):
    assert checks.spread(quote)["ok"] is ok


def test_results_day_and_big_event_stop_signals(monkeypatch):
    rig = DayRig()
    rig.provider.results["TCS"] = [DAY]
    rig.provider.five["TCS"] = SIGNAL
    row = rig.to(at("10:15")).row()
    assert row["action"] == NO_TRADE and "Due or out on 10 Dec 2026" in row["reason"] and rig.day_store.signals() == []
    monkeypatch.setitem(checks.EVENT_DAYS, DAY, "RBI policy decision")
    other = decided()
    assert other.row()["action"] == NO_TRADE and "RBI" in other.engine.state()["intraday"]["event"]
    assert Rig.row(other)["action"] == BUY                                             # swing is not affected


def test_results_dates_are_asked_once_a_day_and_remembered():
    rig = DayRig()
    rig.provider.results["TCS"] = [DAY]
    rig.to(at("09:20")).to(at("09:22"))
    assert [c[0] for c in rig.provider.calls].count("results") == 1
    rig.provider.results["TCS"] = [after(60)]                                          # Yahoo has moved on
    rig.clock += 3600
    rig.to(at("09:20", after(1)))
    assert rig.intraday._dates("TCS", after(1)) == [DAY, after(60)]                    # still blocks the day after
    again = IntradayEngine(Engine(rig.provider, Store(":memory:", "yahoo")), Store(":memory:", "yahoo"))
    assert again._dates("TCS", after(1)) == [DAY, after(60)] and again._dates("TCS", after(9)) is None


def test_unknown_results_date_is_shown_but_does_not_block():
    rig = DayRig()
    rig.provider.results, rig.provider.five["TCS"] = None, SIGNAL
    row = rig.to(at("10:15")).row()
    assert row["action"] == BUY and {"name": "Company results", "ok": None, "text": "Next results date not known"} \
        in row["checks"]


def test_buy_waits_for_the_buy_sell_gap():
    rig = DayRig()
    rig.provider.five["TCS"] = SIGNAL
    rig.provider.quotes["TCS"] = {"bid": 1003, "ask": 1006}
    row = rig.to(at("10:15")).row()
    assert row["action"] == HOLD and "too wide" in row["reason"] and "don't buy" in row["reason"]
    assert [a for a in rig.day_store.alerts() if a["kind"] == "BUY"] == []
    rig.provider.quotes["TCS"] = {"bid": 1005.9, "ask": 1006}
    assert rig.to(at("10:16")).row()["action"] == BUY                                  # asked again each minute
    assert len([a for a in rig.day_store.alerts() if a["kind"] == "BUY"]) == 1
    rig.provider.quotes = None
    row = rig.to(at("10:16") + dt.timedelta(seconds=30)).row()
    assert row["action"] == BUY and row["checks"][-1]["ok"] is None                    # shown as not known


# ------------------------------------------------------------------ daily limits and the stop-loss order
def test_daily_trade_count():
    names = ["TCS", "INFY", "ITC", "LT", "SBIN", "WIPRO"]
    rig = DayRig(symbols=names)
    rig.provider.five = {s: list(SIGNAL) for s in names}
    rig.to(at("10:15"))
    ids = {s["symbol"]: s["id"] for s in rig.day_store.signals()}
    for s in names[:5]:
        rig.intraday.bought(s, 1006, 1, at("10:15"), signal_id=ids[s], save=True)
    row, today = rig.row("WIPRO"), rig.engine.state()["intraday"]["today"]
    assert row["action"] == HOLD and "5 intraday trades today, your daily limit" in row["reason"]
    assert (today["trades"], today["max_trades"], today["loss_limit"]) == (5, 5, 800)
    out = rig.intraday.bought("WIPRO", 1006, 1, at("10:15"), signal_id=ids["WIPRO"])
    assert "goes past it" in out["warnings"][0]                                        # a real purchase can be recorded


def test_daily_loss_limit_counts_open_trades_and_charges():
    rig = DayRig(symbols=("TCS", "INFY"))
    rig.provider.five = {"TCS": list(SIGNAL), "INFY": list(SIGNAL)}
    rig.to(at("10:15"))
    ids = {s["symbol"]: s["id"] for s in rig.day_store.signals()}
    rig.intraday.bought("TCS", 1006, 80, at("10:15"), signal_id=ids["TCS"], save=True)
    assert rig.row("INFY")["action"] == BUY
    rig.provider.five["TCS"].append(bar("10:16", 1005, 1005, 996.5, 996.5))
    rig.provider.five["INFY"].append(bar("10:16", 1006, 1006, 1006, 1006))
    row = rig.to(at("10:16")).row("INFY")
    assert row["action"] == HOLD and "past your daily limit of ₹800.00" in row["reason"]
    assert rig.engine.state()["intraday"]["today"]["net"] < -750


def test_stop_loss_order_is_asked_for_until_confirmed():
    rig = owned(bar("10:16", 1006, 1006, 1006, 1006), bar("10:17", 1006, 1006, 1006, 1006))
    row = rig.row()
    assert row["stop_needed"] and "trigger ₹996.00, limit ₹991.00" in row["reason"]
    rig.to(at("10:17"))
    assert rig.day_store.alerts()[0]["title"] == "Place your stop-loss: TCS"
    rig.intraday.stop_placed(1)
    row = rig.to(at("10:18")).row()
    assert row["action"] == HOLD and "stop_needed" not in row and "Keep the stop-loss" in row["reason"]
    assert len([a for a in rig.day_store.alerts() if a["kind"] == "CHECK"]) == 1
    with pytest.raises(UserError):
        rig.engine.stop_placed(1)                                                      # swing has no such button


def test_a_trade_entered_again_after_removal_still_gets_its_alerts():
    rig = owned(bar("10:16", 1000, 1000, 995, 995))
    rig.to(at("10:16"))
    rig.intraday.remove_trade(1)
    rig.intraday.bought("TCS", 1006.5, 7, at("10:15"), signal_id=1, save=True)
    assert rig.day_store.trades()[0]["id"] == 1 and rig.row()["action"] == SELL
    assert len([a for a in rig.day_store.alerts() if a["kind"] == "SELL"]) == 2


def test_replay_obeys_the_daily_limits():
    def trade(hhmm, out, net):
        return {"t": at(hhmm), "out": at(out), "net": net, "price": 1}
    many = [trade(f"10:{m:02}", "11:00", 1.0) for m in range(8)]
    assert len(ir.within_daily_limits(many, CFG)) == 5
    losing = [trade("10:00", "10:10", -900.0), trade("10:05", "10:30", 1.0), trade("10:20", "10:40", 1.0)]
    assert [t["t"] for t in ir.within_daily_limits(losing, CFG)] == [at("10:00"), at("10:05")]

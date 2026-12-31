"""The Intraday screen: breakout rules, its own signals and trades, and the prices it shares with swing."""
import datetime as dt

import pytest

from app import intraday_rules as ir
from app import rules
from app.engine import BUY, EXIT, HOLD, NO_TRADE, SELL, STALE, WAIT, Engine, UserError
from app.intraday import IntradayEngine
from app.providers import ProviderError
from app.store import Store
from shared import charges_calc
from shared.workspace import DEFAULT_CONFIG
from tests import app_helpers
from tests.app_helpers import DAY, DayRig, Rig, after, at, candle

CFG = {**DEFAULT_CONFIG, **app_helpers.CFG}


def bar(hhmm, o, h, lo, c, volume=1000.0, day=DAY):
    return {**candle(hhmm, o, h, lo, c, day), "volume": volume}


# 09:15-09:30 spans 996 to 1004, so the stop-loss is 1000. Below 1005.50 a trade would risk more than it can
# earn after charges, so that is the buy level.
RANGE = [bar("09:15", 1000, 1004, 996, 1000), bar("09:20", 1000, 1003, 997, 1001), bar("09:25", 1001, 1003, 999, 1002)]
QUIET = bar("09:30", 1002, 1003, 1001, 1003)
BREAK = bar("09:35", 1003, 1006.5, 1002, 1006, 2000)
MORNING = [*RANGE, QUIET, BREAK]
NEXT = bar("09:40", 1006, 1006, 1005, 1005.5, 0)              # the forming candle: BREAK is now complete


def broken_out(now="09:40", *more, **kw) -> DayRig:
    rig = DayRig(**kw)
    rig.provider.five["TCS"] = [*MORNING, NEXT, *more]
    return rig.to(at(now))


def owned(*more) -> DayRig:
    rig = broken_out()
    rig.intraday.bought("TCS", 1006.5, 7, at("09:40"), signal_id=1, save=True)
    rig.provider.five["TCS"] = [*MORNING, NEXT, *more]
    return rig


# ------------------------------------------------------------------ rules
def test_breakout_entry_and_levels():
    found = ir.scan(MORNING, CFG)
    assert found["range"] == {"high": 1004, "low": 996, "middle": 1000} and found["level"] == 1005.5
    assert found["entry"] == {"t": at("09:40"), "price": 1006} and found["problem"] is None
    assert ir.levels(1006, 1000) == {"entry": 1006, "stop": 1000, "risk": 6, "target": 1018, "max_price": 1007.5}


@pytest.mark.parametrize("bars, problem", [
    ([*RANGE, QUIET, {**BREAK, "volume": 1499.0}], "too few shares"),
    ([*RANGE, QUIET, bar("09:35", 1003, 1009, 1002, 1008.05, 2000)], "too far"),
    ([*RANGE, bar("09:30", 1002, 1040, 1001, 1003, 90000), BREAK], "below the day's average"),
    ([*RANGE, QUIET, bar("09:35", 1003, 1009, 1002, 1005.5, 2000)], None),             # touched, did not close above
    ([*RANGE[:2], QUIET, BREAK], None)])                                               # a missing opening candle
def test_breakouts_that_do_not_count(bars, problem):
    found = ir.scan(bars, CFG)
    assert found["entry"] is None and (problem in found["problem"] if problem else found["problem"] is None)


def test_a_failed_breakout_needs_a_fresh_crossing():
    weak = {**BREAK, "volume": 1000.0}
    still_above = bar("09:40", 1006, 1007, 1005, 1007, 5000)
    assert ir.scan([*RANGE, QUIET, weak, still_above], CFG)["entry"] is None
    again = [bar("09:45", 1007, 1007, 1002, 1003), bar("09:50", 1003, 1006, 1003, 1006, 5000)]
    assert ir.scan([*RANGE, QUIET, weak, still_above, *again], CFG)["entry"]["t"] == at("09:55")


@pytest.mark.parametrize("start, counts", [("14:25", True), ("14:30", False)])
def test_no_entry_after_1430(start, counts):
    found = ir.scan([*RANGE, QUIET, {**BREAK, "t": at(start)}], CFG)
    assert bool(found["entry"]) is counts


def test_exit_order_on_one_day():
    both = bar("10:00", 1006, 1020, 999, 1010)
    assert ir.day_exit([both], 1000, 1018)["reason"] == rules.STOP                     # stop before target
    assert ir.day_exit([bar("10:00", 995, 996, 990, 992)], 1000, 1018)["price"] == 995  # opened below the stop
    up = bar("10:00", 1006, 1019, 1005, 1017)
    assert ir.day_exit([up], 1000, 1018) is None                                       # still forming
    assert ir.day_exit([up, bar("10:05", 1017, 1017, 1017, 1017)], 1000, 1018)["price"] == 1018
    late = [bar("15:00", 1006, 1007, 1005, 1006), bar("15:05", 1008, 1030, 990, 1010)]
    assert ir.day_exit(late, 1000, 1018) == {"t": at("15:05"), "price": 1008, "reason": rules.TIME}


def test_replay_counts_finished_days_after_charges():
    win = [*MORNING, bar("09:40", 1006, 1019, 1005, 1018), bar("15:05", 1018, 1018, 1018, 1018)]
    running = [{**c, "t": c["t"] + dt.timedelta(days=1)} for c in MORNING]
    daily = DayRig().provider.daily_data["TCS"]
    out = ir.past_trades([*win, *running], daily, [], CFG)
    net = charges_calc.calculate("intraday", 1006 * 1.0005, 1018 * .9995, 7)["net_pnl"]        # 0.05% worse each way
    assert out["sessions"] == 1 and ir.total(out["trades"]) == {"trades": 1, "wins": 1, "net": rules.r2(net)}
    assert ir.past_trades(win, daily, [DAY], CFG)["trades"] == []                              # a results day
    assert ir.past_trades(win, [{**b, "volume": 1000} for b in daily], [], CFG)["trades"] == []


def test_one_minute_candles_join_into_five():
    ones = [bar("09:34", 1, 2, 1, 2, 5), bar("09:35", 10, 12, 9, 11, 5), bar("09:37", 11, 15, 10, 14, 6)]
    assert rules.five_from_one(ones)[1] == bar("09:35", 10, 15, 9, 14, 11)
    assert ones[1]["high"] == 12                                                       # the originals are untouched


# ------------------------------------------------------------------ the rows
def test_level_appears_at_0930_then_waits_for_a_completed_candle():
    rig = DayRig()
    rig.provider.five["TCS"] = [*MORNING, NEXT]
    row = rig.to(at("09:29")).row()
    assert row["action"] == WAIT and row["level"] is None and "09:30" in row["reason"]
    row = rig.to(at("09:31")).row()
    assert row["action"] == WAIT and (row["level"], row["stop"]) == (1005.5, 1000) and row["estimate"]
    assert row["card"] is None and not row["can_buy"] and "closes above ₹1,005.50" in row["reason"]
    rig.to(at("09:36"))                                                                # BREAK is still forming
    assert rig.row()["action"] == WAIT and rig.day_store.signals() == []


def test_buy_signal_shows_every_level():
    row = broken_out().row()
    assert row["action"] == BUY and row["entry_time"] == at("09:40") and row["detected_at"] == at("09:40")
    assert (row["entry"], row["stop"], row["target"], row["qty"]) == (1006, 1000, 1018, 7)
    assert row["exit_by"] == DAY and row["card"]["max_price"] == 1007.5
    stop, target = (charges_calc.calculate("intraday", 1006, p, 7) for p in (1000, 1018))
    assert row["max_loss"]["total"] == rules.r2(-stop["net_pnl"])                      # intraday rates
    assert row["target_profit"]["total"] == rules.r2(target["net_pnl"])


def test_buy_signal_ends_five_minutes_after_the_breakout():
    rig = broken_out("09:45", bar("09:44", 1006, 1006, 1006, 1006))
    assert rig.row()["action"] == BUY
    rig.provider.five["TCS"].append(bar("09:45", 1006, 1006, 1006, 1006))
    row = rig.to(at("09:46")).row()
    assert row["action"] == HOLD and row["card"] is None and "More than 5 minutes" in row["reason"]


def test_late_start_never_offers_an_old_breakout():
    row = broken_out("11:00", bar("10:59", 1006, 1006, 1006, 1006)).row()
    assert row["action"] == HOLD and row["entry_time"] == at("09:40") and row["detected_at"] == at("11:00")


@pytest.mark.parametrize("price, action", [(1007.5, BUY), (1007.55, HOLD)])
def test_no_chasing_above_the_highest_price(price, action):
    rig = DayRig()
    rig.provider.five["TCS"] = [*MORNING, bar("09:40", 1006, price, 1005, price)]
    assert rig.to(at("09:40")).row()["action"] == action


def test_price_must_be_under_two_minutes_old():
    rig = broken_out("09:41")
    assert rig.row()["action"] == BUY and rig.row()["price"]["age_min"] == 1
    rig.provider.fail = ProviderError("Yahoo request failed: timeout")
    row = rig.to(at("09:42") + dt.timedelta(seconds=1)).row()
    assert row["action"] == STALE and row["card"] is None and "over 2 minutes old" in row["reason"]
    assert rig.engine.state()["error"] == "Yahoo request failed: timeout"


def test_price_and_age_come_from_the_one_minute_candle():
    rig = DayRig()
    rig.provider.five["TCS"] = MORNING[:4]
    rig.provider.ones["TCS"] = [bar("09:35", 1003, 1004, 1002, 1003), bar("09:38", 1003, 1003.5, 1003, 1003.5)]
    price = rig.to(at("09:39")).row()["price"]
    assert (price["value"], price["as_of"], price["age_min"]) == (1003.5, at("09:38"), 1)
    assert Rig.row(rig)["price"]["as_of"] == at("09:35")                               # swing still shows its own candle


def test_reasons_for_no_signal():
    rig = DayRig()
    weak = {**BREAK, "volume": 1000.0}
    rig.provider.five["TCS"] = [*RANGE, QUIET, weak, NEXT]
    assert "without a valid breakout" in rig.to(at("09:41")).row()["reason"]
    assert "too few shares" in rig.row()["reason"]
    rig.provider.five["TCS"] += [bar("14:29", 1003, 1003, 1003, 1003), bar("14:31", 1003, 1003, 1003, 1003)]
    assert rig.to(at("14:31")).row()["action"] == NO_TRADE and "14:30" in rig.row()["reason"]
    assert "Market closed" in rig.to(at("15:31")).row()["reason"] and "11 Dec 2026" in rig.row()["reason"]


def test_one_signal_a_day_that_never_changes(tmp_path):
    rig = broken_out("09:40", bar("09:45", 1006, 1006, 998, 1002), bar("09:50", 1002, 1003, 1002, 1003),
                     bar("09:55", 1003, 1007, 1003, 1006, 9000), bar("10:00", 1006, 1006, 1006, 1006))
    first = rig.day_store.signals()[0]
    row = rig.to(at("10:00")).row()
    assert row["action"] == EXIT and row["exit_reason"] == rules.STOP and row["exit_price"] == 1000
    again = DayRig()
    IntradayEngine(again.engine, rig.day_store)
    again.provider.five = rig.provider.five
    again.to(at("10:01"))
    signals = rig.day_store.signals()
    assert len(signals) == 1 and all(signals[0][k] == first[k] for k in ("entry", "stop", "target", "entry_time"))


def test_signal_leaves_at_1505_and_a_missing_day_is_cancelled():
    rig = broken_out()
    rig.provider.five["TCS"] += [bar("15:00", 1009, 1010, 1008, 1010), bar("15:05", 1011, 1040, 1011, 1040)]
    row = rig.to(at("15:06")).row()
    assert row["action"] == EXIT and row["exit_price"] == 1011 and row["exit_reason"] == rules.TIME
    off = broken_out()
    off.provider.five["TCS"] = [bar("09:15", 1000, 1000, 1000, 1000, day=after(1))]
    off.engine._five.clear()
    off.to(at("09:20", after(1)))
    assert off.day_store.signals()[0]["status"] == "VOID" and off.intraday.view(at("09:20"))["record"]["open"] == 0


# ------------------------------------------------------------------ my trades
def test_sell_alerts_and_result_at_intraday_rates():
    rig = owned(bar("09:45", 1006, 1021, 1006, 1020))
    assert rig.to(at("09:46")).row()["action"] == HOLD                                 # that candle is still forming
    rig.provider.five["TCS"].append(bar("09:50", 1020, 1020, 1020, 1020))
    row = rig.to(at("09:50")).row()
    assert row["action"] == SELL and row["exit_reason"] == rules.TARGET and row["exit_price"] == 1019.5
    alert = rig.engine.state()["intraday"]["alerts"][0]
    assert alert["title"] == "SELL IN GROWW: TCS" and "Sell now." in alert["body"]
    out = rig.intraday.sold(1, 1019, at("09:50"))
    assert out["net"] == rules.r2(charges_calc.calculate("intraday", 1006.5, 1019, 7)["net_pnl"])
    assert rig.engine.state()["intraday"]["trades"]["open"] == []


@pytest.mark.parametrize("now, action, note", [
    ("14:59", HOLD, ""), ("15:00", SELL, "Sell before 15:05"), ("15:06", SELL, "past 15:05"),
    ("15:40", SELL, "market has closed")])
def test_time_limit_alert_leaves_time_to_sell(now, action, note):
    rig = owned(bar("14:58", 1008, 1008, 1008, 1008), bar("14:59", 1008, 1008, 1008, 1008))
    row = rig.to(at(now)).row()
    assert row["action"] == action and note in row["reason"]


def test_time_limit_alert_never_invents_a_price():
    rig = owned()
    rig.engine._five.clear(), rig.engine._minute.clear()
    rig.provider.five, rig.provider.fail = {}, ProviderError("Yahoo request failed")
    row = rig.to(at("15:01")).row()
    assert row["action"] == SELL and row["exit_price"] is None
    assert "no price available" in rig.day_store.alerts()[0]["body"]


def test_prices_before_my_purchase_do_not_count():
    rig = broken_out()
    rig.provider.time = at("09:42")
    rig.intraday.bought("TCS", 1006, 7, at("09:42"), signal_id=1, save=True)
    rig.provider.ones["TCS"] = [*MORNING, bar("09:41", 1006, 1006, 990, 1005), bar("09:42", 1005, 1005, 995, 1005),
                                bar("09:43", 1005, 1006, 1004, 1006)]
    assert rig.to(at("09:43")).row()["action"] == HOLD
    rig.provider.ones["TCS"].append(bar("09:44", 1006, 1006, 999, 1001))
    assert rig.to(at("09:44")).row()["exit_price"] == 1000


def test_buying_needs_todays_signal():
    rig = broken_out()
    for args in (("TCS", 1006, 7, at("09:40")), ("TCS", 1006, 7, at("09:40", DAY - dt.timedelta(days=1)), 1)):
        with pytest.raises(UserError):
            rig.intraday.bought(*args)
    rig.intraday.skipped(1)
    assert rig.row()["action"] == HOLD and "skipped" in rig.row()["reason"]


# ------------------------------------------------------------------ next to swing
def test_swing_and_intraday_are_kept_apart():
    rig = owned()
    state = rig.to(at("09:41")).engine.state()
    assert state["trades"]["open"] == [] and len(state["intraday"]["trades"]["open"]) == 1
    assert state["record"]["signals"][0]["entry"] == 1005 and state["intraday"]["record"]["signals"][0]["entry"] == 1006
    assert len(rig.store.signals()) == len(rig.day_store.signals()) == 1
    with pytest.raises(UserError):
        rig.engine.sold(1, 1010, at("09:41"))                                          # it is an intraday trade


def test_both_screens_share_one_capital():
    rig = owned()
    assert rig.engine.state()["rows"][0]["card"]["warning"] is None
    rig.day_store.update_trade(1, qty=39)
    assert "more than your capital" in rig.engine.state()["rows"][0]["card"]["warning"]


def test_history_once_then_one_batch_a_minute():
    rig = DayRig(at("10:00"))
    rig.provider.five["TCS"] = MORNING
    rig.to(at("10:00"))
    rig.to(at("10:02")).to(at("10:03"))
    assert [c[0] for c in rig.provider.calls] == ["daily", "five", "one", "results", "one", "one"]
    rig.to(at("15:56")).to(at("16:20"))
    rig.provider.calls.clear()
    rig.to(at("09:16", after(1)))                                                      # nothing was missed overnight
    assert [c[0] for c in rig.provider.calls] == ["daily", "one", "results"]
    rig.provider.calls.clear()
    rig.to(at("09:16", after(4)))                                                      # the app was off for days
    assert [c[0] for c in rig.provider.calls] == ["daily", "five", "one", "results"]


@pytest.mark.parametrize("second, wait", [(10, 60), (12, 58), (9.5, 60.5), (33, 97), (0, 70)])
def test_fetches_stay_in_step_with_the_minute(second, wait):
    rig = DayRig()
    pause = rig.engine._pause(at("10:00") + dt.timedelta(seconds=second))
    assert pause == pytest.approx(wait) and (second + pause) % 60 == pytest.approx(10)
    assert Rig().engine._pause(at("10:00")) == 60


def test_a_bad_new_stock_does_not_stop_live_prices():
    rig = broken_out()
    rig.engine.set_watchlist(["TCS", "NEWCO"])
    real = rig.provider.five_minute

    def five_minute(symbols, days=5):
        if symbols == ["NEWCO"]:
            raise ProviderError("Yahoo returned no prices")
        return real(symbols, days)

    rig.provider.five_minute = five_minute
    rig.provider.errors = {"NEWCO": "no such stock"}
    rig.provider.five["TCS"].append(bar("09:42", 1006, 1006, 1006, 1007))
    assert rig.to(at("09:42")).row()["price"]["value"] == 1007 and rig.engine.state()["error"] is None
    assert rig.row("NEWCO")["error"] == "no such stock" and "could not be checked" in rig.row("NEWCO")["reason"]


def test_an_open_trade_is_not_followed_across_missing_prices():
    rig = DayRig()
    rig.provider.five["TCS"] = [candle("10:00", 1003, 1006, c=1005.5)]
    rig.to(at("10:10"))                                                                # a swing signal opens
    real, rig.provider.five_minute = rig.provider.five_minute, lambda symbols, days=5: ({}, {"TCS": "timeout"})
    rig.provider.five["TCS"] = [candle("11:00", 1000, lo=970), candle("09:15", 1003, day=after(1))]
    rig.provider.daily_data["TCS"] += [{**rig.provider.daily_data["TCS"][-1], "date": DAY}]
    rig.to(at("09:16", after(1)))
    assert rig.store.signals()[0]["status"] == "OPEN" and "not checked yet" in Rig.row(rig)["error"]
    rig.provider.five_minute = real
    rig.to(at("09:17", after(1)))                                                      # asked again a minute later
    signal = rig.store.signals()[0]
    assert signal["exit_reason"] == rules.STOP and signal["exit_time"] == at("11:00")


def test_past_record_covers_the_watchlist():
    rig = DayRig()
    past = [{**c, "t": c["t"] - dt.timedelta(days=1)} for c in
            [*MORNING, bar("09:40", 1006, 1019, 1005, 1018), bar("15:05", 1018, 1018, 1018, 1018)]]
    rig.provider.five["TCS"] = [*past, *RANGE]
    state = rig.to(at("09:29")).engine.state()["intraday"]
    assert state["replay"]["trades"] == state["replay"]["wins"] == 1 and state["replay"]["sessions"] == 1
    assert rig.row()["past"]["replay"]["net"] > 0


def test_demo_has_no_intraday():
    from app.providers.demo import DemoProvider
    off = Engine(DemoProvider(), Store(":memory:", "demo")).state()["intraday"]
    assert off["enabled"] is False and "real prices" in off["reason"]

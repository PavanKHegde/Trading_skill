"""The Intraday screen: the 10:15 rules, its own signals and trades, and the prices it shares with swing."""
import datetime as dt

import pytest

from app import intraday_rules as ir
from app import rules
from app.engine import BUY, EXIT, HOLD, NO_TRADE, SELL, STALE, WAIT, Engine, UserError
from app.intraday import IntradayEngine
from app.providers import ProviderError
from app.store import Store
from shared import charges_calc
from shared.market_calendar import previous_trading_day
from shared.workspace import DEFAULT_CONFIG
from tests import app_helpers
from tests.app_helpers import DAY, DayRig, Rig, after, at, candle

CFG = {**DEFAULT_CONFIG, **app_helpers.CFG}


def bar(hhmm, o, h, lo, c, volume=1000.0, day=DAY):
    return {**candle(hhmm, o, h, lo, c, day), "volume": volume}


TIMES = [f"{m // 60:02}:{m % 60:02}" for m in range(555, 615, 5)]                      # 09:15 to 10:10


def first_hour(closes, volume=1000.0, day=DAY):
    """The 12 candles that end at 10:15, each half a rupee wider than its open and close."""
    opens = [closes[0], *closes[:-1]]
    return [bar(t, o, max(o, c) + 0.5, min(o, c) - 0.5, c, volume, day) for t, o, c in zip(TIMES, opens, closes)]


def earlier(days=12, volume=1000.0):
    """Quiet first hours on the sessions before DAY: what the stock usually trades by 10:15."""
    out, day = [], DAY
    for _ in range(days):
        day = previous_trading_day(day)
        out = first_hour([990] * 12, volume, day) + out
    return out


# The highest price of 20 days is 1005 and the usual daily range is 20 (see DayRig). At 10:15 the price is 1006, near the
# hour's high of 1006.5, on 2.5 times the usual volume: entry 1006, stop-loss 996, target 1026.
CLOSES = [1000, 1001, 1000, 1002, 1002, 1003, 1002, 1003, 1003, 1004, 1003.5, 1006]
MORNING = first_hour(CLOSES, 2500.0)
PAST = earlier()
NEXT = bar("10:15", 1006, 1006, 1005, 1005.5, 0)              # the forming candle: the first hour is now complete
SIGNAL = [*PAST, *MORNING, NEXT]


def decided(now="10:15", *more, **kw) -> DayRig:
    rig = DayRig(**kw)
    rig.provider.five["TCS"] = [*SIGNAL, *more]
    return rig.to(at(now))


def owned(*more) -> DayRig:
    rig = decided()
    rig.intraday.bought("TCS", 1006.5, 7, at("10:15"), signal_id=1, save=True)
    rig.provider.five["TCS"] = [*SIGNAL, *more]
    return rig


def before_today():
    return DayRig().provider.daily_data["TCS"]


# ------------------------------------------------------------------ rules
def test_entry_and_levels():
    found = ir.scan(MORNING, 11000, before_today())
    assert (found["level"], found["move"], found["times"]) == (1005, 20, 2.5)
    assert found["entry"] == {"t": at("10:15"), "price": 1006} and found["problem"] is None
    assert ir.levels(1006, 20) == {"entry": 1006, "stop": 996, "risk": 10, "target": 1026, "max_price": 1007}


@pytest.mark.parametrize("closes, usual, problem", [
    ([*CLOSES[:-1], 1005], 11000, "not above its highest price"),                      # level with it is not above it
    (CLOSES, 13751, "only 2.0 times the usual volume"), (CLOSES, None, "usual volume is not known"),
    ([*CLOSES[:5], 1020, *CLOSES[6:]], 11000, "fallen back")])
def test_hours_that_do_not_count(closes, usual, problem):
    found = ir.scan(first_hour(closes, 2500.0), usual, before_today())
    assert found["entry"] is None and problem in found["problem"]


def test_nothing_is_decided_without_the_whole_first_hour():
    for bars in (MORNING[:-1], MORNING[1:], [*MORNING[:4], *MORNING[5:], NEXT], []):
        found = ir.scan(bars, 11000, before_today())
        assert found["level"] == 1005 and found["entry"] is found["problem"] is None
    assert ir.scan(MORNING, 11000, before_today()[-19:])["level"] is None              # fewer than 20 days


def test_later_candles_change_nothing():
    later = [NEXT, bar("10:20", 1006, 1100, 900, 1100, 9e9), bar("14:00", 1100, 1100, 1100, 1100, 9e9)]
    assert ir.scan([*MORNING, *later], 11000, before_today()) == ir.scan(MORNING, 11000, before_today())
    quiet = first_hour([1000] * 12, 2500.0)                                            # above the level, but too late
    assert ir.scan([*quiet, *later], 11000, before_today())["entry"] is None


def test_usual_volume_leaves_out_the_first_candle_and_other_days():
    assert ir.hour_volumes([*PAST, *MORNING])[DAY] == 27500                            # 11 candles of 2500
    odd = [{**c, "volume": 9e9} if c["t"].time() == dt.time(9, 15) else c for c in PAST]
    assert ir.usual_volume(ir.hour_volumes([*odd, *MORNING]), DAY) == 11000
    assert ir.usual_volume(ir.hour_volumes(earlier(9)), DAY) is None                   # too few days to compare with
    assert ir.usual_volume(ir.hour_volumes(earlier(12, 0.0)), DAY) is None
    older = [{**c, "volume": 9e9} if i < 24 else c for i, c in enumerate(earlier(22))]
    assert ir.usual_volume(ir.hour_volumes(older), DAY) == 11000                       # the last 20 days only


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
    win = [*PAST, *MORNING, bar("10:15", 1006, 1027, 1005, 1026), bar("15:05", 1026, 1026, 1026, 1026)]
    running = [{**c, "t": c["t"] + dt.timedelta(days=1)} for c in MORNING]
    daily = before_today()
    out = ir.past_trades([*win, *running], daily, [], CFG)
    net = charges_calc.calculate("intraday", 1006 * 1.0005, 1026 * .9995, 7)["net_pnl"]        # 0.05% worse each way
    assert out["sessions"] == 1 and ir.total(out["trades"]) == {"trades": 1, "wins": 1, "net": rules.r2(net)}
    assert ir.past_trades(win, daily, [DAY], CFG)["trades"] == []                              # a results day
    assert ir.past_trades(win, [{**b, "volume": 1000} for b in daily], [], CFG)["trades"] == []
    assert ir.past_trades(win[12 * 3:], daily, [], CFG)["sessions"] == 0                       # usual volume not known
    later = {"date": DAY, "open": 1000, "high": 5000, "low": 100, "close": 3000, "volume": 1}
    assert ir.past_trades(win, [*daily, later], [], CFG) == ir.past_trades(win, daily, [], CFG)   # no look ahead


def test_one_minute_candles_join_into_five():
    ones = [bar("09:34", 1, 2, 1, 2, 5), bar("09:35", 10, 12, 9, 11, 5), bar("09:37", 11, 15, 10, 14, 6)]
    assert rules.five_from_one(ones)[1] == bar("09:35", 10, 15, 9, 14, 11)
    assert ones[1]["high"] == 12                                                       # the originals are untouched


# ------------------------------------------------------------------ the rows
def test_the_level_is_known_early_and_the_decision_comes_at_1015():
    rig = DayRig()
    rig.provider.five["TCS"] = SIGNAL
    for now in ("08:50", "09:31", "10:06"):
        row = rig.to(at(now)).row()
        assert row["action"] == WAIT and (row["level"], row["stop"], row["target"]) == (1005, 995, 1025)
        assert row["estimate"] and row["card"] is None and not row["can_buy"]
        assert "The decision comes at 10:15." in row["reason"] and "above ₹1,005.00" in row["reason"]
    assert "0.1% higher than now" in rig.row()["reason"] and "unlikely" not in rig.row()["reason"]   # 1003.50 at 10:05
    low = DayRig()
    low.provider.five["TCS"] = [*PAST, *first_hour([975] * 12)]
    assert "3.1% higher than now" in low.to(at("09:31")).row()["reason"]
    assert "unlikely: it usually moves 2.1% in a whole day" in low.row()["reason"]
    assert rig.to(at("10:11")).row()["action"] == WAIT and rig.day_store.signals() == []   # 10:10 is still forming
    assert rig.to(at("10:15")).row()["action"] == BUY


def test_buy_signal_shows_every_level():
    row = decided().row()
    assert row["action"] == BUY and row["entry_time"] == at("10:15") and row["detected_at"] == at("10:15")
    assert (row["entry"], row["stop"], row["target"], row["qty"]) == (1006, 996, 1026, 7)
    assert row["exit_by"] == DAY and row["card"]["max_price"] == 1007
    stop, target = (charges_calc.calculate("intraday", 1006, p, 7) for p in (996, 1026))
    assert row["max_loss"]["total"] == rules.r2(-stop["net_pnl"])                      # intraday rates
    assert row["target_profit"]["total"] == rules.r2(target["net_pnl"])


def test_buy_signal_ends_ten_minutes_after_the_decision():
    rig = decided("10:25", bar("10:24", 1006, 1006, 1006, 1006))
    assert rig.row()["action"] == BUY
    rig.provider.five["TCS"].append(bar("10:25", 1006, 1006, 1006, 1006))
    row = rig.to(at("10:26")).row()
    assert row["action"] == HOLD and row["card"] is None and "More than 10 minutes" in row["reason"]


def test_late_start_never_offers_an_old_signal():
    row = decided("11:00", bar("10:59", 1006, 1006, 1006, 1006)).row()
    assert row["action"] == HOLD and row["entry_time"] == at("10:15") and row["detected_at"] == at("11:00")


@pytest.mark.parametrize("price, action", [(1007, BUY), (1007.1, HOLD)])
def test_no_chasing_above_the_highest_price(price, action):
    rig = DayRig()
    rig.provider.five["TCS"] = [*PAST, *MORNING, bar("10:15", 1006, price, 1005, price)]
    assert rig.to(at("10:15")).row()["action"] == action


def test_price_must_be_under_two_minutes_old():
    rig = decided("10:16")
    assert rig.row()["action"] == BUY and rig.row()["price"]["age_min"] == 1
    rig.provider.fail = ProviderError("Yahoo request failed: timeout")
    row = rig.to(at("10:17") + dt.timedelta(seconds=1)).row()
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
    rig.provider.five["TCS"] = [*PAST, *first_hour(CLOSES, 1500.0), NEXT]
    row = rig.to(at("10:16")).row()
    assert row["action"] == NO_TRADE and "At 10:15 only 1.5 times the usual volume" in row["reason"]
    assert row["level"] == 1005 and row["stop"] is None and not row["estimate"]
    rig.provider.fail = ProviderError("Yahoo request failed")
    assert rig.to(at("10:40")).row()["action"] == NO_TRADE                             # decided, however old the price is
    rig.provider.fail = None
    rig.provider.five["TCS"] += [bar("13:00", 1006, 1030, 1006, 1030, 9e9), bar("13:01", 1030, 1030, 1030, 1030)]
    assert rig.to(at("13:01")).row()["action"] == NO_TRADE and rig.day_store.signals() == []   # one decision a day
    gap = DayRig()
    gap.provider.five["TCS"] = [*PAST, *MORNING[:4], *MORNING[5:], NEXT, bar("10:20", 1006, 1006, 1006, 1006)]
    assert gap.to(at("10:20")).row()["action"] == STALE and "09:15 to 10:15 are incomplete" in gap.row()["reason"]


def test_after_the_close_the_next_session_is_planned():
    rig = DayRig()
    rig.provider.five["TCS"] = [*PAST, *first_hour(CLOSES), NEXT, bar("15:25", 1003, 1003, 1003, 1003)]
    assert rig.to(at("15:41")).row()["level"] == 1006.5                                # from today's 5-minute candles
    rig.provider.daily_data["TCS"].append({"date": DAY, "open": 1000, "high": 1030, "low": 996, "close": 1003, "volume": 5e6})
    rig.engine._daily_key.clear()
    row = rig.to(at("16:20")).row()
    assert row["action"] == WAIT and row["level"] == 1030 and "at 10:15 on 11 Dec 2026" in row["reason"]


def test_a_small_company_gets_no_signal():
    rig = DayRig(symbols=("TINY",))
    rig.provider.five["TINY"] = SIGNAL
    row = rig.to(at("10:15")).row("TINY")
    assert row["action"] == NO_TRADE and "Not in the NIFTY 100 or Midcap 150" in row["reason"]
    assert rig.day_store.signals() == [] and row["past"]["replay"]["trades"] == 0


def test_one_signal_a_day_that_never_changes(tmp_path):
    rig = decided("10:15", bar("10:20", 1006, 1006, 995, 1002), bar("10:25", 1002, 1003, 1002, 1003),
                  bar("10:30", 1003, 1007, 1003, 1006, 9000), bar("10:35", 1006, 1006, 1006, 1006))
    first = rig.day_store.signals()[0]
    row = rig.to(at("10:35")).row()
    assert row["action"] == EXIT and row["exit_reason"] == rules.STOP and row["exit_price"] == 996
    again = DayRig()
    IntradayEngine(again.engine, rig.day_store)
    again.provider.five = rig.provider.five
    again.to(at("10:36"))
    signals = rig.day_store.signals()
    assert len(signals) == 1 and all(signals[0][k] == first[k] for k in ("entry", "stop", "target", "entry_time"))


def test_signal_leaves_at_1505_and_a_missing_day_is_cancelled():
    rig = decided()
    rig.provider.five["TCS"] += [bar("15:00", 1009, 1010, 1008, 1010), bar("15:05", 1011, 1040, 1011, 1040)]
    row = rig.to(at("15:06")).row()
    assert row["action"] == EXIT and row["exit_price"] == 1011 and row["exit_reason"] == rules.TIME
    off = decided()
    off.provider.five["TCS"] = [bar("09:15", 1000, 1000, 1000, 1000, day=after(1))]
    off.engine._five.clear()
    off.to(at("09:20", after(1)))
    assert off.day_store.signals()[0]["status"] == "VOID" and off.intraday.view(at("09:20"))["record"]["open"] == 0


# ------------------------------------------------------------------ my trades
def test_sell_alerts_and_result_at_intraday_rates():
    rig = owned(bar("10:20", 1006, 1029, 1006, 1028))
    assert rig.to(at("10:21")).row()["action"] == HOLD                                 # that candle is still forming
    rig.provider.five["TCS"].append(bar("10:25", 1028, 1028, 1028, 1028))
    row = rig.to(at("10:25")).row()
    assert row["action"] == SELL and row["exit_reason"] == rules.TARGET and row["exit_price"] == 1027.5
    alert = rig.engine.state()["intraday"]["alerts"][0]
    assert alert["title"] == "SELL IN GROWW: TCS" and "Sell now." in alert["body"]
    out = rig.intraday.sold(1, 1027, at("10:25"))
    assert out["net"] == rules.r2(charges_calc.calculate("intraday", 1006.5, 1027, 7)["net_pnl"])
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
    rig = decided()
    rig.provider.time = at("10:17")
    rig.intraday.bought("TCS", 1006, 7, at("10:17"), signal_id=1, save=True)
    rig.provider.ones["TCS"] = [*MORNING, bar("10:16", 1006, 1006, 986, 1005), bar("10:17", 1005, 1005, 991, 1005),
                                bar("10:18", 1005, 1006, 1004, 1006)]
    assert rig.to(at("10:18")).row()["action"] == HOLD
    rig.provider.ones["TCS"].append(bar("10:19", 1006, 1006, 995, 997))
    assert rig.to(at("10:19")).row()["exit_price"] == 996


def test_buying_needs_todays_signal():
    rig = decided()
    for args in (("TCS", 1006, 7, at("10:15")), ("TCS", 1006, 7, at("10:15", DAY - dt.timedelta(days=1)), 1)):
        with pytest.raises(UserError):
            rig.intraday.bought(*args)
    rig.intraday.skipped(1)
    assert rig.row()["action"] == HOLD and "skipped" in rig.row()["reason"]


# ------------------------------------------------------------------ next to swing
def test_swing_and_intraday_are_kept_apart():
    rig = owned()
    state = rig.to(at("10:16")).engine.state()
    assert state["trades"]["open"] == [] and len(state["intraday"]["trades"]["open"]) == 1
    assert state["record"]["signals"][0]["entry"] == 1005 and state["intraday"]["record"]["signals"][0]["entry"] == 1006
    assert len(rig.store.signals()) == len(rig.day_store.signals()) == 1
    with pytest.raises(UserError):
        rig.engine.sold(1, 1010, at("10:16"))                                          # it is an intraday trade


def test_both_screens_share_one_capital():
    rig = owned()
    assert rig.engine.state()["rows"][0]["card"]["warning"] is None
    rig.day_store.update_trade(1, qty=39)
    assert "more than your capital" in rig.engine.state()["rows"][0]["card"]["warning"]


def test_history_once_then_one_batch_a_minute():
    rig = DayRig(at("10:00"))
    rig.provider.five["TCS"] = [*PAST, *MORNING]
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
    rig = decided()
    rig.engine.set_watchlist(["TCS", "SUZLON"])
    real = rig.provider.five_minute

    def five_minute(symbols, days=5):
        if symbols == ["SUZLON"]:
            raise ProviderError("Yahoo returned no prices")
        return real(symbols, days)

    rig.provider.five_minute = five_minute
    rig.provider.errors = {"SUZLON": "no such stock"}
    rig.provider.five["TCS"].append(bar("10:17", 1006, 1006, 1006, 1007))
    assert rig.to(at("10:17")).row()["price"]["value"] == 1007 and rig.engine.state()["error"] is None
    assert rig.row("SUZLON")["error"] == "no such stock" and "could not be checked" in rig.row("SUZLON")["reason"]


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
            [*MORNING, bar("10:15", 1006, 1027, 1005, 1026), bar("15:05", 1026, 1026, 1026, 1026)]]
    rig.provider.five["TCS"] = [*PAST[:-12], *past, *MORNING[:3]]
    state = rig.to(at("09:29")).engine.state()["intraday"]
    assert state["replay"]["trades"] == state["replay"]["wins"] == 1 and state["replay"]["sessions"] == 1
    assert rig.row()["past"]["replay"]["net"] > 0


def test_demo_has_no_intraday():
    from app.providers.demo import DemoProvider
    off = Engine(DemoProvider(), Store(":memory:", "demo")).state()["intraday"]
    assert off["enabled"] is False and "real prices" in off["reason"]

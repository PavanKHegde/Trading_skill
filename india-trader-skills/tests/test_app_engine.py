import datetime as dt
import sqlite3

import pytest

from app import rules
from app.engine import BUY, EXIT, HOLD, MISSED, NO_TRADE, SELL, STALE, WAIT, UserError
from app.providers import ProviderError, RateLimited
from app.store import Store
from tests import app_helpers
from tests.app_helpers import DAY, Rig, after, at, candle, uptrend

QUIET = candle("09:15", 1000, 1002)
CROSS = candle("10:00", 1003, 1006, c=1005.5)


@pytest.fixture(autouse=True, params=[False, True], ids=["alone", "with-intraday"])
def with_intraday(request, monkeypatch):
    """Every swing test runs twice: swing must not change when it shares its prices with intraday."""
    monkeypatch.setattr(app_helpers.Rig, "with_intraday", request.param)
    return request.param


def crossed(now="10:10", **kw) -> Rig:
    rig = Rig(**kw)
    rig.provider.five["TCS"] = [QUIET, CROSS]
    return rig.to(at(now))


# ------------------------------------------------------------------ actions
def test_wait_row_has_a_trade_card():
    rig = Rig()
    rig.provider.five["TCS"] = [QUIET, candle("10:05", 1001)]
    row = rig.to(at("10:10")).row()
    assert row["action"] == WAIT and "Buy only above ₹1,005.00" in row["reason"]
    card = row["card"]
    assert (card["buy_level"], card["max_price"], card["stop"], card["target"], card["qty"]) == \
        (1005.0, 1008.75, 990.0, 1035.0, 7)
    assert card["max_loss"]["total"] > 7 * 15 and card["exit_by"] == after(15)


def test_buy_signal_shows_crossing_and_detection_times():
    row = crossed("10:12").row()
    assert row["action"] == BUY and row["entry_time"] == at("10:00") and row["detected_at"] == at("10:12")
    assert row["entry"] == 1005.0 and row["card"]["max_price"] == 1008.75


def test_buy_window_runs_15_minutes_from_detection():
    rig = crossed("10:12")
    rig.provider.five["TCS"] += [candle("10:20", 1006), candle("10:25", 1006)]
    assert rig.to(at("10:27")).row()["action"] == BUY
    row = rig.to(at("10:28")).row()
    assert row["action"] == HOLD and "Signal open, don't enter late" in row["reason"]


@pytest.mark.parametrize("price, action", [(1008.75, BUY), (1008.76, HOLD), (990.01, BUY)])
def test_buy_signal_price_limits(price, action):
    rig = Rig()
    rig.provider.five["TCS"] = [QUIET, candle("10:00", 1003, 1009, 990.01, price)]
    assert rig.to(at("10:10")).row()["action"] == action


def test_missed_and_too_expensive_make_no_signal():
    rig = Rig(symbols=("TCS", "INFY"))
    rig.provider.five = {"TCS": [candle("09:15", 1011, 1012)], "INFY": [candle("09:15", 9000)]}
    rig.provider.daily_data["INFY"] = uptrend(DAY - dt.timedelta(days=1), close=9000)
    rig.to(at("09:20"))
    assert rig.row()["action"] == MISSED and "Missed, don't chase" in rig.row()["reason"]
    assert rig.row("INFY")["action"] == NO_TRADE and rig.row("INFY")["reason"] == "Too expensive for your limits"
    assert rig.store.signals() == []


def test_rows_are_sorted_by_urgency():
    rig = Rig(symbols=("TCS", "INFY", "SBIN", "LT"))
    rig.provider.five = {"TCS": [candle("09:15", 1011, 1012), candle("10:05", 1011)],
                         "INFY": [QUIET, candle("10:05", 1000)], "SBIN": [QUIET, CROSS],
                         "LT": [candle("09:15", 1003, 1006), candle("09:20", 1000, 1000, 980, 985), candle("10:05", 985)]}
    rig.to(at("10:10"))
    assert [r["action"] for r in rig.engine.state()["rows"]] == [BUY, EXIT, WAIT, MISSED]


# ------------------------------------------------------------------ delayed and stale prices
@pytest.mark.parametrize("now, stale, label", [
    ("10:01", False, ""), ("10:12", False, "Delayed: check the price in Groww"),
    ("10:20", False, "Delayed: check the price in Groww"), ("10:21", True, "Stale")])
def test_price_age_uses_the_candles_own_time(now, stale, label):
    price = crossed(now).row()["price"]
    assert price["as_of"] == at("10:00") and price["stale"] is stale and price["label"] == label
    assert price["age_min"] == (at(now) - at("10:00")).seconds // 60


def test_stale_price_never_shows_a_buy_signal():
    row = crossed("10:21").row()
    assert row["action"] == STALE and row["card"] is None
    rig = Rig()
    rig.provider.five["TCS"] = [QUIET]
    assert rig.to(at("09:36")).row()["action"] == STALE                       # a WAIT row too
    assert rig.to(at("15:35")).row()["price"]["label"] == "Market closed"     # not stale after hours


def test_price_keeps_ageing_while_the_provider_fails():
    rig = crossed("10:05")
    assert rig.row()["action"] == BUY
    rig.provider.fail = ProviderError("Yahoo request failed: timeout")
    rig.to(at("10:15"))
    assert rig.engine.state()["error"] == "Yahoo request failed: timeout" and rig.row()["action"] == BUY
    assert rig.to(at("10:21")).row()["action"] == STALE
    rig.provider.fail = None
    rig.provider.five["TCS"].append(candle("10:20", 1006))
    rig.to(at("10:23"))
    assert rig.engine.state()["error"] is None and rig.row()["action"] == HOLD


def test_missing_daily_candle_blocks_signals():
    rig = Rig()
    rig.provider.daily_data["TCS"] = uptrend(DAY - dt.timedelta(days=2))
    rig.provider.five["TCS"] = [QUIET, CROSS]
    row = rig.to(at("10:10")).row()
    assert row["action"] == STALE and "9 Dec 2026 has not arrived" in row["reason"] and not rig.store.signals()


def test_one_failing_stock_does_not_hide_the_rest():
    rig = Rig(symbols=("TCS", "INFY"))
    rig.provider.five["TCS"] = [QUIET, CROSS]
    rig.provider.errors = {"INFY": "Yahoo returned no prices for INFY.NS"}
    rig.to(at("10:10"))
    assert rig.row()["action"] == BUY and "no prices" in rig.row("INFY")["error"]


# ------------------------------------------------------------------ pacing
def test_one_batch_a_minute_and_cached_daily_candles(with_intraday):
    rig = Rig(symbols=("TCS", "INFY"))
    rig.provider.five = {"TCS": [QUIET], "INFY": [QUIET]}
    rig.to(at("10:00"))
    both = ("TCS", "INFY")
    first = [("five", both, 55), ("one", both), ("results", both)] if with_intraday else [("five", both, 5)]
    assert rig.provider.calls == [("daily", both), *first]
    rig.clock += 30
    assert rig.engine.refresh() is False
    rig.to(at("10:02"))
    assert rig.provider.calls[1 + len(first):] == [first[1 if with_intraday else 0]]     # one batch, either way


def test_back_off_after_error_429():
    rig = Rig(at("10:00"))
    rig.provider.fail = RateLimited("Yahoo is limiting requests (error 429).")
    waits = []
    for _ in range(6):
        start, n = rig.clock, len(rig.provider.calls)
        while len(rig.provider.calls) == n:
            rig.engine.refresh()
            rig.clock += 60
        waits.append(rig.clock - start)
    assert waits[1:] == [120 + 0, 240, 480, 960, 1800]
    assert "429" in rig.engine.state()["error"] and "Waiting" in rig.engine.state()["error"]


def test_daily_cache_survives_a_restart():
    rig = crossed()
    again = Rig(at("10:15"), store=rig.store)
    again.provider.five["TCS"] = [QUIET, CROSS]
    again.to(at("10:16"))
    assert "daily" not in [c[0] for c in again.provider.calls]


# ------------------------------------------------------------------ saved signals
def test_restart_neither_loses_nor_duplicates_a_signal(tmp_path):
    path = tmp_path / "signals.db"
    first = crossed(store=Store(path, "yahoo")).store.signals()
    again = crossed("10:14", store=Store(path, "yahoo")).store.signals()
    assert len(again) == 1 and again == first


def test_saved_levels_cannot_change():
    rig = crossed()
    for field in ("entry", "stop", "target"):
        with pytest.raises(sqlite3.IntegrityError, match="never change"):
            rig.store.update_signal(1, **{field: 1.0})


def test_a_database_belongs_to_one_provider(tmp_path):
    Store(tmp_path / "a.db", "yahoo")
    with pytest.raises(ValueError, match="cannot be used with demo"):
        Store(tmp_path / "a.db", "demo")


def test_one_open_signal_per_stock_and_no_reentry_from_the_same_crossing():
    rig = crossed()
    rig.provider.five["TCS"].append(candle("10:10", 1000, 1000, 985, 986))
    row = rig.to(at("10:20")).row()
    assert (row["action"], row["exit_price"], row["exit_time"]) == (EXIT, 990.0, at("10:10"))
    rig.provider.five["TCS"].append(candle("10:25", 1004, 1010))
    rig.to(at("10:30"))
    assert len(rig.store.signals()) == 1


def test_time_limit_exits_at_the_close_of_the_15th_trading_day():
    rig, last = crossed(), after(15)
    rig.provider.daily_data["TCS"] = uptrend(last, close=1012)
    rig.provider.daily_data["TCS"][-16]["close"] = 999.0                      # unchanged reference day
    rig.store.update_signal(1, ref_close=999.0)
    rig.provider.five["TCS"] += [candle("09:15", 1012, day=last), candle("15:25", 1012, day=last)]
    rig.to(at("15:20", last))
    assert rig.store.signal(1)["status"] == "OPEN"
    rig.to(at("15:50", last))
    assert rig.store.signal(1)["status"] == "OPEN"                            # the auction close may still change
    rig.to(at("16:16", last))
    sig = rig.store.signal(1)
    assert (sig["exit_reason"], sig["exit_price"], sig["exit_time"]) == (rules.TIME, 1012, at("15:30", last))


def test_split_cancels_a_signal_instead_of_faking_a_stop():
    rig, nxt = crossed(), after(1)
    halved = [{**b, **{k: b[k] / 2 for k in ("open", "high", "low", "close")}} for b in uptrend(DAY)]
    rig.provider.daily_data["TCS"] = halved
    rig.provider.five["TCS"] = [candle("09:15", 502, day=nxt)]
    rig.to(at("09:20", nxt))
    assert rig.store.signals()[-1]["status"] == "VOID" and rig.engine.state()["record"]["summary"]["count"] == 0


# ------------------------------------------------------------------ my trades
def test_target_risk_and_loss_come_from_my_price_and_the_stop_stays():
    rig = crossed()
    x = rig.engine.bought("TCS", 1008, 7, at("10:09"), save=True)
    assert (x["stop"], x["target"], x["risk_per_share"], x["warnings"]) == (990.0, 1044.0, 18.0, [])
    assert x["max_loss"]["price"] == 126.0 and x["max_loss"]["total"] == pytest.approx(126 + x["max_loss"]["charges"])
    row = rig.row()
    assert row["action"] == HOLD and "You own 7" in row["reason"] and row["target"] == 1044.0
    assert rig.store.signal(1)["target"] == 1035.0                            # the app's record is untouched


def test_warnings_for_my_price():
    rig = crossed()
    assert "more than ₹1,008.75" in rig.engine.bought("TCS", 1009, 7, at("10:09"))["warnings"][0]
    low = rig.engine.bought("TCS", 990, 7, at("10:09"))
    assert "at or below the stop-loss" in low["warnings"][0] and low["target"] is None
    assert "above your limit" in rig.engine.bought("TCS", 1005, 40, at("10:09"))["warnings"][0]
    assert rig.store.trades() == []                                           # checking saves nothing
    for bad in (dict(when=at("10:30")), dict(when=at("10:00", DAY - dt.timedelta(days=1)))):
        with pytest.raises(UserError):
            rig.engine.bought("TCS", 1005, 7, **bad)


def test_sell_alert_waits_for_me_and_never_says_sold():
    rig = crossed()
    rig.engine.bought("TCS", 1006, 7, at("10:09"), save=True)
    rig.provider.five["TCS"].append(candle("10:15", 1000, 1000, 985, 986))
    row = rig.to(at("10:25")).row()
    assert (row["action"], row["exit_price"], row["exit_time"]) == (SELL, 990.0, at("10:15"))
    alert = rig.engine.state()["alerts"][0]
    assert alert["title"] == "SELL IN GROWW: TCS" and "₹990.00 at 10:15 IST" in alert["body"]
    assert "sold" not in (alert["title"] + alert["body"] + row["reason"]).lower()
    rig.to(at("11:00"))
    assert rig.row()["action"] == SELL and sum(a["kind"] == "SELL" for a in rig.engine.state()["alerts"]) == 1
    rig.engine.sold(1, 988, at("10:40"))
    assert rig.row()["action"] == EXIT


def test_target_alert_uses_my_target():
    rig = crossed()
    rig.engine.bought("TCS", 1008, 7, at("10:09"), save=True)
    rig.provider.five["TCS"] += [candle("10:15", 1030, 1040), candle("10:20", 1040, 1043), candle("10:25", 1043)]
    assert rig.to(at("10:30")).row()["action"] == HOLD                        # 1035 is the app's target, not mine
    rig.provider.five["TCS"] += [candle("10:30", 1043, 1046), candle("10:35", 1045)]
    row = rig.to(at("10:40")).row()
    assert row["action"] == SELL and row["exit_price"] == 1044.0 and row["exit_reason"] == rules.TARGET


def test_prices_before_my_purchase_do_not_count():
    rig = crossed()
    rig.provider.five["TCS"].append(candle("10:10", 1006, 1050, 985, 1007))
    rig.provider.time = at("10:16")
    rig.engine.bought("TCS", 1007, 7, at("10:13"), save=True)
    rig.provider.five["TCS"].append(candle("10:15", 1007))
    assert rig.to(at("10:21")).row()["action"] == HOLD


def test_exit_date_alert_comes_while_i_can_still_sell():
    rig, last = crossed(), after(15)
    rig.engine.bought("TCS", 1006, 7, at("10:09"), save=True)
    rig.provider.five["TCS"].append(candle("09:15", 1010, day=last))
    rig.to(at("09:17", last))
    body = rig.engine.state()["alerts"][0]["body"]
    assert rig.row()["action"] == SELL and "Time limit" in body and "Sell before 15:30 today" in body


def test_profit_after_charges_and_my_summary_is_separate_from_the_apps():
    rig, nxt = crossed(), after(1)
    rig.engine.bought("TCS", 1006, 7, at("10:09"), save=True)
    rig.provider.time = at("11:00", nxt)
    out = rig.engine.sold(1, 1036, at("10:30", nxt))
    assert out["gross"] == 210 and out["net"] == pytest.approx(210 - out["charges"]) and out["charges"] > 40
    s = rig.engine.state()
    assert s["trades"]["summary"] == {"count": 1, "wins": 1, "win_rate": 100, "avg_r": out["r"],
                                      "net": out["net"], "charges": out["charges"]}
    assert s["record"]["summary"]["count"] == 0 and s["record"]["open"] == 1
    with pytest.raises(UserError, match="not open"):
        rig.engine.sold(1, 1036, at("10:31", nxt))


def test_skipped_stays_in_history_but_not_in_my_trades():
    rig = crossed()
    rig.engine.skipped(1)
    s = rig.engine.state()
    assert s["record"]["signals"][0]["skipped"] and s["trades"]["open"] == [] and s["trades"]["summary"]["count"] == 0
    assert rig.row()["action"] == HOLD and "skipped" in rig.row()["reason"]


def test_purchase_recorded_before_the_app_saw_the_crossing_joins_the_signal():
    rig = Rig()
    rig.provider.five["TCS"] = [QUIET]
    rig.to(at("10:03"))
    rig.engine.bought("TCS", 1005.5, 7, at("10:02"), save=True)
    rig.provider.five["TCS"].append(CROSS)
    rig.to(at("10:10"))
    assert rig.store.trades()[0]["signal_id"] == rig.store.signals()[0]["id"]
    assert not [a for a in rig.engine.state()["alerts"] if a["kind"] == "BUY"]


def test_app_off_for_weeks_still_finds_the_stop():
    rig, later = crossed(), after(8)
    rig.engine.bought("TCS", 1006, 7, at("10:09"), save=True)
    bars = uptrend(after(7), close=1006)
    bars[-8]["close"] = 999.0                                                 # the reference day, 9 December
    rig.store.update_signal(1, ref_close=999.0)
    rig.store.update_trade(1, ref_close=999.0)
    bars[-5]["low"] = 980.0
    rig.provider.daily_data["TCS"] = bars
    rig.provider.five["TCS"] = [candle("09:15", 1010, day=later)]
    rig.to(at("09:20", later))
    assert ("five", ("TCS",), 55) in rig.provider.calls                       # asked for the long history
    row = rig.row()
    assert row["action"] == SELL and row["exit_price"] == 990.0 and "app was off" in row["reason"]


# ------------------------------------------------------------------ evening plan, watchlist, intraday
def test_tomorrows_plan_waits_for_the_completed_candle():
    rig = Rig()
    rig.provider.five["TCS"] = [QUIET, candle("15:25", 1002)]
    rig.provider.daily_data["TCS"] = uptrend(DAY)
    assert rig.to(at("15:40")).engine.state()["plan"]["title"] == "Today's plan"
    plan = rig.to(at("15:46")).engine.state()["plan"]
    assert plan["title"] == "Tomorrow's plan" and plan["day"] == after(1) and plan["built_from"] == DAY
    assert plan["settling"]
    rig.provider.daily_data["TCS"][-1]["close"] = 1004.0                      # the closing auction moved it
    plan = rig.to(at("16:16")).engine.state()["plan"]
    row = plan["rows"][0]
    assert not plan["settling"] and row["last_close"] == 1004.0
    assert (row["level"], row["stop"], row["target"], row["qty"]) == (1005.0, 990.0, 1035.0, 7)


def test_no_plan_until_todays_candle_arrives():
    rig = Rig()
    rig.provider.five["TCS"] = [QUIET]
    plan = rig.to(at("15:46")).engine.state()["plan"]
    assert plan["rows"] == [] and "10 Dec 2026 has not arrived" in plan["left_out"][0]["reason"]


def test_watchlist_limits_and_open_stocks_stay_tracked():
    rig = crossed()
    rig.engine.set_watchlist(["infy.ns", "INFY", "M&M"])
    assert rig.engine.watchlist() == ["INFY", "M&M"]
    assert "TCS" in [r["symbol"] for r in rig.engine.state()["rows"]]         # its signal is still open
    for bad in ([], [f"S{i}" for i in range(26)], ["NOT A STOCK"], ["TCS.BO"], "TCS"):
        with pytest.raises(UserError):
            rig.engine.set_watchlist(bad)


def test_broken_config_is_shown_not_hidden(tmp_home):
    rig = crossed()
    (tmp_home / "config.json").write_text('{"capital_inr": -5}')
    s = rig.engine.state()
    assert "capital_inr" in s["error"] and s["rows"] == []


def test_intraday_says_why_when_it_is_off(with_intraday):
    state = Rig().engine.state()["intraday"]
    assert state["enabled"] is with_intraday and (with_intraday or state == {"enabled": False, "reason": "off"})

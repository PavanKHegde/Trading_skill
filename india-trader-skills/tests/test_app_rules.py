import datetime as dt

import pytest

from app import rules
from shared import charges_calc
from tests.app_helpers import ATR, CFG, DAY, LEVEL, at, candle, uptrend


def test_setup_level_atr_and_trend():
    s = rules.setup(uptrend(DAY))
    assert s["ok"] and s["level"] == LEVEL and s["atr"] == pytest.approx(ATR)


def test_no_trade_reason_is_plain_words():
    falling = [{**b, "open": 2000 - b["open"], "close": 2000 - b["close"], "high": 2000 - b["low"],
                "low": 2000 - b["high"]} for b in uptrend(DAY)]
    s = rules.setup(falling)
    assert not s["ok"] and "50-day average" in s["reason"]
    assert "history" in rules.setup(uptrend(DAY, n=60))["reason"]


def test_levels_from_the_spec():
    p = rules.levels(1005, 10)
    assert (p["stop"], p["risk"], p["target"], p["max_price"]) == (990.0, 15.0, 1035.0, 1008.75)


def test_entry_is_the_higher_of_level_and_open():
    cross = [candle("09:15", 1000, 1004), candle("09:20", 1003, 1006), candle("09:25", 1007)]
    assert rules.find_entry(cross, LEVEL, ATR) == {"t": at("09:20"), "price": 1005.0, "missed": False}
    gap = rules.find_entry([candle("09:15", 1009, 1012)], LEVEL, ATR)
    assert gap["price"] == 1009 and not gap["missed"]
    assert rules.find_entry([candle("09:15", 1010, 1012)], LEVEL, ATR)["missed"] is False   # exactly 0.5 ATR
    assert rules.find_entry([candle("09:15", 1010.01, 1012)], LEVEL, ATR)["missed"] is True
    assert rules.find_entry([candle("09:15", 1000, 1004.99)], LEVEL, ATR) is None


@pytest.mark.parametrize("c, expected", [
    (candle("10:00", 1000, 1040, 985), (990.0, rules.STOP)),             # touches both: the stop counts
    (candle("10:00", 985, 1040, 980), (985.0, rules.STOP)),              # opens below the stop: that open
    (candle("10:00", 1000, 1040, 999), (1035.0, rules.TARGET)),
    (candle("10:00", 1000, 1034, 991), None),
])
def test_candle_exit(c, expected):
    hit = rules.candle_exit(c, 990.0, 1035.0)
    assert (hit and (hit["price"], hit["reason"])) == expected


def test_target_waits_for_the_candle_to_finish_but_a_stop_does_not():
    assert rules.candle_exit(candle("10:00", 1000, 1040, 999), 990, 1035, complete=False) is None
    assert rules.candle_exit(candle("10:00", 1000, 1040, 985), 990, 1035, complete=False)["reason"] == rules.STOP


def test_quantity_is_the_smaller_limit_rounded_down():
    assert rules.quantity(1005, 990, CFG) == 7                 # 8000 / 1005 = 7.96; 400 / 15 = 26
    assert rules.quantity(100, 90, CFG) == 40                  # 400 / 10 = 40; 8000 / 100 = 80
    assert rules.quantity(8001, 7900, CFG) == 0                # one share is over the position limit


def test_exit_by_counts_15_trading_days_over_holidays_and_flags_unknown_years():
    day, known = rules.exit_by(dt.date(2027, 3, 8))            # skips 10, 22 and 26 March 2027
    assert day == dt.date(2027, 4, 1) and known
    assert rules.exit_by(dt.date(2027, 12, 20))[1] is False    # runs into 2028, whose list is not loaded


def test_result_after_groww_charges():
    r = rules.result(1000, 1030, 7, 985, DAY, DAY + dt.timedelta(days=1))
    c = charges_calc.calculate("delivery", 1000, 1030, 7)
    assert r["gross"] == 210 and r["charges"] == round(c["total_charges"], 2)
    assert r["net"] == pytest.approx(210 - c["total_charges"], abs=.01)
    assert r["r"] == pytest.approx(r["net"] / (15 * 7), abs=.01)
    same_day = rules.result(1000, 1030, 7, 985, DAY, DAY)
    assert same_day["charges"] < r["charges"]                  # intraday STT and no DP charge


def test_replay_counts_one_trade_per_breakout():
    bars = uptrend(DAY, n=130)
    r = rules.replay(bars, CFG)
    assert r["trades"] >= 1 and 0 <= r["wins"] <= r["trades"]
    assert rules.replay(bars[:50], CFG)["trades"] == 0

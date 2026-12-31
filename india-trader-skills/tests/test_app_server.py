import http.client
import json
import threading

import pytest

from app.server import make_server
from tests.app_helpers import DayRig, Rig, at, candle
from tests.test_app_intraday import MORNING, NEXT


@pytest.fixture
def site():
    rig = Rig()
    rig.provider.five["TCS"] = [candle("10:00", 1003, 1006, c=1005.5)]
    yield from _serve(rig.to(at("10:10")))


@pytest.fixture
def day_site():
    rig = DayRig()
    rig.provider.five["TCS"] = [*MORNING, NEXT]
    yield from _serve(rig.to(at("09:40")))


def _serve(rig):
    server = make_server(rig.engine, 0)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    port = server.server_address[1]

    def call(method, path, body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        send = {"Content-Type": "application/json", **{k.replace("_", "-"): v for k, v in headers.items()}}
        c.request(method, path, None if body is None else json.dumps(body), send)
        r = c.getresponse()
        data = r.read()
        return r.status, json.loads(data) if "json" in r.headers["Content-Type"] else data.decode()

    call.server = server
    yield call
    server.shutdown()
    server.server_close()


def test_listens_on_this_computer_only(site):
    assert site.server.server_address[0] == "127.0.0.1"


def test_page_state_and_footer(site):
    code, page = site("GET", "/")
    assert code == 200 and "Rule-based signals, not investment advice." in page
    assert "Alerts work only while this page is open" in page
    code, state = site("GET", "/api/state")
    assert code == 200 and state["rows"][0]["action"] == "BUY SIGNAL"
    assert state["rows"][0]["price"]["as_of"] == "2026-12-10T10:00:00+05:30"
    assert site("GET", "/api/chart?symbol=TCS")[1]["daily"][-1]["forming"] is True
    assert site("GET", "/../app/engine.py")[0] == 404


def test_intraday_buttons_use_their_own_book(day_site):
    code, page = day_site("GET", "/")
    assert 'data-tab="intraday"' in page and 'data-tab="signals"' in page
    row = day_site("GET", "/api/state")[1]["intraday"]["rows"][0]
    assert row["action"] == "BUY SIGNAL" and row["exit_by"] == "2026-12-10"
    buy = {"mode": "intraday", "symbol": "TCS", "signal_id": row["signal_id"], "price": 1006.5, "qty": 7,
           "time": "2026-12-10T09:40", "save": True}
    assert day_site("POST", "/api/bought", buy)[1]["result"]["target"] == 1019.5
    state = day_site("GET", "/api/state")[1]
    assert len(state["intraday"]["trades"]["open"]) == 1 and state["trades"]["open"] == []
    assert day_site("POST", "/api/stop-placed", {"trade_id": 1})[0] == 400
    assert day_site("POST", "/api/stop-placed", {"mode": "intraday", "trade_id": 1})[0] == 200
    sale = {"trade_id": 1, "price": 1010, "time": "2026-12-10T09:40"}
    assert day_site("POST", "/api/sold", sale)[0] == 400                      # swing has no such trade
    assert day_site("POST", "/api/sold", {**sale, "mode": "intraday"})[0] == 200
    assert day_site("GET", "/api/chart?symbol=TCS&mode=intraday")[1]["five_minute"]


def test_intraday_mode_is_refused_when_off(site):
    for mode in ("intraday", "other"):
        code, out = site("POST", "/api/skipped", {"mode": mode, "signal_id": 1})
        assert code == 400 and out["error"] == "Intraday is off"


def test_other_sites_are_refused(site):
    assert site("GET", "/api/state", Host="evil.example")[0] == 403
    assert site("POST", "/api/skipped", {"signal_id": 1}, Origin="https://evil.example")[0] == 403
    assert site("POST", "/api/skipped", {"signal_id": 1}, Content_Type="text/plain")[0] == 400


def test_buy_check_save_and_sell(site):
    buy = {"symbol": "TCS", "signal_id": 1, "price": "1006", "qty": "7", "time": "2026-12-10T10:09"}
    assert site("POST", "/api/bought", buy)[1]["result"]["saved"] is False
    assert site("GET", "/api/state")[1]["trades"]["open"] == []
    assert site("POST", "/api/bought", {**buy, "save": True})[1]["result"]["target"] == 1038.0
    code, out = site("POST", "/api/sold", {"trade_id": 1, "price": 1010, "time": "2026-12-10T10:10"})
    assert code == 200 and out["result"]["same_day"] and out["result"]["net"] < 28


@pytest.mark.parametrize("change", [{"price": "abc"}, {"price": "nan"}, {"price": -1}, {"qty": 1.5}, {"qty": 0},
                                    {"time": ""}, {"symbol": "<b>"}, {"signal_id": 99}])
def test_bad_input_gets_a_plain_reason(site, change):
    buy = {"symbol": "TCS", "signal_id": 1, "price": 1006, "qty": 7, "time": "2026-12-10T10:09", **change}
    code, out = site("POST", "/api/bought", buy)
    assert code == 400 and out["error"] and "Traceback" not in out["error"]

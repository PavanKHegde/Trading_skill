import ast
import datetime as dt
import logging
import re
import subprocess
import sys

import pytest

from app import settings
from app.engine import Engine
from app.providers import ProviderError, RateLimited, get_provider
from app.providers.demo import STOCKS, DemoProvider
from app.providers.yahoo import YahooProvider
from app.store import Store
from shared.india_constants import IST
from tests.conftest import ROOT

APP = ROOT / "app"
pd = pytest.importorskip("pandas")


def frame(data: dict, index):
    cols = ["Open", "High", "Low", "Close", "Adj Close", "Volume"]
    return pd.concat({t: pd.DataFrame(rows, index=index, columns=cols) for t, rows in data.items()}, axis=1)


# ------------------------------------------------------------------ yahoo
def test_yahoo_asks_once_for_everything_with_unadjusted_prices():
    calls = []

    def download(tickers, **kw):
        calls.append((tickers, kw))
        idx = pd.DatetimeIndex(["2026-12-10 10:00", "2026-12-10 15:30"], tz="Asia/Kolkata")
        return frame({t: [[100, 102, 99, 101, 95, 10], [101, 101, 101, 101, 95, 0]] for t in tickers}, idx)

    out, errors = YahooProvider(download).five_minute(["RELIANCE", "M&M"])
    assert len(calls) == 1 and calls[0][0] == ["RELIANCE.NS", "M&M.NS"]
    assert calls[0][1]["auto_adjust"] is False and calls[0][1]["interval"] == "5m"
    assert errors == {} and len(out["M&M"]) == 1                              # the 15:30 row is after the session
    assert out["M&M"][0]["t"] == dt.datetime(2026, 12, 10, 10, 0, tzinfo=IST) and out["M&M"][0]["close"] == 101


def test_yahoo_live_candle_with_an_odd_time_joins_its_slot():
    def download(tickers, **kw):
        idx = pd.DatetimeIndex(["2026-12-10 09:55", "2026-12-10 10:00", "2026-12-10 10:03:27"], tz="Asia/Kolkata")
        return frame({"TCS.NS": [[100, 101, 99, 100, 95, 10], [100, 102, 100, 101, 95, 5],
                                 [103, 104, 98, 103, 95, 0]]}, idx)

    a, b = YahooProvider(download).five_minute(["TCS"])[0]["TCS"]
    assert a["t"].minute == 55 and b["t"] == dt.datetime(2026, 12, 10, 10, 0, tzinfo=IST)
    assert (b["open"], b["high"], b["low"], b["close"], b["volume"]) == (100, 104, 98, 103, 5)


def test_yahoo_one_minute_candles_for_intraday():
    calls = []

    def download(tickers, **kw):
        calls.append(kw)
        idx = pd.DatetimeIndex(["2026-12-10 10:01", "2026-12-10 10:02", "2026-12-10 10:02:27"], tz="Asia/Kolkata")
        return frame({"TCS.NS": [[100, 101, 99, 100, 95, 10], [100, 102, 100, 101, 95, 5],
                                 [103, 104, 98, 103, 95, 0]]}, idx)

    a, b = YahooProvider(download).one_minute(["TCS"])[0]["TCS"]
    assert (calls[0]["interval"], calls[0]["period"], calls[0]["auto_adjust"]) == ("1m", "1d", False)
    assert a["t"].minute == 1 and b["t"] == dt.datetime(2026, 12, 10, 10, 2, tzinfo=IST) and b["close"] == 103
    assert YahooProvider.intraday_off is None


class FakeTicker:
    def __init__(self, symbol):
        self.symbol = symbol

    def get_earnings_dates(self, limit):
        if self.symbol == "BAD":
            raise KeyError("no table")
        # 8 January 20:00 in New York is already 9 January in India
        return pd.DataFrame({"x": [1, 2]}, index=pd.DatetimeIndex(["2027-01-08 20:00", "2026-10-08 06:00"],
                                                                  tz="America/New_York"))

    @property
    def info(self):
        now = dt.datetime.now(IST).timestamp()
        return {"TCS": {"bid": 2506.8, "ask": 2507.4, "regularMarketTime": now},
                "OLD": {"bid": 2506.8, "ask": 2507.4, "regularMarketTime": now - 600},
                "NONE": {"bid": 0, "ask": 0, "regularMarketTime": now}}[self.symbol]


def test_yahoo_results_dates_are_indian_dates():
    dates, errors = YahooProvider(ticker=FakeTicker).results_dates(["TCS", "BAD"])
    assert dates == {"TCS": [dt.date(2026, 10, 8), dt.date(2027, 1, 9)]} and "no table" in errors["BAD"]


class CompanyTicker:
    """The parts of a yfinance ticker the Short term screen reads, with numbers of the types Yahoo's tables hold."""

    def __init__(self, symbol):
        self.ticker, self.symbol = f"{symbol}.NS", symbol

    def get_earnings_dates(self, limit):
        if self.symbol != "TCS":
            return FakeTicker(self.symbol).get_earnings_dates(limit) if self.symbol == "BAD" else None
        return pd.DataFrame({"EPS Estimate": [37.0, 35.0], "Reported EPS": [float("nan"), 36.5]},
                            index=pd.DatetimeIndex(["2027-01-08 20:00", "2026-10-08 06:00"], tz="America/New_York"))

    info = {"revenueGrowth": 0.05, "debtToEquity": 12.0, "operatingCashflow": 5 * 10**11, "trailingPE": "Infinity",
            "targetMeanPrice": 2900, "exDividendDate": 1798675200}
    eps_trend = pd.DataFrame({"current": [150.0, 165.0], "90daysAgo": [148.0, float("nan")]}, index=["0y", "+1y"])
    eps_revisions = pd.DataFrame({"upLast30days": [4], "downLast30days": [1]}, index=["0y"])
    revenue_estimate = pd.DataFrame({"growth": [0.08], "numberOfAnalysts": [11], "avg": [7.6e11],
                                     "yearAgoRevenue": [7.0e11]}, index=["0q"])
    earnings_estimate = pd.DataFrame({"avg": [37.9], "yearAgoEps": [36.6], "numberOfAnalysts": [7]}, index=["0q"])
    quarterly_income_stmt = pd.DataFrame(
        {pd.Timestamp("2025-09-30"): [6.5e11, float("nan"), 33.4, float("nan")],
         pd.Timestamp("2026-09-30"): [7.3e13, 1.4e11, 38.4, 2.0e11],
         pd.Timestamp("2026-06-30"): [7.2e11, 1.3e11, 36.9, 1.9e11], pd.Timestamp("2025-06-30"): [float("nan")] * 4},
        index=["Total Revenue", "Net Income", "Diluted EPS", "Normalized EBITDA"])
    insider_transactions = pd.DataFrame({
        "Shares": [5000, None], "Text": ["Sale at price 52.79 per share.", ""], "Insider": ["A Director", "B"],
        "Position": ["Director", None], "Start Date": [pd.Timestamp("2026-12-01"), pd.NaT]})


def test_yahoo_results_keep_estimates_and_reported_profit_apart():
    found, errors = YahooProvider(ticker=CompanyTicker).earnings(["TCS", "BAD", "JIOFIN"])
    assert found == {"TCS": [{"date": dt.date(2026, 10, 8), "estimate": 35.0, "reported": 36.5},
                             {"date": dt.date(2027, 1, 9), "estimate": 37.0, "reported": None}]}
    assert "no table" in errors["BAD"] and "no results" in errors["JIOFIN"]


def test_yahoo_company_figures_and_its_own_news_only():
    def news(name):
        entry = {"title": "Q2 Earnings Call Highlights", "link": "https://finance.yahoo.com/news/a.html",
                 "publisher": "GuruFocus.com", "providerPublishTime": 1792000000}
        return [{**entry, "relatedTickers": ["TCS.BO"]}, {**entry, "relatedTickers": ["INFY.NS"]}, entry]

    out = YahooProvider(ticker=CompanyTicker, news=news).company("TCS", "Tata Consultancy Services")
    assert (out["sales_growth"], out["debt"], out["cash"], out["target"]) == (0.05, 0.12, 5e11, 2900.0)
    assert (out["year_eps"], out["year_eps_before"], out["next_eps"]) == (150.0, 148.0, 165.0)
    assert (out["raised"], out["cut"], out["sales_next"], out["pe"], out["roe"]) == (4.0, 1.0, None, None, None)
    assert out["quarter"] == {"eps": 37.9, "eps_ago": 36.6, "eps_analysts": 7.0, "sales": 0.08, "sales_analysts": 11.0,
                              "sales_avg": 7.6e11, "sales_ago": 7.0e11}
    assert set(out["quarter_after"].values()) == {None}
    assert [(q["end"], q["sales"], q["eps"]) for q in out["quarters"]] == [                  # 7.3e13 is Yahoo's mistake
        (dt.date(2026, 9, 30), None, 38.4), (dt.date(2026, 6, 30), 7.2e11, 36.9), (dt.date(2025, 9, 30), 6.5e11, 33.4)]
    assert out["insider_trades"] == [{"date": dt.date(2026, 12, 1), "who": "A Director", "shares": 5000.0,
                                      "position": "Director", "kind": "Sale"}]
    assert out["ex_dividend"] == dt.date(2026, 12, 31) and [c["source"] for c in out["calls"]] == ["GuruFocus.com"]


def test_yahoo_quote_must_be_complete_and_fresh():
    yahoo = YahooProvider(ticker=FakeTicker)
    assert yahoo.quote("TCS") == {"bid": 2506.8, "ask": 2507.4}
    assert yahoo.quote("OLD") is None and yahoo.quote("NONE") is None


def test_yahoo_long_history_uses_a_start_date():
    seen = {}

    def download(tickers, **kw):
        seen.update(kw)
        raise RuntimeError("stop here")

    with pytest.raises(ProviderError):
        YahooProvider(download).five_minute(["TCS"], days=55)
    assert "period" not in seen and seen["start"]                             # Yahoo rejects period="59d"


def test_yahoo_drops_empty_rows_and_names_the_stock_that_failed():
    nan = float("nan")

    def download(tickers, **kw):
        logging.getLogger("yfinance").error("['INFY.NS']: possibly delisted; no price data found")
        return frame({"TCS.NS": [[100, 102, 99, 101, 95, 10], [nan] * 6], "INFY.NS": [[nan] * 6] * 2},
                     pd.DatetimeIndex(["2026-12-09", "2026-12-10"]))

    out, errors = YahooProvider(download).daily(["TCS", "INFY"])
    assert [b["date"] for b in out["TCS"]] == [dt.date(2026, 12, 9)] and "INFY" not in out
    assert "possibly delisted" in errors["INFY"]


def test_yahoo_retries_only_its_own_cache_collision():
    calls = []

    def download(tickers, **kw):
        calls.append(tickers)
        idx, good = pd.DatetimeIndex(["2026-12-09"]), [[100, 102, 99, 101, 95, 10]]
        if len(calls) == 1:
            logging.getLogger("yfinance").error("['INFY.NS']: OperationalError('database is locked')")
            return frame({"TCS.NS": good}, idx)
        return frame({t: good for t in tickers}, idx)

    out, errors = YahooProvider(download).daily(["TCS", "INFY"])
    assert calls == [["TCS.NS", "INFY.NS"], ["INFY.NS"]] and set(out) == {"TCS", "INFY"} and errors == {}


@pytest.mark.parametrize("how", ["raised", "logged"])
def test_yahoo_error_429_is_recognised(how):
    class YFRateLimitError(Exception):
        pass

    def download(tickers, **kw):
        if how == "raised":
            raise YFRateLimitError("Too Many Requests. Rate limited. Try after a while.")
        logging.getLogger("yfinance").error("['TCS.NS']: YFRateLimitError('Too Many Requests')")

    with pytest.raises(RateLimited):
        YahooProvider(download).daily(["TCS"])


def test_yahoo_daily_history_can_go_back_further():
    seen = []

    def download(tickers, **kw):
        seen.append(kw["period"])
        return frame({"TCS.NS": [[100, 102, 99, 101, 95, 10]]}, pd.DatetimeIndex(["2026-12-09"]))

    YahooProvider(download).daily(["TCS"])
    YahooProvider(download).daily(["TCS"], years=6)
    assert seen == ["2y", "6y"]


def test_yahoo_total_failure_is_an_error():
    with pytest.raises(ProviderError, match="no prices"):
        YahooProvider(lambda *a, **k: None).daily(["TCS"])


# ------------------------------------------------------------------ choosing a provider
def test_provider_choice_never_falls_back():
    assert get_provider("").name == "yahoo" and get_provider("DEMO").name == "demo"
    for name in ("angelone", "groww", "nse"):
        with pytest.raises(ProviderError):
            get_provider(name)


def test_env_file(tmp_path, monkeypatch):
    f = tmp_path / ".env"
    f.write_text("# comment\nDATA_PROVIDER='demo'\nPORT=9000\n")
    monkeypatch.delenv("DATA_PROVIDER", raising=False)
    monkeypatch.setenv("PORT", "9100")
    assert settings.env(f)["DATA_PROVIDER"] == "demo" and settings.env(f)["PORT"] == "9100"


def test_default_watchlist_is_created_and_other_keys_kept(tmp_home):
    assert settings.load_watchlist() == settings.DEFAULT_WATCHLIST and len(settings.DEFAULT_WATCHLIST) == 10
    (tmp_home / "watchlist.json").write_text('{"symbols": ["TCS"], "watch_entities": ["X"]}')
    settings.save_watchlist(["INFY"])
    assert '"watch_entities"' in (tmp_home / "watchlist.json").read_text()


# ------------------------------------------------------------------ demo
def test_demo_shows_every_kind_of_row_and_says_it_is_demo():
    clock = [dt.datetime(2026, 12, 10, 21, 0, tzinfo=IST)]
    engine = Engine(DemoProvider(real_now=lambda: clock[0]), Store(":memory:", "demo"))
    seen = set()
    engine.refresh()
    s = engine.state()
    assert s["provider"]["demo"] and {r["symbol"] for r in s["rows"]} == set(STOCKS)
    assert not set(STOCKS) & set(settings.DEFAULT_WATCHLIST) and all(x.startswith("DEMO") for x in STOCKS)
    seen |= {r["action"] for r in s["rows"]}
    steel = next(r for r in s["rows"] if r["symbol"] == "DEMOSTEEL")
    engine.bought("DEMOSTEEL", steel["price"]["value"], 5, s["now"], steel["signal_id"], save=True)
    engine.demo_step("evening")
    s = engine.state()
    seen |= {r["action"] for r in s["rows"]}
    assert seen == {"SELL IN GROWW", "BUY SIGNAL", "EXIT", "HOLD", "WAIT", "STALE", "MISSED", "NO TRADE"}
    assert s["plan"]["title"] == "Tomorrow's plan" and s["plan"]["rows"]
    engine.demo_step("restart")
    assert engine.state()["trades"]["open"] == []


# ------------------------------------------------------------------ no order function, anywhere
ORDER = re.compile(r"((place|modify|cancel|submit|create|send|execute|exit|convert)_?\w*(order|position|gtt)|gtt|smartapi"
                   r"|growwapi|approvedticket|broker)", re.I)
ALLOWED_SHARED = {"charges_calc", "indicators", "india_constants", "market_calendar", "symbols", "workspace"}


def test_app_source_has_no_order_function_or_broker_import():
    files = sorted(APP.rglob("*.py"))
    assert len(files) >= 9
    for path in files:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module, *(a.name for a in node.names)]
                if node.module.split(".")[0] == "shared":
                    parts = node.module.split(".")[1:2] or [a.name for a in node.names]
                    assert set(parts) <= ALLOWED_SHARED, (path.name, parts)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.Attribute):
                names = [node.attr]
            elif isinstance(node, ast.Name):
                names = [node.id]
            elif isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                names = [node.name]
            assert not [n for n in names if ORDER.search(n)], (path.name, node.lineno, names)
    assert not re.search(r"groww\.in|placeOrder", (APP / "static" / "app.js").read_text(encoding="utf-8"))


def test_running_app_never_loads_a_broker_module():
    code = ("import sys, app.server, app.__main__, app.providers.yahoo, app.providers.demo\n"
            "print([m for m in sys.modules if 'broker' in m or 'groww' in m.lower() or m in "
            "('shared.tickets', 'shared.position_monitor')])")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


def test_groww_api_is_gone_from_the_repo():
    assert not (ROOT / "shared" / "brokers" / "groww_api_adapter.py").exists()
    for name in ("requirements.txt", "pyproject.toml", "shared/data_provider.py", "shared/workspace.py"):
        assert not re.search(r"growwapi|groww_api|GROWW_(AUTH|API)", (ROOT / name).read_text(encoding="utf-8")), name


def test_yahoo_finds_nse_stocks_by_name():
    found = [{"symbol": "INFY", "quoteType": "EQUITY", "longname": "Infosys Limited"},
             {"symbol": "INFY.NS", "quoteType": "EQUITY", "longname": "Infosys Limited"},
             {"symbol": "M&M.NS", "quoteType": "EQUITY", "shortname": "MAHINDRA"}, {"symbol": "X.NS", "quoteType": "ETF"}]
    assert YahooProvider(find=lambda text: found).find("infosys") == {"INFY": "Infosys Limited", "M&M": "MAHINDRA"}

    def down(text):
        raise OSError("timeout")

    with pytest.raises(ProviderError, match="timeout"):
        YahooProvider(find=down).find("infosys")

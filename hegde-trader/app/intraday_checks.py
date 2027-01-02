"""Safety checks before an intraday signal. Pure functions: each returns {"name", "text", "ok"}.

ok is True, False (no intraday trade in this stock today) or None (not known: check it yourself).
The limits are ordinary caution, chosen before testing; they are not tuned to past results.
"""
from __future__ import annotations

import datetime as dt

from shared import indicators
from shared.market_calendar import previous_trading_day

MIN_MOVE_PCT, MAX_MOVE_PCT = 1.0, 5.0        # ATR(14) as % of the price: below is flat, above is wild
MAX_GAP_PCT = 3.0                            # opening further than this from the last close usually means news
MAX_SPREAD_PCT = 0.10
VALUE_DAYS = 20
HISTORY = 60                                 # daily candles used for ATR

# Days when one announcement can move every stock. RBI: press release of 23 Mar 2026 (prid 62422).
# The Budget date is the usual one; Parliament has not confirmed it.
EVENT_DAYS = {
    dt.date(2026, 12, 4): "RBI policy decision",
    dt.date(2027, 2, 1): "Union Budget (usual date, not yet confirmed)",
    dt.date(2027, 2, 5): "RBI policy decision",
}
EVENTS_KNOWN_TO = dt.date(2027, 3, 31)


def _check(name: str, ok: bool | None, text: str) -> dict:
    return {"name": name, "ok": ok, "text": text}


def _day(d: dt.date) -> str:
    return f"{d.day} {d:%b %Y}"


def event_day(day: dt.date) -> dict:
    if day in EVENT_DAYS:
        return _check("Big event", False, f"{EVENT_DAYS[day]} on {_day(day)}")
    if day > EVENTS_KNOWN_TO:
        return _check("Big event", None, f"RBI and Budget dates after {_day(EVENTS_KNOWN_TO)} are not loaded")
    return _check("Big event", True, "No RBI decision or Budget")


def results_day(dates: list[dt.date] | None, day: dt.date) -> dict:
    """Results move a stock on the day itself and, as they often come after the close, on the next one."""
    recent = [d for d in dates or [] if previous_trading_day(day) <= d <= day]
    if recent:
        return _check("Company results", False, f"Due or out on {_day(max(recent))}")
    ahead = [d for d in dates or [] if d > day]
    if not ahead:
        return _check("Company results", None, "Next results date not known")
    return _check("Company results", True, f"Next results: {_day(min(ahead))}")


def liquidity(daily: list[dict], config: dict) -> dict:
    rows, need = daily[-VALUE_DAYS:], float(config["mis_min_traded_value_cr"])
    crore = sum(b["close"] * b["volume"] for b in rows) / len(rows) / 1e7
    return _check("Trading volume", crore >= need, f"₹{crore:,.0f} crore a day (needs ₹{need:,.0f} crore)")


def daily_move(daily: list[dict]) -> dict:
    pct = round(indicators.atr(daily[-HISTORY:], 14)[-1] / daily[-1]["close"] * 100, 1)
    return _check("Usual daily move", MIN_MOVE_PCT <= pct <= MAX_MOVE_PCT,
                  f"{pct}% (needs {MIN_MOVE_PCT:.0f}% to {MAX_MOVE_PCT:.0f}%)")


def opening_gap(daily: list[dict], first_open: float) -> dict:
    pct = round((first_open / daily[-1]["close"] - 1) * 100, 1)
    where = f"{abs(pct)}% {'above' if pct > 0 else 'below'}" if pct else "level with"
    return _check("Opening gap", abs(pct) <= MAX_GAP_PCT, f"Opened {where} the last close (limit {MAX_GAP_PCT:.0f}%)")


def for_day(day: dt.date, daily: list[dict] | None, first_open: float | None, dates: list[dt.date] | None,
            config: dict) -> list[dict]:
    """Every check known for one stock on `day`. `daily` ends with the last completed day before it."""
    out = [event_day(day), results_day(dates, day)]
    if not daily or len(daily) < VALUE_DAYS:
        return [*out, _check("Trading volume", False, "Daily prices are missing, so this could not be checked")]
    out += [liquidity(daily, config), daily_move(daily)]
    return out if first_open is None else [*out, opening_gap(daily, first_open)]


def size(known: bool) -> dict:
    return _check("Company size", known, "In the NIFTY 100 or Midcap 150" if known else
                  "Not in the NIFTY 100 or Midcap 150. The rules lost money on smaller companies")


def filing(serious: dict | None, known: bool) -> dict:
    """Only for stocks checked by name. NSE's feed holds the latest day, so older filings can be missing."""
    if serious:
        return _check("Exchange filings", False, f"Read this first: {serious['title'][:160]}")
    return _check("Exchange filings", True if known else None,
                  "No warning in the latest filings" if known else "NSE's feed could not be read")


def failed(checks: list[dict]) -> dict | None:
    return next((c for c in checks if c["ok"] is False), None)


def spread(quote: dict | None) -> dict:
    """The gap between the best buy and sell price. Yahoo's two sides can be seconds apart and cross."""
    if not quote:
        return _check("Buy-sell gap", None, "Not available: look at it in Groww before you buy")
    bid, ask = quote["bid"], quote["ask"]
    pct = max(ask - bid, 0.0) / ((ask + bid) / 2) * 100
    return _check("Buy-sell gap", pct <= MAX_SPREAD_PCT, f"About {pct:.2f}% (limit {MAX_SPREAD_PCT:.2f}%)")

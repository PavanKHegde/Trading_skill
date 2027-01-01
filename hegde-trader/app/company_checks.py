"""One line per question to ask about a company before buying its stock. Pure functions, no I/O, no clock.

Each returns {"name", "ok", "text"}: ok is True, False (look at this first) or None (not known).
Everything comes from published figures. Unpublished company information is illegal to trade on, and is never used.
"""
from __future__ import annotations

import datetime as dt
import re

from . import short_rules as sr

MAX_DEBT = 1.5                               # times the owners' money; the agent skills use the same limit
MAX_FORECAST = 0.40                          # above this, Yahoo has probably mixed two sets of accounts
MAX_QUARTER = 1.0                            # the same for one quarter, which swings more
OTHER_ACCOUNTS = 0.10                        # a year-ago figure this far from the company's report counts differently
INSIDER_DAYS = 183
INSIDER_PART = 0.001                         # insiders selling more of the company than this is worth a look
NOT_PEOPLE = re.compile(r"\btrust|insurance|mutual|\bfund|asset manage|\bamc\b|pension|\bbank\b", re.I)


def day_text(d: dt.date) -> str:
    return f"{d.day} {d:%b %Y}"


def pct(x: float) -> str:
    return f"{abs(x) * 100:.0f}%"


def unit(currency: str | None) -> str:
    return {"INR": "₹", "USD": "$"}.get(currency or "INR", f"{currency} ")


def crore(amount: float, money: str = "₹") -> str:
    sign, size = "−" if amount < 0 else "", abs(amount) / 1e7
    return f"{sign}{money}{size:,.0f} crore" if size >= 10 else f"{sign}{money}{size:,.1f} crore"


def check(name: str, ok: bool | None, text: str) -> dict:
    return {"name": name, "ok": ok, "text": text}


def _change(x: float) -> str:
    return "stay level" if abs(x) < 0.005 else f"{'grow' if x > 0 else 'fall'} {pct(x)}"


def profit(last: dict | None) -> dict:
    name = "Profit growth"
    if not last or last["growth"] is None:
        return check(name, None, "No results to compare with a year ago")
    when = f"in the results of {day_text(last['date'])}"
    if last["before"] < 0:
        change = "better than the loss a year ago" if last["growth"] > 0 else "a bigger loss than a year ago"
        return check(name, last["growth"] > 0, f"Profit per share ₹{last['reported']:,.2f} {when}, {change}")
    way = "up" if last["growth"] > 0 else "down"
    return check(name, last["growth"] > 0,
                 f"Profit per share ₹{last['reported']:,.2f} {when}, {way} {pct(last['growth'])} on a year ago")


def beat(last: dict | None) -> dict:
    name = "Against expectations"
    if not last or last["beat"] is None:
        return check(name, None, "No analysts' estimate to compare with")
    way = f"{pct(last['beat'])} {'above' if last['beat'] > 0 else 'below'}"
    if abs(last["beat"]) < 0.005:
        way = "in line with"
    return check(name, last["beat"] > sr.MISS, f"The last results were {way} the analysts' estimate")


def sales(fig: dict) -> dict:
    v = fig.get("sales_growth")
    if v is None:
        return check("Sales growth", None, "Not known")
    return check("Sales growth", v > 0,
                 f"Sales {'up' if v > 0 else 'down'} {pct(v)} on a year ago in the last quarter")


def forecast(fig: dict) -> dict:
    name, now, before = "Analysts' forecasts", fig.get("year_eps"), fig.get("year_eps_before")
    if not now or not before or before < 0:
        return check(name, None, "No forecast to compare with 3 months ago")
    change = now / before - 1
    text = f"This year's profit forecast was {'raised' if change > 0 else 'cut'} {pct(change)} in 3 months"
    if abs(change) < 0.005:
        text = "This year's profit forecast has not changed in 3 months"
    if fig.get("raised") is not None and fig.get("cut") is not None:
        text += f". In the last 30 days, {fig['raised']:.0f} raised it and {fig['cut']:.0f} cut it"
    return check(name, change > -0.02, text)


def growth_ahead(fig: dict) -> dict:
    name, now, ahead = "Expected growth", fig.get("year_eps"), fig.get("next_eps")
    if not now or not ahead or now < 0:
        return check(name, None, "No forecast for next year")
    change = ahead / now - 1
    if change > MAX_FORECAST:
        return check(name, None, f"Yahoo shows +{pct(change)} profit next year, which is too high to rely on")
    return check(name, change > 0,
                 f"Analysts expect profit to {'grow' if change > 0 else 'fall'} {pct(change)} next year")


def target(fig: dict, price: float | None) -> dict:
    name, target = "Analysts' price target", fig.get("target")
    if not target or not price:
        return check(name, None, "Not known")
    gap, who = target / price - 1, f" ({fig['analysts']:.0f} analysts)" if fig.get("analysts") else ""
    return check(name, gap > 0,
                 f"Average ₹{target:,.0f}, {pct(gap)} {'above' if gap > 0 else 'below'} the price{who}")


def debt(fig: dict) -> dict:
    v = fig.get("debt")
    if v is None:
        return check("Debt", None, "Not known")
    return check("Debt", v <= MAX_DEBT, f"{v:.1f} times the owners' money (caution above {MAX_DEBT})")


def cash(fig: dict) -> dict:
    v = fig.get("cash")
    if v is None:
        return check("Cash from the business", None, "Not known")
    return check("Cash from the business", v > 0,
                 f"{unit(fig.get('currency'))}{abs(v) / 1e7:,.0f} crore "
                 f"{'came in' if v > 0 else 'went out'} over the last year")


# ------------------------------------------------------------------ the company's own quarterly report
def _earlier(rows: list[dict], days: int) -> dict | None:
    """The report of the quarter that ended about `days` before the newest one."""
    return next((q for q in rows[1:] if abs((rows[0]["end"] - q["end"]).days - days) <= 15), None)


def report_growth(last: dict | None, fig: dict) -> dict | None:
    """Profit in the quarterly report behind the last results, against the same quarter a year earlier.

    Yahoo's results list sometimes compares a company's own accounts with its group accounts, which can turn a loss
    into growth. The report is the group's, for both quarters: {"end", "now", "before", "growth", "unit"}.
    A report in dollars is left out: Yahoo rounds its profit per share, and the exchange rate changes the growth.
    """
    if fig.get("quarters_currency", "INR") != "INR":
        return None
    rows = fig.get("quarters") or []
    if not last or not rows or not 0 < (last["date"] - rows[0]["end"]).days <= 100:
        return None                                            # the report of these results has not reached Yahoo
    now = rows[0]
    ago = _earlier(rows, 365)
    for unit in ("eps", "profit"):
        if ago and now[unit] is not None and ago[unit]:
            return {"end": now["end"], "now": now[unit], "before": ago[unit], "unit": unit,
                    "growth": (now[unit] - ago[unit]) / abs(ago[unit])}
    return None


def report(found: dict | None) -> dict:
    name = "Quarterly report"
    if not found:
        return check(name, None, "No matching report to confirm the profit growth. Check it on Screener")
    money = crore if found["unit"] == "profit" else lambda v: f"{'−' if v < 0 else ''}₹{abs(v):,.2f} a share"
    return check(name, found["growth"] > 0,
                 f"The report for {found['end']:%b %Y} shows a {'profit' if found['now'] >= 0 else 'loss'} of "
                 f"{money(abs(found['now']))}, against a {'profit' if found['before'] >= 0 else 'loss'} of "
                 f"{money(abs(found['before']))} a year ago")


def ebitda(fig: dict) -> dict:
    """Profit before interest, tax and depreciation. Yahoo has no figure for the year-ago quarter of most companies."""
    name, rows = "EBITDA", fig.get("quarters") or []
    now = rows[0].get("ebitda") if rows else None
    if now is None:
        return check(name, None, "Yahoo has no figure for the last quarter")
    text = f"{crore(now, unit(fig.get('quarters_currency')))} in the quarter to {rows[0]['end']:%b %Y}"
    if now > 0 and rows[0]["sales"]:
        text += f", {pct(now / rows[0]['sales'])} of sales"
    before = (_earlier(rows, 365) or {}).get("ebitda")
    if not before:
        return check(name, None if now > 0 else False, f"{text}. Yahoo has no figure for a year ago")
    way = "up" if now > before else "down"
    return check(name, now > before and now > 0, f"{text}, {way} {pct((now - before) / before)} on a year ago"
                 if before > 0 else f"{text}, {way} from a loss a year ago")


# ------------------------------------------------------------------ what analysts expect of the coming quarters
def _by(analysts: float | None) -> str:
    return f" ({analysts:.0f} analyst{'' if analysts == 1 else 's'})" if analysts else ""


def coming(fig: dict) -> list[dict]:
    """The forecasts for the next two results. "same" is False when their year-ago sales are not the company's own:
    some forecasts are for the company without its group, or leave out taxes that the report counts as sales."""
    rows, out, rupees = fig.get("quarters") or [], [], fig.get("quarters_currency", "INR") == "INR"
    for key, name, days in (("quarter", "Next results", 274), ("quarter_after", "The results after that", 183)):
        q = fig.get(key)
        if not q or (q["eps"] is None and q.get("sales_avg") is None):
            continue
        ago, own = q.get("sales_ago"), (_earlier(rows, days) or {}).get("sales") if rows else None
        same = not ago or not own or not rupees or abs(ago / own - 1) <= OTHER_ACCOUNTS
        out.append({**q, "name": name, "same": same})
    return out


def _expected(q: dict | None) -> tuple[list[float], str]:
    """([profit change, sales change] as far as known, the same in words)."""
    if not q:
        return [], ""
    out, words = [], []
    if q["eps"] is not None and (q["eps_ago"] or 0) > 0 and (v := q["eps"] / q["eps_ago"] - 1) <= MAX_QUARTER:
        out.append(v)
        words.append(("a loss" if q["eps"] < 0 else f"profit to {_change(v)}") + _by(q["eps_analysts"]))
    if q["same"] and q["sales"] is not None and q["sales_analysts"] and abs(q["sales"]) <= MAX_QUARTER:
        out.append(q["sales"])
        words.append(f"sales to {_change(q['sales'])}" + _by(q["sales_analysts"]))
    return out, " and ".join(words)


def next_quarter(fig: dict) -> dict:
    name = "Coming quarters"
    found = {q["name"]: q for q in coming(fig)}
    first = found.get("Next results")
    (now, text), (_, after) = _expected(first), _expected(found.get("The results after that"))
    other = "" if not first or first["same"] else (". Their sales forecast is not compared, because it counts sales "
                                                   "differently from the company's report")
    if not now:
        return check(name, None, "No usable forecast for the next results" + other)
    return check(name, min(now) > 0, f"In the next results, analysts expect {text} on a year ago"
                 + (f". For the quarter after: {after}" if after else "") + other)


def industry(name: str | None, strong: set[str]) -> dict:
    """`strong` is the better half by 6-month gains. Tested as a buying rule and left out: see short_rules."""
    if not name or not strong:
        return check("Industry strength", None, "Not known")
    return check("Industry strength", name in strong, f"{name} is in the {'stronger' if name in strong else 'weaker'} "
                                                      "half of industries over the last 6 months")


# ------------------------------------------------------------------ what insiders reported to the exchanges
def insider_trades(fig: dict, day: dt.date) -> list[dict]:
    """Purchases and sales by promoters, directors and staff in the last six months. Funds and trusts are left out."""
    return [t for t in fig.get("insider_trades") or [] if 0 <= (day - t["date"]).days <= INSIDER_DAYS
            and t["kind"] in ("Sale", "Purchase", "Acquisition") and not NOT_PEOPLE.search(t["who"])
            and not t["position"].startswith("Institution")]


def insiders(fig: dict, day: dt.date, price: float | None) -> dict:
    name, rows = "Insider trades", insider_trades(fig, day)
    if not rows:
        return check(name, None, "Yahoo shows none by promoters or directors in the last 6 months")
    sold = sum(t["shares"] for t in rows if t["kind"] == "Sale")
    got = sum(t["shares"] for t in rows if t["kind"] != "Sale")
    size = (lambda n: crore(n * price)) if price else (lambda n: f"{n:,.0f} shares")
    text = f"In the last 6 months insiders sold {size(sold)} and bought or received {size(got)}"
    part = (sold - got) / fig["shares"] if fig.get("shares") else None
    if part is None:
        return check(name, None if sold > got else True, text)
    if sold > got:
        text += f", {'more' if part > INSIDER_PART else 'less'} than {INSIDER_PART * 100:.1f}% of the company"
    return check(name, part <= INSIDER_PART, text)

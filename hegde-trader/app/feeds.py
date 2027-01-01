"""Exchange filings and newspaper headlines about the NIFTY 100, from feeds published for news readers.

NSE's terms forbid collecting its web pages automatically, so only its public RSS feed is read. That feed holds
the latest day only, and newspapers keep a few days to weeks, so both lists grow while the app runs. Nothing here
opens an article or a PDF: the page only links to them.
"""
from __future__ import annotations

import datetime as dt
import re
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from html import unescape
from urllib.parse import urlsplit

from shared.india_constants import IST

FILINGS = "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml"
BOARD = "https://nsearchives.nseindia.com/content/RSS/Board_Meetings.xml"
ACTIONS = "https://nsearchives.nseindia.com/content/RSS/Corporate_action.xml"
HOLDERS = "https://nsearchives.nseindia.com/content/RSS/Sast_Regulation29.xml"          # large holders
PLEDGES = "https://nsearchives.nseindia.com/content/RSS/Sast_Regulation31.xml"
OWNERS = "https://nsearchives.nseindia.com/content/RSS/Shareholding_Pattern.xml"
FILED, TALK, MEETING, PLEDGE, DEAL = "filed", "talk", "meeting", "pledge", "deal"       # kinds of filing
NEWS = {
    "CNBC-TV18": ("https://www.cnbctv18.com/commonfeeds/v1/cne/rss/earnings.xml",
                  "https://www.cnbctv18.com/commonfeeds/v1/cne/rss/market.xml"),
    "Economic Times": ("https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms",),
    "Mint": ("https://www.livemint.com/rss/companies", "https://www.livemint.com/rss/markets"),
    "BusinessLine": ("https://www.thehindubusinessline.com/companies/feeder/default.rss",
                     "https://www.thehindubusinessline.com/markets/stock-markets/feeder/default.rss"),
}
LINK_HOSTS = ("nseindia.com", "nseindia.in", "cnbctv18.com", "indiatimes.com", "livemint.com",
              "thehindubusinessline.com", "yahoo.com")
MAX_BYTES = 5_000_000
AGENT = "LiveSignalsFeedReader/1.0"

# Filings every company makes all the time, which say nothing about how the business is doing.
ROUTINE = re.compile(r"trading window|newspaper|declaration of nav|record date|redemption|payment of int|esop|esps|"
                     r"loss of|duplicate|allotment|postal ballot|investor complaint|certificate|shareholders meeting|"
                     r"book closure|annual disclosure|rta\b", re.I)
SERIOUS = re.compile(r"auditor.{0,80}\bresign|\bresign.{0,80}auditor|\bdefault(s|ed)?\b.{0,60}(payment|interest|"
                     r"principal|loan|repay)|insolvency|\bfraud|\bdowngrad|forensic audit", re.I)
NOT_SERIOUS = re.compile(r"\b(no|not|without any|nil)\b.{0,20}\b(default|fraud)|confirmation of", re.I)
TALKS = re.compile(r"investors?'? meet|con\.? ?call|conference call|earnings call|transcript|"
                   r"investors?'? presentation|analysts?'? meet", re.I)
PLANS = re.compile(r"\bQ[1-4]\b|results?\b|earnings|guidance|outlook|\bexpects?\b|\bsees\b|\btargets?\b|\baims?\b|"
                   r"\bplans?\b|\borders?\b|contract|capex|expan|margin|growth|\bprofit|revenue|capacity|launch|"
                   r"joint venture|\bJV\b|\bMoU\b|\bacqui|\bstake\b|\braises?\b", re.I)
# Large sales and purchases of shares, once they are reported.
DEALS = re.compile(r"\b(block|bulk) deals?\b|\boffer for sale\b|\bOFS\b|\boffload|\bstake sale\b|\b(sells?|sold|buys?|"
                   r"bought|trims?|cuts?|exits?|picks? up|hikes?|raises?|acquires?)\b.{0,60}\b(stake|shares worth)\b|"
                   r"\bstake\b.{0,40}\b(sold|bought|acquired)\b", re.I)

# How newspapers write the company, where the first words of its official name would miss or mislead.
_NAMES = {
    "ADANIENSOL": "Adani Energy", "ADANIGREEN": "Adani Green", "ADANIPORTS": "Adani Ports", "AMBUJACEM": "Ambuja",
    "APOLLOHOSP": "Apollo Hospitals?", "BAJAJHLDNG": "Bajaj Holdings", "BEL": "BEL|Bharat Electronics",
    "BHARTIARTL": "Airtel", "BPCL": "BPCL|Bharat Petroleum", "BRITANNIA": "Britannia",
    "BSE": "BSE (?:shares?|stock|Q[1-4]|Ltd|Limited)", "CGPOWER": "CG Power", "CHOLAFIN": "Cholamandalam|Chola Finance",
    "CUMMINSIND": "Cummins", "DIVISLAB": "Divi[’']?s", "DMART": "D-?Mart|Avenue Supermarts",
    "DRREDDY": "Dr\\.? ?Reddy",
    "EICHERMOT": "Eicher", "ENRIN": "Siemens Energy", "ETERNAL": "Eternal|Zomato|Blinkit", "GAIL": "GAIL",
    "GODREJCP": "Godrej Consumer", "GRASIM": "Grasim", "HAL": "HAL|Hindustan Aeronautics", "HCLTECH": "HCL ?Tech",
    "HDFCAMC": "HDFC AMC", "HDFCLIFE": "HDFC Life", "HINDALCO": "Hindalco", "HINDUNILVR": "HUL|Hindustan Unilever",
    "HYUNDAI": "Hyundai", "INDIGO": "IndiGo|InterGlobe", "IOC": "IOCL?|Indian Oil", "IRFC": "IRFC",
    "ITC": "ITC(?! Hotels)", "JIOFIN": "Jio Financial", "KOTAKBANK": "Kotak(?: Mahindra)? Bank",
    "LT": "L&T(?! (?:Finance|Tech))|Larsen", "LTM": "LTIMindtree|LTM",
    "M&M": "M&M(?! Fin)|Mahindra (?:&|and) Mahindra(?! Fin)", "MARUTI": "Maruti", "MAXHEALTH": "Max Health(?:care)?",
    "MAZDOCK": "Mazagon Dock", "MOTHERSON": "Motherson", "NESTLEIND": "Nestl[eé]", "ONGC": "ONGC",
    "PFC": "PFC|Power Finance", "PIDILITIND": "Pidilite", "PNB": "PNB(?! Housing)|Punjab National Bank",
    "POLYCAB": "Polycab", "POWERGRID": "Power ?Grid", "POWERINDIA": "Hitachi Energy",
    "RELIANCE": "Reliance Industries|RIL", "SBILIFE": "SBI Life",
    "SBIN": "SBI(?! (?:Life|Card|Fund|MF|Mutual))|State Bank of India", "SIEMENS": "Siemens(?! Energy)",
    "SOLARINDS": "Solar Industries", "SUNPHARMA": "Sun Pharma", "TATACONSUM": "Tata Consumer",
    "TATAPOWER": "Tata Power", "TCS": "TCS|Tata Consultancy", "TITAN": "Titan",
    "TMCV": "Tata Motors(?! (?:Passenger|PV))", "TMPV": "Tata Motors (?:Passenger|PV)|JLR",
    "TORNTPHARM": "Torrent Pharma",
    "TVSMOTOR": "TVS Motor", "ULTRACEMCO": "UltraTech", "VAML": "Vedanta Aluminium",
    "VEDL": "Vedanta(?! (?:Aluminium|Iron|Power|Oil|Steel))", "ZYDUSLIFE": "Zydus"}


class FeedError(RuntimeError):
    """A feed could not be read. Shown on screen as it is."""


def _get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": AGENT})
    try:
        with urllib.request.urlopen(request, timeout=15) as reply:       # noqa: S310 - fixed https addresses above
            return reply.read(MAX_BYTES + 1)
    except OSError as e:
        raise FeedError(f"{urlsplit(url).hostname} did not answer: {type(e).__name__}") from e


def safe_link(url: str | None) -> str | None:
    """Only https links to the publishers themselves reach the page."""
    parts = urlsplit((url or "").strip())
    host = parts.hostname or ""
    return parts.geturl() if parts.scheme == "https" and any(
        host == h or host.endswith("." + h) for h in LINK_HOSTS) else None


def _time(text: str) -> dt.datetime | None:
    for form in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return dt.datetime.strptime(text, form).replace(tzinfo=IST)
        except ValueError:
            pass
    try:
        t = parsedate_to_datetime(text)
    except (ValueError, TypeError):
        return None
    return (t if t.tzinfo else t.replace(tzinfo=IST)).astimezone(IST)


def read(url: str, get=_get) -> list[dict]:
    """[{"title", "text", "link", "time"}] from one RSS feed. Items without a usable link or time are left out."""
    data = get(url)
    host = urlsplit(url).hostname
    if len(data) > MAX_BYTES or b"<!DOCTYPE" in data[:2000] or b"<!ENTITY" in data:
        raise FeedError(f"{host} sent something that is not a news feed")
    data = data.strip()
    try:
        feed = ET.fromstring(data)
    except ET.ParseError:
        # NSE's file can be caught while it is being written. Its complete items are good; the rest come next time.
        try:
            feed = ET.fromstring(data[:data.rfind(b"</item>") + len(b"</item>")] + b"</channel></rss>")
        except ET.ParseError as e:
            raise FeedError(f"{host} sent something that is not a news feed") from e
    out = []
    for i in feed.iter("item"):
        title, text, link, when = (" ".join(unescape(i.findtext(k) or "").split()) for k in
                                   ("title", "description", "link", "pubDate"))
        if (link := safe_link(link)) and (when := _time(when)) and title:
            out.append({"title": title, "text": text, "link": link, "time": when})
    return out


def _plain(name: str) -> str:
    return " ".join(w for w in re.sub(r"[^a-z0-9&]+", " ", name.lower().replace("'", "")).split()
                    if w not in ("limited", "ltd", "the", "company", "co"))


def _names(stocks: dict) -> dict[str, str]:
    return {_plain(name): s for s, (name, _) in stocks.items()}


def filings(stocks: dict, get=_get) -> dict[str, list[dict]]:
    """{symbol: today's filings that say something, newest first}, matched by company name or file name."""
    names = _names(stocks)
    out: dict[str, list[dict]] = {}
    for item in read(FILINGS, get):
        symbol = names.get(_plain(item["title"])) or next(
            (s for s in (item["link"].rsplit("/", 1)[-1].split("_")[0],) if s in stocks), None)
        text, _, subject = item["text"].partition("|SUBJECT:")
        subject = subject.strip()
        about = re.sub(r"^.*?has informed the exchange\s*(about|regarding|that)?\s*", "", text, flags=re.I)
        about = about.strip(" .'\"")
        whole = f"{subject} {about}"
        serious = bool(SERIOUS.search(whole)) and not NOT_SERIOUS.search(whole)
        repeated = item["link"].endswith(".xml")                # the same filing also comes as a PDF
        if not symbol or repeated or (ROUTINE.search(whole) and not serious):
            continue
        vague = subject.lower() in ("", "updates", "general updates") and about
        out.setdefault(symbol, []).append({
            "title": about if vague else subject, "text": "" if vague or about.lower() == subject.lower() else about,
            "link": item["link"], "time": item["time"], "source": "NSE", "serious": serious,
            "kind": TALK if TALKS.search(whole) else FILED, "day": None})
    return out


def _date(text: str) -> dt.date | None:
    found = re.search(r"\d{1,2}-[A-Za-z]{3}-\d{4}", text)
    try:
        return dt.datetime.strptime(found[0], "%d-%b-%Y").date() if found else None
    except ValueError:
        return None


def _after(text: str, label: str) -> str:
    """The value behind `label:` in NSE's "A:1 |B:2" descriptions."""
    found = re.search(rf"{re.escape(label)}\s*:\s*([^|]*)", text, re.I)
    return found[1].strip(" .-") if found else ""


def _notice(url: str, item: dict) -> tuple[str, str, dt.date | None] | None:
    """(kind, title, day it is about) of one item from the smaller NSE feeds, or None to leave it out."""
    text = item["text"]
    if url == BOARD:
        day = _date(_after(text, "Meeting Date"))
        purpose = text.split("|")[0].strip()
        return (MEETING, f"Board meets on {day.day} {day:%b %Y}: {purpose}", day) if day and purpose else None
    if url == ACTIONS:
        day, purpose = _date(item["title"].rpartition("Ex-Date")[2]), _after(text, "PURPOSE")
        known = day and purpose
        purpose = re.sub(r"\b(rs|re)\b", lambda m: m[0].capitalize(), purpose.capitalize())
        return (FILED, f"{purpose}. You must own it before {day.day} {day:%b %Y}", day) if known else None
    if url == OWNERS:
        day, part = _date(_after(text, "AS ON DATE")), _after(text, "PR_AND_PRGRP")
        return (FILED, f"Promoters held {part}% on {day.day} {day:%b %Y}", day) if day and part else None
    who = _after(text, "PAC)" if url == HOLDERS else "WITH HIM") or "not named"
    return (PLEDGE, f"Promoter pledge or release reported: {who}", None) if url == PLEDGES else \
        (DEAL, f"Large shareholder deal reported: {who}", None)


def notices(stocks: dict, get=_get) -> tuple[dict[str, list[dict]], list[str]]:
    """({symbol: board meetings, dividends and splits, large deals, pledges, promoter holding}, what went wrong)."""
    names, out, errors = _names(stocks), {}, []
    for url in (BOARD, ACTIONS, HOLDERS, PLEDGES, OWNERS):
        try:
            items = read(url, get)
        except FeedError as e:
            errors.append(str(e))
            continue
        for item in items:
            symbol = names.get(_plain(item["title"].split(" - Ex-Date")[0]))
            found = _notice(url, item) if symbol else None
            if found and not (url == BOARD and item["link"].endswith(".xml")):                 # also comes as a PDF
                out.setdefault(symbol, []).append({
                    "kind": found[0], "title": found[1], "day": found[2], "text": "", "link": item["link"],
                    "time": item["time"], "source": "NSE", "serious": False})
    return out, errors


def name_patterns(stocks: dict) -> dict[str, re.Pattern]:
    return {s: re.compile(rf"(?<!\w)(?:{_NAMES.get(s) or re.escape(name)})(?!\w)") for s, (name, _) in stocks.items()}


def headlines(stocks: dict, get=_get) -> tuple[dict[str, list[dict]], list[str]]:
    """({symbol: headlines that name the company}, what went wrong). One silent paper does not hide the rest."""
    patterns, out, errors = name_patterns(stocks), {}, []
    for source, urls in NEWS.items():
        for url in urls:
            try:
                items = read(url, get)
            except FeedError as e:
                errors.append(str(e))
                continue
            for item in items:
                for s, pattern in patterns.items():
                    if pattern.search(item["title"]):
                        out.setdefault(s, []).append({"title": item["title"], "link": item["link"], "source": source,
                                                      "time": item["time"], "plans": bool(PLANS.search(item["title"]))})
    return out, errors

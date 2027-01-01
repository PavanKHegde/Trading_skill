"""The feed reader: what it takes from exchange filings and headlines, and what it refuses."""
import pytest

from app import feeds
from app.nifty100 import STOCKS
from tests.app_helpers import Feeds, item

PDF = "https://nsearchives.nseindia.com/corporate/{}_31122026.pdf"
WHEN = "31-Dec-2026 18:20:05"


def filed(*items) -> dict:
    got = Feeds()
    got.items[feeds.FILINGS] = list(items)
    return feeds.filings(STOCKS, got)


def filing(company: str, about: str, subject: str = "Updates", link: str = PDF.format("X")) -> str:
    return item(company, link, WHEN, f"{company} has informed the Exchange about {about}|SUBJECT: {subject}")


def test_a_filing_is_matched_by_company_or_file_name():
    out = filed(filing("Tata Consultancy Services Limited", "a new order", "Bagging/Receiving of orders/contracts"),
                filing("Some New Name", "a new plant", "Press Release", PDF.format("INFY")),
                filing("Unknown Traders Limited", "a new order"))
    assert set(out) == {"TCS", "INFY"}
    found = out["TCS"][0]
    assert (found["title"], found["text"]) == ("Bagging/Receiving of orders/contracts", "a new order")
    assert found["source"] == "NSE" and found["time"].isoformat() == "2026-12-31T18:20:05+05:30"


def test_an_empty_subject_gives_way_to_the_text_and_routine_filings_are_left_out():
    out = filed(filing("Infosys Limited", "expansion of its campus", "General Updates"),
                filing("Infosys Limited", "Copy of Newspaper Publication", "Updates"),
                filing("Infosys Limited", "Closure of Trading Window", "Trading Window"),
                filing("Infosys Limited", "a new order", link=PDF.format("X").replace(".pdf", ".xml")))
    assert [(f["title"], f["text"]) for f in out["INFY"]] == [("expansion of its campus", "")]


@pytest.mark.parametrize("text, serious", [
    ("Resignation of Statutory Auditors", True), ("default in payment of interest on loans", True),
    ("ICRA has downgraded the rating", True), ("initiation of forensic audit", True),
    ("a fraud at one of its branches", True), ("Resignation of Company Secretary", False),
    ("confirmation of no default in payment of interest", False), ("a new order", False)])
def test_serious_filings_are_marked(text, serious):
    found = filed(filing("Infosys Limited", text)).get("INFY", [])
    assert any(f["serious"] for f in found) is serious


def test_talks_with_investors_are_told_apart():
    text = "Schedule of meet|SUBJECT: Analysts/Institutional Investor Meet/Con. Call Updates"
    out = filed(item("Infosys Limited", PDF.format("X"), WHEN, text), filing("Infosys Limited", "a new order"))
    assert [f["kind"] for f in out["INFY"]] == [feeds.TALK, feeds.FILED]


def test_the_smaller_nse_feeds():
    got = Feeds()
    page = "https://www.nseindia.com/companies-listing/corporate-filings-actions"
    got.items = {
        feeds.BOARD: [item("Infosys Limited", PDF.format("X"), WHEN, "Financial Results |Meeting Date: 14-Jan-2027"),
                      item("Infosys Limited", PDF.format("X").replace("pdf", "xml"), WHEN,
                           "Board Meeting Intimation |Meeting Date: 14-Jan-2027"),
                      item("Infosys Limited", PDF.format("X"), WHEN, "Financial Results |Meeting Date: soon")],
        feeds.ACTIONS: [item("ITC Limited - Ex-Date: 08-Jan-2027", page, WHEN,
                             "SERIES:EQ |PURPOSE:INTERIM DIVIDEND - RS 2 PER SHARE |FACE VALUE:1"),
                        item("Unknown Limited - Ex-Date: 08-Jan-2027", page, WHEN, "PURPOSE:BONUS 1:1")],
        feeds.HOLDERS: [item("TITAN COMPANY LIMITED", PDF.format("X"), "28-Dec-2026 17:22",
                             "NAME(S)OF THE ACQUIRER AND ITS(PAC) : A Investor")],
        feeds.PLEDGES: feeds.FeedError("nsearchives.nseindia.com did not answer"),
        feeds.OWNERS: [item("Bosch Limited", PDF.format("X"), WHEN, "AS ON DATE : 24-Dec-2026 | PR_AND_PRGRP: 70.54")]}
    out, errors = feeds.notices(STOCKS, got)
    assert {s: [(f["kind"], f["title"]) for f in v] for s, v in out.items()} == {
        "INFY": [(feeds.MEETING, "Board meets on 14 Jan 2027: Financial Results")],
        "ITC": [(feeds.FILED, "Interim dividend - Rs 2 per share. You must own it before 8 Jan 2027")],
        "TITAN": [(feeds.DEAL, "Large shareholder deal reported: A Investor")],
        "BOSCHLTD": [(feeds.FILED, "Promoters held 70.54% on 24 Dec 2026")]}
    assert errors == ["nsearchives.nseindia.com did not answer"] and out["TITAN"][0]["time"].minute == 22


@pytest.mark.parametrize("title, deal", [
    ("Block deal: 2% of Titan changes hands", True), ("Promoter to sell 1.5% stake in ITC", True),
    ("LIC raises stake in Infosys", True), ("Government launches offer for sale in IOC", True),
    ("ITC sells more hotels rooms", False), ("Infosys wins a large deal", False), ("Titan expects growth", False)])
def test_large_share_deals_are_told_apart(title, deal):
    assert bool(feeds.DEALS.search(title)) is deal


def test_only_the_publishers_own_https_links_are_kept():
    good = "https://www.livemint.com/companies/x.html"
    assert feeds.safe_link(good) == good
    for bad in ("http://www.livemint.com/x", "javascript:alert(1)", "https://livemint.com.evil.example/x",
                "https://evil.example/?livemint.com", "https://evillivemint.com/x", "", None):
        assert feeds.safe_link(bad) is None
    assert filed(filing("Infosys Limited", "a new order", link="https://evil.example/a.pdf")) == {}


def test_a_feed_that_is_not_a_feed_is_refused():
    for data in (b"<html>busy</p>", b"", b"<rss><channel><item><title>cut",
                 b'<!DOCTYPE x [<!ENTITY a "b">]><rss/>', b"x" * (feeds.MAX_BYTES + 1)):
        with pytest.raises(feeds.FeedError, match="not a news feed"):
            feeds.read(feeds.FILINGS, lambda url, data=data: data)


def test_a_file_caught_while_it_is_written_gives_its_complete_items():
    whole = Feeds()
    whole.items[feeds.FILINGS] = [filing("Infosys Limited", "a new order"), filing("Infosys Limited", "a new plant")]
    data = whole(feeds.FILINGS)
    for cut in (data.rfind(b"</item>") + 3, data.rfind(b"new plant")):
        assert [f["title"] for f in feeds.filings(STOCKS, lambda url, cut=cut: data[:cut])["INFY"]] == ["a new order"]


def test_headlines_name_the_company_and_one_silent_paper_does_not_hide_the_rest():
    url = "https://www.livemint.com/{}.html"
    when = "Thu, 31 Dec 2026 10:00:00 GMT"
    got = Feeds()
    got.items[feeds.NEWS["Mint"][0]] = [
        item("TCS sees double-digit growth next year", url.format(1), when),
        item("Vedanta Aluminium shares jump", url.format(2), when),
        item("SBI Life &amp; its new chief", url.format(3), when),
        item("Titanic opens again", url.format(4), when), item("TCS office reopens", url.format(5), "not a date")]
    got.items[feeds.NEWS["Economic Times"][0]] = feeds.FeedError("economictimes.indiatimes.com did not answer")
    out, errors = feeds.headlines(STOCKS, got)
    assert set(out) == {"TCS", "VAML", "SBILIFE"} and errors == ["economictimes.indiatimes.com did not answer"]
    assert out["TCS"][0]["plans"] is True and out["SBILIFE"][0]["plans"] is False
    assert out["SBILIFE"][0]["title"] == "SBI Life & its new chief"
    assert out["TCS"][0]["source"] == "Mint" and out["TCS"][0]["time"].strftime("%H:%M") == "15:30"


def test_every_stock_has_a_name_to_look_for():
    patterns = feeds.name_patterns(STOCKS)
    assert set(patterns) == set(STOCKS) and set(feeds._NAMES) <= set(STOCKS)
    assert patterns["SBIN"].search("SBI cuts rates") and not patterns["SBIN"].search("SBI Card profit rises")


def test_a_site_that_does_not_answer_is_named(monkeypatch):
    def down(*a, **k):
        raise TimeoutError
    monkeypatch.setattr(feeds.urllib.request, "urlopen", down)
    with pytest.raises(feeds.FeedError, match="nsearchives.nseindia.com did not answer"):
        feeds.read(feeds.FILINGS)

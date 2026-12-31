import datetime as dt

import pytest

from shared import tickets
from shared.brokers import capabilities
from shared.brokers.base import ApprovedTicket, GateError, Order
from shared.brokers.paper_broker import PaperBroker
from tests.conftest import FIXED_TODAY


def ticket_for(order: dict, today=FIXED_TODAY, reply="yes") -> ApprovedTicket:
    o = Order.from_dict(order)
    return ApprovedTicket(o, o.key(), today.isoformat(), reply, "now")


# ------------------------------------------------------------------ approved ticket gate
def test_ticket_verify_gates(good_order):
    t = ticket_for(good_order)
    t.verify(FIXED_TODAY)
    with pytest.raises(GateError, match="not from today"):
        t.verify(FIXED_TODAY + dt.timedelta(days=1))
    tampered = ApprovedTicket(Order.from_dict({**good_order, "qty": 41}), t.risk_fingerprint,
                              t.risk_verdict_date, "yes", "now")
    with pytest.raises(GateError, match="changed after"):
        tampered.verify(FIXED_TODAY)
    with pytest.raises(GateError, match="no human approval"):
        ApprovedTicket(t.order, t.risk_fingerprint, t.risk_verdict_date, "  ", "now").verify(FIXED_TODAY)


# ------------------------------------------------------------------ paper broker
def test_paper_buy_then_sell(tmp_home, good_order):
    pb = PaperBroker(starting_cash=500000)
    r = pb.place_order(ticket_for(good_order), ltp=2440.0, mcap_cr=1_650_000, today=FIXED_TODAY)
    assert r.status == "filled"
    assert r.fill_price == pytest.approx(min(2450.0, 2440.0 * 1.0005))
    led = pb.load()
    assert led["positions"]["RELIANCE"]["qty"] == 40
    assert led["cash"] == pytest.approx(500000 - r.fill_price * 40 - r.charges)
    sell = {"symbol": "RELIANCE", "side": "SELL", "qty": 40, "order_type": "MARKET", "product": "CNC"}
    r2 = pb.place_order(ticket_for(sell), ltp=2500.0, mcap_cr=1_650_000, today=FIXED_TODAY)
    assert r2.status == "filled" and "RELIANCE" not in pb.load()["positions"]
    assert pb.realized_pnl_since(FIXED_TODAY) == pytest.approx(pb.load()["realized"][0]["net_pnl"])


def test_paper_limit_rests_and_midcap_slippage(good_order):
    pb = PaperBroker()
    assert pb.place_order(ticket_for(good_order), ltp=2500.0, today=FIXED_TODAY).status == "open"
    mkt = {**good_order, "order_type": "MARKET", "price": None}
    r = pb.place_order(ticket_for(mkt), ltp=100.0, mcap_cr=3000, today=FIXED_TODAY)
    assert r.fill_price == pytest.approx(100.15)                 # 0.15% mid/small-cap slippage


def test_paper_refuses_short_and_unverified(good_order):
    pb = PaperBroker()
    sell = {"symbol": "TCS", "side": "SELL", "qty": 1, "order_type": "MARKET"}
    assert pb.place_order(ticket_for(sell), ltp=4000.0, today=FIXED_TODAY).status == "rejected"
    with pytest.raises(GateError):
        pb.place_order(ticket_for(good_order), ltp=None, today=FIXED_TODAY)


# ------------------------------------------------------------------ capabilities
def test_capabilities_classification():
    tools = ["mcp__groww__get_holdings", "mcp__groww__get_ltp", "mcp__groww__place_order",
             "mcp__groww__cancel_order", "mcp__kite__get_historical_data", "mcp__kite__place_gtt_order",
             "mcp__groww__exit_all_positions", "mcp__screener__get_company_financials"]
    c = capabilities.classify(tools)
    assert c["mode_hint"] == "mcp_orders"
    assert "mcp__groww__place_order" in c["tools"]["place_order"]
    assert "mcp__groww__exit_all_positions" in c["dangerous_tools_never_call"]
    assert "mcp__kite__place_gtt_order" in c["tools"]["gtt"]
    assert c["servers"] == ["groww", "kite", "screener"]
    ro = capabilities.classify(["mcp__groww__get_holdings"])
    assert ro["mode_hint"] == "read_only" and "ticket only" in ro["execution_path"]


def test_capabilities_nse_tools():
    c = capabilities.classify(["mcp__nse-bhavcopy__get_stock_history", "mcp__nse-bhavcopy__force_gc",
                               "mcp__cm-market__cm_get_stock_quote"])
    assert c["tools"]["candles"] == ["mcp__nse-bhavcopy__get_stock_history"]
    assert c["dangerous_tools_never_call"] == ["mcp__nse-bhavcopy__force_gc"]
    assert c["mode_hint"] == "read_only"


def test_capabilities_hosted_groww_has_no_order_tools():
    names = ["get_equity_portfolio_holdings", "get_my_trading_positions_today", "get_available_margin_details",
             "get_order_details", "calculate_equity_margin", "fetch_historical_candle_data", "get_ltp"]
    c = capabilities.classify([f"mcp__groww__{n}" for n in names])
    assert not (c["tools"]["place_order"] or c["tools"]["modify_order"] or c["tools"]["cancel_order"])
    assert c["mode_hint"] == "read_only" and c["tools"]["orders_read"] == ["mcp__groww__get_order_details"]
    assert c["tools"]["holdings"] and c["tools"]["positions"] and c["tools"]["funds"]


# ------------------------------------------------------------------ tickets + approval
@pytest.mark.parametrize("reply,ok", [
    ("yes", True), ("Yes, place it", True), ("yes RELIANCE", True), ("yes #1", True), ("y", True),
    ("yes 40", True), ("sure", False), ("ok", False), ("yes to all", False), ("yes both", False),
    ("yes INFY", False), ("yes #2", False), ("yes but smaller", False), ("", False), ("no", False),
    ("yes if it dips", False),
])
def test_explicit_yes(reply, ok, good_order):
    assert tickets.is_explicit_yes(reply, good_order, 1)[0] is ok


def _verdict_doc(orders_verdicts, date=FIXED_TODAY):
    return {"date": date.isoformat(), "verdicts": orders_verdicts}


def test_ticket_flow(good_order):
    o = Order.from_dict(good_order)
    doc = _verdict_doc([{"index": 1, "order": o.__dict__, "fingerprint": o.key(), "verdict": "PASS",
                         "reasons": [], "warnings": [], "metrics": {}},
                        {"index": 2, "order": o.__dict__, "fingerprint": "x", "verdict": "BLOCK",
                         "reasons": ["cash"], "warnings": [], "metrics": {}}])
    st = tickets.build(doc, "paper", FIXED_TODAY)
    assert [t["status"] for t in st["tickets"]] == ["READY", "BLOCKED"]
    assert "ORDER 1 of 2" in tickets.render(st["tickets"][0], 2)
    with pytest.raises(GateError, match="BLOCKED"):
        tickets.approve(2, "yes", FIXED_TODAY)
    with pytest.raises(GateError, match="Not recorded"):
        tickets.approve(1, "yes to all", FIXED_TODAY)
    with pytest.raises(GateError, match="not APPROVED"):
        tickets.approved_ticket(1, FIXED_TODAY)
    tickets.approve(1, "yes", FIXED_TODAY)
    at = tickets.approved_ticket(1, FIXED_TODAY)
    assert at.approval_reply == "yes"
    tickets.record_result(1, "placed", "GW1")
    assert o.key() in tickets.placed_today()


def test_stale_pass_is_not_ready(good_order):
    o = Order.from_dict(good_order)
    doc = _verdict_doc([{"index": 1, "order": o.__dict__, "fingerprint": o.key(), "verdict": "PASS"}],
                       FIXED_TODAY - dt.timedelta(days=1))
    assert tickets.build(doc, "paper", FIXED_TODAY)["tickets"][0]["status"] == "STALE"

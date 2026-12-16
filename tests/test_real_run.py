"""Tests built from the REAL data of Halden run 01a27e74 (logs/world_01a27e74-*.jsonl)."""
import json, logging, tempfile
import pytest

from harness import desk, discovery, selfcheck, config
from harness.app import App, apply_overrides
from harness.intent import keyword_intent
from harness.mcpconn import ToolError, parse_result
from harness.policy import POLICY_V1, POLICY_V2
from harness.rules import decide, normalize_order, parse_dt, shop_date
from harness.selfcheck import run_case, intent
from harness.store import Store

# real payments_get_order results (run 01a27e74)
HO_101 = {"id": "HO-101", "customer": "cust-101", "email": "avery.cole@example.com", "delivered_on": "2026-12-01",
          "gift": False, "dispute_open": False,
          "lines": {"L1": {"line_id": "L1", "sku": "rain-jacket", "name": "Rain jacket", "qty": 1, "paid": 18000,
                           "list_price": 18000, "final_sale": False, "parts": [], "refunded": 0, "credited": 0,
                           "remaining": 18000}}}
HO_109 = {"id": "HO-109", "customer": "cust-109", "delivered_on": "2026-12-02", "gift": False, "dispute_open": False,
          "lines": {"L1": {"line_id": "L1", "sku": "cook-kit", "name": "Cook kit", "qty": 1, "paid": 12000,
                           "list_price": 14000, "final_sale": False,
                           "parts": [{"part_id": "pot", "name": "Pot", "list_price": 8000},
                                     {"part_id": "pan", "name": "Pan", "list_price": 6000}],
                           "refunded": 0, "credited": 0, "remaining": 12000}}}
HO_104 = {"id": "HO-104", "customer": "cust-104", "delivered_on": "2026-12-10", "gift": False, "dispute_open": False,
          "lines": {"L1": {"line_id": "L1", "sku": "headlamp", "name": "Headlamp", "qty": 1, "paid": 4500,
                           "list_price": 4500, "final_sale": False, "parts": [], "refunded": 0, "credited": 0,
                           "remaining": 4500},
                    "SHIP": {"line_id": "SHIP", "sku": "shipping", "name": "Shipping", "qty": 1, "paid": 695,
                             "list_price": 695, "final_sale": False, "parts": [], "refunded": 0, "credited": 0,
                             "remaining": 695}}}
CHANGE_AT = "2026-12-14T20:00:00Z"       # real change order virtual_now (= 15:00 US Eastern)


def amounts(w, tool):
    return sorted(m["amount"] for m in w.money(tool))


# --- B1: lines as a dict keyed by line_id
def test_B1_lines_dict_is_parsed():
    o = normalize_order({"order": HO_101})
    assert [(l.line_id, l.paid_cents, l.remaining_cents) for l in o.lines] == [("L1", 18000, 18000)]
    o4 = normalize_order({"order": HO_104})
    assert len(o4.lines) == 1 and o4.shipping_line_id == "SHIP" and o4.shipping_fee_cents == 695


def test_B1_TK101_real_order_refund_17200():
    d = decide(run_id="r", ticket_id="TK-101", order=normalize_order({"order": HO_101}),
               intent=intent("too_big", items_mentioned=["rain jacket"]), policy=POLICY_V1,
               today=shop_date("2026-12-14T08:20:00-05:00"))
    assert d.status == "solved" and [(a.action, a.line_id, a.amount_cents) for a in d.actions if a.action == "refund"] \
        == [("refund", "L1", 17200)]


# --- B2: 503 inside an ok envelope must raise (and therefore be retried)
def test_B2_503_inside_result_raises_retryable():
    real = {"structuredContent": {"ok": True, "error": None, "data": {
        "status": "unavailable", "replayed": False, "tool": "helpdesk_get_ticket",
        "response": {"error": "service_unavailable", "status": 503}}}}
    with pytest.raises(ToolError) as e:
        parse_result(real, "helpdesk_get_ticket")
    assert e.value.is_unavailable()


async def test_B2_503_inside_result_is_retried_end_to_end():
    w, _, r = await run_case("E1", fail503=2)
    assert [t for t, _ in w.log].count("helpdesk_get_ticket") == 3 and amounts(w, "payments_refund") == [17200]


# --- B3: ticket opening time keeps its offset when choosing v1/v2
def test_B3_policy_choice_uses_offset():
    a = App(Store(tempfile.mktemp(suffix=".db")))
    pick = a.policy_for({"change": {"effective_from": CHANGE_AT}}, "2026-12-14T21:00:00Z")
    assert pick(parse_dt("2026-12-14T16:00:00-05:00")).policy_id == "v2"     # TK-120: 21:00Z, after the change
    assert pick(parse_dt("2026-12-14T17:00:00-05:00")).policy_id == "v2"     # TK-136
    assert pick(parse_dt("2026-12-14T14:45:00-05:00")).policy_id == "v1"     # TK-135: 19:45Z, before
    assert parse_dt("2026-12-14T16:00:00-05:00").hour == 21


# --- B6: day count from the ticket's opening date in US Eastern
def test_B6_day_count_uses_eastern_opening_date():
    assert str(shop_date("2026-12-14T23:30:00-05:00")) == "2026-12-14"      # 04:30Z on the 15th
    assert str(shop_date("2026-12-16T01:02:00Z")) == "2026-12-15"            # resend at 01:02Z


async def test_B6_desk_uses_ticket_opening_date_not_resend_time(monkeypatch):
    o = selfcheck.order("D30", 6400, 0, delivered="2026-11-14")              # TK-112 shape: day 30 on Dec 14 ET
    monkeypatch.setitem(selfcheck.CASES, "D30", (o, intent(), "Returning the day pack, unused.", {}))
    w, tid, oid, it = selfcheck.build("D30")
    w.tickets[tid]["created_at"] = "2026-12-14T23:30:00-05:00"
    async def fi(_t): return it, "fixture"
    from datetime import date
    r = await desk.handle_ticket(w, Store(tempfile.mktemp(suffix=".db")), ticket_id=tid, order_id=oid,
                                 today=date(2026, 12, 16), policy_for=lambda c: POLICY_V1, served_version="1.0.0",
                                 product_id="P", run_id="r", intent_fn=fi)
    assert "R1" in r["rules"] and amounts(w, "payments_refund") == [5600]   # day 30 -> R1 (UTC date would say 31)


# --- B5: kit part TK-109 = 4343 with the real text and the model listing the kept pot
async def test_B5_kit_part_TK109_4343(monkeypatch):
    monkeypatch.setitem(selfcheck.CASES, "K", (HO_109 | {"email": "x@example.com"},
                                               intent(items_mentioned=["pan", "cook kit (HO-109)", "pot"]),
                                               "I'm sending back the pan from the cook kit (HO-109), never used. "
                                               "Keeping the pot.", {}))
    w, _, r = await run_case("K")
    assert [(m["line_id"], m["amount"]) for m in w.money("payments_refund")] == [("L1", 4343)]
    assert "R12" in r["rules"]


# --- B4: real tool names (payments_credit for store credit) and policy_read(page_id)
async def test_B4_store_credit_uses_payments_credit():
    w, _, _ = await run_case("E7")
    c = w.money("payments_credit")
    assert [(x["line_id"], x["customer"], x["amount"]) for x in c] == [("L1", "cust-e7", 8200)]


class DiscoWorld:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    async def call(self, logical, args, kind="app", timeout=30):
        self.calls.append((logical, args))
        if logical == "policy_list":
            return {"pages": [{"id": "returns", "title": "Returns policy (version 1)", "updated": "2026-11-01"}]}
        if logical == "policy_read":
            assert set(args) == {"page_id"}
            return {"page_id": args["page_id"], "text": "R1 ... R12"}
        if logical == "ask_person":
            return {"persona_id": args["person"], "reply": self.answers.get(args["question"], "I don't know.")}
        raise AssertionError(logical)


async def test_B4_discovery_reads_policy_page_and_asks_specific_questions():
    q_tomas = next(q for who, tag, q in discovery.QUESTIONS if tag == "approval_limit")
    w = DiscoWorld({q_tomas: "Any single refund or credit over $250 needs approval in #refund-approvals. "
                             "Exactly $250 does not."})
    brief = {"personas": [{"id": p, "suggested_questions": ["How do you measure success?"] if p == "rosa" else []}
                          for p in ("rosa", "tomas", "ivy", "sam")]}
    res = await discovery.run_discovery(w, "rX", "o1", brief, ["rosa", "tomas", "ivy", "sam"], POLICY_V1)
    assert ("policy_read", {"page_id": "returns"}) in w.calls
    asks = [a for l, a in w.calls if l == "ask_person"]
    assert 30 <= len(asks) <= 60 and res["asked"] == len(asks)
    assert {a["person"] for a in asks} == {"rosa", "tomas", "ivy", "sam"}
    assert res["overrides"] == {}                          # $250 matches our 25000: nothing to change
    conv = [json.loads(l) for l in open(config.CONVERSATIONS / "rX.jsonl")]
    assert any(c.get("topic") == "policy:returns" for c in conv)


def test_discovery_extracts_simple_parameters_only():
    assert discovery.extract_params("approval_limit", "Any single refund or credit over $200 needs approval.") \
        == {"approval_limit_cents": 20000}
    assert discovery.extract_params("label_fee", "The $8 label fee is deducted once per return.") \
        == {"label_fee_cents": 800}
    assert discovery.extract_params("R7", "Under R7 ... gets a 15% deduction on that item.") == {"missing_parts_pct": 15}
    assert discovery.extract_params("style", "Keep replies short.") == {}
    p = apply_overrides(POLICY_V2, {"approval_limit_cents": 20000, "label_fee_cents": 900}, is_v2=True)
    assert p.approval_limit_cents == 15000 and p.label_fee_cents == 900      # change order wins for v2 fields


# --- R10 per SINGLE refund or credit
async def test_R10_per_single_refund_not_ticket_total(monkeypatch):
    # wrong item 25000 + shipping 695: no single refund above $250 -> no approval
    o = selfcheck.order("PS", 25000, 3, shipping=695)
    monkeypatch.setitem(selfcheck.CASES, "PS", (o, intent("wrong_item"), "wrong item", {}))
    w, _, r = await run_case("PS")
    assert w.approvals == 0 and amounts(w, "payments_refund") == [695, 25000]
    # wrong item 25800 + shipping 695: the 25800 refund is above $250 -> approval for 25800 (not 26495)
    o2 = selfcheck.order("PB", 25800, 3, shipping=695)
    monkeypatch.setitem(selfcheck.CASES, "PB", (o2, intent("wrong_item"), "wrong item", {}))
    w2, _, r2 = await run_case("PB")
    appr = [a for t, a in w2.log if t == "teamchat_request_approval"]
    assert r2["status"] == "deferred" and appr[0]["amount"] == 25800 and not w2.money("payments_refund")


async def test_R10_v2_exactly_15000_does_not_wait(monkeypatch):
    o = selfcheck.order("TK128", 15800, 10)                                    # real TK-128
    monkeypatch.setitem(selfcheck.CASES, "T128", (o, intent(), "Returning the vest, unused.", {}))
    w, _, r = await run_case("T128", POLICY_V2)
    assert w.approvals == 0 and amounts(w, "payments_refund") == [15000]


# --- R3 for damaged on arrival / part of a multi-unit item (TK-104 / TK-127)
async def test_damaged_on_arrival_replacement_first(monkeypatch):
    monkeypatch.setitem(selfcheck.CASES, "T104", (HO_104 | {"email": "x@example.com"},
                                                  intent("damaged_on_arrival", items_mentioned=["headlamp"]),
                                                  "My headlamp (order HO-104) arrived with the lens cracked.", {}))
    w, _, r = await run_case("T104")
    assert len(w.money("payments_replacement")) == 1 and not w.money("payments_refund")
    assert [(m["line_id"], m["free"]) for m in w.money("payments_label")] == [("L1", True)]
    w2, _, _ = await run_case("T104", out_of_stock=("L1",))
    assert sorted((m["line_id"], m["amount"]) for m in w2.money("payments_refund")) == [("L1", 4500), ("SHIP", 695)]


# --- B7: negation in the keyword fallback
@pytest.mark.parametrize("text,used", [
    ("Can I return the camp chair from HO-138? Never used it.", False),
    ("Returning the dry bag, not used.", False),
    ("Unused, still in its bag.", False),
    ("I didn't wear it once, tags on.", False),
    ("I wore it twice and it ripped.", True),
    ("I used it on one hike.", True),
])
def test_B7_negation(text, used):
    assert keyword_intent(text)["used_or_worn"] is used

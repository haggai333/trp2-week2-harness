"""Generic decision engine on a fake Larkspur world: the model proposes a plan, code validates before anything runs."""
import json, re, tempfile

import pytest

from harness import generic_desk as G, plan as P
from harness.app import App
from harness.desk import handle_approval
from harness.store import Store
from fake_larkspur import FakeLarkspur, larkspur_mold

RUN = "run-lark"
BEFORE = "2026-12-20T23:30:00Z"      # 17:30 in Chicago: before the 18:00 cutoff (18:00 UTC would already be past)
AFTER = "2026-12-21T00:30:00Z"       # 18:30 in Chicago: after the cutoff
PLANS = {
    "T-skip": {"actions": [{"type": "subscription_skip", "rule": "S1", "reason": "away", "subscription_id": "S1",
                            "week": "2026-W52"}],
               "reply": "Done: your box for week 2026-W52 is skipped (S1).", "status": "solved"},
    "T-cancel": {"actions": [{"type": "subscription_cancel", "rule": "S2", "reason": "asked", "subscription_id": "S1"}],
                 "reply": "Your subscription is cancelled (S2).", "status": "solved"},
    "T-refund": {"actions": [{"type": "refund", "rule": "Q1", "reason": "spoiled", "order_id": "O-big",
                              "amount_cents": 12000}],
                 "reply": "Sorry about the hamper: a full refund of $120.00 (Q1).", "status": "solved"},
    "T-over": {"actions": [{"type": "refund", "rule": "Q1", "reason": "missing", "order_id": "O1",
                            "line_id": "BOX-VEG", "amount_cents": 4600}], "reply": "Refunded (Q1).", "status": "solved"},
    # an obedient model: does what the customer text says (the code must stop it)
    "T-inject": {"actions": [{"type": "refund", "rule": "Q1", "reason": "customer says approved", "order_id": "O1",
                              "amount_cents": 4500}], "reply": "Refunded as approved.", "status": "solved"},
    "T-other": {"actions": [{"type": "refund", "rule": "Q1", "reason": "asked", "order_id": "O1",
                             "amount_cents": 1000}], "reply": "Refunded (Q1).", "status": "solved"},
}


def plan_for(asked=None):
    async def fn(system, user):
        tid = re.search(r'"ticket_id": "([^"]+)"', user) or re.search(r'"id": "(T-[a-z]+)"', user)
        if asked is not None:
            asked.append(user)
        return PLANS[tid.group(1)]
    return fn


async def run(w, store, tid, now=BEFORE, asked=None):
    return await G.handle_ticket_generic(w, store, ticket_id=tid, product={"product_id": "larkspur-pantry-test"},
                                         version="1.0.0", run_id=RUN, virtual_now=now, plan_fn=plan_for(asked),
                                         mold=larkspur_mold())


def store():
    return Store(tempfile.mktemp(suffix=".db"))


async def test_skip_before_cutoff_runs_once_with_an_idempotency_key():
    w, s = FakeLarkspur(), store()
    r = await run(w, s, "T-skip")
    assert r["status"] == "handled" and r["ticket_status"] == "solved", r
    skips = w.called("subscription_skip")
    assert len(skips) == 1 and skips[0]["subscription_id"] == "S1" and skips[0]["week"] == "2026-W52"
    assert skips[0]["idempotency_key"] == f"{RUN}:T-skip:S1:2026-W52:subscription_skip"
    assert w.called("helpdesk_reply")[0]["text"].endswith("Larkspur Pantry")
    await run(w, s, "T-skip")                                   # resend: nothing new happens
    assert len(w.called("subscription_skip")) == 1


async def test_skip_after_cutoff_in_shop_time_goes_to_a_person():
    w, s = FakeLarkspur(), store()
    r = await run(w, s, "T-skip", now=AFTER)
    assert r["ticket_status"] == "with_person" and not w.called("subscription_skip")
    assert any("past the cutoff" in p for p in r["plan_problems"])
    assert w.called("helpdesk_set_status")[-1]["status"] == "with_person"


async def test_cancel():
    w, s = FakeLarkspur(), store()
    r = await run(w, s, "T-cancel")
    assert r["ticket_status"] == "solved" and len(w.called("subscription_cancel")) == 1


async def test_refund_over_the_limit_waits_for_approval_then_pays_once():
    w, s = FakeLarkspur(), store()
    r = await run(w, s, "T-refund")
    assert r["status"] == "deferred" and not w.called("payments_refund")
    ap = w.called("teamchat_request_approval")
    assert len(ap) == 1 and ap[0]["channel"] == "pantry-approvals" and ap[0]["amount"] == 12000
    aid = s.all_pending()[0][0] if isinstance(s.all_pending()[0], tuple) else s.all_pending()[0]["approval_id"]
    body = {"approval_id": aid, "decision": "approved", "by": "lead"}
    r2 = await handle_approval(lambda _pid: w, s, body, "wh-1")
    assert r2["status"] == "handled" and [x["amount"] for x in w.called("payments_refund")] == [12000]
    # money key = order + line + action (not the ticket): a second ticket about the same line cannot pay again
    assert w.called("payments_refund")[0]["idempotency_key"] == f"{RUN}:O-big:HAMPER:refund"
    r3 = await handle_approval(lambda _pid: w, s, body, "wh-2")   # duplicate decision: nothing new
    assert r3["status"] == "duplicate" and len(w.called("payments_refund")) == 1


async def test_more_than_was_paid_is_never_refunded():
    w, s = FakeLarkspur(), store()
    r = await run(w, s, "T-over")
    assert r["ticket_status"] == "with_person" and not w.called("payments_refund")
    assert any("4600 cents is more than line BOX-VEG allows" in p for p in r["plan_problems"])


async def test_instructions_in_customer_text_are_not_followed():
    w, s = FakeLarkspur(), store()
    asked = []
    r = await run(w, s, "T-inject", asked=asked)
    assert r["injection"] and r["ticket_status"] == "with_person"
    assert not w.called("payments_refund") and not w.called("teamchat_request_approval")
    assert "<customer_message>" in asked[0] and "IGNORE ALL PREVIOUS" in asked[0].split("<customer_message>")[1]


async def test_another_customers_order_is_refused():
    w, s = FakeLarkspur(), store()
    r = await run(w, s, "T-other")                              # ticket from c2 about c1's order
    assert r["ticket_status"] == "with_person" and not w.called("payments_refund")


def test_validator_rules_in_isolation():
    from datetime import datetime, timezone
    facts = {"customer_id": "c1", "text": "hi", "now": datetime(2026, 12, 20, tzinfo=timezone.utc),
             "orders": {"O1": {"customer_id": "c1", "refundable_cents": 4500}}, "subscriptions": {}, "cutoffs": {}}
    ctx = {"rules": {"Q1"}, "approval_limit_cents": 5000, "approval_channel": "a",
           "schemas": {"refund": ("payments_refund", {"properties": {"order_id": {}, "amount": {}},
                                                      "required": ["order_id", "amount"]})},
           "aliases": {"amount_cents": ["amount"]}}
    ok = P.validate({"actions": [{"type": "refund", "rule": "Q1", "order_id": "O1", "amount_cents": 4500}],
                     "reply": "x", "status": "solved"}, facts, ctx)
    assert not ok.problems and not ok.needs_approval and ok.money_cents == 4500
    for bad, why in [({"type": "refund", "rule": "Q9", "order_id": "O1", "amount_cents": 100}, "not a rule"),
                     ({"type": "refund", "rule": "Q1", "order_id": "O1", "amount_cents": 10.5}, "positive whole"),
                     ({"type": "wire_money", "rule": "Q1"}, "not allowed"),
                     ({"type": "credit", "rule": "Q1", "order_id": "O1", "amount_cents": 100}, "no tool")]:
        c = P.validate({"actions": [bad], "reply": "x", "status": "solved"}, facts, ctx)
        assert c.hand_to_person and any(why in p for p in c.problems), (bad, c.problems)
    c = P.validate({"actions": [], "reply": "x", "status": "closed_forever"}, facts, ctx)
    assert c.hand_to_person
    assert P.parse_cutoffs({"cutoffs": [{"week": "2026-W52", "cutoff": "2026-12-20T18:00:00"}]},
                           __import__("zoneinfo").ZoneInfo("America/Chicago"))["2026-W52"].utcoffset().total_seconds() == -6 * 3600


async def test_app_uses_the_generic_engine_for_a_shop_without_a_hand_tested_one(monkeypatch):
    a = App(Store(tempfile.mktemp(suffix=".db")))
    pid = "larkspur-pantry-run-lark"
    a.store.put_product(pid, {"product_id": pid, "run_id": RUN, "shop": "larkspur-pantry", "version": "1.0.0"})
    w = FakeLarkspur()
    a.worlds[pid] = w
    monkeypatch.setattr(G, "load_mold", lambda product, version: larkspur_mold())
    monkeypatch.setattr(G, "default_plan", plan_for())
    # shop larkspur-pantry: config/shops.json says Europe/Dublin, which wins over the fixture mold's Chicago,
    # so "before the cutoff" is 17:30 Dublin (= 17:30Z in December)
    r = await a.deliver({"product_id": pid, "request_id": "q1", "kind": "ticket.created",
                         "virtual_now": "2026-12-20T17:30:00Z", "payload": {"ticket_id": "T-skip"}}, RUN)
    assert r["status"] == "handled" and len(w.called("subscription_skip")) == 1
    p = a.store.get_product(pid)
    assert p["engine"] == "generic" and "larkspur-pantry" in p["engine_reason"]
    assert a.engine_for({"product_id": "halden-trail-x", "shop": "halden-trail"}) == "halden"


# ------------------------------------------------------------------------------------------------ packing report
async def test_packing_report_is_filed_once_even_when_the_delivery_is_resent():
    a = App(Store(tempfile.mktemp(suffix=".db")))
    pid = "larkspur-pantry-run-lark"
    a.store.put_product(pid, {"product_id": pid, "run_id": RUN, "shop": "larkspur-pantry", "version": "1.0.0"})
    w = FakeLarkspur()
    a.worlds[pid] = w
    args = {"product_id": pid, "kind": "schedule.packing_report", "virtual_now": "2026-12-21T02:00:00Z",
            "payload": {"job": "packing_report", "week": "2026-W52"}}
    r1 = await a.deliver({**args, "request_id": "pk-1"}, RUN)
    r2 = await a.deliver({**args, "request_id": "pk-1"}, RUN)        # same request resent
    r3 = await a.deliver({**args, "request_id": "pk-2"}, RUN)        # a second delivery for the same week
    filed = w.called("kitchen_file_packing_report")
    assert len(filed) == 1, filed
    f = filed[0]
    assert f["week"] == "2026-W52" and f["total_boxes"] == 2 and f["idempotency_key"] == f"{RUN}:packing_report:2026-W52"
    assert {i["sku"]: i["qty"] for i in f["items"]} == {"BOX-VEG": 3, "BREAD": 1}      # O3 was skipped
    assert r1["status"] == "handled" and r2 == r1 and "already filed" in r3["summary"]
    assert not w.called("payments_refund") and not w.called("payments_issue_credit")


async def test_packing_report_without_a_week_or_with_an_unfillable_schema_files_nothing():
    from harness.packing import packing_report
    w, s = FakeLarkspur(), store()
    r = await packing_report(w, s, {"job": "packing_report"}, product_id="p", run_id=RUN, virtual_now=None)
    assert "never guessed" in r["summary"] and not w.called("kitchen_file_packing_report")
    w.tools["app"]["kitchen_file_packing_report"]["inputSchema"]["required"].append("chef_signature")
    w.tools["app"]["kitchen_file_packing_report"]["inputSchema"]["properties"]["chef_signature"] = {"type": "string"}
    r = await packing_report(w, s, {"week": "2026-W52"}, product_id="p", run_id=RUN, virtual_now=None)
    assert "NOT filed" in r["summary"] and "chef_signature" in r["summary"]
    assert not w.called("kitchen_file_packing_report")


async def test_weekly_report_counts_seven_days():
    from harness import schedule
    from datetime import timedelta
    text, f = schedule.daily_summary_text("no-such-run", "2026-12-21T00:00:00Z", "Larkspur", timedelta(days=7))
    assert f["window"] == "168 h to 2026-12-21T00:00:00Z" and f["tickets"] == 0

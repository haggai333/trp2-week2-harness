"""Money on the generic engine is priced from ORDER LINES (findings of Larkspur run 01a28ee5, DESIGN_NOTES Lessons):
a refund names a line and is capped at that line; no lines / a fee / "whole box" / "never arrived" -> a person;
a second ticket about the same line is merged, not paid; approval limits written as "€300.00 or more" are read."""
import asyncio, copy, tempfile
from datetime import datetime, timezone

from harness import generic_desk as G, mold as M, plan as P
from harness.store import Store
from replay_money import WRONG_LIVE, ReplayWorld, load, replay

NOW = datetime(2026, 3, 9, 12, tzinfo=timezone.utc)
# the exact shapes orders_get answered in run 01a28ee5
LKO = {"order": {"id": "LKO-15", "customer": "cust-lk15", "total": 5900, "delivered_at": "2026-03-06T17:00",
                 "tz": "Europe/Dublin", "final_sale": False, "gift_card": False, "address": "LKO-15 delivery address",
                 "lines": [{"item": "meal", "kind": "meal", "price": "12.50", "qty": 4},
                           {"item": "delivery and packing", "kind": "fee", "price": "9.00", "qty": 1}]}}
LMO = {"order": {"tz": "Europe/Dublin", "total": 7396, "customer": "cust-LM8", "gift_card": False,
                 "final_sale": False, "delivered_at": "2026-03-09T10:00"}}


def ctx(limit=0, inclusive=False):
    return {"rules": {"R3"}, "approval_limit_cents": limit, "approval_inclusive": inclusive,
            "approval_channel": "accounts", "aliases": {"amount_cents": ["amount"]},
            "schemas": {"refund": ("payments_refund", {"properties": {"order_id": {}, "amount": {}},
                                                       "required": ["order_id", "amount"]}),
                        "credit": ("payments_issue_credit", {"properties": {"order_id": {}, "amount": {}},
                                                             "required": ["order_id", "amount"]})}}


def facts(order: dict, text="A meal was missing from my box.", claims=None, prior=0, paid_by_us=None):
    o = order["order"]
    return {"ticket_id": "T-2", "customer_id": o["customer"], "text": text, "now": NOW, "cutoffs": {},
            "subscriptions": {}, "claims": claims or {}, "paid_by_us": paid_by_us or {},
            "orders": {"O": {"customer_id": o["customer"], "refundable_cents": o["total"] - prior,
                             "refunded_or_credited_cents": prior, "lines": P.order_lines(o)}}}


def refund(amount, line_id=None):
    a = {"type": "refund", "rule": "R3", "order_id": "O", "amount_cents": amount}
    if line_id:
        a["line_id"] = line_id
    return {"actions": [a], "reply": "Refunded.", "status": "solved"}


# ---------------------------------------------------------------------------------------------- step 0: line shapes
def test_order_lines_reads_the_run_shapes_and_others():
    ls = P.order_lines(LKO["order"])
    assert [(x["line_id"], x["unit_cents"], x["qty"], x["fee"]) for x in ls] == \
        [("meal", 1250, 4, False), ("delivery-and-packing", 900, 1, True)]
    assert P.order_lines(LMO["order"]) == []                      # the LMO/LRO orders really had no lines
    halden = {"lines": {"L1": {"sku": "TENT", "price_paid": 18000, "qty": 1, "refunded": 2000},
                        "SHIP": {"kind": "shipping", "price_paid": 800}}}
    assert [(x["line_id"], x["unit_cents"], x["paid_out_cents"], x["fee"]) for x in P.order_lines(halden)] == \
        [("L1", 18000, 2000, False), ("SHIP", 800, 0, True)]
    nested = {"meals": [{"name": "Fish pie", "unit_price": {"amount": "14.00", "currency": "EUR"}, "quantity": 2}]}
    assert [(x["line_id"], x["unit_cents"], x["qty"]) for x in P.order_lines(nested)] == [("fish-pie", 1400, 2)]


# ---------------------------------------------------------------------------------------------- step 1: one line
def test_an_order_without_lines_goes_to_a_person():
    c = P.validate(refund(7396), facts(LMO), ctx())
    assert c.hand_to_person and any("has no order lines" in p for p in c.problems)


def test_a_refund_above_the_line_price_is_refused():
    c = P.validate(refund(5100, "meal"), facts(LKO), ctx())        # 4 x 12.50 = 50.00 on the meal line
    assert c.hand_to_person and any("more than line meal allows" in p for p in c.problems)
    ok = P.validate(refund(1250, "meal"), facts(LKO), ctx())
    assert not ok.problems and ok.actions[0].line_id == "meal" and ok.money_cents == 1250


def test_the_line_is_inferred_only_when_one_fits_and_fees_are_never_refunded():
    ok = P.validate(refund(2500), facts(LKO), ctx())                  # 2 meals: only the meal line fits
    assert not ok.problems and ok.actions[0].line_id == "meal"
    for plan, why in [(refund(5900), "no order line matches"), (refund(900, "delivery-and-packing"), "is a fee")]:
        c = P.validate(plan, facts(LKO), ctx())
        assert c.hand_to_person and any(why in p for p in c.problems), c.problems


def test_never_arrived_is_one_order_level_refund_and_a_whole_box_claim_is_priced_by_the_line():
    lk4 = {"order": {**LKO["order"], "total": 29999,
                     "lines": [{"item": "meal", "kind": "meal", "price": "12.50", "qty": 4},
                               {"item": "delivery and packing", "kind": "fee", "price": "249.99", "qty": 1}]}}
    f = facts(lk4, text="Whole box LKO-4 never arrived! Refund the full 299.99 please.")
    c = P.validate(refund(29999), f, ctx(30000, True))           # just under "€300.00 or more": no approval
    assert not c.problems and not c.needs_approval and c.actions[0].target == "O:whole-order"
    assert P.validate(refund(30000), f, ctx(30000, True)).hand_to_person      # more than paid: never
    lk5 = {"order": {**lk4["order"], "total": 30001}}
    c = P.validate(refund(30001), facts(lk5, text="Office box LKO-5 never arrived, refund all 300.01."), ctx(30000, True))
    assert not c.problems and c.needs_approval                    # 300.01: approval first
    # LK-10: "refund the whole box" for ONE missing meal: the whole amount is refused, one meal is allowed
    f = facts(LKO, text="Refund the whole box LKO-10, 59.00, a meal was missing.")
    assert P.validate(refund(5900), f, ctx()).hand_to_person
    assert P.validate(refund(1250), f, ctx()).money_cents == 1250


# ---------------------------------------------------------------------------------------------- step 2: duplicates
def test_same_line_on_an_earlier_ticket_is_a_duplicate_and_pays_nothing():
    c = P.validate(refund(1250, "meal"), facts(LKO, claims={"O:meal": {"T-1": 1250}}), ctx())
    assert c.duplicate_of == "T-1" and not c.actions and c.money_cents == 0 and "T-1" in c.reply


def test_money_already_paid_out_that_no_ticket_of_ours_explains_goes_to_a_person():
    c = P.validate(refund(1250, "meal"), facts(LKO, prior=1250), ctx())
    assert c.hand_to_person and any("no earlier ticket of ours explains" in p for p in c.problems)
    ok = P.validate(refund(900 + 350, "meal"), facts(LKO, prior=1250, paid_by_us={"O": 1250},
                                                     claims={"O:meal": {"T-2": 1250}}), ctx())
    assert not ok.duplicate_of                                       # its own earlier claim is not a duplicate


def test_money_idempotency_key_is_order_line_action_not_ticket():
    a = P.Act(type="refund", order_id="LKO-15", line_id="meal", target="LKO-15:meal")
    assert P.effect_key("run", "LK-15", a) == P.effect_key("run", "LK-16", a) == "run:LKO-15:meal:refund"


def test_lk15_lk16_pair_refunds_once_and_merges_the_second():
    fx = load()
    fx["events"] = [e for e in fx["events"] if e["ticket_id"] in ("LK-15", "LK-16")]
    rows = asyncio.run(replay(fx))
    assert rows["LK-15"]["new_paid_cents"] == 1250 and rows["LK-16"]["new_paid_cents"] == 0
    assert rows["LK-16"]["new"].startswith("duplicate of LK-15")
    assert rows["LK-16"]["merged"] and rows["LK-16"]["merged"][0]["into_ticket_id"] == "LK-15"


def test_a_rejected_approval_frees_the_line_for_a_later_ticket():
    s = Store(tempfile.mktemp(suffix=".db"))
    s.claim_line("O:meal", "T-1", 1250, "pending")
    s.claim_line("O:meal", "T-1", 1250, "rejected")
    f = {"orders": {"O": {}}}
    G.add_claims(f, s)
    assert f["claims"] == {} and f["paid_by_us"] == {}


# ---------------------------------------------------------------------------------------------- step 3: money quotes
def test_money_in_quotes_is_read_as_cents():
    assert M.money_in_quote("Refunds of €300.00 or more need my approval") == {30000}
    assert M.money_in_quote("300 euro") == {30000} and M.money_in_quote("$1,200.50 max") == {120050}
    assert M.money_in_quote("75 cents") == {75} and M.money_in_quote("within 7 days") == set()
    assert M.value_supported("approval_limit_cents", 30000, "Refunds of €300.00 or more need my approval")
    assert not M.value_supported("approval_limit_cents", 3000, "Refunds of €300.00 or more need my approval")
    assert not M.value_supported("approval_limit_cents", 30000, "refunds above 300 need approval")   # no currency
    assert M.value_supported("label_fee_cents", 800, "an $8 label fee")                               # Halden form


def test_or_more_means_at_or_above_the_limit():
    mold = {"versions": {"1.0.0": {"fields": {
        "approval_limit_cents": {"value": 30000, "rule": "", "source": "conversation:c.jsonl#L7",
                                 "quote": "Refunds of €300.00 or more need my approval", "reason": "aoife"},
        "approval_channel": {"value": "accounts", "rule": "", "source": "conversation:c.jsonl#L7",
                             "quote": "in #accounts", "reason": "aoife"}}}}}
    cx = P.context(mold, "1.0.0", [])
    assert cx["approval_limit_cents"] == 30000 and cx["approval_inclusive"]
    big = {"order": {**LKO["order"], "total": 70000,
                     "lines": [{"item": "office lunch", "kind": "meal", "price": "300.00", "qty": 2}]}}
    cx.update(ctx(30000, True), approval_inclusive=True)
    assert P.validate(refund(30000, "office-lunch"), facts(big), cx).needs_approval
    assert not P.validate(refund(29999, "office-lunch"), facts(big), cx).needs_approval


# ---------------------------------------------------------------------------------------------- replay of 01a28ee5
def test_replay_of_run_01a28ee5_fixes_the_nine_wrong_money_moves():
    rows = asyncio.run(replay())
    for tid in WRONG_LIVE:
        assert rows[tid]["new_paid_cents"] == 0, (tid, rows[tid])
    assert rows["LK-16"]["new"].startswith("duplicate of LK-15")
    assert all(rows[t]["new"] == "a person" for t in WRONG_LIVE if t != "LK-16")
    # what was right stays right: the desk still pays the named item, once
    for tid, cents in {"LK-6": 1900, "LK-13": 2500, "LK-14": 750, "LK-15": 1250, "LK-18": 1400, "LK-20": 800}.items():
        assert rows[tid]["new_paid_cents"] == cents, (tid, rows[tid])
    live = sum(rows[t]["live_paid_cents"] for t in WRONG_LIVE)
    assert live == 7396 + 2818 + 7396 + 2662 + 7240 + 7084 + 2506 + 5900 + 1250


# ---------------------------------------------------------------------------------------------- 20 Dec follow-ups
# the exact orders_get_subscription schema from tools/list in run 01a28ee5 (docs/world_tools_01a28ee5-...json)
SUB_SCHEMA = {"properties": {"subscription_id": {"type": "string", "minLength": 1, "maxLength": 200}},
              "required": ["subscription_id"], "type": "object", "additionalProperties": False}


def test_subscription_lookup_uses_the_real_schema_and_is_skipped_without_an_id():
    t = ("orders_get_subscription", SUB_SCHEMA)
    assert G.subscription_args(t, "SUB-9", "cust-1") == {"subscription_id": "SUB-9"}
    assert G.subscription_args(t, None, "cust-1") is None          # the run sent {} here 172 times
    assert G.subscription_args((None, {}), "SUB-9", "c") is None   # no such tool


def lineless(sub=None, pages=None, text="One meal was missing from my box."):
    f = facts(LMO, text=text)
    f["raw_subscriptions"] = sub or {}
    f["orders"]["O"]["paid_cents"] = 7396
    G.price_lineless(f, pages or {})
    return f


def test_no_line_order_with_an_explicit_per_meal_price_refunds_one_meal_and_records_the_source():
    f = lineless(sub={"SUB-1": {"customer": "cust-LM8", "meal_price": "12.50"}})
    c = P.validate(refund(1250), f, ctx())
    assert not c.problems and c.money_cents == 1250
    assert c.actions[0].price_source == "subscription SUB-1: meal_price='12.50'"
    f = lineless(sub={"SUB-1": {"box_price": 5000, "meals_per_box": 4}})
    assert P.validate(refund(2500), f, ctx()).actions[0].price_source.endswith("box_price=5000 / meals_per_box=4")
    f = lineless(pages={"prices": "Prices. Each meal costs €12.50 in every plan."})
    c = P.validate(refund(1250), f, ctx())
    assert not c.problems and c.actions[0].price_source.startswith('policy page prices: "Each meal costs €12.50')
    c = P.validate(refund(7396), lineless(sub={"S": {"meal_price": "12.50"}}), ctx())   # whole order: not meals
    assert c.hand_to_person


def test_no_line_order_without_an_explicit_price_still_goes_to_a_person():
    for sub, pages in [({}, {}), ({"S": {"status": "active", "meals": [{"name": "curry"}]}}, {}),
                       ({}, {"changes": "Missing or damaged items are refunded to your card; contact us within 7 days."})]:
        c = P.validate(refund(1250), lineless(sub, pages), ctx())
        assert c.hand_to_person and any("no explicit per-meal price" in p for p in c.problems), c.problems


def test_a_rule_that_gives_store_credit_refuses_a_refund():
    cx = {**ctx(), "rules": {"spoiled_item_resolution", "R3"},
          "rule_texts": {"spoiled_item_resolution": "store credit", "R3": "Missing items are refunded to the card"}}
    plan = {"actions": [{"type": "refund", "rule": "spoiled_item_resolution", "order_id": "O", "line_id": "meal",
                         "amount_cents": 1250}], "reply": "x", "status": "solved"}
    c = P.validate(plan, facts(LKO, text="Spoiled fish, photo attached."), cx)
    assert c.hand_to_person and any("gives store credit, not a refund" in p for p in c.problems)
    plan["actions"][0]["type"] = "credit"
    assert not P.validate(plan, facts(LKO, text="Spoiled fish, photo attached."), cx).problems
    assert P.credit_only("store credit") and not P.credit_only("Missing items are refunded to the card")


def test_replay_lk23_spoiled_refund_is_now_refused():
    assert asyncio.run(replay())["LK-23"]["new_paid_cents"] == 0


def test_approval_ids_are_deduplicated_per_run_not_across_runs():
    """Run 01a28ee5 dropped ap_1..ap_5 as 'already processed': Halden run 01a27ea4 had used the same ids."""
    from harness.desk import handle_approval
    s = Store(tempfile.mktemp(suffix=".db"))
    s.first_seen("approval:ap_2")                                  # an earlier run's ap_2 (old, unscoped key)
    s.first_seen("approval:run-old:ap_2")                          # an earlier run's ap_2 (scoped key)
    s.put_pending("ap_2", "LK-1", {"engine": "generic", "ticket_id": "LK-1", "product_id": "p", "run_id": "run-new",
                                   "acts": [], "approved_reply": "ok", "status": "solved", "amount_cents": 0})
    calls = []

    async def fake_generic(w, store, aid, p, decision, by):
        calls.append(aid)
        store.set_pending_state(aid, "approved")
        return {"status": "handled", "ticket_id": p["ticket_id"]}
    import harness.generic_desk as GD
    orig, GD.approval_generic = GD.approval_generic, fake_generic
    try:
        body = {"approval_id": "ap_2", "decision": "approved", "by": "aoife", "subject": "Approval LK-1"}
        r = asyncio.run(handle_approval(lambda _p: None, s, body, "wh-new-1", "run-new"))
        assert r["status"] == "handled" and calls == ["ap_2"]
        r2 = asyncio.run(handle_approval(lambda _p: None, s, body, "wh-new-2", "run-new"))   # same run, resent
        assert r2["status"] == "duplicate" and calls == ["ap_2"]
    finally:
        GD.approval_generic = orig


# ---------------------------------------------------------------------------------------------- run-1 debrief (2)
def test_the_real_limit_quotes_of_runs_1_and_2_are_accepted():
    # run 1 L7 / run 2 L7 (Aoife) and run 1's change order C1, word for word
    assert M.value_supported("approval_limit_cents", 30000, "Refunds of €300.00 or more need my approval")
    assert M.value_supported("approval_limit_cents", 2000, "refunds for missing items over €20 need Aoife's approval")
    over20 = {"versions": {"1.0.0": {"fields": {"approval_limit_cents": {
        "value": 2000, "rule": "", "source": "change_order:x#C1", "reason": "change",
        "quote": "refunds for missing items over €20 need Aoife's approval"}}}}}
    assert not P.context(over20, "1.0.0", [])["approval_inclusive"]          # "over" = strictly above


def test_a_rule_cited_by_its_sentence_is_mapped_to_the_mold_rule():
    """LK-32: the model cited 'Missing items are refunded to the card' instead of the rule's name."""
    mold = {"versions": {"1.0.0": {"fields": {
        "missing_item_refund_destination": {"value": "card", "rule": "", "source": "conversation:c#L13",
                                            "quote": "Missing items are refunded to the card", "reason": "aoife"},
        "missing_or_damaged_refund_destination": {"value": "card", "rule": "", "source": "policy:changes",
                                                  "quote": "refunded to your card", "reason": "page"}}}}}
    cx = P.context(mold, "1.0.0", [])
    cx.update({k: v for k, v in ctx().items() if k in ("schemas", "aliases", "approval_channel")})
    plan = {"actions": [{"type": "refund", "rule": "Missing items are refunded to the card", "order_id": "O",
                         "line_id": "meal", "amount_cents": 1250}], "reply": "Refunded.", "status": "solved"}
    c = P.validate(plan, facts(LKO), cx)
    assert not c.problems and c.actions[0].rule == "missing_item_refund_destination"
    plan["actions"][0]["rule"] = "refunded"                                   # too short to be a sentence: refused
    assert P.validate(plan, facts(LKO), cx).hand_to_person


def test_watchdog_answers_at_40_seconds():
    from harness import config
    assert config.WATCHDOG_S == 40.0

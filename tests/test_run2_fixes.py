"""Tests for the fixes from Halden run 01a27ea4 (score 93): R8 credit recipient, R6 cap order, 'wrong size',
the 50 s deliver watchdog, world-call timeout retry with the same idempotency key, and the Groq 429 skip."""
import asyncio, json, logging, tempfile, time
from datetime import date

import httpx
import pytest

from harness import app as app_mod, config, desk, intent as I, selfcheck
from harness.app import App
from harness.policy import POLICY_V1, POLICY_V2
from harness.relay import Relay
from harness.rules import decide, normalize_order
from harness.selfcheck import intent, order, run_case
from harness.store import Store


# --- R8 (TK-107 / TK-126): a gift recipient's credit goes to the TICKET's customer, not the order's buyer
async def test_R8_credit_goes_to_ticket_customer_not_buyer(monkeypatch):
    o = order("G", 9000, 10, name="Fleece", gift=True)          # order customer = buyer "cust-g"
    monkeypatch.setitem(selfcheck.CASES, "G", (o, intent(is_gift_recipient=True),
                                               "I got a fleece as a gift and it's not my style.",
                                               {"customer": "cust-107"}))
    w, tid, oid, it = selfcheck.build("G")
    w.returns["cust-g"] = [1, 2, 3, 4]                         # the BUYER's returns must not trigger R11
    async def fi(_t): return it, "fixture"
    r = await desk.handle_ticket(w, Store(tempfile.mktemp(suffix=".db")), ticket_id=tid, order_id=oid,
                                 today=selfcheck.TODAY, policy_for=lambda c: POLICY_V1, served_version="1.0.0",
                                 product_id="P", run_id="r", intent_fn=fi)
    c = w.money("payments_credit")
    assert [(x["customer"], x["amount"]) for x in c] == [("cust-107", 8200)]
    assert "R11" not in r["rules"] and w.money("payments_refund") == []
    assert [a["customer"] for t, a in w.log if t == "helpdesk_customer_returns"] == ["cust-107"]


# --- R6 (TK-119): cap at paid less already refunded FIRST, then the $8 fee: 15000 - 5000 - 800 = 9200
def _tk119(**kw):
    o = order("TK119", 15000, 7, name="Sleeping bag", remaining=10000, **kw)
    o["lines"]["L1"]["refunded"] = 5000
    return o


def test_R6_cap_then_fee_TK119_9200():
    d = decide(run_id="r", ticket_id="TK-119", order=normalize_order({"order": _tk119()}),
               intent=intent(), policy=POLICY_V1, today=selfcheck.TODAY)
    assert [(a.action, a.amount_cents) for a in d.actions if a.action == "refund"] == [("refund", 9200)]


async def test_R6_TK119_end_to_end(monkeypatch):
    monkeypatch.setitem(selfcheck.CASES, "TK119", (_tk119(), intent(),
                                                   "Returning the sleeping bag, unused. You already gave me $50 back.", {}))
    w, _, _ = await run_case("TK119")
    assert sorted(m["amount"] for m in w.money("payments_refund")) == [9200]


def test_R6_order_keeps_E3_v2_16720_bonus_after_cap_and_fee():
    o = normalize_order({"order": order("E3", 16000, 0, name="Hiking Boots", delivered="2026-11-01")})
    d = decide(run_id="r", ticket_id="T", order=o, intent=intent("too_big"), policy=POLICY_V2,
               today=date(2026, 12, 14))                       # day 43, not a holiday delivery -> R2 with +10%
    assert d.offer_cents == 16720                              # (16000 - 800) * 1.10
    o2 = normalize_order({"order": order("E3", 16000, 0, delivered="2026-11-01", remaining=10000)})
    d2 = decide(run_id="r", ticket_id="T", order=o2, intent=intent("too_big"), policy=POLICY_V2,
                today=date(2026, 12, 14))
    assert d2.offer_cents == 10120                             # cap 10000, fee -> 9200, bonus -> 10120


# --- TK-131: "wrong size" is the customer's size choice -> too_big -> R1 2400 - 800 = 1600
async def test_wrong_size_is_too_big_TK131_1600(monkeypatch):
    text = "Returning the hiking socks from HO-131, unused, wrong size."
    async def model_says_wrong_item(_t):
        return intent("wrong_item"), "gemini"
    monkeypatch.setattr(I, "_models", model_says_wrong_item)
    it, src = await I.read_intent(text)
    assert it["reason"] == "too_big" and src == "gemini"
    assert I.keyword_intent(text)["reason"] == "too_big"
    assert I.guard_reason(intent("wrong_item"), "You sent the wrong size: I ordered M and got XL")["reason"] == "wrong_item"
    monkeypatch.setitem(selfcheck.CASES, "TK131", (order("TK131", 2400, 6, name="Hiking socks 3-pack", shipping=695),
                                                   it, text, {}))
    w, _, r = await run_case("TK131")
    assert sorted(m["amount"] for m in w.money("payments_refund")) == [1600]
    assert [a["free"] for t, a in w.log if t == "payments_label"] == [False] and "R5" not in r["rules"]


# --- watchdog: answer 'deferred' at WATCHDOG_S after sent_at; the work still finishes and records the real result
async def test_watchdog_defers_then_background_work_records_real_outcome(monkeypatch, caplog):
    monkeypatch.setattr(config, "WATCHDOG_S", 0.3)
    a = App(Store(tempfile.mktemp(suffix=".db")))
    a.store.put_product("halden-rw", {"product_id": "halden-rw", "run_id": "rw", "version": "1.0.0", "change": None,
                                      "world": {"mcp_url": "https://w.example/mcp", "factory_token": "x" * 16}})
    calls = []

    async def slow_ticket(w, store, **kw):
        calls.append(kw["ticket_id"])
        await asyncio.sleep(0.8)
        return {"status": "handled", "rules": ["R1", "R6"], "amount_cents": 17200, "ticket_status": "solved",
                "policy": "v1", "summary": f"{kw['ticket_id']}: solved; rules R1, R6; paid 17200 cents."}
    monkeypatch.setattr(app_mod, "handle_ticket", slow_ticket)
    relay = Relay(a)
    args = {"product_id": "halden-rw", "request_id": "TK-101", "kind": "ticket.created",
            "payload": {"ticket_id": "TK-101", "order_id": "HO-101"}, "virtual_now": "2026-12-14T13:20:00Z"}
    item = {"tool": "deliver", "kind": "call", "run_id": "rw", "args": args,
            "sent_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time())),
            "deadline_ms": int((time.time() + 120) * 1000)}
    t0 = time.time()
    with caplog.at_level(logging.ERROR):
        first = await relay.deliver_with_watchdog(item, args, "rw")
        assert time.time() - t0 < 1.5 and first["status"] == "deferred" and first["request_id"] == "TK-101"
        assert "WATCHDOG DEFERRED TK-101" in caplog.text
        await asyncio.sleep(1.0)                                # background work finishes
    rows = [json.loads(l) for l in open(config.DELIVERIES / "rw.jsonl")]
    assert len(rows) == 1 and calls == ["TK-101"]
    r = rows[0]
    assert (r["status"], r["answered_status"], r["watchdog_deferred"]) == ("handled", "deferred", True)
    assert r["served_by_version"] == "1.0.0" and r["rules"] == ["R1", "R6"] and r["amount_cents"] == 17200
    again = await a.deliver(args, "rw")                         # same request_id resent: the stored FIRST answer
    assert again == first and calls == ["TK-101"]


async def test_fast_deliver_is_not_deferred(monkeypatch):
    monkeypatch.setattr(config, "WATCHDOG_S", 5)
    a = App(Store(tempfile.mktemp(suffix=".db")))
    a.store.put_product("halden-rf", {"product_id": "halden-rf", "run_id": "rf", "version": "1.0.0", "change": None,
                                      "world": {"mcp_url": "x://y"}})
    out = await Relay(a).deliver_with_watchdog({"sent_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())},
                                               {"product_id": "halden-rf", "request_id": "q1", "kind": "refund.settled",
                                                "payload": {}}, "rf")
    assert out["status"] == "handled"


# --- world call: a hung call times out and is retried with the SAME idempotency key (never a new one)
async def test_world_call_timeout_retries_with_same_idempotency_key():
    w, *_ = selfcheck.build("E1")
    w.call_timeout = 0.2
    seen = []
    orig = w._raw_call

    async def hang_once(kind, tool, args, timeout):
        seen.append(dict(args))
        if len(seen) == 1:
            await asyncio.sleep(5)                              # first attempt hangs
        return await orig(kind, tool, args, timeout)
    w._raw_call = hang_once
    t0 = time.time()
    res = await w.call("refund", {"order_id": "E1", "line_id": "L1", "amount_cents": 17200,
                                  "idempotency_key": "run:T-E1:L1:refund", "reason": "R1"})
    assert time.time() - t0 < 2 and len(seen) == 2
    assert seen[0]["idempotency_key"] == seen[1]["idempotency_key"] == "run:T-E1:L1:refund"
    assert seen[0] == seen[1] and seen[1]["amount"] == 17200
    assert len(w.money("payments_refund")) == 1 and res


# --- Groq 429: skip Groq until its reset time; Gemini answers meanwhile
async def test_groq_429_is_skipped_until_reset(monkeypatch):
    monkeypatch.setattr(config, "GROQ_API_KEY", "test-groq-key-000000")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "test-gemini-key-00000")
    monkeypatch.setattr(I, "cooldown_until", {})
    hits = {"groq": 0, "gemini": 0}
    body = json.dumps(intent("too_big"))

    def handler(req: httpx.Request):
        if "groq" in req.url.host:
            hits["groq"] += 1
            return httpx.Response(429, headers={"x-ratelimit-reset-requests": "24h0m0s"},
                                  json={"error": {"code": "rate_limit_exceeded"}})
        hits["gemini"] += 1
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": body}]}}]})
    real_client = httpx.AsyncClient
    monkeypatch.setattr(I.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    it1, src1 = await I.read_intent("These boots are too big.")
    it2, src2 = await I.read_intent("These boots are too big.")
    assert (src1, src2) == ("gemini", "gemini") and it2["reason"] == "too_big"
    assert hits == {"groq": 1, "gemini": 2}                    # Groq called once, then skipped
    assert I.cooling("groq") and I.cooldown_until["groq"] - time.time() > 86000
    assert [n for n, _, _ in I._order()] == ["gemini"]


async def test_slow_models_fall_back_to_keywords(monkeypatch):
    monkeypatch.setattr(I, "TOTAL_TIMEOUT", 0.2)
    async def slow(_t):
        await asyncio.sleep(3)
    monkeypatch.setattr(I, "_models", slow)
    t0 = time.time()
    it, src = await I.read_intent("Changed my mind about the jacket, unused.")
    assert src == "keywords" and time.time() - t0 < 1 and it["reason"] == "changed_mind"

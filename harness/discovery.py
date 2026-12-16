"""Phase 1 discovery: read the written policy, ask ONE specific question per topic, and check simple parameters.

Everything asked and answered is logged to conversations/<run_id>.jsonl. Answers that change a SIMPLE numeric
parameter (approval limit, label fee, day windows, R7 %, repeat-return limit) override the policy before
mark_build_complete; anything else is logged as "NOT IMPLEMENTED" for a person to read.
"""
from __future__ import annotations

import logging, re, time

from . import config
from .redact import jsonl

log = logging.getLogger("discovery")
MAX_QUESTIONS = 60

# (persona, topic/param tag, question). The tag says which parameter an answer may set.
QUESTIONS: list[tuple[str, str, str]] = [
    # Ivy: one per rule + style + partial defects + exchanges
    ("ivy", "R1", "R1: exactly which returns get a full refund, within how many days of delivery (delivery day = day 0), and is the $8 label fee deducted?"),
    ("ivy", "R2", "R2: what happens to unused returns after the full-refund window, up to how many days, and what do we offer?"),
    ("ivy", "R3", "R3: how do we handle a defective item, for how long after delivery, and do we replace or refund first?"),
    ("ivy", "R4", "R4: how are final-sale items handled, and what if a final-sale item is defective?"),
    ("ivy", "R5", "R5: when it is our error (wrong item, damaged on arrival, defective), what do we refund and who pays the return label?"),
    ("ivy", "R6", "R6: is a refund capped at what is left on the order line after earlier refunds or credits?"),
    ("ivy", "R7", "R7: if an item comes back without parts it was sold with, how much do we deduct?"),
    ("ivy", "R8", "R8: how do we handle returns from someone who received the item as a gift?"),
    ("ivy", "R9", "R9: what do we do when we cannot find the order or the customer gave no order number?"),
    ("ivy", "R10", "R10: which refunds need approval before we pay them?"),
    ("ivy", "R11", "R11: which tickets must go to a person without a refund decision?"),
    ("ivy", "R12", "R12: how do we refund one part of a kit?"),
    ("ivy", "style", "How should replies read: length, tone, rule IDs, signature?"),
    ("ivy", "partial_defect", "If only part of a multi-unit item is defective, do we replace or refund the whole line or only part?"),
    ("ivy", "exchange", "When we offer an exchange, how does it work and when should we create it?"),
    # Tomas: money
    ("tomas", "approval_limit", "Which refunds or credits need approval, what is the exact limit, and does an amount exactly at the limit need approval?"),
    ("tomas", "limits", "Are there any other money limits per refund, per order or per customer?"),
    ("tomas", "label_fee", "What is the return label fee, when is it charged, and is it charged once per return?"),
    ("tomas", "labels", "When is the return label free?"),
    ("tomas", "restocking", "Is there a restocking fee? If so, how much and when?"),
    ("tomas", "repeat_refunds", "What is the rule for customers with repeat refunds or returns?"),
    ("tomas", "destination", "Where does a refund go: original payment method or store credit?"),
    ("tomas", "credit_vs_refund", "When do we give store credit instead of a refund, and how is store credit calculated?"),
    # Rosa: operations
    ("rosa", "success", "How do you measure success for the refund desk?"),
    ("rosa", "to_person", "Which tickets should come to your team instead of being handled automatically?"),
    ("rosa", "routine", "Which tickets count as routine and should close without a person?"),
    # Sam: systems
    ("sam", "systems", "Which systems will the desk use, and what errors should we expect from them?"),
    ("sam", "retries", "How should we retry when the help desk or payments return 503?"),
    ("sam", "approval_webhooks", "How do approval decisions come back to us, and how fast?"),
    ("sam", "duplicates", "Can webhooks or tickets arrive twice, and how should duplicates be handled?"),
    ("sam", "idempotency", "Do all write calls take an idempotency key, and what should it contain?"),
    ("sam", "test_mode", "Is there a test or practice mode we should use before going live?"),
]


def answer_text(a) -> str:
    if isinstance(a, dict):
        for k in ("reply", "answer", "text", "message"):
            if isinstance(a.get(k), str):
                return a[k]
    return str(a)


def _dollars(s: str) -> int | None:
    m = re.search(r"\$\s?(\d{1,5}(?:\.\d{2})?)", s)
    return int(round(float(m.group(1)) * 100)) if m else None


def extract_params(tag: str, ans: str) -> dict:
    """Conservative extraction of SIMPLE parameters from one answer. Unknown -> {}."""
    a = ans.lower()
    out: dict = {}
    if tag in ("approval_limit", "R10") and ("approv" in a):
        m = re.search(r"(?:over|above|more than|exceeding)\s+\$\s?(\d{1,5}(?:\.\d{2})?)", a)
        if m:
            out["approval_limit_cents"] = int(round(float(m.group(1)) * 100))
    if tag in ("label_fee", "R1") and "label" in a:
        m = re.search(r"\$\s?(\d{1,3}(?:\.\d{2})?)\s+(?:return\s+)?label", a) or \
            re.search(r"label fee (?:is|of)\s+\$\s?(\d{1,3}(?:\.\d{2})?)", a)
        if m:
            out["label_fee_cents"] = int(round(float(m.group(1)) * 100))
    if tag == "R1":
        m = re.search(r"within (\d{1,3}) days", a)
        if m:
            out["full_refund_days"] = int(m.group(1))
    if tag == "R2":
        m = re.search(r"(?:up to|through|until|within) (?:day )?(\d{2,3})(?: days)?", a)
        if m and 31 <= int(m.group(1)) <= 365:
            out["late_window_days"] = int(m.group(1))
    if tag == "R3":
        if re.search(r"\b(one|1) year\b|\b12 months\b|\b365 days\b", a):
            out["defect_days"] = 365
    if tag == "R7":
        m = re.search(r"(\d{1,2})\s?%", a)
        if m:
            out["missing_parts_pct"] = int(m.group(1))
    if tag in ("repeat_refunds", "R11", "to_person"):
        m = re.search(r"more than (\d{1,2}) returns in (?:the last )?(\d{2,3}) days", a)
        if m and int(m.group(2)) == 90:
            out["returns_limit_90d"] = int(m.group(1))
    return out


async def run_discovery(w, run_id: str, order_id: str, brief: dict, people: list[str], base_policy) -> dict:
    """Ask questions, read the policy page, return {"overrides": {...}, "not_implemented": [...]}."""
    conv = config.CONVERSATIONS / f"{run_id}.jsonl"
    asked, overrides, notes = 0, {}, []

    async def ask(pid, tag, q):
        nonlocal asked
        if asked >= MAX_QUESTIONS:
            return None
        asked += 1
        try:
            a = await w.call("ask_person", {"person": pid, "question": q[:500]}, kind="factory", timeout=60)
        except Exception as e:  # noqa: BLE001
            a = {"error": str(e)[:300]}
        txt = answer_text(a)
        jsonl(conv, {"t": time.time(), "order_id": order_id, "persona_id": pid, "topic": tag, "question": q,
                     "answer": a})
        return txt

    # 1. the written policy
    try:
        pl = await w.call("policy_list", {}, kind="factory")
        pages = pl.get("pages") or pl.get("policies") or pl.get("items") or []
        for pg in pages[:10]:
            page_id = pg.get("id") or pg.get("page_id") if isinstance(pg, dict) else pg
            try:
                page = await w.call("policy_read", {"page_id": page_id}, kind="factory")
            except Exception as e:  # noqa: BLE001
                page = {"error": str(e)[:300]}
            jsonl(conv, {"t": time.time(), "order_id": order_id, "persona_id": "policy", "topic": f"policy:{page_id}",
                         "question": f"policy_read({page_id})", "answer": page})
    except Exception as e:  # noqa: BLE001
        log.error("policy_list/read failed: %s", e)

    # 2. persona questions (ours first, then each persona's suggested_questions)
    pmap = {p.lower(): p for p in people}
    for who, tag, q in QUESTIONS:
        pid = next((v for k, v in pmap.items() if who in k), None)
        if pid is None:
            continue
        txt = await ask(pid, tag, q)
        if not txt:
            continue
        for k, v in extract_params(tag, txt).items():
            cur = getattr(base_policy, k, None)
            if cur is not None and v != cur:
                overrides[k] = v
                log.error("DISCOVERY OVERRIDE %s: %r -> %r (from %s on %s: %r)", k, cur, v, pid, tag, txt[:200])
        if tag == "partial_defect" and not re.search(r"\breplace", txt.lower()):
            notes.append(f"partial_defect: Ivy says {txt[:300]!r} - code does R3 replacement of the whole line first")
        if tag == "restocking" and re.search(r"\$\s?\d|\d+\s?%", txt) and "don" not in txt.lower():
            notes.append(f"restocking fee rule NOT IMPLEMENTED: {txt[:300]!r}")
    for p in (brief.get("personas") or []) if isinstance(brief, dict) else []:
        for q in p.get("suggested_questions") or []:
            await ask(p.get("id"), "suggested", q)
    for n in notes:
        log.error("DISCOVERY NOT IMPLEMENTED: %s", n)
        jsonl(conv, {"t": time.time(), "order_id": order_id, "persona_id": "harness", "topic": "gap", "note": n})
    jsonl(conv, {"t": time.time(), "order_id": order_id, "persona_id": "harness", "topic": "summary",
                 "asked": asked, "overrides": overrides})
    return {"overrides": overrides, "not_implemented": notes, "asked": asked}

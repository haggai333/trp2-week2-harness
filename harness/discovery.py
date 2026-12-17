"""Phase 1 discovery: read the written policy, ask ONE specific question per topic, and check simple parameters.

Everything asked and answered is logged to conversations/<run_id>.jsonl. Answers that change a SIMPLE numeric
parameter (approval limit, label fee, day windows, R7 %, repeat-return limit) override the policy before
mark_build_complete; anything else is logged as "NOT IMPLEMENTED" for a person to read.
"""
from __future__ import annotations

import asyncio, logging, re, time

from . import config
from .redact import jsonl

log = logging.getLogger("discovery")
MAX_QUESTIONS = 60

# (persona, topic/param tag, question). The tag says which parameter an answer may set.
QUESTIONS: list[tuple[str, str, str]] = [
    # Ivy: one per rule + style + partial defects + exchanges
    # Short, ONE-topic questions in the policy's own words: the people answer by keyword, and long questions that
    # mention other rules ("defective", "refund window") got the wrong clause in run 2 (R2, R4, R5, R6, R7 missed).
    ("ivy", "R1", "R1 Return window: how many days do customers have for a full refund?"),
    ("ivy", "R2", "R2 Late returns: what do we offer for a late return?"),
    ("ivy", "R3", "R3 Defects: how do we handle a defective item?"),
    ("ivy", "R4", "R4 Final sale: can final-sale items be returned?"),
    ("ivy", "R5", "R5 Shipping: who pays for return shipping and the label?"),
    ("ivy", "R6", "R6 Cap: what is the most a refund or credit can be?"),
    ("ivy", "R7", "R7 Incomplete returns: what if an item comes back incomplete?"),
    ("ivy", "R8", "R8 Gifts: what does a gift recipient get?"),
    ("ivy", "R9", "R9 Identification: what does a return need before we act?"),
    ("ivy", "R10", "R10 Approval: which refunds wait for approval?"),
    ("ivy", "R11", "R11 Hand to a person: which tickets go to a person?"),
    ("ivy", "R12", "R12 Kits: how is a returned kit part refunded?"),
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


RULE_TITLES = {"R1": "Return window", "R2": "Late returns", "R3": "Defects", "R4": "Final sale", "R5": "Shipping",
               "R6": "Cap", "R7": "Incomplete returns", "R8": "Gifts", "R9": "Identification", "R10": "Approval",
               "R11": "Hand to a person", "R12": "Kits"}


def on_topic(tag: str, txt: str) -> bool:
    """A rule question is answered when the reply quotes that rule (e.g. 'R6 Cap.')."""
    if tag not in RULE_TITLES:
        return True
    return bool(re.search(r"\b" + tag + r"\b", txt) or re.search(r"\b" + RULE_TITLES[tag].lower() + r"\b", txt.lower()))


def rephrasings(tag: str) -> list[tuple[str, str]]:
    """Other ways to ask about one rule when the first reply was about something else: (persona, question)."""
    t = RULE_TITLES[tag]
    return [("ivy", f"What does {tag} {t} say?"), ("ivy", f"Tell me the {t} rule."), ("tomas", f"{tag} {t}: what is the rule?")]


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


async def run_discovery(w, run_id: str, order_id: str, brief: dict, people: list[str], base_policy,
                        deadline_s: float | None = None) -> dict:
    """Ask questions, read the policy page, return {"overrides": {...}, "not_implemented": [...], "cut": bool}.

    deadline_s: overall budget. Once it is spent no new question is asked and an in-flight one is abandoned;
    the decisions are made from the answers so far (run 3: discovery must never block mark_build_complete)."""
    conv = config.CONVERSATIONS / f"{run_id}.jsonl"
    asked, overrides, notes = 0, {}, []
    loop = asyncio.get_running_loop()
    t_end = loop.time() + deadline_s if deadline_s else None
    cut = {"at": None}

    def left() -> float | None:
        return None if t_end is None else t_end - loop.time()

    async def bounded(coro):
        """Run one world call within what is left of the deadline (TimeoutError when spent)."""
        rem = left()
        if rem is not None and rem <= 0:
            coro.close()
            raise asyncio.TimeoutError
        return await (asyncio.wait_for(coro, rem) if rem is not None else coro)

    async def ask(pid, tag, q):
        nonlocal asked
        if asked >= MAX_QUESTIONS:
            return None
        if left() is not None and left() <= 0:
            cut["at"] = cut["at"] or asked
            return None
        asked += 1
        try:
            a = await bounded(w.call("ask_person", {"person": pid, "question": q[:500]}, kind="factory", timeout=60))
        except asyncio.TimeoutError:
            cut["at"] = cut["at"] or asked
            a = {"error": "discovery deadline reached; question abandoned"}
        except Exception as e:  # noqa: BLE001
            a = {"error": str(e)[:300]}
        txt = answer_text(a)
        jsonl(conv, {"t": time.time(), "order_id": order_id, "persona_id": pid, "topic": tag, "question": q,
                     "answer": a})
        return txt

    # 1. the written policy
    try:
        pl = await bounded(w.call("policy_list", {}, kind="factory"))
        pages = pl.get("pages") or pl.get("policies") or pl.get("items") or []
        for pg in pages[:10]:
            page_id = pg.get("id") or pg.get("page_id") if isinstance(pg, dict) else pg
            try:
                page = await bounded(w.call("policy_read", {"page_id": page_id}, kind="factory"))
            except asyncio.TimeoutError:
                cut["at"] = cut["at"] or 0
                break
            except Exception as e:  # noqa: BLE001
                page = {"error": str(e)[:300]}
            jsonl(conv, {"t": time.time(), "order_id": order_id, "persona_id": "policy", "topic": f"policy:{page_id}",
                         "question": f"policy_read({page_id})", "answer": page})
    except asyncio.TimeoutError:
        cut["at"] = cut["at"] or 0
        log.error("policy_list/read cut by the discovery deadline")
    except Exception as e:  # noqa: BLE001
        log.error("policy_list/read failed: %s", e)

    # 2. persona questions (ours first, then each persona's suggested_questions)
    pmap = {p.lower(): p for p in people}
    def persona(who):
        return next((v for k, v in pmap.items() if who in k), None)

    # pass 1: every base question, then each persona's suggested_questions
    answers: dict[str, tuple[str, str]] = {}            # tag -> (persona, answer text)
    for who, tag, q in QUESTIONS:
        pid = persona(who)
        if pid is None:
            continue
        txt = await ask(pid, tag, q)
        if txt:
            answers[tag] = (pid, txt)
    suggested: list[str] = []
    for p in (brief.get("personas") or []) if isinstance(brief, dict) else []:
        for q in p.get("suggested_questions") or []:
            t = await ask(p.get("id"), "suggested", q)
            if t:
                suggested.append(t)
    # pass 2: a rule whose reply was about something else is asked again, differently (budget permitting)
    for tag in RULE_TITLES:
        if tag not in answers or on_topic(tag, answers[tag][1]):
            continue
        hit = next((t for t in suggested if on_topic(tag, t) and re.search(r"\b" + tag + r"\b", t)), None)
        if hit:
            answers[tag] = ("suggested", hit)
            continue
        for who2, q2 in rephrasings(tag):
            log.info("discovery: %s answer was off-topic; asking again: %s", tag, q2)
            pid2 = persona(who2)
            t2 = await ask(pid2, tag, q2) if pid2 else None
            if t2 and on_topic(tag, t2):
                answers[tag] = (pid2, t2)
                break
        if not on_topic(tag, answers[tag][1]):
            notes.append(f"{tag} {RULE_TITLES[tag]}: no person stated this rule; following the policy page")
    # use the final answers
    for tag, (pid, txt) in answers.items():
        for k, v in extract_params(tag, txt).items():
            cur = getattr(base_policy, k, None)
            if cur is not None and v != cur:
                overrides[k] = v
                log.error("DISCOVERY OVERRIDE %s: %r -> %r (from %s on %s: %r)", k, cur, v, pid, tag, txt[:200])
        if tag == "partial_defect" and not re.search(r"\breplace", txt.lower()):
            notes.append(f"partial_defect: Ivy says {txt[:300]!r} - code does R3 replacement of the whole line first")
        if tag == "restocking" and "restock" in txt.lower() and re.search(r"\$\s?\d|\d+\s?%", txt) \
                and not re.search(r"\b(no|don'?t|never|not)\b[^.]{0,30}restock", txt.lower()):   # run 2: fired on R5's $8
            notes.append(f"restocking fee rule NOT IMPLEMENTED: {txt[:300]!r}")
    if cut["at"] is not None:
        n = (f"DISCOVERY CUT: {deadline_s:.0f} s deadline reached after {cut['at']} questions; "
             f"decisions use the answers so far, unasked topics follow the policy page")
        log.error(n)
        jsonl(conv, {"t": time.time(), "order_id": order_id, "persona_id": "harness", "topic": "cut", "note": n})
    for n in notes:
        log.error("DISCOVERY NOT IMPLEMENTED: %s", n)
        jsonl(conv, {"t": time.time(), "order_id": order_id, "persona_id": "harness", "topic": "gap", "note": n})
    jsonl(conv, {"t": time.time(), "order_id": order_id, "persona_id": "harness", "topic": "summary",
                 "asked": asked, "overrides": overrides, "cut": cut["at"] is not None})
    return {"overrides": overrides, "not_implemented": notes, "asked": asked, "cut": cut["at"] is not None}

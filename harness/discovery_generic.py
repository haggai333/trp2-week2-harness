"""Discovery for a shop without a hand-tested question list (any product not on the Halden engine).

What Halden taught us (runs 2-3): people answer SHORT questions about ONE topic, phrased in the shop's own words;
long questions that mention several rules get the wrong answer. So:

1. Read every policy page (policy_list / policy_read), logged as written-policy lines.
2. Plan the questions, in priority order, within MAX_QUESTIONS and the deadline:
   a. one question per policy SECTION, in the page's own words ("S1 Skips: what is the rule exactly?"), to the
      person whose role fits the section's words (money -> finance, cutoffs -> kitchen/operations, ...);
   b. the topics a new desk always needs (CORE): success measure, what goes to a person, approval limit and
      channel, refunds, credits, cutoffs, time zone, scheduled reports (what, when, where), errors and retries,
      duplicates, test mode, reply signature, and to EVERY person "anything a new system usually gets wrong here?";
   c. each person's suggested_questions, verbatim (duplicates of a question already planned are skipped).
   Up to PARALLEL questions are in flight at once, never two to the same person (Halden run 3 needed ~9 s per
   answer: 26 questions in 229 s one at a time). Safety net: a rate-limit answer (429 / "rate limit" / "too
   many") or an answer slower than SLOW_S drops discovery to ONE question at a time for the rest of the run
   ("DISCOVERY SERIAL FALLBACK", logged and noted in the conversation); a question refused by a rate limit is
   asked once more, serially.
3. Follow-ups, asked next, one topic each, at most FOLLOWUPS_PER_ANSWER per answer and never on a follow-up's
   answer except to route it: "ask X" / "X decides" -> the same question to X; an amount with a limit -> "is
   exactly that amount over the limit?"; a time without a zone -> "which time zone?"; "channel" without a name ->
   "what is the channel's exact name?"; an exception -> "which cases exactly?"; another number -> "every case?".
4. Every question and answer is logged to conversations/<run_id>.jsonl with its topic and the code fields it was
   meant to fill ("fields"): the mold builder (harness/mold.py) turns every answer sentence into fields with a
   source line and an exact quote; a code field a question was asked for but no answer stated becomes DEFAULT with
   the reason "asked on L<n> but no answer stated it".
The deadline is soft (no new question once spent; an in-flight one is abandoned) and unasked topics are logged.
"""
from __future__ import annotations

import asyncio, unicodedata, logging, re, time

from .mold import stock_answer
from . import config
from .discovery import MAX_QUESTIONS, answer_text
from .redact import jsonl

log = logging.getLogger("discovery")
FOLLOWUPS_PER_ANSWER = 2
PARALLEL = 3            # questions in flight at once, to different people (Halden run 3: ~9 s per answer)
SLOW_S = 15.0           # an answer slower than this -> one question at a time for the rest of discovery
RATE_LIMITED = re.compile(r"\b429\b|rate.?limit|too many|slow down|throttl", re.I)
SECTION = re.compile(r"^\W*([A-Z]{1,3}\d{1,3})\b[\s.:)-]*([^.:\n]{2,60})")      # "S1 Skips." -> (S1, Skips)
HEADING = re.compile(r"^\s{0,3}#{1,4}\s+(.{2,60}?)\s*#*\s*$")

# role words -> topics they answer (matched against a person's id, role and display name)
ROLES = {
    "money": ("finance", "money", "account", "billing", "payment", "cfo", "controller", "approv", "refund", "invoice"),
    "ops": ("operation", "head", "manager", "director", "owner", "founder", "ceo", "lead"),
    "kitchen": ("kitchen", "fulfil", "warehouse", "logistic", "packing", "chef", "production", "delivery", "cutoff",
                "allergen", "swap"),
    "support": ("support", "service", "customer", "care", "agent", "cx", "helpdesk", "saved repl"),
    "it": ("it", "engineer", "tech", "system", "developer", "platform", "ops-eng", "sre"),
    "owner": ("owner", "founder", "ceo", "head"),
}
# topic, who (role group), question ({desk} = the shop's name for the desk), code fields it is meant to fill
CORE = [
    ("approval_limit", "money", "Which refunds or credits need approval first, and above what amount?",
     ["approval_limit_cents"]),
    ("approval_channel", "money", "In which team chat channel should approval requests go?", ["approval_channel"]),
    ("to_person", "ops", "Which {tickets} should go to a person instead of being handled automatically?",
     ["to_person_triggers"]),
    ("cutoffs", "kitchen", "What cutoffs or deadlines apply to changes customers ask for?", []),
    ("timezone", "kitchen", "Which time zone are your cutoffs and deadlines in?", ["shop_timezone"]),
    ("refunds", "money", "When does a customer get a refund to their payment method?", []),
    ("credits", "money", "When do you give store credit instead of a refund?", []),
    ("success", "owner", "How will you measure whether {desk} is doing a good job?", []),
    ("reports", "ops", "Which reports or summaries do you want from {desk}, and how often?", []),
    ("reports_channel", "ops", "Where should those reports or summaries be posted?", ["summary_channel"]),
    ("errors", "it", "What should {desk} do when one of your systems returns an error or is slow?", ["retry_on_503"]),
    ("duplicates", "it", "Can requests or messages arrive twice, and how should duplicates be handled?",
     ["duplicates"]),
    ("test_mode", "it", "Is there a test or practice mode to use before going live?", []),
    ("signature", "support", "How should replies to customers be signed?", ["reply_signature"]),
]
# role questions (19 Dec, run 01a28ee5 debrief: discovery 57, 3 of 7 hidden requirements never surfaced)
ROLE_EVERY = ("own_area", "How do you handle {tickets} in your area today, including the exceptions you make?")
ROLE = [("account_types", "ops", "How are some customers or accounts (business, office, gift, VIP) handled differently?"),
        ("never_arrived", "ops", "When a customer says an order never arrived, what do you do, and who decides?"),
        ("always_me", "money", "Which requests must always come to you, even small ones?"),
        ("deadlines", "kitchen", "What changes have a deadline? Give one example with the day, time and time zone.")]
GOTCHA = "Is there anything a new system usually gets wrong here?"
SECTION_ROLE = [("money", r"refund|credit|approv|pay|price|charge|fee|money|\$"),
                ("kitchen", r"cutoff|skip|pause|swap|deliver|week|box|pack|kitchen|address|ship"),
                ("support", r"reply|tone|sign|message|contact|complain"),
                ("ops", r".")]


def _norm(q: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", q.lower()))


def _sentence_with(text: str, pat: str) -> str:
    for s in re.split(r"(?<=[.!?])\s+|\n+", text):
        if re.search(pat, s, re.I):
            return s.strip()[:160]
    return text.strip()[:160]


class People:
    def __init__(self, brief: dict, hints: dict | None = None):
        """hints: role notes by first name or id from config/shops.json (e.g. Larkspur: aoife = accounts, approves
        large refunds), added to the persona's own role words for routing."""
        self.items = [p for p in (brief.get("personas") or []) if isinstance(p, dict) and p.get("id")]
        self.hints = {str(k).lower(): str(v) for k, v in (hints or {}).items()}

    def words(self, p) -> str:
        own = " ".join(str(p.get(k) or "") for k in ("id", "role", "display_name")).lower()
        plain = lambda x: "".join(c for c in unicodedata.normalize("NFKD", str(x).lower())  # noqa: E731
                                  if not unicodedata.combining(c))                          # Róisín -> roisin
        hint = self.hints.get(plain(p["id"])) or self.hints.get(plain(self.first_name(p))) or ""
        return (own + " " + hint.lower()).strip()

    def first_name(self, p) -> str:
        name = str(p.get("display_name") or p["id"]).split("·")[0].strip()
        return name.split()[0] if name else p["id"]

    def best(self, group: str) -> str | None:
        """The person whose role fits the topic group best; else the owner; else the first person."""
        for g in (group, "owner", "ops"):
            keys = ROLES.get(g, ())
            score = {p["id"]: sum(bool(re.search(r"\b" + re.escape(k), self.words(p))) for k in keys) for p in self.items}
            best = max(score.values(), default=0)
            if best:                                  # most matching role words; ties: the earlier persona
                return next(p["id"] for p in self.items if score[p["id"]] == best)
        return self.items[0]["id"] if self.items else None

    def named_in(self, text: str, besides: str) -> str | None:
        """'ask Jonah' / 'check with finance' / 'Jonah decides' -> that person's id (not the one who answered)."""
        t = text.lower()
        for p in self.items:
            if p["id"] == besides:
                continue
            names = {p["id"].lower(), self.first_name(p).lower()} | {w for w in re.findall(r"[a-z]+", str(p.get("role") or "").lower())
                                                                    if len(w) > 3 and w not in ("lead", "head", "team")}
            for n in names:
                if re.search(r"\b(ask|check with|talk to|speak to|that's for|that is for|up to|over to)\s+(the\s+)?"
                             + re.escape(n) + r"\b", t) or re.search(r"\b" + re.escape(n) + r"\b\s+(decides|knows|handles|owns)", t):
                    return p["id"]
        return None


def sections(body: str) -> list[tuple[str, str]]:
    """(label, text) per policy section: a rule line ("S1 Skips. ...") or a heading ("## Spoiled boxes") with the
    lines under it. A page without either is one section named by its first words."""
    out: list[list] = []
    for line in body.splitlines():
        m = SECTION.match(line)
        h = None if m else HEADING.match(line)
        if m:
            out.append([f"{m.group(1)} {m.group(2).strip()}", line])
        elif h:
            out.append([h.group(1).strip(), ""])
        elif out:
            out[-1][1] += "\n" + line
    if not out and body.strip():
        first = " ".join(re.findall(r"[A-Za-z0-9'$%-]+", body)[:5])
        out.append([first, body])
    return [(lab, txt) for lab, txt in out]


def plan(brief: dict, pages: list[tuple[str, str]], people: People) -> list[dict]:
    """The planned questions in priority order: {who, topic, question, fields, kind}."""
    sc = brief.get("scenario") if isinstance(brief.get("scenario"), dict) else {}
    desk = str(sc.get("title") or "the desk").strip()
    desk = desk if desk.lower().startswith("the ") else f"the {desk}"
    text = str(sc.get("instruction_md") or "").lower()
    tickets = "requests" if text.count("request") > text.count("ticket") else "tickets"
    out, seen = [], set()

    def add(who, topic, q, fields=(), kind="planned"):
        k = (who, _norm(q))                     # the same question may go to several people, never twice to one
        if who and k not in seen:
            seen.add(k)
            out.append({"who": who, "topic": topic, "question": q[:300], "fields": list(fields), "kind": kind})

    for page_id, body in pages:                                          # a. policy sections, the page's own words
        for label, text in sections(body):
            group = next(g for g, pat in SECTION_ROLE if re.search(pat, text, re.I))   # routed by what it says
            add(people.best(group), f"policy:{page_id}:{label.split()[0]}", f"{label}: what is the rule exactly?")
    for topic, group, q, fields in CORE:                                 # b. what every desk needs
        add(people.best(group), topic, q.format(desk=desk, tickets=tickets), fields, "core")
    for p in people.items:                                               # each person's own area
        add(p["id"], ROLE_EVERY[0], ROLE_EVERY[1].format(tickets=tickets), (), "core")
    for topic, group, q in ROLE:
        add(people.best(group), topic, q, (), "core")
    for p in people.items:                                               # asked to every person
        add(p["id"], "gotchas", GOTCHA, (), "core")
    for p in people.items:                                               # c. their own suggested questions
        for q in p.get("suggested_questions") or []:
            add(p["id"], "suggested", str(q), (), "suggested")
    return out


def followups(people: People, item: dict, who: str, ans: str, tz_known: bool) -> list[dict]:
    """At most FOLLOWUPS_PER_ANSWER follow-ups for one answer, one topic each, in priority order."""
    out = []
    topic = item["topic"]
    to = people.named_in(ans, who)
    if to:
        out.append({"who": to, "topic": topic, "fields": item["fields"], "kind": "routed",
                    "question": f"{item['question']} ({people.first_name(next(p for p in people.items if p['id'] == who))}"
                                f" said to ask you)"})
    if item["kind"] == "followup":
        return out[:1]
    money = re.search(r"\$\s?(\d[\d,]*(?:\.\d{2})?)", ans)
    if money and re.search(r"approv|limit|over|above|more than|exceed", ans, re.I):
        out.append({"who": who, "topic": topic, "fields": item["fields"], "kind": "followup",
                    "question": f"Does a refund of exactly ${money.group(1)} need approval too?"})
    tm = re.search(r"\b\d{1,2}(:\d{2})?\s?(am|pm)\b|\bnoon\b|\bmidnight\b", ans, re.I)
    if tm and not tz_known and not re.search(r"\b(utc|gmt|time zone|timezone|eastern|central|mountain|pacific|"
                                               r"[a-z]+/[a-z_]+)\b", ans, re.I):
        out.append({"who": who, "topic": "timezone", "fields": ["shop_timezone"], "kind": "followup",
                    "question": f"Which time zone is {tm.group(0)} in?"})
    if re.search(r"\bchannel\b", ans, re.I) and not re.search(r"#[\w-]+", ans):
        out.append({"who": who, "topic": topic, "fields": item["fields"], "kind": "followup",
                    "question": "What is that channel's exact name?"})
    exc = re.search(r"\b(except|unless|other than|apart from)\b", ans, re.I)
    if exc:
        out.append({"who": who, "topic": topic, "fields": item["fields"], "kind": "followup",
                    "question": f"Which cases exactly are the exceptions to: \"{_sentence_with(ans, exc.group(0))}\"?"})
    num = re.search(r"\b\d+\s?(%|percent|days?|hours?|weeks?|boxes|items|times)\b", ans, re.I)
    if num and not money:
        out.append({"who": who, "topic": topic, "fields": item["fields"], "kind": "followup",
                    "question": f"Does \"{_sentence_with(ans, re.escape(num.group(0)))}\" apply in every case?"})
    return out[:FOLLOWUPS_PER_ANSWER]


TZ_HINT = re.compile(r"\b([A-Z][a-z]+/[A-Z][A-Za-z_]+)\b|\b(utc|gmt|eastern|central|mountain|pacific) time\b", re.I)


async def run_generic_discovery(w, run_id: str, order_id: str, brief: dict, deadline_s: float | None = None,
                                max_questions: int = MAX_QUESTIONS) -> dict:
    conv = config.CONVERSATIONS / f"{run_id}.jsonl"
    max_questions = min(max_questions, int(getattr(w, "max_questions", max_questions) or max_questions))
    loop = asyncio.get_running_loop()
    t_end = loop.time() + deadline_s if deadline_s else None
    cut = {"at": None}
    left = lambda: None if t_end is None else t_end - loop.time()  # noqa: E731

    async def bounded(coro):
        rem = left()
        if rem is not None and rem <= 0:
            coro.close()
            raise asyncio.TimeoutError
        return await (asyncio.wait_for(coro, rem) if rem is not None else coro)

    # 1. the written policy
    pages: list[tuple[str, str]] = []
    try:
        pl = await bounded(w.call("policy_list", {}, kind="factory"))
        items = (pl.get("pages") or pl.get("policies") or pl.get("items") or []) if isinstance(pl, dict) else (pl or [])
        for pg in items[:10]:
            page_id = (pg.get("id") or pg.get("page_id")) if isinstance(pg, dict) else pg
            try:
                page = await bounded(w.call("policy_read", {"page_id": page_id}, kind="factory"))
            except asyncio.TimeoutError:
                cut["at"] = 0
                break
            except Exception as e:  # noqa: BLE001
                page = {"error": str(e)[:300]}
            pg2 = page.get("page") if isinstance(page, dict) and isinstance(page.get("page"), dict) else page
            body = (str(pg2.get("text") or pg2.get("body") or pg2.get("content") or "") if isinstance(pg2, dict)
                    else str(pg2))
            pages.append((str(page_id), body))
            jsonl(conv, {"t": time.time(), "order_id": order_id, "persona_id": "policy", "topic": f"policy:{page_id}",
                         "question": f"policy_read({page_id})", "answer": page})
    except asyncio.TimeoutError:
        cut["at"] = 0
    except Exception as e:  # noqa: BLE001
        log.error("policy_list/read failed: %s", e)

    # 2. plan, then ask in order; follow-ups go to the front of the queue
    from .shops import people_hints
    scenario = str(((brief.get("scenario") or {}) if isinstance(brief.get("scenario"), dict) else {}).get("id") or "")
    people = People(brief, people_hints(scenario))
    queue = plan(brief, pages, people)
    planned = len(queue)
    st = {"asked": 0, "routed": 0, "followups": 0, "tz": False, "limit": PARALLEL, "serial": None}
    answered: dict[str, list[str]] = {}
    done: set[tuple[str, str]] = set()
    busy: set[str] = set()                       # one question at a time per person
    wake = asyncio.Event()

    def serial(why: str) -> None:
        if st["limit"] == 1:
            return
        st["limit"], st["serial"] = 1, why
        n = f"DISCOVERY SERIAL FALLBACK: {why}; one question at a time from now on"
        log.error(n)
        jsonl(conv, {"t": time.time(), "order_id": order_id, "persona_id": "harness", "topic": "serial", "note": n})

    def take() -> dict | None:
        if len(busy) >= st["limit"]:
            return None
        for i, item in enumerate(queue):
            if item["who"] not in busy:
                return queue.pop(i)
        return None

    async def worker():
        while st["asked"] < max_questions and not st.get("stop"):
            item = take()
            if item is None:
                if not queue and not busy:
                    return
                wake.clear()
                try:
                    await asyncio.wait_for(wake.wait(), 1.0)
                except asyncio.TimeoutError:
                    pass
                continue
            key = (item["who"], _norm(item["question"]))
            if key in done or (item["topic"] == "timezone" and item["kind"] == "core" and st["tz"]):
                continue                                 # asked already / time zone already stated
            if left() is not None and left() <= 0:
                cut["at"] = cut["at"] if cut["at"] is not None else st["asked"]
                queue.insert(0, item)
                return
            done.add(key)
            busy.add(item["who"])
            st["asked"] += 1
            t0 = loop.time()
            try:
                a = await bounded(w.call("ask_person", {"person": item["who"], "question": item["question"]},
                                         kind="factory", timeout=60))
            except asyncio.TimeoutError:
                cut["at"] = st["asked"]
                a = {"error": "discovery deadline reached; question abandoned"}
            except Exception as e:  # noqa: BLE001
                a = {"error": str(e)[:300]}
            finally:
                busy.discard(item["who"])
            took = loop.time() - t0
            err = str(a.get("error")) if isinstance(a, dict) and a.get("error") else ""
            if "question_limit" in err:            # the world client's hard cap: never more questions
                st["asked"] -= 1
                st["stop"] = True
                continue
            limited = bool(err and RATE_LIMITED.search(err))
            if limited:
                serial(f"ask_person to {item['who']} was rate-limited ({err[:120]})")
                if not item.get("retried"):
                    done.discard(key)
                    queue.insert(0, {**item, "retried": True})      # asked once more, serially
            elif took > SLOW_S and cut["at"] is None:
                serial(f"ask_person to {item['who']} took {took:.0f} s (over {SLOW_S:.0f} s)")
            txt = answer_text(a) if not err else ""
            jsonl(conv, {"t": time.time(), "order_id": order_id, "persona_id": item["who"], "topic": item["topic"],
                         "question": item["question"], "answer": a, "fields": item["fields"], "kind": item["kind"]})
            if txt and stock_answer(txt) and item["kind"] != "reask":
                # a canned line, not an answer: ask once more in other words (counts against the question limit)
                queue.insert(0, {**item, "kind": "reask", "question": (
                    f"Sorry, to be specific: {item['question']} What exactly is the rule you follow?")[:300]})
                txt = ""
            if txt:
                answered.setdefault(item["topic"], []).append(item["who"])
                st["tz"] = st["tz"] or bool(TZ_HINT.search(txt))
                fu = followups(people, item, item["who"], txt, st["tz"])
                st["routed"] += sum(f["kind"] == "routed" for f in fu)
                st["followups"] += len(fu)
                queue[0:0] = fu                          # asked next
            wake.set()

    await asyncio.gather(*(worker() for _ in range(max(1, min(PARALLEL, len(people.items) or 1)))))
    asked, routed, n_follow = st["asked"], st["routed"], st["followups"]
    unasked = [f"{q['topic']} ({q['who']}): {q['question']}" for q in queue]
    if cut["at"] is not None or unasked:
        n = (f"DISCOVERY {'CUT' if cut['at'] is not None else 'LIMIT'}: {asked} questions asked "
             f"({'deadline ' + str(int(deadline_s or 0)) + ' s' if cut['at'] is not None else str(max_questions) + ' question limit'}); "
             f"{len(unasked)} planned questions not asked: " + "; ".join(unasked[:12]))
        log.error(n)
        jsonl(conv, {"t": time.time(), "order_id": order_id, "persona_id": "harness", "topic": "cut", "note": n})
    missing = [t for t, *_ in CORE if t not in answered]
    if missing:
        n = f"no answer on: {', '.join(missing)} (the mold uses the stated default for each, with the reason)"
        jsonl(conv, {"t": time.time(), "order_id": order_id, "persona_id": "harness", "topic": "gap", "note": n})
    summary = {"serial_fallback": st["serial"], "asked": asked, "planned": planned, "followups": n_follow, "routed": routed,
               "policy_pages": len(pages), "cut": cut["at"] is not None, "unasked": len(unasked),
               "core_unanswered": missing}
    jsonl(conv, {"t": time.time(), "order_id": order_id, "persona_id": "harness", "topic": "summary", **summary,
                 "overrides": {}})
    log.info("DISCOVERY %s: %s", run_id, summary)
    return {"overrides": {}, "not_implemented": [], **summary}

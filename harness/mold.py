"""Mold: the product's decisions, each with its value, where it came from, and why (PLAN_FINALS step 4).

GENERIC: nothing here is written for one shop. The mold is built from logged FILES only:
  B1      the brief from `view` (docs/brief_<run>.json, scenario instruction)
  L<n>    line n of the discovery log conversations/<run>.jsonl: the policy pages read and every ask_person answer
  C1      the change order text (docs/change_order_<run>.json)
A model reads those numbered lines and proposes fields: {name, value, line, quote, reason}. The model only
PROPOSES; code decides what is accepted:
  * the quote must appear on the cited line (else the field is rejected and logged);
  * a number must appear in its quote ($8 -> 800 cents, 15% -> 15, 1 year -> 365 days), and most words of a text
    value must appear in its quote (else rejected: a model cannot invent a value);
  * if a PERSON said the quoted sentence, the field cites the earliest person who did, even when the model cited
    the policy page (people's answers come first); "the policy page says the same" is added when it does;
  * every field the code reads (CODE_FIELDS) that is not accepted becomes DEFAULT, with a value chosen without
    knowing the shop (no fee, no bonus, every refund waits for approval...) and the reason.
Field sources: conversation:<file>#L<n> | policy:<page>@<file>#L<n> | brief:<file> | change_order:<file> | DEFAULT.
check_mold re-verifies every citation from the files.
"""
from __future__ import annotations

import copy
import json, logging, re, time
from dataclasses import fields as dc_fields
from pathlib import Path

from . import config
from .policy import Policy

log = logging.getLogger("mold")

SOURCE_RE = re.compile(r"^(conversation:\S+#L\d+|policy:\S+@\S+#L\d+|brief:\S+|change_order:\S+|DEFAULT)$")
NOT_PEOPLE = ("policy", "harness")

# What the product code reads. (name, type, meaning for the model, default when nobody states it, why that default).
# A default may name another field ("=full_refund_days"). Defaults are chosen without knowing the shop.
CODE_FIELDS = [
    ("full_refund_days", "days", "days after delivery in which an unused item gets a full refund", 30,
     "no full-refund window stated; 30 days is the harness's assumption and is flagged as an open question"),
    ("holiday_full_refund_days", "days", "full-refund window for holiday-season deliveries, only if the shop states a "
     "separate one", "=full_refund_days", "no separate holiday window stated, so it equals the full-refund window"),
    ("late_window_days", "days", "last day (counted from delivery) a late return is still accepted for store credit "
     "or exchange", "=full_refund_days", "no late-return window stated, so nothing is accepted after the full-refund "
     "window"),
    ("late_credit_bonus_pct", "percent", "bonus percent added to store credit for a late return", 0,
     "no bonus on late-return credit stated, so none is added"),
    ("label_fee_cents", "cents", "return label fee deducted from a refund", 0, "no return label fee stated, so none "
     "is deducted"),
    ("missing_parts_pct", "percent", "percent deducted when an item comes back without some of its parts", 0,
     "no deduction for missing parts stated, so none is made"),
    ("defect_days", "days", "how long after delivery a defect is covered", "=full_refund_days",
     "no defect cover period stated, so defects are covered only inside the full-refund window"),
    ("approval_limit_cents", "cents", "a single refund or credit ABOVE this amount waits for approval", 0,
     "no approval limit stated, so every refund or credit waits for a person's approval (the safe choice)"),
    ("returns_limit_90d", "count", "a customer with MORE than this many returns in 90 days goes to a person", 999,
     "no repeat-return limit stated, so repeat returns are not sent to a person for that reason"),
    ("restocking_fee_cents", "cents", "restocking fee deducted from a refund", 0, "no restocking fee stated, so none "
     "is charged"),
    ("holiday_window", "text", "delivery dates (from - to) that get holiday_full_refund_days, only if stated", None,
     "no holiday window stated, so every delivery uses the full-refund window"),
    ("approval_channel", "text", "team chat channel where approvals are requested (name without '#')", None,
     "no approval channel stated: approvals cannot be requested, so money above the limit goes to a person"),
    ("to_person_triggers", "list", "situations that must be handed to a person instead of handled automatically",
     [], "no hand-to-a-person rule stated; the desk still sends what it cannot decide to a person"),
    ("reply_signature", "text", "how customer replies are signed", None,
     "no signature stated; replies are signed with the shop's name from the brief"),
    ("shop_timezone", "text", "the shop's time zone for deadlines and cutoffs (IANA name, e.g. America/Chicago)", None,
     "no time zone stated: deadlines with an explicit offset are used as given; others are taken as UTC"),
    ("summary_channel", "text", "team chat channel where the shop wants a daily summary of the desk's work "
     "(name without '#')", None, "no summary channel stated: daily summaries are recorded and returned, not posted"),
    ("money_unit", "text", "unit of money amounts in the shop's systems", "integer US cents",
     "not stated by a person; the world's tool schemas take integer minor units, so all money is cents"),
    ("retry_on_503", "text", "how to retry when a service answers 503 / unavailable",
     "retry after 1, 2, 4, 8 s with the same idempotency key",
     "not stated by a person; the harness retries with backoff and never changes the idempotency key"),
    ("duplicates", "text", "how duplicate tickets / webhooks / requests are handled",
     "dedupe deliver on request_id, webhooks on webhook-id and approval_id",
     "not stated by a person; resends happen, so every entry point is deduped"),
    ("idempotency_key", "text", "what an idempotency key on a write call contains",
     "{run_id}:{ticket_id}:{line_id}:{action}",
     "not stated by a person; one key per logical money call, built once and reused on every retry"),
]
CODE_NAMES = [c[0] for c in CODE_FIELDS]
# Words the model may use for other decisions (any other snake_case name is allowed too).
VOCABULARY = ["refund_destination", "late_return_offer", "after_late_window", "defect_first_action",
              "final_sale_returnable", "our_error_cases", "our_error_free_label_and_shipping",
              "label_fee_once_per_return", "refund_cap", "gift_recipient_gets", "identification_needed",
              "identification_missing_action", "approval_exactly_at_limit_waits", "reply_style", "success_measure",
              "delivery_day_is_day_0", "prices_include_tax", "partial_defect"]

SYSTEM = """You turn a shop's logged sources into fields for software that will apply its rules.
You get numbered SENTENCES (S1, S2, ...), each from a source line (B1 = the client's brief, L<n> = a policy page or a
person's answer, C1 = a change order). For EVERY sentence, list the fields it states. One sentence may state several
facts: give one field per fact. If a sentence states no rule the software must follow (small talk, background, a
status remark), mark it not_rule.
Return JSON only:
{"sentences": [{"s": "S3", "not_rule": false,
                "fields": [{"name": snake_case, "rule": rule id or topic (e.g. "R5") or "",
                            "value": number | true/false | short text | list of short texts,
                            "quote": the EXACT words of this sentence that state it, "reason": one short sentence}]}],
 "unanswered": [{"name": snake_case, "asked_lines": ["L12"], "note": what was asked but no sentence states}]}
Rules:
- Only state what the sentence says. Never guess. Copy quotes exactly from the sentence.
- Text values: a few words taken from the sentence itself (do not paraphrase).
- Money: integer CENTS ($8 -> 800, $250 -> 25000). Days and percents: integers (1 year -> 365).
- Use these names when they apply. Code fields (the software reads these):
%CODE%
  Other names you may use: %VOCAB%. Any other rule gets your own clear snake_case name.
- Keep the same name for the same fact in different sentences.
"""


# ---------------------------------------------------------------------------------------------------- sources
def _answer_text(a) -> str:
    if isinstance(a, dict):
        if isinstance(a.get("page"), dict):
            return str(a["page"].get("text") or "")
        if a.get("error"):
            return ""
        for k in ("reply", "answer", "text", "message"):
            if isinstance(a.get(k), str):
                return a[k]
        return ""
    return a if isinstance(a, str) else ""


def _rel(p: Path) -> str:
    try:
        return str(p.resolve().relative_to(config.ROOT))
    except ValueError:
        return str(p)


def _norm(s: str) -> str:
    s = (s or "").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", s).strip().rstrip(".").lower()


def load_conversation(path: Path) -> list[dict]:
    rows = []
    for n, line in enumerate(path.read_text().splitlines(), 1):
        if line.strip():
            r = json.loads(line)
            r["_line"] = n
            r["_text"] = _answer_text(r.get("answer"))
            rows.append(r)
    return rows


def brief_text(brief) -> str:
    if not isinstance(brief, dict):
        return ""
    sc = brief.get("scenario") if isinstance(brief.get("scenario"), dict) else {}
    return str(sc.get("instruction_md") or brief.get("instruction_md") or "")


class Sources:
    """The numbered lines the model sees, and the citation each id stands for."""

    def __init__(self, conversation: Path, brief: Path | None = None, change_order: Path | None = None):
        self.conv_file = _rel(conversation)
        self.rows = load_conversation(conversation)
        self.by_id: dict[str, dict] = {}
        if brief and brief.exists():
            self.by_id["B1"] = {"id": "B1", "kind": "brief", "who": "brief", "text": brief_text(json.loads(brief.read_text())),
                                "source": f"brief:{_rel(brief)}"}
        for r in self.rows:
            if not r["_text"] or r.get("persona_id") == "harness":
                continue
            who = r.get("persona_id")
            if who == "policy":
                page = str(r.get("topic", "policy")).split(":", 1)[-1]
                src = f"policy:{page}@{self.conv_file}#L{r['_line']}"
            else:
                src = f"conversation:{self.conv_file}#L{r['_line']}"
            self.by_id[f"L{r['_line']}"] = {"id": f"L{r['_line']}", "kind": "policy" if who == "policy" else "person",
                                            "who": who, "topic": r.get("topic"), "question": r.get("question"),
                                            "text": r["_text"], "source": src}
        self.change = None
        if change_order and change_order.exists():
            co = json.loads(change_order.read_text())
            self.change = co
            self.by_id["C1"] = {"id": "C1", "kind": "change", "who": "change order", "text": co.get("request_text") or "",
                                "source": f"change_order:{_rel(change_order)}"}

    def prompt_lines(self, ids) -> str:
        out = []
        for i in ids:
            s = self.by_id[i]
            if s["kind"] == "person":
                out.append(f"[{i}] {s['who']} was asked ({s['topic']}): {s['question']}\n    answer: {s['text']}")
            elif s["kind"] == "policy":
                out.append(f"[{i}] written policy page:\n{s['text']}")
            else:
                out.append(f"[{i}] {s['who']}:\n{s['text']}")
        return "\n".join(out)

    def asked_lines(self) -> list[dict]:
        return [s for s in self.by_id.values() if s["kind"] == "person"]


# ---------------------------------------------------------------------------------------------------- checks
_WORDS = re.compile(r"[a-z0-9]+")


_CUR_PRE = r"(?:[$€£]|(?:us|eur|usd|gbp)\s?)"
_CUR_POST = r"(?:\s?(?:dollars?|euros?|eur|usd|pounds?|gbp|quid|bucks?))"
_AMT = r"(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?"
_MONEY_RE = re.compile(rf"{_CUR_PRE}\s?{_AMT}|{_AMT}{_CUR_POST}\b|{_AMT}\s?(?:cents?|c|p|pence)\b", re.I)


def money_in_quote(quote: str) -> set[int]:
    """Every money amount written in a quote, in cents: "€300.00" / "300 euro" / "$1,200.50" / "EUR 50" / "75 cents".
    A bare number with no currency is not money. A rule's cents value must be one of these to be accepted."""
    out = set()
    for m in _MONEY_RE.finditer(quote or ""):
        g = m.groups()
        if g[0] is not None or g[2] is not None:             # currency before or after: major units
            whole, frac = (g[0], g[1]) if g[0] is not None else (g[2], g[3])
            out.add(int(whole.replace(",", "")) * 100 + int((frac or "0").ljust(2, "0")))
        elif g[4] is not None:                               # "75 cents": minor units
            out.add(int(g[4].replace(",", "")))
    return out


STOCK = re.compile(r"^\s*(at \d{1,2}:\d{2}:|ask me about\b|i only know about\b|that'?s for \w+|nothing comes to mind)"
                   r"|ask me about anything specific", re.I)


def stock_answer(text: str) -> bool:
    """A person's canned line instead of an answer ("Ask me about refunds…", "At 09:00: …")."""
    return bool(STOCK.search(text or ""))


def value_supported(name: str, value, quote: str) -> bool:
    """A model may not invent a value: numbers must be in the quote, most words of a text value too."""
    q = _norm(quote)
    if isinstance(value, bool) or value is None:
        return True
    if isinstance(value, (int, float)):
        v = float(value)
        if name.endswith("_cents"):
            return int(round(v)) in money_in_quote(quote)
        nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", q.replace(",", ""))]
        if v in nums:
            return True
        words = {"one": 1, "two": 2, "three": 3}
        for m in re.finditer(r"(\d+|one|two|three) (year|month|week)s?", q):
            k = float(words.get(m.group(1), m.group(1)) if not m.group(1).isdigit() else m.group(1))
            if v in (k * 365, k * 30, k * 7):
                return True
        return False
    items = value if isinstance(value, list) else [value]
    qw = set(_WORDS.findall(q))
    for it in items:
        w = [x for x in _WORDS.findall(_norm(str(it))) if len(x) > 3]
        if w and sum(x in qw or any(y.startswith(x[:5]) for y in qw) for x in w) / len(w) < 0.6:
            return False
    return True


def _quote_on(text: str, quote: str) -> bool:
    return bool(quote) and _norm(quote) in _norm(text)


# ---------------------------------------------------------------------------------------------------- sentences
def sentences(text: str) -> list[str]:
    """Sentences of a source text (3+ words; short headings like 'R6 Cap.' are dropped)."""
    out = []
    for part in re.split(r"(?<=[.!?])\s+|\n+", text or ""):
        part = part.strip()
        if len(_WORDS.findall(part.lower())) >= 3 and not re.fullmatch(r"[A-Z]{1,3}\d{1,3}\b[^.]{0,40}\.", part):
            out.append(part)
    return out


def sentence_table(src: Sources, ids: list[str]) -> list[dict]:
    """Unique sentences in source order: {sid, line, text}. A sentence repeated on several lines is listed once, at
    its first line; accept() then re-cites it to the earliest PERSON who said it."""
    seen, out = set(), []
    for i in ids:
        for sent in sentences(src.by_id[i]["text"]):
            k = _norm(sent)
            if k and k not in seen:
                seen.add(k)
                out.append({"sid": f"S{len(out) + 1}", "line": i, "text": sent})
    return out


def _sentence_prompt(src: Sources, table: list[dict]) -> str:
    out, last = [], None
    for t in table:
        if t["line"] != last:
            s = src.by_id[t["line"]]
            head = (f"[{t['line']}] {s['who']} was asked ({s.get('topic')}): {s.get('question')}" if s["kind"] == "person"
                    else f"[{t['line']}] {'written policy page' if s['kind'] == 'policy' else s['who']}")
            out.append(head)
            last = t["line"]
        out.append(f"  {t['sid']}: {t['text']}")
    return "\n".join(out)


async def extract(src: Sources, ask_model, system: str, table: list[dict], label: str, extracted_by: list,
                  rejected: list, open_q: list, intro: str = "") -> tuple[dict, list, list]:
    """Ask for every sentence; ask again once for sentences the model skipped. Returns (fields, not_rules,
    unanswered). Sentences with no accepted field that are not small talk go to open_questions."""
    fields: dict[str, dict] = {}
    by_sid = {t["sid"]: t for t in table}
    answered: dict[str, bool] = {}          # sid -> has an accepted field / is not a rule
    not_rules: list[str] = []
    unanswered: list = []
    todo = list(table)
    for attempt in range(2):
        if not todo:
            break
        try:
            data, meta = await ask_model(system, intro + "Sentences:\n" + _sentence_prompt(src, todo))
            extracted_by.append({"version": label, "pass": "sentences" if attempt == 0 else "skipped sentences",
                                 "sentences": len(todo), **meta})
        except Exception as e:  # noqa: BLE001
            log.error("MOLD MODEL FAILED (%s, %s)", label, e)
            open_q.append({"field": None, "source": "DEFAULT", "question": f"model extraction failed ({e})"})
            break
        unanswered += [u for u in (data.get("unanswered") or []) if isinstance(u, dict)]
        for e in data.get("sentences") or []:
            t = by_sid.get(str(e.get("s") or "").strip()) if isinstance(e, dict) else None
            if t is None:
                continue
            props = [{**f, "line": t["line"]} for f in (e.get("fields") or []) if isinstance(f, dict)]
            got = accept(src, props, {t["line"]}, rejected, fields)
            if got:
                answered[t["sid"]] = True
            elif e.get("not_rule"):
                if src.by_id[t["line"]]["kind"] in ("policy", "change") or any(
                        x["kind"] in ("policy", "change") and _quote_on(x["text"], t["text"]) for x in src.by_id.values()):
                    rejected.append({"name": None, "line": t["line"], "value": None, "quote": t["text"][:200],
                                     "why": "a policy or change-order sentence cannot be 'not a rule'"})
                else:
                    answered[t["sid"]] = True
                    not_rules.append(t["text"])
        todo = [t for t in table if t["sid"] not in answered and t["sid"] not in {e.get("s") for e in
                                                                                   data.get("sentences") or [] if
                                                                                   isinstance(e, dict)}]
    for t in table:
        if t["sid"] not in answered:
            open_q.append({"field": None, "source": src.by_id[t["line"]]["source"],
                           "question": f"no field for: \"{t['text']}\""})
    return fields, not_rules, unanswered


FILL = """These code fields have no value yet: %MISSING%.
For each one, if ANY sentence below states it, return it (quote exact words of that sentence). If none states it,
leave it out. Return JSON: {"sentences": [{"s": "S3", "fields": [...]}]}
"""


async def _fill_code(src: Sources, ask_model, system: str, table: list[dict], fields: dict, names: list[str],
                     rejected: list, extracted_by: list, label: str) -> None:
    missing = [n for n in names if n not in fields]
    kinds = {n: t for n, t, *_ in CODE_FIELDS}
    if missing and all(kinds.get(n) in ("days", "percent", "cents", "count") for n in missing):
        # numbers only: show only sentences that contain a number (a weaker fallback model finds them more easily)
        table = [t for t in table if re.search(r"\d|\b(one|two|three|four|five|ten)\b", t["text"].lower())]
    if not missing or not table:
        return
    try:
        data, meta = await ask_model(system, FILL.replace("%MISSING%", ", ".join(missing)) + "Sentences:\n" +
                                     _sentence_prompt(src, table))
        extracted_by.append({"version": label, "pass": "code fields", **meta})
    except Exception as e:  # noqa: BLE001
        log.error("MOLD CODE-FIELD PASS FAILED (%s)", e)
        return
    by_sid = {t["sid"]: t for t in table}
    for e in data.get("sentences") or []:
        t = by_sid.get(str(e.get("s") or "").strip()) if isinstance(e, dict) else None
        if t is None:
            continue
        props = [{**f, "line": t["line"]} for f in (e.get("fields") or []) if isinstance(f, dict)
                 and str(f.get("name")) in missing]
        accept(src, props, {t["line"]}, rejected, fields)


# ---------------------------------------------------------------------------------------------------- build
def _default(name: str) -> tuple[object, str]:
    for n, _t, _d, dv, why in CODE_FIELDS:
        if n == name:
            return dv, why
    raise KeyError(name)


RULE_ID = re.compile(r"^\W*([A-Z]{1,3}\d{1,3})\b")


def rule_of(src: Sources, quote: str) -> str:
    """The rule id written at the start of the source line that holds the quote (e.g. 'R6 Cap. A refund ...'),
    looked up on the policy pages first, then in people's answers. '' when the shop does not number its rules."""
    q = _norm(quote)
    for kind in ("policy", "person"):
        for s in src.by_id.values():
            if s["kind"] != kind:
                continue
            for line in s["text"].splitlines():
                if q and q in _norm(line):
                    m = RULE_ID.match(line)
                    if m:
                        return m.group(1)
    return ""


def accept(src: Sources, proposed: list[dict], allowed_ids: set[str], rejected: list[dict],
           out: dict | None = None) -> dict:
    """Turn the model's proposals into fields in `out`, keeping only what the cited lines support. Returns the fields
    accepted by THIS call (a repeat of a known field with the same value counts as accepted)."""
    out = {} if out is None else out
    added: dict[str, dict] = {}
    for p in proposed if isinstance(proposed, list) else []:
        name = re.sub(r"[^a-z0-9_]", "_", str(p.get("name") or "").strip().lower()).strip("_")
        line, quote, value = str(p.get("line") or "").strip().strip("[]"), str(p.get("quote") or ""), p.get("value")
        why, moved = None, ""
        if name and not line and not quote:
            continue                         # the model lists it as not stated: it becomes DEFAULT below
        if line in allowed_ids and not _quote_on(src.by_id[line]["text"], quote):
            # wrong line, right words: re-cite to the first allowed line that really holds the quote
            hit = next((i for i in allowed_ids if _quote_on(src.by_id[i]["text"], quote)), None)
            if hit:
                moved, line = f"model cited {line}; the quote is on {hit}", hit
        if not name:
            why = "no name"
        elif line not in allowed_ids:
            why = f"cites {line!r}, not a source line"
        elif not _quote_on(src.by_id[line]["text"], quote):
            why = f"quote not on {line}"
        elif not value_supported(name, value, quote):
            why = f"value {value!r} not in the quote"
        elif name in out and out[name]["value"] == value:
            added[name] = out[name]          # the same fact again (often a person repeating the page)
            continue
        elif name in out:
            why = f"conflicts with {out[name]['source']} value {out[name]['value']!r} (first kept)"
        if why:
            rejected.append({"name": name, "line": line, "value": value, "quote": quote[:200], "why": why})
            log.warning("MOLD FIELD REJECTED %s: %s", name, why)
            continue
        s = src.by_id[line]
        # people first: the earliest person line that says the same words wins over the page or a later person
        person = next((x for x in src.by_id.values() if x["kind"] == "person" and _quote_on(x["text"], quote)), None)
        page = next((x for x in src.by_id.values() if x["kind"] == "policy" and _quote_on(x["text"], quote)), None)
        if s["kind"] in ("person", "policy") and person is not None:
            s = person
        if s["kind"] == "person":
            reason = f"{s['who']} (asked about {s['topic']}) said it"
            if page:
                reason += "; the policy page says the same"
        elif s["kind"] == "policy":
            asked = [x["id"] for x in src.asked_lines() if str(p.get("rule") or "~") in str(x.get("topic"))]
            reason = "written policy page; no person stated it" + (f" (asked on {', '.join(asked[:3])})" if asked else "")
        else:
            reason = f"{s['who']} says it"
        if moved:
            reason += f" ({moved})"
        if p.get("reason"):
            reason += f". {str(p['reason']).strip()}"
        model_rule = str(p.get("rule") or "")
        rule = rule_of(src, quote) or (model_rule if RULE_ID.match(model_rule) and not re.match(r"^[SLBC]\d+$", model_rule)
                                       else "")
        out[name] = added[name] = {"rule": rule, "value": value, "source": s["source"],
                                   "quote": quote.strip(), "reason": reason}
    return added


def _resolve_defaults(fields: dict, unanswered: list, open_q: list, only: list[str] | None = None) -> None:
    for name in (only if only is not None else CODE_NAMES):
        if name in fields:
            continue
        dv, why = _default(name)
        if isinstance(dv, str) and dv.startswith("="):
            dv = fields[dv[1:]]["value"]
        asked = next((u for u in unanswered if isinstance(u, dict) and u.get("name") == name), None)
        if asked and asked.get("asked_lines"):
            why += f"; asked on {', '.join(map(str, asked['asked_lines'][:3]))} but no answer stated it"
        fields[name] = {"rule": "", "value": dv, "source": "DEFAULT", "reason": why}
        if "assumption" in why or (asked and name not in ("money_unit", "retry_on_503", "duplicates", "idempotency_key")):
            open_q.append({"field": name, "question": f"confirm {name} = {dv!r}", "source": "DEFAULT"})


def apply_shop_config(fields: dict, shop: str, open_q: list) -> None:
    """The shop's configured time zone (config/shops.json, e.g. Larkspur Pantry = Europe/Dublin) wins over what was
    read from people: "Irish time" is not a zone name, and cutoffs must never fall back to UTC. Kept as stated when
    it already names the same zone; otherwise replaced by a DEFAULT whose reason quotes what was said."""
    from .shops import shop as shop_conf, timezone_name
    tz = timezone_name(shop)
    if not tz:
        return
    cur = fields.get("shop_timezone") or {}
    if cur.get("source") != "DEFAULT" and cur.get("value") == tz:
        return
    said = (f"; discovery read {cur.get('value')!r} from {cur.get('source')} (\"{cur.get('quote', '')}\")"
            if cur.get("source") not in (None, "DEFAULT") else "")
    fields["shop_timezone"] = {"rule": cur.get("rule", ""), "value": tz, "source": "DEFAULT",
                               "reason": f"set from config/shops.json ({shop_conf(shop).get('source') or 'scenario config'}): "
                                         f"the shop's time zone is {tz}{said}"}
    if said:
        open_q.append({"field": "shop_timezone", "source": "DEFAULT",
                       "question": f"people said {cur.get('value')!r}; config says {tz}: confirm the shop time zone"})


async def build_mold(product_id: str, run_id: str, conversation: Path, brief: Path | None = None,
                     change_order: Path | None = None, order: Path | None = None, ask_model=None,
                     shop: str = "", frozen: dict | None = None) -> dict:
    """ask_model(system, user) -> (json, meta). Default: harness.llm.json_chat (Groq, then Gemini).
    frozen: the mold already built for this product. Its 1.0.0 is kept as it is (not extracted again) when a change
    order arrives: re-extracting moved full_refund_days 7 -> 30 in BOTH Larkspur runs, so the committed
    policy/1.0.0.json no longer matched the mold and v1.1.0 failed its own product test."""
    if ask_model is None:
        from .llm import json_chat as ask_model
    src = Sources(conversation, brief, change_order)
    open_q: list = []
    rejected: list = []
    extracted_by: list = []
    system = SYSTEM.replace("%CODE%", "\n".join(f"  {n} ({t}): {d}" for n, t, d, _v, _w in CODE_FIELDS)) \
                   .replace("%VOCAB%", ", ".join(VOCABULARY))
    old = ((frozen or {}).get("versions") or {}).get("1.0.0")
    if old and old.get("fields") and src.change is not None:
        v1 = copy.deepcopy(old["fields"])
        open_q = list(frozen.get("open_questions") or [])
        rejected = list(frozen.get("rejected_proposals") or [])
        extracted_by = list(frozen.get("extracted_by") or [])
        not_rules = list(frozen.get("not_rules") or [])
        log.info("MOLD %s: 1.0.0 kept as built (%d fields); only the change order is extracted", product_id, len(v1))
    else:
        for r in src.rows:   # the harness's own gap / cut notes from discovery
            if r.get("persona_id") == "harness" and r.get("topic") in ("gap", "cut"):
                open_q.append({"field": None, "question": r.get("note"),
                               "source": f"conversation:{src.conv_file}#L{r['_line']}"})
        if not any(r.get("persona_id") == "harness" and r.get("topic") == "summary" for r in src.rows):
            open_q.append({"field": None, "source": f"conversation:{src.conv_file}",
                           "question": f"discovery did not finish (no summary line; {len(src.asked_lines())} answers logged)"})
        # policy pages first, then people in the order asked, then the brief (people are re-cited first by accept())
        v1_ids = [i for i in src.by_id if src.by_id[i]["kind"] == "policy"] + \
                 [i for i in src.by_id if src.by_id[i]["kind"] == "person"] + [i for i in src.by_id if i == "B1"]
        table = sentence_table(src, v1_ids)
        v1, not_rules, unanswered = await extract(src, ask_model, system, table, "1.0.0", extracted_by, rejected, open_q)
        # discovery says which code fields each question was asked for: a field asked for and not stated gets a DEFAULT
        # whose reason names those lines (first, so it wins over the model's own unanswered list)
        asked_for: dict[str, list[str]] = {}
        for r in src.rows:
            if r.get("persona_id") not in NOT_PEOPLE and isinstance(r.get("fields"), list):
                for f in r["fields"]:
                    asked_for.setdefault(str(f), []).append(f"L{r['_line']}")
        unanswered = [{"name": n, "asked_lines": ls} for n, ls in asked_for.items()] + unanswered
        await _fill_code(src, ask_model, system, table, v1, CODE_NAMES, rejected, extracted_by, "1.0.0")
        _resolve_defaults(v1, unanswered, open_q)
        apply_shop_config(v1, shop, open_q)
    v1 = {k: v1[k] for k in CODE_NAMES if k in v1} | {k: v for k, v in sorted(v1.items()) if k not in CODE_NAMES}
    mold = {"mold_format": 2, "shop": shop, "product_id": product_id, "run_id": run_id,
            "built_from": {"brief": src.by_id.get("B1", {}).get("source", "").removeprefix("brief:") or None,
                           "conversation": src.conv_file, "order": _rel(order) if order else None,
                           "change_order": src.by_id.get("C1", {}).get("source", "").removeprefix("change_order:") or None},
            "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "versions": {"1.0.0": {"fields": v1}}, "open_questions": open_q, "rejected_proposals": rejected}
    if src.change is not None:
        ctable = sentence_table(src, ["C1"])
        known = "\n".join(f"  {k} = {json.dumps(f['value'], ensure_ascii=False)}" for k, f in v1.items())
        intro = ("The shop's current fields are below. These sentences are a CHANGE ORDER: give the fields each sentence "
                 "changes or adds (same name when it changes an existing field). A sentence saying the rest is "
                 "unchanged gets the field rest_unchanged = true.\nCurrent fields:\n" + known + "\n\n")
        changed, cn, _u = await extract(src, ask_model, system, ctable, "1.1.0", extracted_by, rejected, open_q, intro)
        await _fill_code(src, ask_model, system, ctable, changed, [n for n in CODE_NAMES if n not in changed],
                         rejected, extracted_by, "1.1.0")
        not_rules += cn
        rest = changed.pop("rest_unchanged", None)
        for k, f in changed.items():
            if not f.get("rule") and k in v1:
                f["rule"] = v1[k].get("rule", "")
        for k in [k for k in changed if k in v1 and changed[k]["value"] == v1[k]["value"]]:
            del changed[k]                   # restated, not changed
        mold["versions"]["1.1.0"] = {
            "inherits": "1.0.0", "inherits_source": src.by_id["C1"]["source"],
            "inherits_reason": (f"the change order says: \"{rest['quote']}\"" if rest and rest["value"] is True else
                                "DEFAULT: the change order does not say the rest is unchanged; unchanged fields are kept"),
            "effective_from": src.change.get("virtual_now"), "fields": changed}
        if not (rest and rest["value"] is True):
            open_q.append({"field": None, "source": "DEFAULT", "question": "does the rest of the policy stay the same?"})
    mold["not_rules"] = sorted(set(not_rules))
    mold["extracted_by"] = extracted_by
    return mold


def fields_of(mold: dict, version: str) -> dict:
    """All fields of a version, following 'inherits'."""
    v = mold["versions"][version]
    base = fields_of(mold, v["inherits"]) if v.get("inherits") else {}
    return {**base, **v["fields"]}


def policy_from_mold(mold: dict, version: str) -> Policy:
    """The rules code's Policy for a mold version (Policy attributes only; the rest is for the desk)."""
    names = {f.name for f in dc_fields(Policy)} - {"version", "policy_id"}
    vals = {k: f["value"] for k, f in fields_of(mold, version).items() if k in names}
    order = sorted(mold["versions"], key=lambda v: [int(x) for x in v.split(".")])
    return Policy(version=version, policy_id=f"v{order.index(version) + 1}", **vals)


def check_mold(mold: dict, root: Path | None = None) -> list[str]:
    """Problems with a mold (empty = good). Re-reads the cited files: every source has an allowed form, every
    cited line exists and holds the quote, every value is supported by its quote, every field has a reason."""
    root = root or config.ROOT
    errs = []
    convs: dict[str, list[dict]] = {}

    def text_of(src: str) -> str | None:
        m = re.match(r"^(?:conversation:|policy:[^@]+@)(\S+)#L(\d+)$", src)
        if m:
            path, n = m.group(1), int(m.group(2))
            p = root / path
            rows = convs.setdefault(path, load_conversation(p) if p.exists() else [])
            row = next((r for r in rows if r["_line"] == n), None)
            return None if row is None else row["_text"]
        if src.startswith("brief:"):
            p = root / src.split(":", 1)[1]
            return brief_text(json.loads(p.read_text())) if p.exists() else None
        if src.startswith("change_order:"):
            p = root / src.split(":", 1)[1]
            return (json.loads(p.read_text()).get("request_text") or "") if p.exists() else None
        return None

    for ver, v in mold.get("versions", {}).items():
        for name, f in v.get("fields", {}).items():
            where = f"{ver}.{name}"
            for k in ("value", "source", "reason"):
                if k not in f:
                    errs.append(f"{where}: missing {k}")
            src = str(f.get("source", ""))
            if not SOURCE_RE.match(src):
                errs.append(f"{where}: bad source {src!r}")
                continue
            if not str(f.get("reason", "")).strip():
                errs.append(f"{where}: empty reason")
            if src == "DEFAULT":
                continue
            text = text_of(src)
            if text is None:
                errs.append(f"{where}: cited {src} does not exist")
            elif not _quote_on(text, f.get("quote", "")):
                errs.append(f"{where}: quote not found in {src}")
            elif not value_supported(name, f.get("value"), f.get("quote", "")):
                errs.append(f"{where}: value {f.get('value')!r} not supported by its quote")
    for name in CODE_NAMES:
        if "1.0.0" in mold.get("versions", {}) and name not in mold["versions"]["1.0.0"]["fields"]:
            errs.append(f"1.0.0.{name}: code field missing")
    return errs


# ---------------------------------------------------------------------------------------------------- YAML
def _scalar(v) -> str:
    return json.dumps(v, ensure_ascii=False)   # JSON scalars are valid YAML (strings double-quoted)


def to_yaml(obj, indent: int = 0) -> str:
    """Small YAML writer for dicts / lists / scalars (no dependency)."""
    pad = "  " * indent
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = k if re.fullmatch(r"[A-Za-z_][\w-]*", str(k)) else _scalar(str(k))
            if isinstance(v, (dict, list)) and v:
                out.append(f"{pad}{key}:")
                out.append(to_yaml(v, indent + 1))
            elif isinstance(v, dict):
                out.append(f"{pad}{key}: {{}}")
            elif isinstance(v, list):
                out.append(f"{pad}{key}: []")
            else:
                out.append(f"{pad}{key}: {_scalar(v)}")
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, dict) and v:
                inner = to_yaml(v, indent + 1).splitlines()
                out.append(f"{pad}- {inner[0].strip()}")
                out.extend(inner[1:])
            else:
                out.append(f"{pad}- {_scalar(v)}")
    return "\n".join(out)


def write_mold(mold: dict, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / "mold.yaml"
    head = ("# Mold: every decision with its value, source, quote and reason. Written by harness/mold.py from logged\n"
            "# files (a model proposes, code verifies each quote on its cited line); do not edit by hand.\n"
            "# source: conversation:<file>#L<n> | policy:<page>@<file>#L<n> | brief:<file> | change_order:<file>"
            " | DEFAULT\n")
    p.write_text(head + to_yaml(mold) + "\n")
    (out_dir / "mold.json").write_text(json.dumps(mold, indent=1, ensure_ascii=False) + "\n")   # for code
    return p

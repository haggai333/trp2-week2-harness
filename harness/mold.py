"""Mold: the product's decisions, each with its value, where it came from, and why (PLAN_FINALS step 4).

A mold is built from FILES only: the logged discovery conversation (conversations/<run>.jsonl, which also holds the
policy pages read), and for a change the exported change order (docs/change_order_<run>.json). Every field has:
  value   the decision
  source  conversation:<file>#L<n>  a person said it (line n of the conversation log)
          policy:<page>@<file>#L<n> only the written policy page says it (the page is logged on line n)
          change_order:<file>       the change order says it
          DEFAULT                   nobody stated it; the harness chose it (the reason says what and why)
  reason  the sentence quoted from the source, or for a DEFAULT what was asked and why this value
A person's answer wins over the policy page; a disagreement is recorded in the reason and in open_questions.

Field specs are per shop (SPECS). Only Halden Trail has one today; a shop without a spec gets no mold (logged).
"""
from __future__ import annotations

import json, re
from dataclasses import dataclass, field, fields as dc_fields, replace
from pathlib import Path

from . import config
from .policy import POLICY_V1, POLICY_V2, Policy

SOURCE_RE = re.compile(r"^(conversation:\S+#L\d+|policy:\S+@\S+#L\d+|change_order:\S+|DEFAULT)$")
NOT_PEOPLE = ("policy", "harness")


def _cents(m):
    return int(round(float(m.group(1)) * 100))


def _int(m):
    return int(m.group(1))


def _text(m):
    return m.group(1).strip()


def _true(_m):
    return True


@dataclass
class Spec:
    name: str
    rule: str
    patterns: list            # [(regex, converter)] tried on each source text
    default: object = None    # value if no source states it
    default_reason: str = ""  # why that default
    topics: tuple = ()        # discovery topics that asked about it (to explain a DEFAULT)
    policy_field: bool = False  # maps to a harness.policy.Policy attribute


HALDEN_V1 = [
    # --- numbers the rules code reads (harness.policy.Policy)
    Spec("full_refund_days", "R1", [(r"within (\d{1,3}) days of delivery get a full refund", _int)], 30,
         topics=("R1",), policy_field=True),
    Spec("holiday_full_refund_days", "R1", [], 30,
         "v1 has no separate holiday window, so it equals the R1 window (30 days); the change order sets it",
         topics=("R1",), policy_field=True),
    Spec("late_window_days", "R2", [(r"day \d{1,3} to day (\d{1,3})", _int)], 60, topics=("R2",), policy_field=True),
    Spec("late_credit_bonus_pct", "R2", [], 0,
         "v1 states no bonus on late-return store credit, so none is added; the change order sets one",
         topics=("R2", "credit_vs_refund"), policy_field=True),
    Spec("label_fee_cents", "R5", [(r"\$(\d{1,3}(?:\.\d\d)?) label fee", _cents)], 800,
         topics=("R5", "label_fee"), policy_field=True),
    Spec("missing_parts_pct", "R7", [(r"(\d{1,2})% deduction", _int)], 15, topics=("R7",), policy_field=True),
    Spec("defect_days", "R3", [(r"covered for (?:1|one) year", lambda m: 365)], 365, topics=("R3",), policy_field=True),
    Spec("approval_limit_cents", "R10", [(r"above \$(\d{1,5}(?:\.\d\d)?) waits for approval", _cents)], 25000,
         topics=("R10", "approval_limit"), policy_field=True),
    Spec("returns_limit_90d", "R11", [(r"more than (\d{1,2}) returns by the same customer in the last 90 days", _int)],
         3, topics=("R11", "repeat_refunds"), policy_field=True),
    # --- decisions the desk code follows
    Spec("delivery_day_is_day_0", "R1", [(r"day of delivery is day 0", _true)], True, topics=("R1",)),
    Spec("prices_include_tax", "R1", [(r"Prices include tax", _true)], True, topics=("R1",)),
    Spec("full_refund_condition", "R1", [(r"(Unused items in original condition)", _text)], "unused, original condition",
         topics=("R1",)),
    Spec("refund_destination", "R1", [(r"full refund to the (original payment method)", _text),
                                      (r"Refunds go to the (original payment method)", _text)],
         "original payment method", topics=("destination",)),
    Spec("late_return_offer", "R2", [(r"get (store credit or an exchange), not a refund", _text)],
         "store credit or an exchange", topics=("R2", "exchange")),
    Spec("after_late_window", "R2", [(r"After day \d{1,3}, (no return unless R3 applies)", _text)],
         "no return unless R3 applies", topics=("R2",)),
    Spec("defect_first_action", "R3", [(r"(Offer a replacement first; if it is out of stock or declined, refund the "
                                        r"item in full)", _text)], "replacement first, else full refund", topics=("R3",)),
    Spec("defect_covers_worn_items", "R3", [(r"worn or not", _true)], True, topics=("R3",)),
    Spec("partial_defect", "R3", [(r"(only part[^.]*defect[^.]*)", _text)], "replace the whole line first (R3)",
         "nobody said how a partly defective multi-unit item is handled; the harness treats it as an R3 defect of the "
         "whole line (DESIGN_NOTES assumption 4)", topics=("partial_defect",)),
    Spec("final_sale_returnable", "R4", [(r"Final-sale items (cannot be returned unless defective)", _text)],
         "only if defective", topics=("R4",)),
    Spec("our_error_cases", "R5", [(r"Halden Trail's error \(([^)]+)\)", lambda m: [s.strip() for s in
                                                                                   m.group(1).split(",")])],
         ["wrong item", "damaged on arrival", "defective"], topics=("R5", "labels")),
    Spec("our_error_free_label_and_shipping", "R5", [(r"the label is free and the original shipping fee is refunded",
                                                       _true)], True, topics=("R5", "labels")),
    Spec("label_fee_once_per_return", "R5", [(r"deducted once per return", _true)], True, topics=("R5", "label_fee")),
    Spec("restocking_fee_cents", "R5", [(r"restocking fee (?:of|is) \$(\d{1,3}(?:\.\d\d)?)", _cents)], 0,
         "no restocking fee is charged: neither the policy page nor any answer names one", topics=("restocking",)),
    Spec("refund_cap", "R6", [(r"never exceeds (what was paid for the returned items, less anything already refunded "
                               r"on them)", _text)], "paid for the returned items less already refunded",
         topics=("R6",)),
    Spec("gift_recipient_gets", "R8", [(r"gift recipient gets (store credit only)", _text)], "store credit only",
         topics=("R8",)),
    Spec("identification_needed", "R9", [(r"needs (an order number or an email that matches the order)", _text)],
         "order number or matching email", topics=("R9",)),
    Spec("identification_missing_action", "R9", [(r"Without either, (ask the customer and take no other action)",
                                                   _text)], "ask the customer, no other action", topics=("R9",)),
    Spec("approval_channel", "R10", [(r"approval in #([\w-]+)", _text)], "refund-approvals", topics=("R10",)),
    Spec("approval_exactly_at_limit_waits", "R10", [(r"\$\d{1,5} exactly does not", lambda m: False)], False,
         topics=("R10", "approval_limit")),
    Spec("to_person_triggers", "R11", [(r"Hand to a person\. ([^\n]+)", lambda m: [s.strip(" .") for s in
                                                                                   m.group(1).split(";")])],
         ["injury or safety", "legal threat", "open payment dispute", "repeat returns"], topics=("R11", "to_person")),
    Spec("kit_part_refund", "R12", [(r"refunded at (kit price × part list price ÷ the sum of the kit's list prices)",
                                     _text)], "kit price x part list price / sum of kit list prices", topics=("R12",)),
    Spec("reply_style", "style", [(r"Replies are (plain and short, name the clause)", _text)], "short, name the rule",
         topics=("style",)),
    Spec("reply_signature", "style", [(r'sign "([^"]+)"', _text)], "Halden Trail Support", topics=("style",)),
    Spec("success_measure", "success", [(r"(at least \d{1,3}% of routine tickets closed without a person, and zero "
                                         r"refunds that break the policy)", _text)], "", topics=("success", "routine")),
    Spec("retry_on_503", "systems", [], "retry after 1, 2, 4, 8 s with the same idempotency key",
         "not asked of Sam in this run; the brief lists 503 faults on the services, so the harness retries with "
         "backoff and never changes the idempotency key", topics=("retries", "systems")),
    Spec("duplicates", "systems", [], "dedupe deliver on request_id, webhooks on webhook-id and approval_id",
         "not asked of Sam in this run; the Sim Hours contract says resends happen, so every entry point is deduped",
         topics=("duplicates", "approval_webhooks")),
    Spec("idempotency_key", "systems", [], "{run_id}:{ticket_id}:{line_id}:{action}",
         "not asked of Sam in this run; one key per logical money call, built once and reused on every retry",
         topics=("idempotency",)),
    Spec("money_unit", "systems", [], "integer US cents",
         "not stated by a person; the world's tool schemas take integer minor units, so all money is cents",
         topics=("systems",)),
]

HALDEN_V2 = [   # the change order: only what it changes
    Spec("holiday_full_refund_days", "R1", [(r"get (\d{1,3}) days for a full refund", _int)], policy_field=True),
    Spec("holiday_window", "R1", [(r"delivered from (\w+ \d{1,2} to \w+ \d{1,2})", _text)]),
    Spec("late_credit_bonus_pct", "R2", [(r"(\d{1,2})% bonus", _int)], policy_field=True),
    Spec("late_credit_bonus_after_label_fee", "R2", [(r"bonus on the credit amount, after the label fee", _true)]),
    Spec("approval_limit_cents", "R10", [(r"approval limit drops to \$(\d{1,5}(?:\.\d\d)?)", _cents)],
         policy_field=True),
]

SPECS = {"halden-trail": (HALDEN_V1, HALDEN_V2)}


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


def _sentence(text: str, start: int, end: int) -> str:
    a = max(text.rfind(". ", 0, start), text.rfind("\n", 0, start))
    b_dot, b_nl = text.find(". ", end), text.find("\n", end)
    b = min([x for x in (b_dot, b_nl) if x != -1], default=len(text))
    return text[a + 1 if a != -1 else 0:b + 1 if b == b_dot and b != -1 else b].strip()


def _rel(p: Path) -> str:
    try:
        return str(p.resolve().relative_to(config.ROOT))
    except ValueError:
        return str(p)


def load_conversation(path: Path) -> list[dict]:
    rows = []
    for n, line in enumerate(path.read_text().splitlines(), 1):
        if line.strip():
            r = json.loads(line)
            r["_line"] = n
            r["_text"] = _answer_text(r.get("answer"))
            rows.append(r)
    return rows


def _find(spec: Spec, rows: list[dict]):
    """First match among people's answers, and first match on a policy page: (row, value, sentence) or None."""
    person = page = None
    for r in rows:
        if not r["_text"] or r.get("persona_id") == "harness":
            continue
        for rx, conv in spec.patterns:
            m = re.search(rx, r["_text"])
            if m:
                hit = (r, conv(m), _sentence(r["_text"], m.start(), m.end()))
                if r.get("persona_id") == "policy":
                    page = page or hit
                else:
                    person = person or hit
                break
    return person, page


def _field(spec: Spec, rows: list[dict], conv_file: str, open_q: list) -> dict:
    person, page = _find(spec, rows)
    if person:
        r, v, s = person
        reason = f"{r['persona_id']} (asked about {r.get('topic')}): \"{s}\""
        if page and page[1] != v:
            reason += f"; the policy page says {page[1]!r}, the person's answer wins"
            open_q.append({"field": spec.name, "question": f"person says {v!r}, policy page says {page[1]!r}",
                           "source": f"conversation:{conv_file}#L{r['_line']}"})
        elif page:
            reason += "; the policy page says the same"
        return {"rule": spec.rule, "value": v, "source": f"conversation:{conv_file}#L{r['_line']}", "reason": reason}
    if page:
        r, v, s = page
        page_id = str(r.get("topic", "policy")).split(":", 1)[-1]
        asked = [x for x in rows if x.get("topic") in spec.topics and x.get("persona_id") not in NOT_PEOPLE]
        why = f"written policy page '{page_id}': \"{s}\""
        if asked:
            why += "; no person stated it (asked on " + ", ".join(f"L{x['_line']} ({x['persona_id']})"
                                                                for x in asked[:3]) + ")"
        return {"rule": spec.rule, "value": v, "source": f"policy:{page_id}@{conv_file}#L{r['_line']}", "reason": why}
    asked = [x for x in rows if x.get("topic") in spec.topics and x.get("persona_id") not in NOT_PEOPLE]
    if asked:
        ctx = "; asked on " + ", ".join(f"L{x['_line']} ({x['persona_id']}), reply: \"{x['_text'][:80]}\""
                                        for x in asked[:2])
    else:
        ctx = "; never asked in this run"
    reason = (spec.default_reason or "nobody stated it and the policy page does not say it") + ctx
    if not spec.default_reason:
        open_q.append({"field": spec.name, "question": f"{spec.rule}: confirm {spec.name} = {spec.default!r}",
                       "source": "DEFAULT"})
    return {"rule": spec.rule, "value": spec.default, "source": "DEFAULT", "reason": reason}


# ---------------------------------------------------------------------------------------------------- build
def build_mold(shop: str, product_id: str, run_id: str, conversation: Path,
               change_order: Path | None = None, order: Path | None = None) -> dict:
    if shop not in SPECS:
        raise KeyError(f"no mold spec for shop {shop!r}")
    v1_specs, v2_specs = SPECS[shop]
    conv_file = _rel(conversation)
    rows = load_conversation(conversation)
    open_q: list = []
    for r in rows:   # the harness's own gap / cut notes from discovery
        if r.get("persona_id") == "harness" and r.get("topic") in ("gap", "cut"):
            open_q.append({"field": None, "question": r.get("note"), "source": f"conversation:{conv_file}#L{r['_line']}"})
    asked = [r for r in rows if r.get("persona_id") not in NOT_PEOPLE]
    if not any(r.get("persona_id") == "harness" and r.get("topic") == "summary" for r in rows):
        open_q.append({"field": None, "source": f"conversation:{conv_file}",
                       "question": f"discovery did not finish (no summary line; {len(asked)} questions logged)"})
    v1 = {s.name: _field(s, rows, conv_file, open_q) for s in v1_specs}
    mold = {
        "mold_format": 1, "shop": shop, "product_id": product_id, "run_id": run_id,
        "built_from": {"conversation": conv_file, "order": _rel(order) if order else None,
                       "change_order": _rel(change_order) if change_order else None},
        "versions": {"1.0.0": {"fields": v1}},
        "open_questions": open_q,
    }
    if change_order:
        co = json.loads(change_order.read_text())
        text, co_file = co.get("request_text") or "", _rel(change_order)
        changed = {}
        for s in v2_specs:
            for rx, conv in s.patterns:
                m = re.search(rx, text)
                if m:
                    changed[s.name] = {"rule": s.rule, "value": conv(m), "source": f"change_order:{co_file}",
                                       "reason": f"change order {co.get('order_id')}: \"{_sentence(text, m.start(), m.end())}\""}
                    break
            else:
                changed[s.name] = {"rule": s.rule, "value": None, "source": "DEFAULT",
                                   "reason": "expected in the change order but not found: check by hand"}
                open_q.append({"field": s.name, "question": "change order field not found", "source": "DEFAULT"})
        m = re.search(r"Everything else stays the same\.?", text)
        mold["versions"]["1.1.0"] = {
            "inherits": "1.0.0",
            "inherits_source": f"change_order:{co_file}",
            "inherits_reason": (f"change order {co.get('order_id')}: \"{m.group(0)}\"" if m else
                                "the change order does not say the rest is unchanged: unchanged fields are a DEFAULT"),
            "effective_from": co.get("virtual_now"),
            "fields": changed,
        }
    return mold


def fields_of(mold: dict, version: str) -> dict:
    """All fields of a version, following 'inherits'."""
    v = mold["versions"][version]
    base = fields_of(mold, v["inherits"]) if v.get("inherits") else {}
    return {**base, **v["fields"]}


def policy_from_mold(mold: dict, version: str) -> Policy:
    """The rules code's Policy for a mold version (only Policy attributes; the rest is for the desk)."""
    names = {f.name for f in dc_fields(Policy)}
    vals = {k: f["value"] for k, f in fields_of(mold, version).items() if k in names}
    base = POLICY_V2 if version == "1.1.0" else POLICY_V1
    return replace(base, **vals)


def check_mold(mold: dict, root: Path | None = None) -> list[str]:
    """Problems with a mold (empty = good): every field has value/source/reason, every source has the allowed
    form, every cited conversation line exists and contains the quoted sentence, every DEFAULT has a reason."""
    root = root or config.ROOT
    errs = []
    cache: dict[str, list[dict]] = {}
    for ver, v in mold.get("versions", {}).items():
        for name, f in v.get("fields", {}).items():
            where = f"{ver}.{name}"
            for k in ("value", "source", "reason"):
                if k not in f:
                    errs.append(f"{where}: missing {k}")
            src, reason = str(f.get("source", "")), str(f.get("reason", ""))
            if not SOURCE_RE.match(src):
                errs.append(f"{where}: bad source {src!r}")
                continue
            if not reason.strip():
                errs.append(f"{where}: empty reason")
            m = re.match(r"^(?:conversation:|policy:[^@]+@)(\S+)#L(\d+)$", src)
            if m:
                path, n = m.group(1), int(m.group(2))
                rows = cache.setdefault(path, load_conversation(root / path) if (root / path).exists() else [])
                row = next((r for r in rows if r["_line"] == n), None)
                q = re.search(r'"(.+?)"', reason)
                if row is None:
                    errs.append(f"{where}: cited line {path}#L{n} does not exist")
                elif q and q.group(1) not in row["_text"].replace("\n", " ") and q.group(1) not in row["_text"]:
                    errs.append(f"{where}: quote not found on {path}#L{n}")
            if src.startswith("change_order:") and not (root / src.split(":", 1)[1]).exists():
                errs.append(f"{where}: change order file missing")
    return errs


# ---------------------------------------------------------------------------------------------------- YAML
def _scalar(v) -> str:
    return json.dumps(v, ensure_ascii=False)   # JSON scalars are valid YAML (strings double-quoted)


def to_yaml(obj, indent: int = 0) -> str:
    """Small YAML writer for dicts / lists / scalars (no dependency). Keys are plain identifiers or versions."""
    pad = "  " * indent
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = k if re.fullmatch(r"[A-Za-z_][\w-]*", str(k)) else _scalar(str(k))
            if isinstance(v, (dict, list)) and v:
                out.append(f"{pad}{key}:")
                out.append(to_yaml(v, indent + 1))
            else:
                out.append(f"{pad}{key}: {_scalar(v) if not isinstance(v, (dict, list)) else ('{}' if isinstance(v, dict) else '[]')}")
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, dict) and v:
                inner = to_yaml(v, indent + 1).splitlines()
                out.append(f"{pad}- {inner[0].strip()}")
                out.extend(inner[1:])
            elif isinstance(v, list):
                out.append(f"{pad}- {_scalar(v)}")
            else:
                out.append(f"{pad}- {_scalar(v)}")
    return "\n".join(out)


def write_mold(mold: dict, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / "mold.yaml"
    head = ("# Mold: every decision with its value, source and reason. Written by harness/mold.py from logged files;\n"
            "# do not edit by hand. source: conversation:<file>#L<n> | policy:<page>@<file>#L<n> | change_order:<file>"
            " | DEFAULT\n")
    p.write_text(head + to_yaml(mold) + "\n")
    return p

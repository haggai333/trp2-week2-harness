"""Generic decision engine, part 2: facts -> model plan -> code validation -> actions (for any shop without a
hand-tested engine; Halden keeps harness/desk.py + harness/rules.py).

One ticket: read it (helpdesk_get_ticket) -> facts from the shop's systems (orders_get / orders_search,
payments_get, orders_get_subscription, kitchen_get_cutoffs) -> the mold's rules -> a model proposes a STRUCTURED
PLAN (harness/plan.py) -> plan.validate() decides in code what may run -> effects run once each (idempotency key per
action + the money table), or one approval is requested first, or the ticket goes to a person. Any error: a person,
no money guessed.
"""
from __future__ import annotations

import json, logging, traceback
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import config
from .desk import _try, finish, note
from . import plan as P
from .plan import EFFECTS, LOGICAL, MONEY, Act, parse_cutoffs, prompt, validate, week_of
from .rules import key, money_field, parse_aware
from .world import ALIASES, find_key

log = logging.getLogger("generic")


# ------------------------------------------------------------------------------------------------ rules (the mold)
def mold_context(mold: dict, version: str, shop: str = "") -> dict:
    from .gate import rules_of
    try:
        rules = rules_of(mold, version) if mold else []
    except Exception as e:  # noqa: BLE001
        log.warning("rules_of failed: %s", e)
        rules = []
    from .shops import timezone_name
    return P.context(mold or {}, version, rules, tz_name=timezone_name((mold or {}).get("shop") or shop))


def load_mold(product: dict, version: str) -> dict | None:
    """The mold of the version being served: from the release tag when the slot came from one, else molds/<id>/."""
    from .deploy import slot_for
    pid = product.get("product_id") or ""
    slot = slot_for(product, version) or {}
    if slot.get("tag"):
        import subprocess
        p = subprocess.run(["git", "show", f"{slot['tag']}:mold.json"], cwd=config.PRODUCTS / pid,
                           capture_output=True, text=True, timeout=30)
        if p.returncode == 0:
            return json.loads(p.stdout)
    mp = config.MOLDS / pid / "mold.json"
    return json.loads(mp.read_text()) if mp.exists() else None


# ------------------------------------------------------------------------------------------------ facts
def _items(res, *keys):
    if isinstance(res, list):
        return res
    for k in keys:
        v = res.get(k) if isinstance(res, dict) else None
        if isinstance(v, list):
            return v
    return []


def _id(x, *names):
    if isinstance(x, str):
        return x
    if isinstance(x, dict):
        for n in names:
            if x.get(n):
                return str(x[n])
    return ""


def _cust(x) -> str:
    c = x.get("customer") if isinstance(x, dict) else None
    if isinstance(c, dict):
        return str(c.get("id") or c.get("customer_id") or "")
    return str(c or (x.get("customer_id") if isinstance(x, dict) else "") or "")


async def gather(w, ticket_id: str, now: datetime, tz) -> dict:
    t = await w.call("get_ticket", {"ticket_id": ticket_id})
    text = t.get("text") if isinstance(t.get("text"), str) else (find_key(t, "text") or find_key(t, "body") or "")
    tk = t.get("ticket", t) if isinstance(t.get("ticket"), dict) else t
    cust = _cust(tk)
    email = tk.get("customer_email") or tk.get("email") or ""
    order_ids = [str(tk["order_id"])] if tk.get("order_id") else []
    if not order_ids and (cust or email):
        r = await _try(w, "orders_search", {"customer": cust} if cust else {"query": email})
        order_ids = [_id(o, "order_id", "id") for o in _items(r or {}, "orders", "results", "items")][:3]
    orders, raw_orders = {}, {}
    for oid in [o for o in order_ids if o]:
        o = await _try(w, "orders_get", {"order_id": oid})
        o = (o or {}).get("order", o) if isinstance(o, dict) else None
        pay = await _try(w, "payments_get", {"order_id": oid}) if w.resolve("app", "payments_get") else None
        pay = (pay or {}).get("payment", pay) if isinstance(pay, dict) else {}
        src = {**(o or {}), **(pay or {})}
        paid = money_field(src, "paid", "amount_paid", "captured", "charged", "total_paid", "total", "amount")
        done = sum(money_field(src, n) or 0 for n in ("refunded", "amount_refunded", "refunded_total")) + \
            sum(money_field(src, n) or 0 for n in ("credited", "credit_issued", "credits_issued"))
        left = money_field(src, "refundable", "remaining", "refundable_amount", "amount_refundable")
        if left is None and paid is not None:
            left = max(0, paid - done)
        week = (o or {}).get("week") or (o or {}).get("delivery_week") or week_of(
            (o or {}).get("delivery_date") or (o or {}).get("delivers_on") or (o or {}).get("delivered_on"))
        cut = (o or {}).get("cutoff") or (o or {}).get("cutoff_at") or (o or {}).get("editable_until")
        orders[oid] = {"customer_id": _cust(o or {}) or cust, "paid_cents": paid, "refunded_or_credited_cents": done,
                       "refundable_cents": left, "week": week, "cutoff": _tzd(cut, tz),
                       "lines": P.order_lines(o or {})}
        raw_orders[oid] = o
    subs, raw_subs = {}, {}
    sid = tk.get("subscription_id") or next((o.get("subscription_id") for o in raw_orders.values()
                                              if isinstance(o, dict) and o.get("subscription_id")), None)
    sargs = subscription_args(w.schema("app", "get_subscription"), sid, cust)
    if sargs is not None:
        r = await _try(w, "get_subscription", sargs)
        for s in _items(r or {}, "subscriptions", "items") or ([r.get("subscription", r)] if isinstance(r, dict) else []):
            if isinstance(s, dict) and _id(s, "subscription_id", "id"):
                subs[_id(s, "subscription_id", "id")] = {"customer_id": _cust(s) or cust}
                raw_subs[_id(s, "subscription_id", "id")] = s
    cutoffs = {}
    if w.resolve("app", "kitchen_cutoffs"):
        cutoffs = parse_cutoffs(await _try(w, "kitchen_cutoffs", {}) or {}, tz)
    return {"ticket_id": ticket_id, "customer_id": cust, "text": text or "", "now": now, "orders": orders,
            "subscriptions": subs, "cutoffs": cutoffs, "raw_orders": raw_orders, "raw_subscriptions": raw_subs,
            "ticket": {k: v for k, v in tk.items() if k not in ("text", "body")}}


def subscription_args(tool_schema: tuple, sid, cust) -> dict | None:
    """Arguments for the subscription lookup from the tool's REAL schema, or None when a required one is unknown (then
    it is not called: run 01a28ee5 sent {} 172 times, because the schema requires subscription_id and the ticket and
    order gave none, and `customer` is not one of its arguments)."""
    tool, schema = tool_schema if isinstance(tool_schema, tuple) else (None, {})
    if not tool:
        return None
    props, req = (schema or {}).get("properties") or {}, (schema or {}).get("required") or []
    have = {"subscription_id": sid, "sub_id": sid, "customer": cust, "customer_id": cust}
    args = {k: str(have[k]) for k in props if have.get(k)}
    if not props and (sid or cust):            # no schema to go by: the id we have
        args = {"subscription_id": str(sid)} if sid else {"customer": str(cust)}
    if not args or any(r not in args for r in req):
        return None
    return args


def policy_pages(mold: dict | None) -> dict:
    """Policy pages read during discovery (the mold's conversation, persona "policy"): {page: text}."""
    conv = ((mold or {}).get("built_from") or {}).get("conversation")
    path = config.ROOT / conv if conv else None
    if not path or not path.exists():
        return {}
    from .mold import load_conversation
    out = {}
    for r in load_conversation(path):
        if r.get("persona_id") == "policy":
            out[str(r.get("topic") or r.get("question") or len(out))] = r.get("_text") or ""
    return out


def price_lineless(f: dict, pages: dict) -> None:
    """Orders without lines get ONE meal line when an explicit per-meal price is known (subscription or a policy page
    we read); its source is kept on the line. No explicit price -> no line (the validator sends money to a person)."""
    for oid, o in (f.get("orders") or {}).items():
        if o.get("lines"):
            continue
        price, src = P.per_meal_price(f.get("raw_subscriptions") or {}, pages)
        if price:
            o["lines"] = [P.meal_line(o.get("paid_cents"), price, src)]
        else:
            o["no_price"] = src


def _tzd(v, tz):
    if not v:
        return None
    import re
    dt = parse_aware(v)
    if dt is not None and not re.search(r"(Z|[+-]\d\d:?\d\d)$", str(v).strip()):
        dt = dt.replace(tzinfo=tz or timezone.utc)
    return dt


def facts_view(f: dict, tz) -> dict:
    now = f["now"]
    return {"now": now.astimezone(tz).isoformat() if tz else now.isoformat(),
            "ticket": f["ticket"], "customer_id": f["customer_id"],
            "orders": {oid: {**(f["raw_orders"].get(oid) or {}), "_money": {
                k: v for k, v in o.items() if k in ("paid_cents", "refunded_or_credited_cents", "refundable_cents")},
                "_lines": [{k: v for k, v in ln.items() if k != "paid_out_cents"} for ln in o.get("lines") or []]
                or "NO LINES: no item prices; any refund or credit goes to a person"}
                for oid, o in f["orders"].items()},
            "subscriptions": f["raw_subscriptions"],
            "cutoffs": {w: {"cutoff": c.isoformat(), "open": now < c} for w, c in sorted(f["cutoffs"].items())}}


def add_claims(f: dict, store) -> None:
    """Money our earlier tickets asked for (pending approval) or paid, per order line: the duplicate check's facts.
    claims {"<order>:<line>": {ticket_id: cents}} (rejected ones left out); paid_by_us {order: cents paid}."""
    claims, paid = {}, {}
    for oid in f.get("orders") or {}:
        rows = store.claims_for_order(oid) if hasattr(store, "claims_for_order") else []
        for target, tid, cents, state in rows:
            if state == "rejected":
                continue
            claims.setdefault(target, {})[tid] = int(cents)
            if state == "done":
                paid[oid] = paid.get(oid, 0) + int(cents)
    f["claims"], f["paid_by_us"] = claims, paid


async def merge_duplicate(w, run_id: str, ticket_id: str, c) -> None:
    """A second ticket about money an earlier ticket already has: merge it into that ticket when the world has a merge
    tool, else a note; reply once; nothing is paid."""
    merged = False
    if w.resolve("app", "merge"):
        try:
            await w.call("merge", {"ticket_id": ticket_id, "into_ticket_id": c.duplicate_of,
                                   "idempotency_key": key(run_id, ticket_id, "merge", c.duplicate_of)})
            merged = True
        except Exception as e:  # noqa: BLE001  the reply and note still go out; still nothing paid
            log.warning("merge %s -> %s failed: %s", ticket_id, c.duplicate_of, e)
    await finish(w, run_id, ticket_id, c.reply, c.status,
                 f"Duplicate of {c.duplicate_of} ({'merged' if merged else 'not merged: no merge tool'}); "
                 f"nothing paid on this ticket.", "duplicate")


# ------------------------------------------------------------------------------------------------ run
async def default_plan(system: str, user: str) -> dict:
    from .llm import json_chat
    data, _meta = await json_chat(system, user, purpose="plan")
    return data


async def run_effects(w, store, acts: list[Act], ticket_id: str, run_id: str) -> list[dict]:
    """Each effect once: an idempotency key per action (same on a resend) and the money table as a second guard."""
    done = []
    for a in acts:
        if a.type not in EFFECTS:
            continue
        k = P.effect_key(run_id, ticket_id, a)
        if store.money_done(k):
            log.info("effect already done: %s", k)
            continue
        res = await w.call(LOGICAL[a.type], {**a.args, "idempotency_key": k})
        store.money_record(k, "done", res)
        if a.type in MONEY and hasattr(store, "claim_line"):
            store.claim_line(a.target, ticket_id, a.amount_cents, "done")
        done.append({"type": a.type, "key": k, "amount_cents": a.amount_cents})
    return done


async def handle_ticket_generic(w, store, *, ticket_id: str, product: dict, version: str, run_id: str,
                                virtual_now: str | None, plan_fn=None, mold: dict | None = None) -> dict:
    info = {"engine": "generic", "rules": [], "amount_cents": 0, "policy": f"mold {version}", "policy_version": version}
    try:
        mold = mold if mold is not None else load_mold(product, version)
        ctx = mold_context(mold or {}, version, str(product.get("shop") or ""))
        ctx["aliases"] = ALIASES
        ctx["schemas"] = {lg: w.schema("app", lg) for lg in set(LOGICAL.values())}
        now = parse_aware(virtual_now) or datetime.now(timezone.utc)
        f = await gather(w, ticket_id, now, ctx["tz"])
        add_claims(f, store)
        price_lineless(f, policy_pages(mold))
        tools_view = {t: {"tool": s[0], "properties": sorted(((s[1] or {}).get("properties") or {})),
                          "required": (s[1] or {}).get("required") or []}
                      for t, s in ctx["schemas"].items() if s[0]}
        if not mold:
            plan, why = {"actions": [{"type": "hand_to_person", "reason": "no mold: the shop's rules are unknown"}]}, ""
        else:
            system, user = prompt(f["text"], facts_view(f, ctx["tz"]), ctx["rules_view"], tools_view)
            try:
                plan = await (plan_fn or default_plan)(system, user)
            except Exception as e:  # noqa: BLE001
                plan = {"actions": [{"type": "hand_to_person", "reason": f"planning model failed: {type(e).__name__}"}]}
        c = validate(plan, f, ctx)
        info.update(rules=sorted({a.rule for a in c.actions if a.rule}), amount_cents=c.money_cents,
                    ticket_status=c.status, plan_problems=c.problems, injection=c.injection,
                    plan_actions=[a.type for a in c.actions],
                    price_sources=[a.price_source for a in c.actions if a.type in MONEY])
        if c.problems:
            log.warning("PLAN REJECTED %s: %s", ticket_id, c.problems)
        if c.duplicate_of:
            await merge_duplicate(w, run_id, ticket_id, c)
            return {"status": "handled", **info, "ticket_status": "solved", "duplicate_of": c.duplicate_of,
                    "amount_cents": 0, "summary": f"{ticket_id}: duplicate of {c.duplicate_of}; merged, nothing paid."}
        if c.hand_to_person:
            await finish(w, run_id, ticket_id, c.reply, "with_person",
                         "Generic desk: handed to a person. " + "; ".join(c.problems)[:1500], "person")
            return {"status": "handled", **info, "ticket_status": "with_person",
                    "summary": f"{ticket_id}: with a person ({'; '.join(c.problems)[:300] or 'model asked'}); no action taken."}
        if c.needs_approval:
            akey = key(run_id, ticket_id, "approval", "request")
            res = await w.call("request_approval", {
                "channel": ctx["approval_channel"], "amount_cents": c.approval_cents, "idempotency_key": akey,
                "subject": f"Approval {ticket_id}",
                "summary": f"Ticket {ticket_id}: " + "; ".join(f"{a.type} {a.amount_cents} cents ({a.rule})"
                                                           for a in c.actions if a.type in MONEY)
                           + f" - above the {ctx['approval_limit_cents']} cent limit."})
            approval_id = str(find_key(res, "approval_id") or find_key(res, "id") or akey)
            for a in c.actions:
                if a.type in MONEY and hasattr(store, "claim_line"):
                    store.claim_line(a.target, ticket_id, a.amount_cents, "pending")
            store.put_pending(approval_id, ticket_id, {
                "engine": "generic", "ticket_id": ticket_id, "product_id": product.get("product_id"), "run_id": run_id,
                "acts": [a.as_dict() for a in c.actions], "approved_reply": c.reply, "status": c.status,
                "amount_cents": c.money_cents, "approval_cents": c.approval_cents, "signature": ctx["signature"]})
            await note(w, run_id, ticket_id, f"Approval {approval_id} requested in {ctx['approval_channel']} for "
                                             f"{c.approval_cents} cents. Waiting.", "approval")
            return {"status": "deferred", **info, "ticket_status": "deferred",
                    "summary": f"{ticket_id}: approval requested for {c.approval_cents} cents; nothing paid yet."}
        await run_effects(w, store, c.actions, ticket_id, run_id)
        await finish(w, run_id, ticket_id, c.reply, c.status)
        return {"status": "handled", **info,
                "summary": f"{ticket_id}: {c.status}; {', '.join(a.type for a in c.actions) or 'reply only'}; "
                           f"money {c.money_cents} cents."}
    except Exception as e:  # noqa: BLE001  never guess: a person
        log.error("generic ticket %s failed: %s\n%s", ticket_id, e, traceback.format_exc())
        try:
            await finish(w, run_id, ticket_id, None, "with_person",
                         f"Generic desk error ({type(e).__name__}); no action taken. Needs a person.", "error")
        except Exception:  # noqa: BLE001
            pass
        return {"status": "handled", **info, "ticket_status": "with_person",
                "summary": f"{ticket_id}: error {type(e).__name__}; handed to a person, nothing done."}


async def approval_generic(w, store, aid: str, p: dict, decision: str, by) -> dict:
    tid, run_id = p["ticket_id"], p.get("run_id", "")
    if decision in ("approved", "approve", "yes", "accepted"):
        acts = [Act(**a) for a in p["acts"]]
        await run_effects(w, store, acts, tid, run_id)
        await finish(w, run_id, tid, p["approved_reply"], p.get("status") or "solved",
                     f"Approval {aid} approved by {by}; done.", "approved")
        store.set_pending_state(aid, "approved")
        return {"status": "handled", "summary": f"{tid}: approved; {p['amount_cents']} cents paid",
                "ticket_id": tid, "amount_cents": p["amount_cents"]}
    sig = p.get("signature")
    reply = "Thanks for your patience. A member of our team will follow up with you personally." + \
        (f"\n\n{sig}" if sig else "")
    await finish(w, run_id, tid, reply, "with_person", f"Approval {aid} {decision or 'not approved'} by {by}; nothing paid.",
                 "rejected")
    store.set_pending_state(aid, "rejected")
    for a in p.get("acts") or []:
        if a.get("type") in MONEY and hasattr(store, "claim_line"):
            store.claim_line(a.get("target") or "", tid, a.get("amount_cents") or 0, "rejected")
    return {"status": "handled", "summary": f"{tid}: approval {decision}; nothing paid; with a person",
            "ticket_id": tid, "amount_cents": 0}

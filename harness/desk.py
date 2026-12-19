"""Refund desk behind `deliver`: ticket.created and approval.decided.

Order of work for one ticket: read ticket (top-level text) -> find order -> count recent returns ->
model reads intent -> rules.decide() (deterministic) -> money calls with idempotency keys ->
note / reply / status. Any unexpected error: hand to a person with a note; never guess money.
"""
from __future__ import annotations

import asyncio, logging, traceback
from datetime import date, datetime, timedelta

from .intent import read_intent
from .mcpconn import ToolError
from .policy import Policy
import re

from .rules import Decision, MoneyAction, decide, key, normalize_order, parse_date, parse_dt, shop_date, SIGNATURE
from .store import Store
from .world import find_key

log = logging.getLogger("desk")
APPROVAL_CHANNEL = "refund-approvals"   # no '#'


def _list(res, *keys):
    if isinstance(res, list):
        return res
    for k in keys:
        v = res.get(k) if isinstance(res, dict) else None
        if isinstance(v, list):
            return v
    return []


async def _try(w, logical, args, **kw):
    try:
        return await w.call(logical, args, **kw)
    except ToolError as e:
        log.warning("%s failed: %s", logical, e)
        return None


def _order_ids(res) -> list[str]:
    """payments_find_orders -> order ids (accepts ids or order objects)."""
    items = _list(res or {}, "order_ids", "orders", "results", "items", "matches")
    out = []
    for it in items:
        oid = it if isinstance(it, str) else (it.get("order_id") or it.get("id") if isinstance(it, dict) else None)
        if oid:
            out.append(str(oid))
    return out


async def load_order(w, order_id: str | None, customer: str | None, email: str | None = None):
    """payments_get_order(order_id). With no order id: payments_find_orders(query=customer id, then email);
    if several match, the most recently delivered. None -> R9."""
    if order_id:
        r = await _try(w, "get_order", {"order_id": order_id})
        return (r.get("order", r) if r else None)
    ids: list[str] = []
    for q in (customer, email):
        if q and not ids:
            ids = _order_ids(await _try(w, "find_orders", {"query": q}))
    best, best_d = None, None
    for oid in dict.fromkeys(ids):
        r = await _try(w, "get_order", {"order_id": oid})
        if not r:
            continue
        o = r.get("order", r)
        d = normalize_order(o).delivered_on
        if best is None or (d and (best_d is None or d > best_d)):
            best, best_d = o, d
    return best


async def count_returns_90d(w, customer: str) -> int:
    """helpdesk_customer_returns(days=90, customer=<customer id>)."""
    if not customer:
        return 0
    r = await _try(w, "customer_returns", {"days": 90, "customer": customer})
    if r is None:
        return 0
    if isinstance(r, dict):
        for k in ("count", "returns_count", "total", "returns"):
            if isinstance(r.get(k), int) and not isinstance(r.get(k), bool):
                return r[k]
    return len(_list(r, "returns", "items", "results"))


async def _all(coros):
    """Run calls together; wait for ALL to finish (so nothing is left half-done), then raise the first error."""
    res = await asyncio.gather(*coros, return_exceptions=True)
    for r in res:
        if isinstance(r, BaseException):
            raise r
    return res


def _out_of_stock(x) -> bool:
    s = str(x).lower()
    return "out_of_stock" in s or "out of stock" in s


async def run_money(w, store: Store, order_id: str, customer: str, acts: list[MoneyAction], ticket_id: str,
                    run_id: str) -> list[str]:
    """Execute money actions once each (sqlite check + idempotency_key on the call).
    Returns extra reply lines (e.g. out-of-stock fallback)."""
    extra = []

    async def refund_line(line_id, amount, k, reason):
        if amount <= 0 or store.money_done(k):
            return
        res = await w.call("refund", {"order_id": order_id, "line_id": line_id, "amount_cents": amount,
                                      "idempotency_key": k, "reason": reason})
        store.money_record(k, "done", res)

    async def one(a: MoneyAction):
        k = a.idempotency_key
        if store.money_done(k):
            log.info("money already done: %s", k)
            return
        if a.action == "replacement":
            try:
                res = await w.call("replacement", {"order_id": order_id, "line_id": a.line_id, "idempotency_key": k})
                if _out_of_stock(res) and not res.get("replacement_id"):
                    raise ToolError("replacement", res)
                store.money_record(k, "done", res)
            except ToolError as e:
                if not _out_of_stock(e.payload):
                    raise
                store.money_record(k, "done", {"out_of_stock": True})
                fb = [refund_line(a.line_id, a.fallback_refund_cents, key(run_id, ticket_id, a.line_id, "refund"),
                                  f"R3 replacement out of stock: refund item in full (ticket {ticket_id})")]
                total = a.fallback_refund_cents
                if a.fallback_shipping_line and a.fallback_shipping_cents > 0:
                    fb.append(refund_line(a.fallback_shipping_line, a.fallback_shipping_cents,
                                          key(run_id, ticket_id, a.fallback_shipping_line, "refund"),
                                          f"R5 original shipping fee (ticket {ticket_id})"))
                    total += a.fallback_shipping_cents
                await _all(fb)
                extra.append(f"The replacement is out of stock, so we've refunded ${total/100:.2f} instead "
                             f"(item in full, R3, plus original shipping, R5).")
            return
        if a.action == "label":
            res = await w.call("label", {"order_id": order_id, "line_id": a.line_id, "free": a.free, "idempotency_key": k})
        elif a.action in ("refund", "shipping_refund"):
            await refund_line(a.line_id, a.amount_cents, k,
                              ("R5 original shipping fee" if a.action == "shipping_refund" else f"{a.rule} return")
                              + f" (ticket {ticket_id})")
            return
        elif a.action == "store_credit":
            # R8: credit goes to the customer on the TICKET (the gift recipient), passed in as `customer`
            res = await w.call("store_credit", {"order_id": order_id, "line_id": a.line_id, "customer": customer,
                                                "amount_cents": a.amount_cents, "idempotency_key": k,
                                                "reason": f"{a.rule} store credit (ticket {ticket_id})"})
        else:
            return
        store.money_record(k, "done", res)

    # independent money calls (different lines / kinds, each with its own idempotency key) run together
    await _all([one(a) for a in acts])
    return extra


KEEP_RE = re.compile(r"\b(?:keep|keeping|i'll keep|will keep)\s+(?:the\s+|my\s+)?([a-z][a-z \-]{1,40}?)(?=[.,;!]|$| and\b| but\b)")


def drop_kept_items(intent: dict, text: str) -> dict:
    """Remove items the customer says they are KEEPING ("Keeping the pot") from items_mentioned (R12 kit parts)."""
    kept = [k.strip() for k in KEEP_RE.findall(text.lower())]
    if not kept:
        return intent
    items = [m for m in intent.get("items_mentioned") or []
             if not any(k == m.lower().strip() or re.search(r"\b" + re.escape(m.lower().strip()) + r"\b", k) for k in kept)]
    return {**intent, "items_mentioned": items}


async def note(w, run_id, ticket_id, text, tag="note"):
    """Internal note. Uses helpdesk note tool if the world has one; never fatal."""
    try:
        await w.call("note", {"ticket_id": ticket_id, "text": text[:2000], "idempotency_key": key(run_id, ticket_id, "note", tag)})
    except Exception as e:  # noqa: BLE001
        log.error("NOTE NOT WRITTEN on %s (%s): %s", ticket_id, type(e).__name__, text[:200])


async def finish(w, run_id, ticket_id, reply: str | None, status: str, note_text: str | None = None, tag="final"):
    """Note, reply and status together (each carries its own idempotency key, repeat-safe in the world)."""
    async def do_status():
        try:
            value, fallback = await w.status_for(status)
            if fallback and status == "with_person":
                await note(w, run_id, ticket_id, "needs a person", f"{tag}-needs-person")
            await w.call("set_status", {"ticket_id": ticket_id, "status": value,
                                        "idempotency_key": key(run_id, ticket_id, "status", f"{tag}-{value}")})
        except Exception as e:  # noqa: BLE001  reply already sent; a status problem must not hide that
            log.error("STATUS NOT SET on %s to %r: %s", ticket_id, status, e)

    jobs = [do_status()]
    if note_text:
        jobs.append(note(w, run_id, ticket_id, note_text, tag))
    if reply:
        jobs.append(w.call("reply", {"ticket_id": ticket_id, "text": reply[:2000],
                                     "idempotency_key": key(run_id, ticket_id, "reply", tag)}))
    await _all(jobs)


async def handle_ticket(w, store: Store, *, ticket_id: str, order_id: str | None, today: date,
                        policy_for, served_version: str, product_id: str, run_id: str, intent_fn=None) -> dict:
    """Returns {"status": handled|deferred|rejected, "summary", "rules", "amount_cents", "policy"}."""
    info = {"rules": [], "amount_cents": 0}
    try:
        t = await w.call("get_ticket", {"ticket_id": ticket_id})
        # real shape: {"text", "replies", "merged_into", "ticket": {"id","customer","order_id","channel","kind","text","status"}}
        text = t.get("text") if isinstance(t.get("text"), str) else (find_key(t, "text") or find_key(t, "body") or "")
        tk = t.get("ticket", t) if isinstance(t.get("ticket"), dict) else t
        cust = tk.get("customer")
        email = tk.get("customer_email") or tk.get("email") or (find_key(cust, "email") if isinstance(cust, dict) else None) \
            or find_key(tk.get("requester") or {}, "email") or tk.get("from") or (cust if isinstance(cust, str) else "") or ""
        order_id = order_id or tk.get("order_id") or None      # empty "" when the customer gave none
        customer = (cust if isinstance(cust, str) else (cust or {}).get("id")) if cust else ""
        created_raw = tk.get("created_at") or tk.get("opened_at") or tk.get("created")
        created = parse_dt(created_raw)                 # naive UTC with the offset APPLIED (B3)
        policy: Policy = policy_for(created)            # v1/v2 by ticket opening time vs change time
        today = shop_date(created_raw) or today         # B6: day count from the ticket's opening date, US Eastern
        # order lookup, returns count (R11, for the TICKET's customer) and the model reading run together
        raw, returns, (intent, src) = await asyncio.gather(
            load_order(w, order_id, customer, email if "@" in str(email) else None),
            count_returns_90d(w, customer),
            (intent_fn or read_intent)(text or ""))
        order = normalize_order(raw) if raw else None
        if order and not customer:                   # ticket without a customer id: fall back to the order's
            customer = order.customer_id or ""
            returns = await count_returns_90d(w, customer)
        if order and not order.customer_id:
            order.customer_id = customer or ""
        intent = drop_kept_items(intent, text or "")
        d: Decision = decide(run_id=run_id, ticket_id=ticket_id, order=order, intent=intent, policy=policy, today=today,
                             returns_90d=returns)
        info.update(rules=d.rules, amount_cents=d.total_cents, policy=policy.policy_id, policy_version=policy.version,
                    intent=intent,
                    intent_source=src, ticket_status=d.status, offer_cents=d.offer_cents)

        if d.needs_approval:
            akey = key(run_id, ticket_id, "approval", "request")
            res = await w.call("request_approval", {
                "channel": APPROVAL_CHANNEL, "amount_cents": d.approval_cents, "idempotency_key": akey,
                "subject": f"Refund approval {ticket_id} order {order.order_id}",
                "summary": f"Ticket {ticket_id}, order {order.order_id}: a single refund/credit of "
                           f"${d.approval_cents/100:.2f} ({', '.join(d.rules)}) is above the "
                           f"${policy.approval_limit_cents/100:.2f} limit (R10). Actions: "
                           + "; ".join(f"{a.action} {a.line_id} {a.amount_cents}" for a in d.actions)})
            approval_id = str(find_key(res, "approval_id") or find_key(res, "id") or akey)
            store.put_pending(approval_id, ticket_id, {
                "ticket_id": ticket_id, "order_id": order.order_id, "customer": customer or order.customer_id, "product_id": product_id,
                "run_id": run_id, "actions": [a.as_dict() for a in d.actions], "approved_reply": d.approved_reply,
                "amount_cents": d.total_cents, "approval_cents": d.approval_cents, "policy": policy.policy_id})
            await note(w, run_id, ticket_id, f"R10: single refund/credit ${d.approval_cents/100:.2f} above approval limit; "
                                             f"approval {approval_id} requested in {APPROVAL_CHANNEL}. Waiting.", "r10")
            return {"status": "deferred", **info,
                    "summary": f"{ticket_id}: R10 approval requested for {d.approval_cents} cents ({', '.join(d.rules)})."}

        # R8: store credit goes to the ticket's customer (gift recipient), not the order's buyer (TK-107/126)
        extra = await run_money(w, store, order.order_id if order else "", (customer or order.customer_id) if order else "",
                                d.actions, ticket_id, run_id) if d.actions else []
        reply = d.reply
        if extra:
            reply = reply.replace(f"\n\n{SIGNATURE}", " " + " ".join(extra) + f"\n\n{SIGNATURE}")
        await finish(w, run_id, ticket_id, reply, d.status, d.note or None)
        return {"status": "handled", **info,
                "summary": f"{ticket_id}: {d.status}; rules {', '.join(d.rules)}; paid {d.total_cents} cents"
                           f"{'; offer ' + str(d.offer_cents) + ' cents' if d.offer_cents else ''}."}
    except Exception as e:  # noqa: BLE001  never guess money: hand to a person
        log.error("ticket %s failed: %s\n%s", ticket_id, e, traceback.format_exc())
        try:
            await finish(w, run_id, ticket_id, None, "with_person",
                         f"Refund desk error ({type(e).__name__}); no further money action taken. Needs a person.", "error")
        except Exception:  # noqa: BLE001
            pass
        return {"status": "handled", **info, "ticket_status": "with_person",
                "summary": f"{ticket_id}: error {type(e).__name__}; handed to a person, no money guessed."}


async def handle_approval(world_for, store: Store, body: dict, webhook_id: str | None, run_id: str = "") -> dict:
    """approval.decided {approval_id, subject, amount, decision, by}. Duplicates change nothing.
    Approval ids are per run (every run starts again at ap_1), so the "seen" key carries the run: run 01a28ee5
    dropped ap_1..ap_5 (LR-2, LK-1, LK-2, LM-2, LK-4) as "already processed" because Halden run 01a27ea4 had used
    the same ids."""
    approval_id = str(body.get("approval_id") or "")
    if webhook_id and not store.first_seen(f"wh:{webhook_id}"):
        return {"status": "duplicate", "summary": f"webhook {webhook_id} already processed"}
    if approval_id and not store.first_seen(f"approval:{run_id}:{approval_id}" if run_id else f"approval:{approval_id}"):
        return {"status": "duplicate", "summary": f"approval {approval_id} already processed"}
    ticket_hint = None
    subj = str(body.get("subject") or "")
    for tok in subj.replace(",", " ").split():
        if store.find_pending(ticket_id=tok):
            ticket_hint = tok
            break
    found = store.find_pending(approval_id=approval_id, ticket_id=ticket_hint)
    if not found:
        return {"status": "rejected", "summary": f"no pending action for approval {approval_id}"}
    aid, p, state = found
    if state != "pending":
        return {"status": "duplicate", "summary": f"approval {aid} already {state}"}
    store.set_pending_state(aid, "processing")
    w = world_for(p["product_id"])
    tid = p["ticket_id"]
    decision = str(body.get("decision") or "").lower()
    try:
        if p.get("engine") == "generic":
            from .generic_desk import approval_generic
            return await approval_generic(w, store, aid, p, decision, body.get("by"))
        if decision in ("approved", "approve", "yes", "accepted"):
            acts = [MoneyAction(**a) for a in p["actions"]]
            extra = await run_money(w, store, p["order_id"], p.get("customer", ""), acts, tid, p.get("run_id", ""))
            reply = p["approved_reply"]
            if extra:
                reply = reply.replace(f"\n\n{SIGNATURE}", " " + " ".join(extra) + f"\n\n{SIGNATURE}")
            await finish(w, p.get("run_id", ""), tid, reply, "solved", f"R10 approval {aid} approved by {body.get('by')}; paid.",
                         "approved")
            store.set_pending_state(aid, "approved")
            return {"status": "handled", "summary": f"{tid}: approved, paid {p['amount_cents']} cents, solved",
                    "ticket_id": tid, "amount_cents": p["amount_cents"], "rules": ["R10"]}
        await finish(w, p.get("run_id", ""), tid, f"Thanks for your patience. A member of our team will follow up on your return "
                             f"personally (R10).\n\n{SIGNATURE}", "with_person",
                     f"R10 approval {aid} {decision or 'not approved'} by {body.get('by')}; no money moved.", "rejected")
        store.set_pending_state(aid, "rejected")
        return {"status": "handled", "summary": f"{tid}: approval {decision}; no money; with person",
                "ticket_id": tid, "amount_cents": 0, "rules": ["R10"]}
    except Exception as e:  # noqa: BLE001
        log.error("approval %s failed: %s", aid, e)
        store.set_pending_state(aid, "pending")   # allow a later retry; money calls are idempotent
        if webhook_id:
            store.unsee(f"wh:{webhook_id}")
        if approval_id:
            store.unsee(f"approval:{approval_id}")
        return {"status": "deferred", "summary": f"{tid}: approval processing error {type(e).__name__}"}

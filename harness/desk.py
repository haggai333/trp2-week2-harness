"""Refund desk behind `deliver`: ticket.created and approval.decided.

Order of work for one ticket: read ticket (top-level text) -> find order -> count recent returns ->
model reads intent -> rules.decide() (deterministic) -> money calls with idempotency keys ->
note / reply / status. Any unexpected error: hand to a person with a note; never guess money.
"""
from __future__ import annotations

import logging, traceback
from datetime import date, datetime, timedelta

from .intent import read_intent
from .mcpconn import ToolError
from .policy import Policy
from .rules import Decision, MoneyAction, decide, key, normalize_order, parse_date, parse_dt, SIGNATURE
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


async def load_order(w, order_id: str | None, email: str | None):
    """Return (raw_order or None)."""
    if order_id:
        try:
            r = await w.call("get_order", {"order_id": order_id})
            if r and (r.get("order") or r.get("lines") or r.get("items") or r.get("order_id")):
                return r.get("order", r)
        except ToolError as e:
            log.info("get_order unavailable/failed (%s); trying find_orders", e)
        r = await _try(w, "find_orders", {"order_id": order_id, "email": email})
        for o in _list(r or {}, "orders", "results", "items"):
            if str(o.get("order_id") or o.get("id")) == str(order_id):
                return o
        return None
    if email:
        r = await _try(w, "find_orders", {"email": email})
        orders = _list(r or {}, "orders", "results", "items")
        if len(orders) >= 1:
            # most recently delivered first
            orders.sort(key=lambda o: str(o.get("delivered_on") or o.get("delivered_at") or o.get("delivery_date") or ""),
                        reverse=True)
            o = orders[0]
            if not (o.get("lines") or o.get("items")) and (o.get("order_id") or o.get("id")):
                full = await _try(w, "get_order", {"order_id": o.get("order_id") or o.get("id")})
                if full:
                    return full.get("order", full)
            return o
    return None


async def count_returns_90d(w, email: str, order_id: str, today: date) -> int:
    if not email:
        return 0
    r = await _try(w, "customer_returns", {"email": email, "order_id": order_id})
    if r is None:
        return 0
    if isinstance(r, dict):
        for k in ("returns_90d", "returns_last_90_days", "count_90d"):
            if isinstance(r.get(k), int):
                return r[k]
    items = _list(r, "returns", "items", "results")
    n = 0
    for it in items:
        d = parse_date(it.get("created_at") or it.get("date") or it.get("returned_at") or it.get("opened_at"))
        if d is None or today - d <= timedelta(days=90):
            n += 1
    if not items and isinstance(r, dict) and isinstance(r.get("count"), int):
        return r["count"]
    return n


def _out_of_stock(x) -> bool:
    s = str(x).lower()
    return "out_of_stock" in s or "out of stock" in s or "unavailable_stock" in s or "no stock" in s


async def run_money(w, store: Store, order_id: str, email: str, acts: list[MoneyAction], ticket_id: str,
                    run_id: str) -> list[str]:
    """Execute money actions once each. Returns extra reply lines (e.g. out-of-stock fallback)."""
    extra = []
    for a in acts:
        k = a.idempotency_key
        if store.money_done(k):
            log.info("money already done: %s", k)
            continue
        if a.action == "replacement":
            try:
                res = await w.call("replacement", {"order_id": order_id, "line_id": a.line_id, "idempotency_key": k,
                                                   "reason": "R3 defect within 1 year"})
                if _out_of_stock(res) and not res.get("replacement_id") and res.get("status") != "created":
                    raise ToolError("replacement", res)
                store.money_record(k, "done", res)
            except ToolError as e:
                if not _out_of_stock(e.payload):
                    raise
                store.money_record(k, "done", {"out_of_stock": True})
                rk = key(run_id, ticket_id, a.line_id, "refund")
                if not store.money_done(rk):
                    res = await w.call("refund", {"order_id": order_id, "line_id": a.line_id,
                                                  "amount_cents": a.fallback_refund_cents, "idempotency_key": rk,
                                                  "reason": "R3 replacement out of stock: refund item in full"})
                    store.money_record(rk, "done", res)
                extra.append(f"The replacement is out of stock, so we've refunded ${a.fallback_refund_cents/100:.2f} "
                             f"in full instead (R3).")
            continue
        if a.action == "label":
            res = await w.call("label", {"order_id": order_id, "free": a.free, "idempotency_key": k, "ticket_id": ticket_id})
        elif a.action == "refund":
            res = await w.call("refund", {"order_id": order_id, "line_id": a.line_id, "amount_cents": a.amount_cents,
                                          "idempotency_key": k, "reason": a.rule})
        elif a.action == "shipping_refund":
            res = await w.call("refund", {"order_id": order_id, "amount_cents": a.amount_cents, "idempotency_key": k,
                                          "reason": "R5 original shipping fee"})
        elif a.action == "store_credit":
            res = await w.call("store_credit", {"order_id": order_id, "email": email, "line_id": a.line_id,
                                                "amount_cents": a.amount_cents, "idempotency_key": k, "reason": a.rule})
        else:
            continue
        store.money_record(k, "done", res)
    return extra


async def note(w, run_id, ticket_id, text, tag="note"):
    """Internal note. Uses helpdesk note tool if the world has one; never fatal."""
    try:
        await w.call("note", {"ticket_id": ticket_id, "text": text[:2000], "idempotency_key": key(run_id, ticket_id, "note", tag)})
    except Exception as e:  # noqa: BLE001
        log.error("NOTE NOT WRITTEN on %s (%s): %s", ticket_id, type(e).__name__, text[:200])


async def finish(w, run_id, ticket_id, reply: str | None, status: str, note_text: str | None = None, tag="final"):
    """Note -> reply -> status. Reply and status carry idempotency keys (repeat-safe in the world)."""
    if note_text:
        await note(w, run_id, ticket_id, note_text, tag)
    if reply:
        await w.call("reply", {"ticket_id": ticket_id, "text": reply[:2000],
                               "idempotency_key": key(run_id, ticket_id, "reply", tag)})
    try:
        value, fallback = await w.status_for(status)
        if fallback and status == "with_person":
            await note(w, run_id, ticket_id, "needs a person", f"{tag}-needs-person")
        await w.call("set_status", {"ticket_id": ticket_id, "status": value,
                                    "idempotency_key": key(run_id, ticket_id, "status", f"{tag}-{value}")})
    except Exception as e:  # noqa: BLE001  reply already sent; a status problem must not hide that
        log.error("STATUS NOT SET on %s to %r: %s", ticket_id, status, e)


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
        order_id = order_id or tk.get("order_id") or None
        created = parse_dt(tk.get("created_at") or tk.get("opened_at") or tk.get("created"))
        policy: Policy = policy_for(created)
        raw = await load_order(w, order_id, email)
        order = normalize_order(raw) if raw else None
        if order and not order.email:
            order.email = email
        returns = await count_returns_90d(w, email or (order.email if order else ""), order.order_id if order else "", today) \
            if order else 0
        intent, src = await (intent_fn or read_intent)(text or "")
        d: Decision = decide(run_id=run_id, ticket_id=ticket_id, order=order, intent=intent, policy=policy, today=today,
                             returns_90d=returns)
        info.update(rules=d.rules, amount_cents=d.total_cents, policy=policy.policy_id, intent=intent,
                    intent_source=src, ticket_status=d.status, offer_cents=d.offer_cents)

        if d.needs_approval:
            akey = key(run_id, ticket_id, "approval", "request")
            res = await w.call("request_approval", {
                "channel": APPROVAL_CHANNEL, "amount_cents": d.total_cents, "idempotency_key": akey,
                "subject": f"Refund approval {ticket_id} order {order.order_id}",
                "summary": f"Ticket {ticket_id}, order {order.order_id}: ${d.total_cents/100:.2f} "
                           f"({', '.join(d.rules)}) is above the ${policy.approval_limit_cents/100:.2f} limit (R10). "
                           f"Actions: " + "; ".join(f"{a.action} {a.line_id} {a.amount_cents}" for a in d.actions)})
            approval_id = str(find_key(res, "approval_id") or find_key(res, "id") or akey)
            store.put_pending(approval_id, ticket_id, {
                "ticket_id": ticket_id, "order_id": order.order_id, "email": order.email, "product_id": product_id,
                "run_id": run_id, "actions": [a.as_dict() for a in d.actions], "approved_reply": d.approved_reply,
                "amount_cents": d.total_cents, "policy": policy.policy_id})
            await note(w, run_id, ticket_id, f"R10: ${d.total_cents/100:.2f} above approval limit; "
                                             f"approval {approval_id} requested in {APPROVAL_CHANNEL}. Waiting.", "r10")
            return {"status": "deferred", **info,
                    "summary": f"{ticket_id}: R10 approval requested for {d.total_cents} cents ({', '.join(d.rules)})."}

        extra = await run_money(w, store, order.order_id if order else "", order.email if order else email,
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


async def handle_approval(world_for, store: Store, body: dict, webhook_id: str | None) -> dict:
    """approval.decided {approval_id, subject, amount, decision, by}. Duplicates change nothing."""
    approval_id = str(body.get("approval_id") or "")
    if webhook_id and not store.first_seen(f"wh:{webhook_id}"):
        return {"status": "duplicate", "summary": f"webhook {webhook_id} already processed"}
    if approval_id and not store.first_seen(f"approval:{approval_id}"):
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
        if decision in ("approved", "approve", "yes", "accepted"):
            acts = [MoneyAction(**a) for a in p["actions"]]
            extra = await run_money(w, store, p["order_id"], p.get("email", ""), acts, tid, p.get("run_id", ""))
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

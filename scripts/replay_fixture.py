"""Build an offline replay fixture for the generic desk from one run's logs (read-only).

    .venv/bin/python scripts/replay_fixture.py <run_id> [<harness dir with the run's logs>] > tests/data/replay_<id>.json

From logs/world_<run>.jsonl (what the world answered) and deliveries/<run>.jsonl (event order) it keeps, for every
ticket the live desk planned money on: the ticket, its order and payment answers (the FIRST answer seen, i.e. before
our own refunds), the money actions the live desk ran or asked approval for (the model's plan as it was carried
out: type, rule, order, amount; no line ids, because the model gave none), and the order in which tickets arrived
and approvals were decided. No model is called and nothing is sent anywhere; the replay test feeds these plans to
the CURRENT validator and desk.
"""
from __future__ import annotations

import json, re, sys
from pathlib import Path


def build(run: str, root: Path) -> dict:
    world = [json.loads(x) for x in (root / f"logs/world_{run}.jsonl").read_text().splitlines() if x.strip()]
    tickets, orders, payments, plans = {}, {}, {}, {}
    for d in world:
        if d.get("kind") != "app" or not d.get("ok"):
            continue
        a, r = d.get("args") or {}, d.get("result") or {}
        if d["tool"] == "helpdesk_get_ticket":
            tickets.setdefault(a.get("ticket_id"), r)
        elif d["tool"] == "orders_get":
            orders.setdefault(a.get("order_id"), r)
        elif d["tool"] == "payments_get":
            payments.setdefault(a.get("order_id"), r)          # first answer: before any refund of ours
        elif d["tool"] == "teamchat_request_approval":
            tid = a["idempotency_key"].split(":")[1]
            for typ, amt, rule in re.findall(r"(refund|credit) (\d+) cents \(([^)]*)\)", a.get("reason") or ""):
                oid = ((tickets.get(tid) or {}).get("ticket") or {}).get("order_id")
                plans.setdefault(tid, []).append({"type": typ, "rule": rule, "order_id": oid, "amount_cents": int(amt),
                                                  "reason": "as asked for approval in the live run"})
        elif d["tool"] in ("payments_refund", "payments_issue_credit"):
            tid = a["idempotency_key"].split(":")[1]
            typ = "refund" if d["tool"] == "payments_refund" else "credit"
            rule, _, why = str(a.get("reason") or "").partition(":")
            acts = plans.setdefault(tid, [])
            same = next((x for x in acts if x["type"] == typ and x["amount_cents"] == a["amount"]
                         and x["reason"].startswith("as asked")), None)
            act = {"type": typ, "rule": rule.strip(), "order_id": a["order_id"], "amount_cents": a["amount"],
                   "reason": why.strip()[:200]}
            if same:
                same.update(act)
            else:
                acts.append(act)
    events = []
    for x in (root / f"deliveries/{run}.jsonl").read_text().splitlines():
        d = json.loads(x)
        if d.get("kind") == "ticket.created" and d.get("ticket_id") in plans:
            events.append({"event": "ticket", "ticket_id": d["ticket_id"], "virtual_now": d.get("virtual_now")})
        elif d.get("kind") == "approval.decided" and d.get("ticket_id") in plans and d.get("status") == "handled":
            events.append({"event": "approved", "ticket_id": d["ticket_id"], "live_paid_cents": d.get("amount_cents")})
    keep = set(plans)
    oids = {((tickets.get(t) or {}).get("ticket") or {}).get("order_id") for t in keep}
    mold_dir = next((p for p in (root / "molds").glob(f"*-{run[:8]}") if p.is_dir()), None)
    return {"run_id": run, "source": f"logs/world_{run}.jsonl + deliveries/{run}.jsonl (read-only)",
            "mold": json.loads((mold_dir / "mold.json").read_text()) if mold_dir else None,
            "tickets": {t: tickets[t] for t in sorted(keep) if t in tickets},
            "orders": {o: orders[o] for o in sorted(oids) if o in orders},
            "payments": {o: payments[o] for o in sorted(oids) if o in payments},
            "plans": {t: plans[t] for t in sorted(keep)}, "events": events}


if __name__ == "__main__":
    run = sys.argv[1]
    root = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(__file__).resolve().parents[1]
    json.dump(build(run, root), sys.stdout, indent=1, ensure_ascii=False)

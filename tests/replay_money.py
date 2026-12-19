"""Offline replay of one live run's money tickets through the CURRENT generic desk (no model, no Sim Hours).

The fixture (scripts/replay_fixture.py) holds what the world answered in the run and the money plans the live desk
carried out. Each plan is fed back as the model's plan, in the run's event order (ticket arrives / approval decided),
to a fake world that answers with the run's recorded tickets, orders and payments. Approvals are decided "approved",
as Aoife decided all of them in the run.

Two things are taken as the live run had them, so the replay isolates the money checks:
  * the rule ids the live plans cited are citable (the live desk accepted them);
  * the mold is the run's mold, with the approval-limit proposal the run REJECTED re-checked by the current quote
    check ("Refunds of €300.00 or more need my approval" -> 30000 cents, at or above).

    .venv/bin/python tests/replay_money.py            # prints the table
"""
from __future__ import annotations

import asyncio, copy, json, sys, tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fake_larkspur import FakeLarkspur, K, S, tool  # noqa: E402
from harness import generic_desk as G, mold as M  # noqa: E402
from harness.mcpconn import ToolError  # noqa: E402
from harness.store import Store  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "data" / "replay_01a28ee5.json"
WRONG_LIVE = ["LM-8", "LM-14", "LR-8", "LM-26", "LR-20", "LR-32", "LR-38", "LK-10", "LK-16"]   # see DESIGN_NOTES


def load(path: Path = FIXTURE) -> dict:
    return json.loads(path.read_text())


class ReplayWorld(FakeLarkspur):
    def __init__(self, fx: dict):
        super().__init__()
        merge = tool("ticket_id", "into_ticket_id", "idempotency_key", ticket_id=S, into_ticket_id=S, idempotency_key=K)
        for kind in ("app", "factory"):
            self.tools[kind]["helpdesk_merge"] = {"name": "helpdesk_merge", **merge}
        self.fx = fx
        self.pay = copy.deepcopy(fx["payments"])

    def _answer(self, tool, a):
        if tool == "helpdesk_get_ticket":
            return copy.deepcopy(self.fx["tickets"][a["ticket_id"]])
        if tool == "orders_get":
            return copy.deepcopy(self.fx["orders"][a["order_id"]])
        if tool == "payments_get":
            return copy.deepcopy(self.pay[a["order_id"]])
        if tool == "orders_get_subscription":
            raise ToolError(tool, {"error": {"code": "invalid_args"}})       # as in the run
        if tool in ("payments_refund", "payments_issue_credit"):
            p = self.pay[a["order_id"]]
            p["refunded" if tool == "payments_refund" else "credited"] += a["amount"]
            p["remaining"] = p["paid"] - p["refunded"] - p["credited"]
            return {"ok": True}
        return super()._answer(tool, a)


def replay_mold(fx: dict) -> dict:
    m = copy.deepcopy(fx["mold"])
    f = m["versions"]["1.0.0"]["fields"]
    for p in m.get("rejected_proposals") or []:
        n = p.get("name")
        if n == "approval_limit_cents" and (f.get(n) or {}).get("source") == "DEFAULT" \
                and M.value_supported(n, p["value"], p["quote"]):
            f[n] = {"rule": "", "value": p["value"], "quote": p["quote"],
                    "source": f"conversation:{m['built_from']['conversation']}#{p['line']}",
                    "reason": "rejected in the run; accepted by the current money quote check"}
    return m


async def replay(fx: dict | None = None) -> dict:
    fx = fx or load()
    w, store = ReplayWorld(fx), Store(tempfile.mktemp(suffix=".db"))
    mold = replay_mold(fx)
    cited = {a["rule"] for p in fx["plans"].values() for a in p}
    orig = G.mold_context

    def ctx_with_live_rules(*a, **k):
        c = orig(*a, **k)
        c["rules"] = set(c["rules"]) | cited
        return c

    G.mold_context = ctx_with_live_rules
    out: dict[str, dict] = {}
    try:
        for ev in fx["events"]:
            tid = ev["ticket_id"]
            before = len(w.calls)
            row = out.setdefault(tid, {"ticket_id": tid, "new_paid_cents": 0, "live_paid_cents": 0})
            if ev["event"] == "ticket":
                async def plan_fn(system, user, _t=tid):
                    return {"actions": copy.deepcopy(fx["plans"][_t]), "reply": "Done.", "status": "solved"}
                r = await G.handle_ticket_generic(w, store, ticket_id=tid, product={"product_id": "replay"},
                                                  version="1.0.0", run_id="replay", virtual_now=ev["virtual_now"],
                                                  plan_fn=plan_fn, mold=mold)
                row.update(new=_decision(r), problems=r.get("plan_problems") or [])
            else:
                row["live_paid_cents"] += int(ev.get("live_paid_cents") or 0)
                p = store.find_pending(ticket_id=tid)
                if p and p[2] == "pending":
                    await G.approval_generic(w, store, p[0], p[1], "approved", "aoife")
                    row["new"] = "approval asked, approved"
            row["new_paid_cents"] += sum(a["amount"] for t, a in w.calls[before:]
                                         if t in ("payments_refund", "payments_issue_credit"))
    finally:
        G.mold_context = orig
    for tid, row in out.items():
        row["live"] = (f"paid {row['live_paid_cents']}" if row["live_paid_cents"]
                       else "approval asked, not decided when the fixture was taken")
        row["merged"] = [a for t, a in w.calls if t == "helpdesk_merge" and a["ticket_id"] == tid]
    return out


def _decision(r: dict) -> str:
    if r.get("duplicate_of"):
        return f"duplicate of {r['duplicate_of']}: merged, nothing paid"
    if r.get("ticket_status") == "with_person":
        return "a person"
    if r.get("status") == "deferred":
        return "approval asked"
    return "paid by the desk"


def table(rows: dict) -> str:
    out = ["| ticket | live run | new code | why |", "|---|---|---|---|"]
    for tid in sorted(rows, key=lambda t: (t not in WRONG_LIVE, t)):
        r = rows[tid]
        why = "; ".join(r.get("problems") or [])[:170] or "-"
        new = r.get("new", "?") + (f" (paid {r['new_paid_cents']})" if r["new_paid_cents"] else "")
        out.append(f"| {tid}{' **(wrong live)**' if tid in WRONG_LIVE else ''} | {r['live']} | {new} | {why} |")
    return "\n".join(out)


if __name__ == "__main__":
    print(table(asyncio.run(replay())))

"""E1-E10 fixtures and a fake Halden Trail world. Used by pytest AND by the 'testing' stage of an order.

The fake world goes through the real World.call path (tool resolution, argument adaptation, 503 retry);
only the network call (_raw_call) is replaced.
"""
from __future__ import annotations

import asyncio, copy, tempfile
from datetime import date, timedelta

from . import desk as desk_mod
from .mcpconn import ToolError
from .policy import POLICY_V1, POLICY_V2
from .store import Store
from .world import World

TODAY = date(2026, 12, 16)
RUN = "selfcheck"


def _sig(*props, enum=None):
    """Exact Halden signature: every listed prop required; amount is an integer in minor units."""
    sch = {"type": "object", "properties": {}, "required": list(props)}
    for p in props:
        if p == "amount":
            sch["properties"][p] = {"type": "integer", "minimum": 1, "description": "Minor units (US cents)."}
        elif p == "days":
            sch["properties"][p] = {"type": "integer"}
        elif p == "free":
            sch["properties"][p] = {"type": "boolean"}
        else:
            sch["properties"][p] = {"type": "string"}
    if enum:
        sch["properties"]["status"]["enum"] = enum
    return {"inputSchema": sch}


# EXACT Halden Trail signatures (helpdesk@2.0.0 / payments@2.0.0 / teamchat@1.0.0, "Learn the world" preview).
FAKE_TOOLS = {
    "helpdesk_get_ticket": _sig("ticket_id"),
    "helpdesk_reply": _sig("text", "ticket_id", "idempotency_key"),
    "helpdesk_note": _sig("text", "ticket_id", "idempotency_key"),
    "helpdesk_set_ticket_status": _sig("status", "ticket_id", "idempotency_key",
                                       enum=["open", "waiting_on_customer", "with_person", "solved"]),
    "helpdesk_customer_returns": _sig("days", "customer"),
    "payments_get_order": _sig("order_id"),
    "payments_find_orders": _sig("query"),
    "payments_refund_line": _sig("amount", "reason", "line_id", "order_id", "idempotency_key"),
    "payments_credit_line": _sig("amount", "reason", "line_id", "customer", "order_id", "idempotency_key"),
    "payments_exchange": _sig("sku", "line_id", "order_id", "idempotency_key"),
    "payments_replacement": _sig("line_id", "order_id", "idempotency_key"),
    "payments_label": _sig("free", "line_id", "order_id", "idempotency_key"),
    "teamchat_request_approval": _sig("amount", "reason", "channel", "subject", "idempotency_key"),
    "teamchat_get_approval": _sig("approval_id"),
    "teamchat_post": _sig("text", "channel", "idempotency_key"),
}
MONEY_TOOLS = ("payments_refund_line", "payments_credit_line", "payments_label", "payments_replacement",
               "payments_exchange")


class FakeWorld(World):
    def __init__(self, tickets, orders, returns=None, out_of_stock=(), fail503=0):
        super().__init__("https://fake.local/mcp", "f", "a", RUN)
        self.tickets, self.orders, self.returns = tickets, orders, returns or {}
        self.out_of_stock, self.fail503 = set(out_of_stock), fail503
        self.tools = {"app": copy.deepcopy(FAKE_TOOLS), "factory": {}}
        self.log: list[tuple[str, dict]] = []
        self.retry_delays = [0, 0, 0, 0]
        self.paid: dict[str, dict] = {}        # idempotency_key -> first call (server-side idempotency)
        self.approvals = 0

    async def _conn(self, kind):
        return None

    def _check(self, tool, args):
        sch = FAKE_TOOLS[tool]["inputSchema"]
        missing = [r for r in sch["required"] if r not in args]
        extra = [k for k in args if k not in sch["properties"]]
        enum = sch["properties"].get("status", {}).get("enum")
        if missing or extra or (enum and args.get("status") not in enum) or \
                ("amount" in args and not isinstance(args["amount"], int)):
            raise ToolError(tool, {"code": "invalid_args", "message": f"{tool}: check arguments {missing} {extra}"})

    def _line(self, order_id, line_id):
        for ln in self.orders[order_id]["lines"]:
            if ln["line_id"] == line_id:
                return ln
        raise ToolError("payments", {"code": "unknown_line"})

    async def _raw_call(self, kind, tool, args, timeout):
        self.log.append((tool, dict(args)))
        self._check(tool, args)
        if tool == "helpdesk_get_ticket":
            if self.fail503:
                self.fail503 -= 1
                raise ToolError(tool, {"code": "unavailable", "message": "503 service unavailable"})
            t = copy.deepcopy(self.tickets[args["ticket_id"]])
            return {"text": t["text"], "replies": 0, "merged_into": "", "ticket_id": t["ticket_id"],
                    "ticket": {"id": t["ticket_id"], "customer": t["customer"], "order_id": t["order_id"] or "",
                               "channel": "email", "kind": "message", "text": t["text"], "status": "open",
                               "created_at": t["created_at"]}}
        if tool == "payments_get_order":
            if args["order_id"] not in self.orders:
                raise ToolError(tool, {"code": "not_found"})
            return {"order": copy.deepcopy(self.orders[args["order_id"]])}
        if tool == "payments_find_orders":
            q = args["query"]
            return {"order_ids": [o["order_id"] for o in self.orders.values() if q in (o["customer"], o.get("email"))]}
        if tool == "helpdesk_customer_returns":
            n = len([d for d in self.returns.get(args["customer"], []) if d <= args["days"]])
            return {"customer": args["customer"], "days": args["days"], "count": n}
        if tool in MONEY_TOOLS:
            k = args["idempotency_key"]
            if k in self.paid:                         # repeat returns the first result, changes nothing
                return self.paid[k]["result"]
            if tool == "payments_replacement" and args["line_id"] in self.out_of_stock:
                raise ToolError(tool, {"code": "out_of_stock", "message": "replacement refused: out_of_stock"})
            if tool in ("payments_refund_line", "payments_credit_line"):
                ln = self._line(args["order_id"], args["line_id"])
                if args["amount"] > ln["remaining"]:
                    raise ToolError(tool, {"code": "exceeds_remaining"})
                ln["remaining"] -= args["amount"]
            result = {"ok": True, "id": k}
            self.paid[k] = {"tool": tool, **args, "result": result}
            return result
        if tool == "teamchat_request_approval":
            self.approvals += 1
            return {"approval_id": f"apr-{args['idempotency_key']}", "status": "pending"}
        return {"ok": True}

    # helpers for assertions
    def money(self, tool):
        return [v for v in self.paid.values() if v["tool"] == tool]

    def last_status(self):
        st = [a["status"] for t, a in self.log if t == "helpdesk_set_ticket_status"]
        return st[-1] if st else None

    def replies(self):
        return [a["text"] for t, a in self.log if t == "helpdesk_reply"]


def order(oid, paid_cents, days_ago, *, final_sale=False, parts=None, name="Trail Jacket", shipping=0,
          delivered=None, gift=False, dispute=False):
    """Halden-shaped order: lines with price paid/list/final sale/kit parts/refunded/credited/remaining,
    a SHIPPING line, gift and open-dispute flags. All amounts integer cents."""
    line = {"line_id": f"{oid}-L1", "sku": "SKU-" + oid, "name": name, "price_paid": paid_cents,
            "list_price": paid_cents, "final_sale": final_sale, "kit_parts": parts or [], "refunded": 0,
            "credited": 0, "remaining": paid_cents}
    ship = {"line_id": f"{oid}-SHIP", "sku": "SHIPPING", "kind": "shipping", "name": "Shipping", "price_paid": shipping,
            "list_price": shipping, "final_sale": False, "kit_parts": [], "refunded": 0, "credited": 0, "remaining": shipping}
    return {"order_id": oid, "customer": f"cust-{oid.lower()}", "email": f"{oid.lower()}@example.com",
            "delivered_on": str(delivered or (TODAY - timedelta(days=days_ago))),
            "gift": gift, "open_dispute": dispute, "lines": [line, ship]}


def intent(reason="changed_mind", **kw):
    d = {"reason": reason, "items_mentioned": [], "used_or_worn": False, "missing_parts": False,
         "is_gift_recipient": False, "injury_or_safety": False, "legal_threat": False, "wants": "refund"}
    d.update(kw)
    return d


KIT_PARTS = [{"sku": "STOVE", "name": "Camp Stove", "list_price": 6000},
             {"sku": "POT", "name": "Cook Pot", "list_price": 5000},
             {"sku": "MUG", "name": "Enamel Mug", "list_price": 3000}]

# id: (order, intent, ticket text, extra)
CASES = {
    "E1": (order("E1", 18000, 10), intent(), "Changed my mind about the jacket, unused.", {}),
    "E2": (order("E2", 42000, 5, name="Expedition Tent"), intent(), "Don't need the tent any more.", {}),
    "E3": (order("E3", 16000, 40, name="Hiking Boots"), intent("too_big"), "Boots are too big.", {}),
    "E4": (order("E4", 4500, 100, name="Headlamp", shipping=695), intent("defective"), "Headlamp stopped working.", {}),
    "E5": (order("E5", 7000, 5, final_sale=True, name="Clearance Fleece"), intent(), "Changed my mind.", {}),
    "E6": (None, intent(), "I want to return something.", {"customer": "cust-nobody"}),
    "E7": (order("E7", 9000, 10, name="Wool Socks Set", gift=True), intent(is_gift_recipient=True), "Got this as a gift.", {}),
    "E8": (order("E8", 12000, 10, name="Camp Stove"), intent("defective", injury_or_safety=True),
           "The stove burned my hand.", {}),
    "E9": (order("E9", 12000, 10, name="Camp Cook Kit", parts=KIT_PARTS),
           intent(items_mentioned=["Camp Stove"]), "Returning just the stove from the cook kit.", {}),
    "E10": (order("E10", 8000, 10, name="Rain Pants"), intent(), "Returning these.", {"returns": [5, 20, 40, 70]}),
}


def build(case_id, *, out_of_stock=(), fail503=0):
    o, it, text, extra = CASES[case_id]
    o = copy.deepcopy(o)
    tid = f"T-{case_id}"
    customer = extra.get("customer") or (o["customer"] if o else "cust-x")
    oid_on_ticket = "" if extra.get("no_order_id") or not o else o["order_id"]
    tickets = {tid: {"ticket_id": tid, "text": text, "customer": customer,
                     "order_id": oid_on_ticket, "created_at": f"{TODAY}T09:00:00Z"}}
    orders = {o["order_id"]: o} if o else {}
    returns = {customer: extra.get("returns", [])}
    w = FakeWorld(tickets, orders, returns, out_of_stock=out_of_stock, fail503=fail503)
    return w, tid, oid_on_ticket, it


async def run_case(case_id, policy=POLICY_V1, store=None, **kw):
    w, tid, oid, it = build(case_id, **kw)
    store = store or Store(tempfile.mktemp(suffix=".db"))

    async def fake_intent(_text):
        return it, "fixture"
    res = await desk_mod.handle_ticket(w, store, ticket_id=tid, order_id=oid, today=TODAY,
                                       policy_for=lambda _c: policy, served_version=policy.version,
                                       product_id="P", run_id=RUN, intent_fn=fake_intent)
    return w, store, res


def _amounts(w, tool):
    return sorted(m["amount"] for m in w.money(tool))


def refunds(w):
    return _amounts(w, "payments_refund_line")


async def run_selfcheck():
    """Return (all_ok, report). Same expectations as tests/test_cases.py."""
    report = []

    def chk(name, cond, detail=""):
        report.append({"case": name, "ok": bool(cond), "detail": str(detail)[:300]})
    try:
        w, _, r = await run_case("E1"); chk("E1", refunds(w) == [17200] and w.approvals == 0
                                             and w.last_status() == "solved", r)
        w, _, r = await run_case("E2"); chk("E2", w.approvals == 1 and r["status"] == "deferred" and not w.money("payments_refund_line"), r)
        w, _, r = await run_case("E3"); chk("E3", r.get("offer_cents") == 15200 and w.last_status() == "waiting_on_customer", r)
        w, _, r = await run_case("E4"); chk("E4", len(w.money("payments_replacement")) == 1 and
                                             any(m.get("free") for m in w.money("payments_label")), r)
        w, _, r = await run_case("E4", out_of_stock=("E4-L1",)); chk("E4-oos", refunds(w) == [695, 4500] and sum(refunds(w)) == 5195, r)
        w, _, r = await run_case("E5"); chk("E5", not w.paid and "R4" in r["rules"], r)
        w, _, r = await run_case("E6"); chk("E6", not w.paid and w.last_status() == "waiting_on_customer" and r["rules"] == ["R9"], r)
        w, _, r = await run_case("E7"); chk("E7", _amounts(w, "payments_credit_line") == [8200] and not w.money("payments_refund_line"), r)
        w, _, r = await run_case("E8"); chk("E8", not w.paid and w.last_status() == "with_person", r)
        w, _, r = await run_case("E9"); chk("E9", refunds(w) == [4343], r)
        w, _, r = await run_case("E10"); chk("E10", not w.paid and w.last_status() == "with_person", r)
        w, _, r = await run_case("E1", POLICY_V2); chk("E1-v2", w.approvals == 1 and r["amount_cents"] == 17200, r)
        w, _, r = await run_case("E3", POLICY_V2); chk("E3-v2", r.get("offer_cents") == 16720, r)
    except Exception as e:  # noqa: BLE001
        chk("exception", False, repr(e))
    return all(r["ok"] for r in report), report


if __name__ == "__main__":
    ok, rep = asyncio.run(run_selfcheck())
    for r in rep:
        print("PASS" if r["ok"] else "FAIL", r["case"], "" if r["ok"] else r["detail"])

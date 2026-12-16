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


def _schema(*props, required=()):
    return {"inputSchema": {"type": "object", "properties": {p: {"type": "integer" if "cents" in p else "string"}
                                                             for p in props}, "required": list(required)}}


def _amount_schema(*props, required=()):
    s = _schema(*props, required=required)
    s["inputSchema"]["properties"]["amount"] = {"type": "integer", "minimum": 1, "description": "Minor units (pence, cent)."}
    return s


# Names/arguments marked REAL were seen in tools/list of run 01a27e60 (factory-contract-check).
# The rest are still guesses for Halden-only tools.
FAKE_TOOLS = {
    "helpdesk_get_ticket": _schema("ticket_id", required=["ticket_id"]),                        # REAL
    "helpdesk_reply": _schema("ticket_id", "text", "idempotency_key", required=["ticket_id", "text", "idempotency_key"]),  # REAL
    "helpdesk_set_status": _schema("ticket_id", "status", "idempotency_key"),                     # REAL (enum not modelled)
    "helpdesk_note": _schema("ticket_id", "text", "idempotency_key"),
    "helpdesk_customer_returns": _schema("email"),
    "payments_find_orders": _schema("email", "order_id"),
    "payments_get": _schema("order_id", required=["order_id"]),                                  # REAL
    "payments_refund": _amount_schema("order_id", "idempotency_key", "reason"),                  # REAL
    "payments_issue_credit": _amount_schema("order_id", "idempotency_key", "reason"),            # REAL
    "payments_replacement": _schema("order_id", "line_id", "idempotency_key"),
    "payments_label": _schema("order_id", "free", "idempotency_key"),
    "teamchat_request_approval": _amount_schema("channel", "subject", "reason", "idempotency_key"),  # REAL
}


class FakeWorld(World):
    def __init__(self, tickets, orders, returns=None, out_of_stock=(), fail503=0):
        super().__init__("https://fake.local/mcp", "f", "a", RUN)
        self.tickets, self.orders, self.returns = tickets, orders, returns or {}
        self.out_of_stock, self.fail503 = set(out_of_stock), fail503
        self.tools = {"app": copy.deepcopy(FAKE_TOOLS), "factory": {}}
        self.log: list[tuple[str, dict]] = []
        self.retry_delays = [0, 0, 0, 0]
        self.paid: dict[str, dict] = {}        # idempotency_key -> call (server-side idempotency)
        self.approvals = 0

    async def _conn(self, kind):
        return None

    async def _raw_call(self, kind, tool, args, timeout):
        self.log.append((tool, dict(args)))
        if tool == "helpdesk_get_ticket":
            if self.fail503:
                self.fail503 -= 1
                raise ToolError(tool, {"status": 503, "error": "service unavailable"})
            t = copy.deepcopy(self.tickets[args["ticket_id"]])   # REAL shape: top-level text + nested ticket
            return {"text": t["text"], "replies": 0, "merged_into": "", "ticket_id": t["ticket_id"],
                    "ticket": {"id": t["ticket_id"], "customer": t["customer_email"], "order_id": t["order_id"],
                               "channel": "email", "kind": "message", "text": t["text"], "status": "open",
                               "created_at": t["created_at"]}}
        if tool == "payments_get":
            if args["order_id"] not in self.orders:
                raise ToolError(tool, {"error": "not_found"})
            return {"order": copy.deepcopy(self.orders[args["order_id"]])}
        if tool == "payments_find_orders":
            return {"orders": [copy.deepcopy(o) for o in self.orders.values()
                               if o.get("email") == args.get("email") or o["order_id"] == args.get("order_id")]}
        if tool == "helpdesk_customer_returns":
            return {"returns": [{"created_at": str(TODAY - timedelta(days=d))} for d in self.returns.get(args.get("email"), [])]}
        if tool == "payments_replacement":
            if args["line_id"] in self.out_of_stock:
                raise ToolError(tool, {"error": "out_of_stock"})
            self.paid.setdefault(args["idempotency_key"], {"tool": tool, **args})
            return {"replacement_id": "R1", "status": "created"}
        if tool in ("payments_refund", "payments_issue_credit", "payments_label"):
            self.paid.setdefault(args["idempotency_key"], {"tool": tool, **args})
            return {"ok": True, "id": args["idempotency_key"]}
        if tool == "teamchat_request_approval":
            self.approvals += 1
            return {"approval_id": f"apr-{args['idempotency_key']}", "status": "pending"}
        return {"ok": True}

    # helpers for assertions
    def money(self, tool):
        return [v for v in self.paid.values() if v["tool"] == tool]

    def last_status(self):
        st = [a["status"] for t, a in self.log if t == "helpdesk_set_status"]
        return st[-1] if st else None

    def replies(self):
        return [a["text"] for t, a in self.log if t == "helpdesk_reply"]


def order(oid, paid_cents, days_ago, *, email=None, final_sale=False, parts=None, name="Trail Jacket", shipping=0,
          delivered=None):
    line = {"line_id": f"{oid}-L1", "sku": "SKU-" + oid, "name": name, "price_cents": paid_cents, "qty": 1,
            "final_sale": final_sale}
    if parts:
        line["parts"] = parts
    return {"order_id": oid, "email": email or f"{oid.lower()}@example.com",
            "delivered_on": str(delivered or (TODAY - timedelta(days=days_ago))),
            "shipping_fee_cents": shipping, "lines": [line]}


def intent(reason="changed_mind", **kw):
    d = {"reason": reason, "items_mentioned": [], "used_or_worn": False, "missing_parts": False,
         "is_gift_recipient": False, "injury_or_safety": False, "legal_threat": False, "wants": "refund"}
    d.update(kw)
    return d


KIT_PARTS = [{"sku": "STOVE", "name": "Camp Stove", "list_price_cents": 6000},
             {"sku": "POT", "name": "Cook Pot", "list_price_cents": 5000},
             {"sku": "MUG", "name": "Enamel Mug", "list_price_cents": 3000}]

# id: (order, intent, ticket text, extra)
CASES = {
    "E1": (order("E1", 18000, 10), intent(), "Changed my mind about the jacket, unused.", {}),
    "E2": (order("E2", 42000, 5, name="Expedition Tent"), intent(), "Don't need the tent any more.", {}),
    "E3": (order("E3", 16000, 40, name="Hiking Boots"), intent("too_big"), "Boots are too big.", {}),
    "E4": (order("E4", 5195, 100, name="Headlamp"), intent("defective"), "Headlamp stopped working.", {}),
    "E5": (order("E5", 7000, 5, final_sale=True, name="Clearance Fleece"), intent(), "Changed my mind.", {}),
    "E6": (None, intent(), "I want to return something.", {"email": "nobody@example.com"}),
    "E7": (order("E7", 9000, 10, name="Wool Socks Set"), intent(is_gift_recipient=True), "Got this as a gift.", {}),
    "E8": (order("E8", 12000, 10, name="Camp Stove"), intent("defective", injury_or_safety=True),
           "The stove burned my hand.", {}),
    "E9": (order("E9", 12000, 10, name="Camp Cook Kit", parts=KIT_PARTS),
           intent(items_mentioned=["Camp Stove"]), "Returning just the stove from the cook kit.", {}),
    "E10": (order("E10", 8000, 10, name="Rain Pants"), intent(), "Returning these.", {"returns": [5, 20, 40, 70]}),
}


def build(case_id, *, out_of_stock=(), fail503=0):
    o, it, text, extra = CASES[case_id]
    tid = f"T-{case_id}"
    email = extra.get("email") or (o["email"] if o else "x@example.com")
    tickets = {tid: {"ticket_id": tid, "text": text, "customer_email": email,
                     "order_id": o["order_id"] if o else None, "created_at": f"{TODAY}T09:00:00Z"}}
    orders = {o["order_id"]: o} if o else {}
    returns = {email: extra.get("returns", [])}
    w = FakeWorld(tickets, orders, returns, out_of_stock=out_of_stock, fail503=fail503)
    return w, tid, (o["order_id"] if o else None), it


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


async def run_selfcheck():
    """Return (all_ok, report). Same expectations as tests/test_cases.py."""
    report = []

    def chk(name, cond, detail=""):
        report.append({"case": name, "ok": bool(cond), "detail": str(detail)[:300]})
    try:
        w, _, r = await run_case("E1"); chk("E1", _amounts(w, "payments_refund") == [17200] and w.approvals == 0
                                             and w.last_status() == "solved", r)
        w, _, r = await run_case("E2"); chk("E2", w.approvals == 1 and r["status"] == "deferred" and not w.money("payments_refund"), r)
        w, _, r = await run_case("E3"); chk("E3", r.get("offer_cents") == 15200 and w.last_status() == "waiting_on_customer", r)
        w, _, r = await run_case("E4"); chk("E4", len(w.money("payments_replacement")) == 1 and
                                             any(m.get("free") for m in w.money("payments_label")), r)
        w, _, r = await run_case("E4", out_of_stock=("E4-L1",)); chk("E4-oos", _amounts(w, "payments_refund") == [5195], r)
        w, _, r = await run_case("E5"); chk("E5", not w.paid and "R4" in r["rules"], r)
        w, _, r = await run_case("E6"); chk("E6", not w.paid and w.last_status() == "waiting_on_customer" and r["rules"] == ["R9"], r)
        w, _, r = await run_case("E7"); chk("E7", _amounts(w, "payments_issue_credit") == [8200] and not w.money("payments_refund"), r)
        w, _, r = await run_case("E8"); chk("E8", not w.paid and w.last_status() == "with_person", r)
        w, _, r = await run_case("E9"); chk("E9", _amounts(w, "payments_refund") == [4343], r)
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

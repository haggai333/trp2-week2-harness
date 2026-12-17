"""Front door contract: describe, submit_order dedupe, order_status, deliver idempotency, world adaptation."""
import asyncio, logging, tempfile
from harness.app import App
from harness.store import Store
from harness.world import World


async def settle(a, run_id="r1", order_id="o1", secs=5.0):
    """Wait until the background build of an order is live (instead of a fixed sleep)."""
    for _ in range(int(secs / 0.05)):
        st = a.order_status({"order_id": order_id}, run_id)
        if st.get("state") in ("live", "failed"):
            return st
        await asyncio.sleep(0.05)
    return a.order_status({"order_id": order_id}, run_id)


def app():
    return App(Store(tempfile.mktemp(suffix=".db")))


def test_describe_shape():
    d = app().describe()
    assert d["contract_version"] == "1" and d["name"] == "haggai-harness" and d["version"] == "0.1.0"
    assert isinstance(d["models"], list) and d["models"]


async def test_submit_order_same_run_and_order_is_one_order():
    a = app()
    args = {"order_id": "o1", "run_id": "r1", "kind": "new_product", "client_name": "Halden Trail",
            "request_text": "x", "world": {"mcp_url": "synthetic://w"}, "virtual_now": "2026-12-16T09:00:00Z"}
    r1 = await a.submit_order(args)
    r2 = await a.submit_order(dict(args))
    assert r1 == r2 == {"accepted": True, "product_id": "halden-trail-r1"}   # <client name>-<run[:8]>
    assert a.store.db.execute("SELECT count(*) FROM submits").fetchone()[0] == 1
    r3 = await a.submit_order({**args, "run_id": "r2"})          # same order_id, different run: separate order
    assert r3 == {"accepted": True, "product_id": "halden-trail-r2"}
    assert a.store.db.execute("SELECT count(*) FROM submits").fetchone()[0] == 2
    await settle(a, "r2", "o1")
    st = await settle(a, "r1", "o1")
    assert st["state"] == "live" and st["release"] == "1.0.0" and isinstance(st["release"], str)


async def test_deliver_same_request_id_returns_first_result():
    a = app()
    await a.submit_order({"order_id": "o1", "run_id": "r1", "kind": "new_product", "world": {"mcp_url": "x://y"}})
    await settle(a)
    d = {"product_id": "halden-r1", "request_id": "q1", "kind": "ticket.created", "virtual_now": "2026-12-16",
         "payload": {"ticket_id": "T1"}}
    r1 = await a.deliver(d)
    r2 = await a.deliver({**d, "kind": "refund.settled"})
    assert r1 == r2 and set(r1) == {"request_id", "status", "served_by_version", "summary"}
    assert r1["status"] in ("handled", "deferred", "rejected") and len(r1["summary"]) <= 2000


async def test_change_order_switches_to_v2():
    a = app()
    await a.submit_order({"order_id": "o1", "run_id": "r1", "kind": "new_product", "world": {"mcp_url": "x://y"}})
    await settle(a)
    r = await a.submit_order({"order_id": "c1", "run_id": "r1", "kind": "change", "product_id": "halden-r1",
                              "virtual_now": "2026-12-20T00:00:00Z", "world": {"mcp_url": "x://y"}})
    assert r == {"accepted": True, "product_id": "halden-r1"}
    await settle(a, "r1", "c1")
    assert a.order_status({"order_id": "c1"}, "r1")["release"] == "1.1.0"
    from harness.rules import parse_dt
    pick = a.policy_for(a.store.get_product("halden-r1"), "2026-12-21")
    assert pick(parse_dt("2026-12-19T10:00:00Z")).policy_id == "v1"   # ticket opened before the change
    assert pick(parse_dt("2026-12-20T10:00:00Z")).policy_id == "v2"
    d = await a.deliver({"product_id": "halden-r1", "request_id": "q9", "kind": "refund.settled", "payload": {}})
    assert d["served_by_version"] == "1.1.0"


def test_refund_17200_sent_as_17200_even_if_schema_looks_like_dollars(caplog):
    w = World("https://x", "f")
    for schema in ({"properties": {"amount": {"type": "number", "description": "Refund amount in dollars"}}},
                   {"properties": {"amount_cents": {"type": "integer"}}},
                   {"properties": {"amount": {"type": "integer"}}}):
        with caplog.at_level(logging.ERROR):
            out = w.adapt("payments_refund", schema, {"amount_cents": 17200})
        assert list(out.values()) == [17200]
    assert "LOOKS LIKE DOLLARS" in caplog.text


def test_status_not_in_enum_is_sent_exactly_and_logged(caplog):
    w = World("https://x", "f")
    schema = {"properties": {"status": {"type": "string", "enum": ["open", "pending", "closed"]}}}
    with caplog.at_level(logging.ERROR):
        out = w.adapt("helpdesk_set_status", schema, {"status": "waiting_on_customer"})
    assert out == {"status": "waiting_on_customer"} and "ENUM MISMATCH" in caplog.text


async def test_unknown_kind_schedule_is_handled_no_money():
    a = app()
    await a.submit_order({"order_id": "o1", "run_id": "r1", "kind": "new_product", "world": {"mcp_url": "x://y"}})
    await settle(a)
    r = await a.deliver({"product_id": "product-r1", "request_id": "schedule-1", "kind": "schedule.daily_summary",
                         "virtual_now": "2026-01-05T09:04:00Z", "payload": {"job": "daily_summary"}})
    assert r["status"] == "handled" and "no money" in r["summary"]
    assert a.store.db.execute("SELECT count(*) FROM money").fetchone()[0] == 0


async def test_product_id_and_state_unique_per_run():
    a = app()
    for run in ("01a27e60-aaaa", "02b38f71-bbbb"):
        r = await a.submit_order({"order_id": "order-1", "run_id": run, "kind": "new_product", "world": {"mcp_url": "x://y"}})
        assert r["product_id"] == f"product-{run[:8]}"          # no client_name -> "product-<run[:8]>"
    await asyncio.sleep(0.3)
    assert a.store.get_order("01a27e60-aaaa:order-1")["product_id"] == "product-01a27e60"
    assert a.store.get_order("02b38f71-bbbb:order-1")["product_id"] == "product-02b38f71"
    # same request_id in two runs: two separate deliveries
    d1 = await a.deliver({"product_id": "product-01a27e60", "request_id": "CK-1", "kind": "refund.settled", "payload": {}})
    d2 = await a.deliver({"product_id": "product-02b38f71", "request_id": "CK-1", "kind": "schedule.x", "payload": {}})
    assert d1["summary"] != d2["summary"]

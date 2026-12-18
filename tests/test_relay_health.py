"""Health / describe through the relay worker is answered in under 2 s while every poller is waiting.

18 Dec 15:54: a health check (5 s deadline) was answered after 16.7 s ("expired"): the ack and reply went over the
session whose 4 long polls filled the platform's 4 waiting slots. The fake relay below enforces that limit
(at most 4 requests in flight per relay key; a poll waits up to 5 s for an item)."""
import asyncio, tempfile, time

from harness import config, relay as R
from harness.app import App
from harness.store import Store


class FakeRelayServer:
    def __init__(self):
        self.slots = asyncio.Semaphore(4)        # the platform's limit, per relay key (not per session)
        self.items: asyncio.Queue = asyncio.Queue()
        self.replies: dict[str, float] = {}
        self.in_flight = 0
        self.max_in_flight = 0


SERVER: FakeRelayServer | None = None


class FakeConn:
    def __init__(self, url, token, name="mcp"):
        self.name = name

    async def open(self):
        return self

    async def close(self):
        pass

    async def call(self, tool, args, timeout=60):
        s = SERVER
        async with s.slots:
            s.in_flight += 1
            s.max_in_flight = max(s.max_in_flight, s.in_flight)
            try:
                if tool == "endpoint_inbox_next":
                    try:
                        return {"item": await asyncio.wait_for(s.items.get(), 5)}
                    except asyncio.TimeoutError:
                        return {}
                if tool == "endpoint_reply":
                    s.replies[args["message_id"]] = time.time()
                    return {"message_id": args["message_id"], "status": "accepted"}
                return {"status": "ok"}
            finally:
                s.in_flight -= 1


async def test_health_reply_under_2_s_while_all_pollers_wait(monkeypatch):
    global SERVER
    SERVER = FakeRelayServer()
    monkeypatch.setattr(R, "MCPConn", FakeConn)
    relay = R.Relay(App(Store(tempfile.mktemp(suffix=".db"))))
    await relay.connect(which="poll")
    await relay.connect(which="ctl")
    pollers = [asyncio.create_task(relay.poller(i)) for i in range(max(1, min(config.POLLERS, 3)))]
    try:
        await asyncio.sleep(0.3)                                    # every poller is now waiting on the server
        for i in range(3):                                          # three health checks in a row
            mid = f"health-{i}"
            sent = time.time()
            await SERVER.items.put({"message_id": mid, "kind": "health", "tool": "describe",
                                    "sent_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(sent)),
                                    "args": {}})
            for _ in range(100):
                if mid in SERVER.replies:
                    break
                await asyncio.sleep(0.05)
            assert mid in SERVER.replies and SERVER.replies[mid] - sent < 2.0, SERVER.replies
            await asyncio.sleep(0.2)                                # the poller is back to waiting
        assert SERVER.max_in_flight <= 4
    finally:
        relay.stop.set()
        for p in pollers:
            p.cancel()


def test_describe_answers_at_once():
    a = App(Store(tempfile.mktemp(suffix=".db")))
    t0 = time.time()
    d = a.describe()
    assert time.time() - t0 < 2.0 and d["contract_version"] == "1" and d["name"] == config.NAME

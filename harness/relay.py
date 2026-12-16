"""Relay worker: the front door, reached through Sim Hours' relay (no public server needed).

Loop per poller: endpoint_inbox_next(wait_s=20) -> endpoint_inbox_ack -> handle in its own task ->
endpoint_reply(message_id, output|error). One shared MCP session; reconnects on failure.
"""
from __future__ import annotations

import asyncio, logging, signal, time
from datetime import datetime

from . import config
from .app import App
from .mcpconn import MCPConn
from .redact import jsonl

log = logging.getLogger("relay")
RAW_LOG = config.LOGS / "relay.jsonl"


def deadline_s(item) -> float:
    """Seconds left until the item's deadline (deadlines run from sent_wall_ms)."""
    now = time.time()
    d = item.get("deadline") or item.get("deadline_ms")
    try:
        if isinstance(d, (int, float)):
            return (d / 1000 if d > 1e11 else d) - now
        if isinstance(d, str):
            return datetime.fromisoformat(d.replace("Z", "+00:00")).timestamp() - now
    except ValueError:
        pass
    sent = item.get("sent_wall_ms")
    budget = {"deliver": 120, "submit_order": 10}.get(_tool(item), 5)
    return (sent / 1000 + budget - now) if sent else budget


def _tool(item) -> str:
    t = str(item.get("tool") or "")
    return t.replace("/", ".").split(".")[-1]


class Relay:
    def __init__(self, app: App):
        self.app = app
        self.conn: MCPConn | None = None
        self.gen = 0
        self.lock = asyncio.Lock()
        self.active: set[str] = set()
        self.tasks: set[asyncio.Task] = set()
        self.stop = asyncio.Event()

    async def connect(self, seen_gen=None):
        async with self.lock:
            if self.conn is not None and (seen_gen is None or seen_gen != self.gen):
                return
            if self.conn is not None:
                await self.conn.close()
                self.conn = None
            delay = 1
            while not self.stop.is_set():
                try:
                    self.conn = await MCPConn(config.RELAY_URL, config.RELAY_KEY, "relay").open()
                    self.gen += 1
                    log.info("relay connected (gen %d)", self.gen)
                    return
                except Exception as e:  # noqa: BLE001
                    log.error("relay connect failed: %s; retry in %ds", type(e).__name__, delay)
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 30)

    async def rcall(self, tool, args, timeout=40):
        for attempt in range(3):
            gen = self.gen
            try:
                return await self.conn.call(tool, args, timeout=timeout)
            except Exception as e:  # noqa: BLE001
                if type(e).__name__ == "ToolError":
                    raise
                log.warning("relay %s failed (%s); reconnecting", tool, type(e).__name__)
                await self.connect(seen_gen=gen)
        raise RuntimeError(f"relay {tool} failed after reconnects")

    async def poller(self, n):
        while not self.stop.is_set():
            try:
                res = await self.rcall("endpoint_inbox_next", {"wait_s": 20}, timeout=45)
            except Exception as e:  # noqa: BLE001
                log.error("poller %d: %s", n, e)
                await asyncio.sleep(2)
                continue
            item = res.get("item") if "item" in res else (res if res.get("message_id") else None)
            if not item:
                continue
            t = asyncio.create_task(self.handle(item))
            self.tasks.add(t)
            t.add_done_callback(self.tasks.discard)

    async def handle(self, item: dict):
        mid = str(item.get("message_id") or "")
        jsonl(RAW_LOG, {"t": time.time(), "dir": "in", "item": item})
        if not mid or mid in self.active:
            return                                   # duplicate delivery of an item we are already working on
        cached = self.app.store.get_reply(mid)
        self.active.add(mid)
        try:
            try:
                await self.rcall("endpoint_inbox_ack", {"message_id": mid}, timeout=15)
            except Exception as e:  # noqa: BLE001
                log.warning("ack %s failed: %s", mid, e)
            if cached is not None:
                out, err = cached.get("output"), cached.get("error")
            else:
                out, err = await self.dispatch(item)
                self.app.store.put_reply(mid, {"output": out, "error": err})
            args = {"message_id": mid}
            if err:
                args["error"] = err
            else:
                args["output"] = out
            res = await self.rcall("endpoint_reply", args, timeout=20)
            jsonl(RAW_LOG, {"t": time.time(), "dir": "out", "message_id": mid, "kind": item.get("kind"),
                            "tool": item.get("tool"), "reply": args, "relay_status": res})
        except Exception as e:  # noqa: BLE001
            log.error("handle %s failed: %s", mid, e)
        finally:
            self.active.discard(mid)

    async def dispatch(self, item) -> tuple[dict | None, dict | None]:
        kind = item.get("kind")
        run_id = str(item.get("run_id") or "")
        args = item.get("args") or item.get("arguments") or {}
        try:
            if kind == "health":
                return self.app.describe(), None
            if kind == "probe":
                return {"status": 200, "body": self.app.describe()}, None
            if kind == "webhook":
                body = item.get("body") or {}
                t = asyncio.create_task(self.app.webhook(str(item.get("type") or ""), str(item.get("webhook_id") or ""),
                                                         body, run_id))
                self.tasks.add(t)
                t.add_done_callback(self.tasks.discard)
                return {}, None                          # answer fast; work continues in background
            if kind == "call":
                tool = _tool(item)
                if tool == "describe":
                    return self.app.describe(args), None
                if tool == "order_status":
                    return self.app.order_status(args, run_id), None
                if tool == "submit_order":
                    return await asyncio.wait_for(self.app.submit_order(args, run_id), timeout=8), None
                if tool == "deliver":
                    budget = max(5.0, min(deadline_s(item) - 3, 115))
                    try:
                        return await asyncio.wait_for(asyncio.shield(self.app.deliver(args, run_id)), timeout=budget), None
                    except asyncio.TimeoutError:
                        rid = str(args.get("request_id") or "")
                        prod = self.app.store.get_product(str(args.get("product_id") or "")) or {}
                        out = {"request_id": rid, "status": "deferred", "served_by_version": prod.get("version") or "1.0.0",
                               "summary": "still processing; result recorded when done"}
                        dk = self.app._dkey(args, run_id)
                        return self.app.store.put_deliver(dk, out) if dk else out, None
                return None, {"code": "unknown_tool", "message": f"unknown tool {tool}"[:500]}
            return None, {"code": "unknown_kind", "message": f"unknown kind {kind}"[:500]}
        except Exception as e:  # noqa: BLE001
            log.exception("dispatch failed")
            return None, {"code": "internal_error", "message": f"{type(e).__name__}"[:500]}


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=[logging.FileHandler(config.LOGS / "harness.log"), logging.StreamHandler()])
    for noisy in ("httpx", "httpx2", "mcp"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if not config.RELAY_KEY:
        raise SystemExit("SIMHOURS_RELAY_KEY missing in .env")
    relay = Relay(App())
    loop = asyncio.get_running_loop()
    for s in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(s, relay.stop.set)
    await relay.connect()
    pollers = [asyncio.create_task(relay.poller(i)) for i in range(min(config.POLLERS, 4))]
    log.info("worker up: %d pollers", len(pollers))
    await relay.stop.wait()
    for p in pollers:
        p.cancel()
    if relay.conn:
        await relay.conn.close()


if __name__ == "__main__":
    asyncio.run(main())

"""Relay worker: the front door, reached through Sim Hours' relay (no public server needed).

Loop per poller: endpoint_inbox_next(wait_s=20) -> endpoint_inbox_ack -> handle in its own task ->
endpoint_reply(message_id, output|error). Reconnects on failure.

Two MCP sessions: "poll" carries the long polls (endpoint_inbox_next, up to 20 s each) and "ctl" carries acks and
replies. 18 Dec 15:54: with 4 long polls and the acks/replies on ONE session, a health reply waited 16.7 s behind
the waiting polls (5 s deadline, "expired"); the platform allows 4 waiting polls, so we keep 3 pollers and send
acks/replies on their own session, which never waits behind a poll. Every reply records its timings (relay.jsonl).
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


def sent_ts(item) -> float:
    """Epoch seconds the relay sent the item (sent_at / sent_wall_ms); now if missing."""
    v = item.get("sent_wall_ms")
    if isinstance(v, (int, float)):
        return v / 1000
    v = item.get("sent_at")
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return time.time()


def _tool(item) -> str:
    t = str(item.get("tool") or "")
    return t.replace("/", ".").split(".")[-1]


class Relay:
    def __init__(self, app: App):
        self.app = app
        self.conns: dict[str, MCPConn | None] = {"poll": None, "ctl": None}
        self.gens: dict[str, int] = {"poll": 0, "ctl": 0}
        self.locks: dict[str, asyncio.Lock] = {"poll": asyncio.Lock(), "ctl": asyncio.Lock()}
        self.active: set[str] = set()
        self.tasks: set[asyncio.Task] = set()
        self.stop = asyncio.Event()

    @property
    def conn(self) -> MCPConn | None:            # the polling session (kept for callers and tests)
        return self.conns["poll"]

    @property
    def gen(self) -> int:
        return self.gens["poll"]

    async def connect(self, seen_gen=None, which: str = "poll"):
        async with self.locks[which]:
            if self.conns[which] is not None and (seen_gen is None or seen_gen != self.gens[which]):
                return
            if self.conns[which] is not None:
                await self.conns[which].close()
                self.conns[which] = None
            delay = 1
            while not self.stop.is_set():
                try:
                    self.conns[which] = await MCPConn(config.RELAY_URL, config.RELAY_KEY, f"relay-{which}").open()
                    self.gens[which] += 1
                    log.info("relay connected (%s, gen %d)", which, self.gens[which])
                    return
                except Exception as e:  # noqa: BLE001
                    log.error("relay connect (%s) failed: %s; retry in %ds", which, type(e).__name__, delay)
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 30)

    async def rcall(self, tool, args, timeout=40):
        which = "poll" if tool == "endpoint_inbox_next" else "ctl"     # acks/replies never wait behind a poll
        for attempt in range(3):
            if self.conns[which] is None:
                await self.connect(which=which)
            gen = self.gens[which]
            try:
                return await self.conns[which].call(tool, args, timeout=timeout)
            except Exception as e:  # noqa: BLE001
                if type(e).__name__ == "ToolError":
                    raise
                log.warning("relay %s failed (%s); reconnecting %s", tool, type(e).__name__, which)
                await self.connect(seen_gen=gen, which=which)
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
            async def ack():
                try:
                    await self.rcall("endpoint_inbox_ack", {"message_id": mid}, timeout=15)
                except Exception as e:  # noqa: BLE001
                    log.warning("ack %s failed: %s", mid, e)
            t0 = time.time()
            ack_task = asyncio.create_task(ack())        # ack runs alongside the work, not before it
            if cached is not None:
                out, err = cached.get("output"), cached.get("error")
            else:
                out, err = await self.dispatch(item)
                self.app.store.put_reply(mid, {"output": out, "error": err})
            t_work = time.time()
            await ack_task
            t_ack = time.time()
            args = {"message_id": mid}
            if err:
                args["error"] = err
            else:
                args["output"] = out
            res = await self.rcall("endpoint_reply", args, timeout=20)
            t_end = time.time()
            timing = {"work_s": round(t_work - t0, 3), "ack_wait_s": round(t_ack - t_work, 3),
                      "reply_s": round(t_end - t_ack, 3), "since_sent_s": round(t_end - sent_ts(item), 3)}
            jsonl(RAW_LOG, {"t": t_end, "dir": "out", "message_id": mid, "kind": item.get("kind"),
                            "tool": item.get("tool"), "reply": args, "relay_status": res, "timing": timing})
            if timing["since_sent_s"] > 2 or str((res or {}).get("status")) == "expired":
                log.warning("SLOW REPLY %s %s: %s, relay status %s", item.get("kind"), mid, timing,
                            (res or {}).get("status"))
        except Exception as e:  # noqa: BLE001
            log.error("handle %s failed: %s", mid, e)
        finally:
            self.active.discard(mid)

    async def deliver_with_watchdog(self, item, args, run_id) -> dict:
        """Answer within config.WATCHDOG_S of sent_at. If the work is slower, answer 'deferred' (stored as the first
        answer for this request_id) and let the work finish in the background; it records the real outcome."""
        left = config.WATCHDOG_S - (time.time() - sent_ts(item))
        budget = max(min(2.0, config.WATCHDOG_S), min(left, deadline_s(item) - 3))
        work = asyncio.ensure_future(self.app.deliver(args, run_id))   # keeps running after the watchdog fires
        self.tasks.add(work)
        work.add_done_callback(self.tasks.discard)
        try:
            return await asyncio.wait_for(asyncio.shield(work), timeout=budget)
        except asyncio.TimeoutError:
            rid = str(args.get("request_id") or "")
            tid = (args.get("payload") or {}).get("ticket_id") or rid
            prod = self.app.store.get_product(str(args.get("product_id") or "")) or {}
            out = {"request_id": rid, "status": "deferred", "served_by_version": prod.get("version") or "1.0.0",
                   "summary": f"{tid}: still processing; the result is recorded when done"}
            dk = self.app._dkey(args, run_id)
            stored = self.app.store.put_deliver(dk, out) if dk else out
            self.app.watchdogged.add(dk)
            log.error("WATCHDOG DEFERRED %s (request %s) after %.0f s since sent_at; work continues in background",
                      tid, rid, time.time() - sent_ts(item))
            return stored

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
                    return await self.deliver_with_watchdog(item, args, run_id), None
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
    await relay.connect(which="poll")
    await relay.connect(which="ctl")
    pollers = [asyncio.create_task(relay.poller(i)) for i in range(max(1, min(config.POLLERS, 3)))]
    log.info("worker up: %d pollers", len(pollers))
    await relay.stop.wait()
    for p in pollers:
        p.cancel()
    for c in relay.conns.values():
        if c:
            await c.close()


if __name__ == "__main__":
    asyncio.run(main())

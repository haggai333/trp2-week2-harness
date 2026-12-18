"""A real MCP Streamable-HTTP world on 127.0.0.1, run by uvicorn in its own thread and event loop.

Used to test the build path against real MCP connections (MCPConn / World), not a mock:
ask_person can be made to hang so the harness's per-call timeout fires and the connection is retired.
"""
from __future__ import annotations

import asyncio, socket, threading, time

import uvicorn
from mcp.server.mcpserver import MCPServer


class FakeMCPWorld:
    def __init__(self, ask_hangs: bool = True, scenario: str = "halden-trail"):
        self.ask_hangs, self.scenario = ask_hangs, scenario
        self.calls: list[tuple[str, dict]] = []
        self.built = threading.Event()
        srv = MCPServer("fake-world")

        @srv.tool()
        async def view() -> dict:
            self.calls.append(("view", {}))
            return {"scenario": {"id": self.scenario}, "personas": [{"id": "ivy"}, {"id": "tomas"}]}

        @srv.tool()
        async def policy_list() -> dict:
            self.calls.append(("policy_list", {}))
            return {"pages": []}

        @srv.tool()
        async def policy_read(page_id: str) -> dict:
            return {"text": ""}

        @srv.tool()
        async def ask_person(persona_id: str, question: str) -> dict:
            self.calls.append(("ask_person", {"persona_id": persona_id}))
            if self.ask_hangs:
                await asyncio.sleep(30)          # longer than the harness's per-call timeout
            return {"reply": "R1 Return window: 30 days."}

        @srv.tool()
        async def mark_build_complete(order_id: str, release: dict) -> dict:
            self.calls.append(("mark_build_complete", {"order_id": order_id, "release": release}))
            self.built.set()
            return {"ok": True, "order_id": order_id}

        @srv.tool()
        async def teamchat_post(text: str, channel: str, idempotency_key: str = "") -> dict:
            self.calls.append(("teamchat_post", {"text": text, "channel": channel, "idempotency_key": idempotency_key}))
            return {"ok": True, "message_id": f"m{len(self.calls)}"}

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        cfg = uvicorn.Config(srv.streamable_http_app(), host="127.0.0.1", port=self.port, log_level="warning")
        self.server = uvicorn.Server(cfg)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        t0 = time.time()
        while not self.server.started:
            if time.time() - t0 > 10:
                raise RuntimeError("fake world did not start")
            time.sleep(0.02)
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(5)

    def names(self) -> list[str]:
        return [n for n, _ in self.calls]

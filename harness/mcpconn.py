"""One reusable MCP Streamable-HTTP connection (session kept open until closed)."""
import asyncio, contextlib, json, logging
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

log = logging.getLogger("mcpconn")


class MCPConn:
    """One MCP session, owned by ONE task.

    The MCP client's streamable_http_client / ClientSession use anyio task groups and cancel scopes, which must be
    exited by the same task that entered them. Run 3 (01a27ed8) closed a retired connection from another task and the
    shared session broke, so the build never reached mark_build_complete. Now open() starts an owner task that enters
    the contexts, waits for a close event, and exits them itself. close() (from any task) only sets the event and
    waits for the owner. Calls (call/list_tools) may come from any task.
    """
    CLOSE_WAIT_S = 10.0     # close() waits this long for the owner task to exit its contexts, then cancels it

    def __init__(self, url: str, token: str, name: str = "mcp"):
        self.url, self.token, self.name = url, token, name
        self.session: ClientSession | None = None
        self._owner: asyncio.Task | None = None
        self._close_ev: asyncio.Event | None = None

    async def _own(self, ready: asyncio.Future):
        try:
            async with contextlib.AsyncExitStack() as stack:
                http = create_mcp_http_client(headers={"Authorization": f"Bearer {self.token}"})
                await stack.enter_async_context(http)
                read, write = await stack.enter_async_context(streamable_http_client(self.url, http_client=http))
                session = await stack.enter_async_context(ClientSession(read, write))
                await session.initialize()
                self.session = session
                ready.set_result(self)
                await self._close_ev.wait()          # the only way out: close() sets it (or the task is cancelled)
                self.session = None
        except BaseException as e:  # noqa: BLE001
            self.session = None
            if not ready.done():
                ready.set_exception(e if isinstance(e, Exception) else RuntimeError(f"{self.name}: {e!r}"))
            elif not isinstance(e, (asyncio.CancelledError, GeneratorExit)):
                log.warning("%s: connection ended with %s: %s", self.name, type(e).__name__, str(e)[:200])
        finally:
            self.session = None

    async def open(self):
        loop = asyncio.get_running_loop()
        ready = loop.create_future()
        self._close_ev = asyncio.Event()
        self._owner = loop.create_task(self._own(ready), name=f"mcp-owner-{self.name}")
        try:
            return await ready
        except BaseException:
            self._close_ev.set()
            if not self._owner.done():
                self._owner.cancel()
            raise

    async def close(self):
        """Safe from any task: signal the owner task and wait for it to exit its own contexts."""
        self.session = None
        if self._close_ev is not None:
            self._close_ev.set()
        t = self._owner
        if t is not None and not t.done() and t is not asyncio.current_task():
            done, _ = await asyncio.wait({t}, timeout=self.CLOSE_WAIT_S)
            if not done:
                log.error("%s: owner task did not exit in %.0f s; cancelling it", self.name, self.CLOSE_WAIT_S)
                t.cancel()
                await asyncio.wait({t}, timeout=self.CLOSE_WAIT_S)

    @property
    def closed(self) -> bool:
        return self._owner is None or self._owner.done()

    async def list_tools(self) -> list[dict]:
        if self.session is None:
            raise ConnectionError(f"{self.name}: connection closed")
        res = await self.session.list_tools()
        return [t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in res.tools]

    async def call(self, tool: str, args: dict, timeout: float = 60) -> dict:
        """Call a tool; return parsed result dict. Raises ToolError on isError."""
        if self.session is None:
            raise ConnectionError(f"{self.name}: connection closed")
        res = await self.session.call_tool(tool, args, read_timeout_seconds=timeout)
        return parse_result(res, tool)


class ToolError(Exception):
    def __init__(self, tool, payload):
        self.tool, self.payload = tool, payload
        super().__init__(f"{tool}: {str(payload)[:500]}")

    def is_unavailable(self) -> bool:
        """True for a 503 / temporarily-unavailable answer (safe to retry)."""
        s = json.dumps(self.payload).lower() if not isinstance(self.payload, str) else self.payload.lower()
        return any(w in s for w in ("503", "unavailable", "try again", "brownout", "temporar", "timeout", "overloaded"))

    def text(self) -> str:
        return json.dumps(self.payload).lower() if not isinstance(self.payload, str) else self.payload.lower()


def parse_result(res, tool="?") -> dict:
    d = res.model_dump(mode="json", by_alias=True, exclude_none=True) if hasattr(res, "model_dump") else res
    payload = d.get("structuredContent")
    if payload is None:
        texts = [c.get("text", "") for c in d.get("content", []) if c.get("type") == "text"]
        txt = "\n".join(texts)
        try:
            payload = json.loads(txt) if txt else {}
        except ValueError:
            payload = {"text": txt}
    if d.get("isError"):
        raise ToolError(tool, payload)
    # Sim Hours world envelope: {"ok": bool, "data": {..., "response": {...}}, "error": {...}, "grade": ...}
    if isinstance(payload, dict) and "ok" in payload and ("data" in payload or "error" in payload):
        if payload.get("ok") is False:
            raise ToolError(tool, payload.get("error") or payload)
        data = payload.get("data")
        # B2: a 503 arrives INSIDE an ok envelope: data.status "unavailable", response {"error": ..., "status": 503}
        if isinstance(data, dict):
            resp = data.get("response") if isinstance(data.get("response"), dict) else {}
            st = str(data.get("status") or "ok").lower()
            if st not in ("ok", "") or resp.get("status") in (429, 500, 502, 503, 504) or \
                    (isinstance(resp.get("error"), str) and resp.get("status") not in (None, 200)):
                raise ToolError(tool, {"envelope_status": st, **resp})
        if isinstance(data, dict) and isinstance(data.get("response"), dict):
            inner = dict(data["response"])
            inner.setdefault("_envelope", {k: v for k, v in data.items() if k != "response"})
            return inner
        payload = data if data is not None else {}
    return payload if isinstance(payload, dict) else {"result": payload}

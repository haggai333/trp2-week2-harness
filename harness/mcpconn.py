"""One reusable MCP Streamable-HTTP connection (session kept open until closed)."""
import contextlib, json
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client


class MCPConn:
    def __init__(self, url: str, token: str, name: str = "mcp"):
        self.url, self.token, self.name = url, token, name
        self.session: ClientSession | None = None
        self._stack: contextlib.AsyncExitStack | None = None

    async def open(self):
        stack = contextlib.AsyncExitStack()
        try:
            http = create_mcp_http_client(headers={"Authorization": f"Bearer {self.token}"})
            await stack.enter_async_context(http)
            read, write = await stack.enter_async_context(streamable_http_client(self.url, http_client=http))
            self.session = await stack.enter_async_context(ClientSession(read, write))
            await self.session.initialize()
        except BaseException:
            await stack.aclose()
            raise
        self._stack = stack
        return self

    async def close(self):
        if self._stack:
            with contextlib.suppress(BaseException):
                await self._stack.aclose()
        self._stack, self.session = None, None

    async def list_tools(self) -> list[dict]:
        res = await self.session.list_tools()
        return [t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in res.tools]

    async def call(self, tool: str, args: dict, timeout: float = 60) -> dict:
        """Call a tool; return parsed result dict. Raises ToolError on isError."""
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

"""World client: calls the scenario's MCP tools with the right token, adapting to its schemas.

* Logical names ("refund") are resolved to the world's real tool names from tools/list.
* Our canonical argument names are mapped onto the schema's property names; mismatches are logged loudly.
* 503 / unavailable answers are retried after 1, 2, 4, 8 s (same idempotency key, so safe).
"""
from __future__ import annotations

import asyncio, json, logging, time

from .mcpconn import MCPConn, ToolError
from .redact import add_secret, jsonl, redact
from . import config

log = logging.getLogger("world")

# Names seen in tools/list of Halden run 01a27e74 FIRST (helpdesk_set_status, payments_refund, payments_credit),
# then the "Learn the world" preview names, then contract-check names. tools/list at run time decides.
CANDIDATES = {
    "view": ["view"],
    "ask_person": ["ask_person"],
    "practice_reset": ["practice_reset"],
    "mark_build_complete": ["mark_build_complete"],
    "report_change_live": ["report_change_live"],
    "policy_list": ["policy_list"],
    "policy_read": ["policy_read"],
    "get_ticket": ["helpdesk_get_ticket"],
    "reply": ["helpdesk_reply"],
    "note": ["helpdesk_note"],
    "set_status": ["helpdesk_set_status", "helpdesk_set_ticket_status"],
    "customer_returns": ["helpdesk_customer_returns"],
    "get_order": ["payments_get_order", "payments_get"],
    "find_orders": ["payments_find_orders"],
    "refund": ["payments_refund", "payments_refund_line"],
    "store_credit": ["payments_credit", "payments_credit_line", "payments_issue_credit"],
    "replacement": ["payments_replacement"],
    "label": ["payments_label"],
    "exchange": ["payments_exchange"],          # R2 only OFFERS an exchange; never called by the desk
    "request_approval": ["teamchat_request_approval"],
    "get_approval": ["teamchat_get_approval"],
    "post": ["teamchat_post"],
    # generic engine (Larkspur-style worlds; Sim Hours Factory contract guide). Explicit names, no guessing.
    "search_tickets": ["helpdesk_search"],
    "merge": ["helpdesk_merge"],
    "orders_get": ["orders_get"],
    "orders_search": ["orders_search"],
    "orders_update_address": ["orders_update_address"],
    "get_subscription": ["orders_get_subscription"],
    "subscription_skip": ["subscription_skip"],
    "subscription_pause": ["subscription_pause"],
    "subscription_cancel": ["subscription_cancel"],
    "subscription_swap": ["subscription_swap"],
    "payments_get": ["payments_get"],
    "credit": ["payments_issue_credit", "payments_credit"],
    "kitchen_cutoffs": ["kitchen_get_cutoffs"],
    "kitchen_report": ["kitchen_file_packing_report"],
}
FUZZY: dict[str, list[str]] = {}   # no fuzzy tool guessing: a missing tool is logged loudly
ALIASES = {
    "ticket_id": ["ticket_id"],
    "order_id": ["order_id"],
    "line_id": ["line_id"],
    "customer": ["customer", "customer_id"],
    "query": ["query"],
    "days": ["days"],
    "text": ["text"],
    "status": ["status"],
    "amount_cents": ["amount", "amount_cents"],
    "idempotency_key": ["idempotency_key"],
    "reason": ["reason"],
    "free": ["free"],
    "sku": ["sku"],
    "channel": ["channel"],
    "subject": ["subject"],
    "summary": ["reason"],
    "person": ["persona_id"],
    "question": ["question"],
    "release": ["release"],
    "version": ["version"],
    "page_id": ["page_id"],
    "policy_id": ["page_id", "policy_id"],
    "approval_id": ["approval_id"],
    "subscription_id": ["subscription_id", "sub_id"],
    "week": ["week", "week_id", "iso_week"],
    "address": ["address", "new_address", "shipping_address"],
}
RETRY_DELAYS = [1, 2, 4, 8]
RETIRE_CLOSE_AFTER_S = 60.0   # a retired connection is closed this long after it is retired
CALL_TIMEOUT = 15.0     # seconds per attempt; a hung call is abandoned and retried with the SAME args/key
# Exact ticket-status mapping table (our status -> help desk status). No fuzzy matching.
STATUS_MAP = {"waiting_on_customer": "waiting_on_customer", "with_person": "with_person", "solved": "solved"}
# FALLBACK ONLY when the world's status enum lacks our exact value (e.g. the contract-check world:
# open|pending|solved|closed). Halden accepts our exact values, so this must never fire there.
STATUS_FALLBACK = {"waiting_on_customer": "pending", "with_person": "open"}


def find_key(obj, name):
    """Find the first value for key `name` anywhere in a nested dict/list."""
    if isinstance(obj, dict):
        if obj.get(name):
            return obj[name]
        for v in obj.values():
            r = find_key(v, name)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_key(v, name)
            if r:
                return r
    return None


class World:
    """One scenario world (mcp_url) with a factory token and maybe an app token."""

    def __init__(self, mcp_url: str, factory_token: str, app_token: str | None = None, run_id: str = "?"):
        self.url, self.factory_token, self.app_token, self.run_id = mcp_url, factory_token, app_token, run_id
        add_secret(factory_token or "")
        add_secret(app_token or "")
        self.conns: dict[str, MCPConn] = {}
        self.tools: dict[str, dict[str, dict]] = {}     # token-kind -> tool name -> schema
        self.locks: dict[str, asyncio.Lock] = {}
        self.calls_log = config.LOGS / f"world_{run_id}.jsonl"
        self.retry_delays: list[int] | None = None   # None = module default (1, 2, 4, 8 s)
        self.call_timeout: float | None = None       # None = module default CALL_TIMEOUT
        self._retired_tasks: set = set()     # delayed closes of retired connections
        self._retired: set[MCPConn] = set()
        self.questions_asked = 0       # ask_person calls for this order (hard cap: max_questions, never exceeded)
        self.max_questions = 60        # set from config/shops.json once the scenario is known
        self.live_locked = False       # True during the build: only the practice copy (factory token) may be used

    @property
    def real(self) -> bool:
        return isinstance(self.url, str) and self.url.startswith("https://")

    def _token(self, kind):
        return self.app_token if kind == "app" and self.app_token else self.factory_token

    async def _conn(self, kind) -> MCPConn:
        lock = self.locks.setdefault(kind, asyncio.Lock())
        async with lock:
            c = self.conns.get(kind)
            if c is not None and c.session is None:      # its owner task ended (server dropped it): clean up
                await c.close()
            if c is None or c.session is None:
                c = await MCPConn(self.url, self._token(kind), f"world-{kind}").open()
                self.conns[kind] = c
                if kind not in self.tools:
                    self.tools[kind] = {t["name"]: t for t in await c.list_tools()}
            return c

    async def list_all_tools(self) -> dict:
        out = {}
        for kind in ("factory", "app"):
            if kind == "app" and not self.app_token:
                continue
            try:
                await self._conn(kind)
                out[kind] = list(self.tools[kind].values())
            except Exception as e:  # noqa: BLE001
                out[kind] = {"error": f"{type(e).__name__}: {str(e)[:300]}"}
        return out

    async def status_for(self, status: str, kind: str = "app") -> tuple[str, bool]:
        """Value to send to set_status: our exact value if the enum allows it (or there is no enum),
        else the STATUS_FALLBACK value (logged as ERROR). Returns (value, fallback_used)."""
        try:
            await self._conn(kind)
        except Exception:  # noqa: BLE001
            return status, False
        tool = self.resolve(kind, "set_status")
        props = ((self.tools.get(kind, {}).get(tool) or {}).get("inputSchema") or {}).get("properties") or {}
        enum = (props.get("status") or props.get("state") or {}).get("enum")
        if not enum or status in enum:
            return status, False
        fb = STATUS_FALLBACK.get(status)
        if fb in enum:
            log.error("STATUS FALLBACK USED: %r not in %s enum %s -> sending %r", status, tool, enum, fb)
            return fb, True
        log.error("STATUS %r not in %s enum %s and no fallback; sending exact value", status, tool, enum)
        return status, False

    async def _raw_call(self, kind, tool, args, timeout):
        c = await self._conn(kind)
        return await c.call(tool, args, timeout=timeout)

    def _retire(self, kind):
        """Drop a suspect connection for NEW calls; close it RETIRE_CLOSE_AFTER_S later so other tickets' in-flight
        calls on it are not cut off (closing it at once caused 'Connection closed' on unrelated calls).
        The close only signals the connection's owner task (MCPConn.close), so doing it from this delayed task is
        safe: run 3's hang came from exiting the MCP client's contexts in a task that did not enter them."""
        old = self.conns.pop(kind, None)
        if old is not None:
            self._retired.add(old)
            log.warning("retiring %s connection; closing it in %.0f s", kind, RETIRE_CLOSE_AFTER_S)

            async def later():
                try:
                    await asyncio.sleep(RETIRE_CLOSE_AFTER_S)
                finally:
                    await old.close()
                    self._retired.discard(old)
            t = asyncio.get_running_loop().create_task(later())
            self._retired_tasks.add(t)
            t.add_done_callback(self._retired_tasks.discard)

    async def close(self):
        for c in list(self.conns.values()) + list(self._retired):
            await c.close()
        self.conns.clear()
        self._retired.clear()
        for t in list(self._retired_tasks):
            t.cancel()

    def resolve(self, kind: str, logical: str) -> str | None:
        names = self.tools.get(kind, {})
        for n in CANDIDATES.get(logical, [logical]):
            if n in names:
                return n
        for frag in FUZZY.get(logical, []):
            hits = [n for n in names if frag in n and not n.startswith(("teamchat", "policy", "practice"))]
            if hits:
                log.error("TOOL NAME GUESS: %s -> %s (fuzzy)", logical, hits[0])
                return hits[0]
        return None

    def schema(self, kind: str, logical: str) -> tuple[str | None, dict]:
        """(real tool name, inputSchema) for a logical name, or (None, {}) when the world lacks it."""
        tool = self.resolve(kind, logical)
        return (tool, (self.tools.get(kind, {}).get(tool) or {}).get("inputSchema") or {}) if tool else (None, {})

    def adapt(self, tool: str, schema: dict, args: dict) -> dict:
        props = (schema or {}).get("properties") or {}
        if not props:
            return args
        out = {}
        for k, v in args.items():
            if v is None:
                continue
            target = k if k in props else next((a for a in ALIASES.get(k, []) if a in props and a not in out), None)
            if target is None:
                log.warning("ARG DROPPED: %s.%s not in schema %s", tool, k, sorted(props))
                continue
            if k == "amount_cents":
                # Halden Trail amounts are US cents (integers), per the Sim Hours Factory guide.
                # We ALWAYS send cents unchanged; a dollars-looking schema is only reported.
                p = props[target]
                desc = (p.get("description") or "").lower()
                if p.get("type") == "number" or "dollar" in desc or ("cent" not in target.lower() and "cent" not in desc and "minor unit" not in desc):
                    log.error("AMOUNT SCHEMA LOOKS LIKE DOLLARS: %s.%s (type=%s) - sending cents %r UNCHANGED",
                              tool, target, p.get("type"), v)
            if k == "status":
                v = STATUS_MAP.get(v, v)   # exact mapping table, never a guess
            enum = props[target].get("enum")
            if enum and isinstance(v, str) and v not in enum:
                log.error("ENUM MISMATCH: %s.%s=%r not in schema enum %s - sending exact value unchanged",
                          tool, target, v, enum)
            if target != k:
                log.info("arg rename %s.%s -> %s", tool, k, target)
            out[target] = v
        missing = [r for r in (schema.get("required") or []) if r not in out]
        if missing:
            log.error("SCHEMA MISMATCH: %s missing required %s (have %s)", tool, missing, sorted(out))
        return out

    async def call(self, logical: str, args: dict, *, kind: str = "app", timeout: float = 30) -> dict:
        """Call a logical tool. kind: 'app' (live services) or 'factory'."""
        if not self.real:
            raise RuntimeError("synthetic world: no calls")
        if kind == "app" and getattr(self, "live_locked", False):
            # Phase 1: the live copy is not touched before mark_build_complete (practice copy only)
            log.error("LIVE COPY LOCKED: %s refused before mark_build_complete", logical)
            raise ToolError(logical, {"error": "live_locked: the live copy is not used before mark_build_complete"})
        if kind == "app" and str(args.get("idempotency_key") or "").startswith("practice:"):
            raise ToolError(logical, {"error": "practice key on the live copy refused"})
        if logical == "ask_person":
            n, cap = getattr(self, "questions_asked", 0), getattr(self, "max_questions", 60)
            if n >= cap:
                log.error("QUESTION LIMIT: %d questions already asked for this order; not asking more", n)
                raise ToolError(logical, {"error": f"question_limit: {cap} questions already asked for this order"})
            self.questions_asked = n + 1          # counted before the call: concurrent questions cannot pass the cap
        await self._conn(kind)
        tool = self.resolve(kind, logical)
        if tool is None and kind == "app":
            await self._conn("factory")
            if self.resolve("factory", logical):
                kind, tool = "factory", self.resolve("factory", logical)
        if tool is None:
            raise ToolError(logical, {"error": "tool_not_found", "available": sorted(self.tools.get(kind, {}))})
        sent = self.adapt(tool, self.tools[kind][tool].get("inputSchema", {}), args)
        last = None
        delays = self.retry_delays if self.retry_delays is not None else RETRY_DELAYS
        for attempt, delay in enumerate([0] + delays):
            if delay:
                await asyncio.sleep(delay)
            t0 = time.time()
            per_try = min(timeout, self.call_timeout if self.call_timeout is not None else CALL_TIMEOUT)
            try:
                # `sent` (incl. idempotency_key) was built ONCE above: every retry repeats the exact same call
                res = await asyncio.wait_for(self._raw_call(kind, tool, sent, per_try), per_try)
                jsonl(self.calls_log, {"t": t0, "tool": tool, "kind": kind, "args": sent, "ok": True, "result": res,
                                       "attempt": attempt})
                return res
            except ToolError as e:
                jsonl(self.calls_log, {"t": t0, "tool": tool, "kind": kind, "args": sent, "ok": False,
                                       "error": redact(e.payload), "attempt": attempt})
                if not e.is_unavailable():
                    raise
                last = e
            except Exception as e:  # noqa: BLE001  transport error: reconnect and retry
                jsonl(self.calls_log, {"t": t0, "tool": tool, "kind": kind, "args": sent, "ok": False,
                                       "error": f"{type(e).__name__}: {str(e)[:300]}", "attempt": attempt})
                if isinstance(e, asyncio.TimeoutError):
                    log.warning("%s timed out after %.0f s (attempt %d); retrying with the same idempotency key",
                                tool, per_try, attempt)
                last = e
                self._retire(kind)
        raise last if last else RuntimeError("retries exhausted")


def world_from(world_obj: dict | None, run_id: str = "?", extra: dict | None = None) -> World:
    w = world_obj or {}
    url = w.get("mcp_url") or find_key(w, "mcp_url") or ""
    ft = w.get("factory_token") or find_key(w, "factory_token") or ""
    at = w.get("app_token") or find_key(w, "app_token") or (find_key(extra, "app_token") if extra else None)
    return World(url, ft, at, run_id)


def dump_schemas(path, tools: dict):
    with open(path, "w") as f:
        json.dump(redact(tools), f, indent=1)

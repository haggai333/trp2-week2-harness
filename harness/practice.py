"""Phase-1 smoke tests on the PRACTICE copy of the shop's services, then practice_reset.

During the build the factory token reaches the practice instance (the brief lists `instances: ["practice"]` and
`practice_reset`); the app token reaches the live copy, which World refuses while `live_locked` is set (until
mark_build_complete). Every call here uses kind="factory".

What the smoke does, read-only, bounded, never fatal:
  1. schema check: each logical tool the desk uses is resolved on the practice copy and our canonical arguments are
     adapted to its schema; required arguments we cannot fill are listed (no call made for this part);
  2. reads: kitchen cutoffs (parsed in the shop's time zone), an orders search, and for the first order found its
     payment record and tickets: the answer SHAPES (keys) are recorded, so a parser mismatch shows before go-live;
  3. practice_reset, always, after the smoke (even if a step failed).
Written to docs/practice_smoke_<run>.json.
"""
from __future__ import annotations

import asyncio, json, logging, time
from datetime import datetime, timezone

from . import config
from .redact import redact

log = logging.getLogger("practice")
SMOKE_S = 30.0
# logical tool -> canonical arguments we would send (values are placeholders; only the NAMES are checked)
DESK_ARGS = {
    "get_ticket": {"ticket_id": "t"}, "reply": {"ticket_id": "t", "text": "x", "idempotency_key": "k"},
    "set_status": {"ticket_id": "t", "status": "solved", "idempotency_key": "k"},
    "orders_get": {"order_id": "o"}, "payments_get": {"order_id": "o"},
    "refund": {"order_id": "o", "amount_cents": 1, "reason": "r", "idempotency_key": "k"},
    "credit": {"customer": "c", "order_id": "o", "amount_cents": 1, "reason": "r", "idempotency_key": "k"},
    "request_approval": {"channel": "c", "subject": "s", "amount_cents": 1, "reason": "r", "idempotency_key": "k"},
    "kitchen_cutoffs": {}, "kitchen_report": {"week": "2026-W52", "idempotency_key": "k"},
}


def _shape(v, depth: int = 0):
    if isinstance(v, dict):
        return {k: _shape(x, depth + 1) for k, x in list(v.items())[:20]} if depth < 2 else sorted(v)[:20]
    if isinstance(v, list):
        return [_shape(v[0], depth + 1)] if v else []
    return type(v).__name__


def schema_check(w) -> dict:
    out = {}
    for logical, args in DESK_ARGS.items():
        tool, schema = w.schema("factory", logical) if hasattr(w, "schema") else (None, None)
        if not tool:
            out[logical] = {"tool": None}
            continue
        sent = w.adapt(tool, schema or {}, args)
        missing = [r for r in (schema or {}).get("required") or [] if r not in sent]
        out[logical] = {"tool": tool, "sent": sorted(sent), "missing_required": missing}
    return out


async def smoke(w, run_id: str, tz=None) -> dict:
    from .plan import parse_cutoffs
    rec: dict = {"t": time.time(), "run_id": run_id, "kind": "factory (practice copy)", "steps": []}

    async def step(name, logical, args):
        t0 = time.time()
        try:
            res = await w.call(logical, args, kind="factory", timeout=10)
            rec["steps"].append({"step": name, "ok": True, "time_s": round(time.time() - t0, 2), "shape": _shape(res)})
            return res
        except Exception as e:  # noqa: BLE001
            rec["steps"].append({"step": name, "ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"})
            return None

    try:
        rec["schemas"] = schema_check(w)
        cuts = await step("kitchen cutoffs", "kitchen_cutoffs", {})
        if cuts is not None:
            parsed = parse_cutoffs(cuts, tz)
            rec["cutoffs_parsed"] = {k: v.isoformat() for k, v in list(parsed.items())[:5]}
            rec["cutoffs_tz"] = str(tz) if tz else "UTC (no shop time zone)"
        week = datetime.now(timezone.utc).strftime("%G-W%V")
        found = await step("orders search", "orders_search", {"week": week})
        orders = (found.get("orders") or found.get("results") or []) if isinstance(found, dict) else (found or [])
        oid = next((o if isinstance(o, str) else (o.get("order_id") or o.get("id"))
                    for o in orders if o), None) if isinstance(orders, list) else None
        if oid:
            await step("order", "orders_get", {"order_id": oid})
            await step("payments", "payments_get", {"order_id": oid})
            await step("tickets for the order", "search_tickets", {"query": str(oid)})
    finally:
        # always restore the practice copy, whatever the smoke did
        await step("practice_reset", "practice_reset", {})
        rec["reset"] = rec["steps"][-1]["ok"]
        (config.DOCS / f"practice_smoke_{run_id}.json").write_text(json.dumps(redact(rec), indent=1, default=str))
    ok = sum(s["ok"] for s in rec["steps"])
    log.info("PRACTICE SMOKE %s: %d/%d steps ok, practice_reset %s", run_id, ok, len(rec["steps"]),
             "done" if rec["reset"] else "FAILED")
    return rec


async def smoke_bounded(w, run_id: str, tz=None) -> dict | None:
    try:
        return await asyncio.wait_for(smoke(w, run_id, tz), SMOKE_S)
    except Exception as e:  # noqa: BLE001  (incl. timeout): the build goes on
        log.error("PRACTICE SMOKE %s did not finish: %s", run_id, type(e).__name__)
        try:          # still restore the practice copy
            await asyncio.wait_for(w.call("practice_reset", {}, kind="factory", timeout=10), 12)
        except Exception as e2:  # noqa: BLE001
            log.error("practice_reset after the smoke failed: %s", type(e2).__name__)
        return None

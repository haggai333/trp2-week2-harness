"""Phase-1 smoke tests on the PRACTICE copy of the shop's services, then practice_reset.

During the build the factory token reaches the practice instance (the brief lists `instances: ["practice"]` and
`practice_reset`); the app token reaches the live copy, which World refuses while `live_locked` is set (until
mark_build_complete). Every call here uses kind="factory".

  1. schema check: each logical tool the desk uses is resolved on the practice copy and our canonical arguments are
     adapted to its schema; required arguments we cannot fill are listed (no call made for this part);
  2. reads: kitchen cutoffs (parsed in the shop's time zone), an orders search, and for the first order found the
     order, its payment record, its subscription and its tickets: real ids for step 3, answer shapes recorded;
  3. writes: ONE call per write tool the desk may use for this mold (note, address, refund 1 cent, credit 1 cent,
     subscription skip / pause / swap / cancel; cancel last), with the real ids from step 2 and the argument names the
     live desk sends. Idempotency keys start "practice:" (live keys start with the run id, and World refuses a
     "practice:" key on the live copy). A failed write is a BUILD FINDING (kind "argument" when the error names an
     argument, a schema or validation), never a crash: the build goes on;
  4. practice_reset, always (try/finally), also when a step failed or timed out.
Every write's result goes to ledger/practice_<run>.jsonl (tool, argument shape, ok/error, error text, finding);
the whole record to docs/practice_smoke_<run>.json.
"""
from __future__ import annotations

import asyncio, json, logging, re, time
from datetime import datetime, timezone

from . import config
from .redact import redact

log = logging.getLogger("practice")
SMOKE_S = 45.0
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


ARG_ERROR = re.compile(r"argument|param|field|schema|validat|required|missing|unexpected|invalid|type|"
                       r"additional ?propert|not allowed|unknown", re.I)
# mold words -> the write tools that mold can lead the desk to call (a tool no rule mentions is not tried)
MOLD_WORDS = {"subscription_skip": r"skip", "subscription_pause": r"pause", "subscription_swap": r"swap",
              "subscription_cancel": r"cancel", "orders_update_address": r"address",
              "refund": r"refund", "credit": r"credit"}


def practice_key(run_id: str, logical: str, n: int) -> str:
    """Never equal to a live key: live keys start with the run id (plan.effect_key, desk.key)."""
    return f"practice:{run_id}:{logical}:{n}"


def write_tools(mold: dict | None) -> list[str]:
    """Write tools the desk may call for this mold, in a safe order (cancel last); 'note' always."""
    if not mold:
        wanted = list(MOLD_WORDS)
    else:
        text = json.dumps(mold.get("versions") or {}, ensure_ascii=False).lower()
        wanted = [t for t, pat in MOLD_WORDS.items() if re.search(pat, text)]
    order = ["note", "orders_update_address", "refund", "credit", "subscription_skip", "subscription_pause",
             "subscription_swap", "subscription_cancel"]
    return [t for t in order if t == "note" or t in wanted]


def _args_shape(a: dict) -> dict:
    return {k: (type(v).__name__ if k != "idempotency_key" else "practice:...") for k, v in a.items()}


def _ledger(run_id: str, rec: dict) -> None:
    config.LEDGER.mkdir(parents=True, exist_ok=True)
    with open(config.LEDGER / f"practice_{run_id}.jsonl", "a") as f:
        f.write(json.dumps(redact(rec), ensure_ascii=False, default=str) + "\n")


def _first(res, *keys):
    if isinstance(res, dict):
        for k in keys:
            if res.get(k) not in (None, "", [], {}):
                return res[k]
        for v in res.values():
            if isinstance(v, dict):
                got = _first(v, *keys)
                if got not in (None, "", [], {}):
                    return got
    return None


async def smoke(w, run_id: str, tz=None, mold: dict | None = None) -> dict:
    from .plan import parse_cutoffs
    rec: dict = {"t": time.time(), "run_id": run_id, "kind": "factory (practice copy)", "steps": [], "writes": [],
                 "findings": []}

    async def step(name, logical, args):
        t0 = time.time()
        try:
            res = await w.call(logical, args, kind="factory", timeout=10)
            rec["steps"].append({"step": name, "ok": True, "time_s": round(time.time() - t0, 2), "shape": _shape(res)})
            return res
        except Exception as e:  # noqa: BLE001
            rec["steps"].append({"step": name, "ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"})
            return None

    async def write(n, logical, args):
        tool, schema = w.schema("factory", logical)
        args = {**args, "idempotency_key": practice_key(run_id, logical, n)}
        row = {"t": time.time(), "run_id": run_id, "copy": "practice", "logical": logical, "tool": tool,
               "args_shape": _args_shape(args)}
        if not tool:
            row.update(ok=False, error="tool not on the practice copy", finding="missing_tool")
        else:
            row["sent_shape"] = _args_shape(w.adapt(tool, schema, args))
            try:
                res = await w.call(logical, args, kind="factory", timeout=10)
                row.update(ok=True, error="", result_shape=_shape(res))
            except Exception as e:  # noqa: BLE001  a build finding, not a crash
                err = str(getattr(e, "payload", "") or e)[:300]
                row.update(ok=False, error=f"{type(e).__name__}: {err}",
                           finding="argument" if ARG_ERROR.search(err) else "other")
        rec["writes"].append(row)
        _ledger(run_id, row)
        if not row["ok"]:
            rec["findings"].append({k: row[k] for k in ("logical", "tool", "error", "finding")})
            log.error("PRACTICE WRITE FINDING %s (%s): %s", logical, row["finding"], row["error"])

    try:
        rec["schemas"] = schema_check(w)
        cuts = await step("kitchen cutoffs", "kitchen_cutoffs", {})
        if cuts is not None:
            parsed = parse_cutoffs(cuts, tz)
            rec["cutoffs_parsed"] = {k: v.isoformat() for k, v in list(parsed.items())[:5]}
            rec["cutoffs_tz"] = str(tz) if tz else "UTC (no shop time zone)"
        week = datetime.now(timezone.utc).strftime("%G-W%V")
        weeks = sorted(parsed)[:3] if cuts is not None and parsed else []
        orders = []
        for wk in [week] + [x for x in weeks if x != week]:
            found = await step(f"orders search {wk}", "orders_search", {"week": wk})
            got = (found.get("orders") or found.get("results") or []) if isinstance(found, dict) else (found or [])
            orders = [o for o in got if o] if isinstance(got, list) else []
            if orders:
                break
        first = orders[0] if orders else None
        oid = (first if isinstance(first, str) else (first.get("order_id") or first.get("id"))) if first else None
        ids: dict = {}
        if oid:
            o = await step("order", "orders_get", {"order_id": oid})
            order = (o.get("order") if isinstance(o, dict) and isinstance(o.get("order"), dict) else o) or \
                (first if isinstance(first, dict) else {})
            await step("payments", "payments_get", {"order_id": oid})
            t = await step("tickets for the order", "search_tickets", {"query": str(oid)})
            tids = _first(t, "ticket_ids", "tickets", "results", "ids") if isinstance(t, dict) else t
            tid = (tids[0] if isinstance(tids, list) and tids else None)
            tid = tid if isinstance(tid, str) else (_first(tid, "ticket_id", "id") if isinstance(tid, dict) else None)
            cust = _first(order, "customer", "customer_id")
            sid = _first(order, "subscription_id")
            from .generic_desk import subscription_args
            sargs = subscription_args(w.schema("app", "get_subscription"), sid, cust)
            if sargs is not None:
                sub = await step("subscription", "get_subscription", sargs)
                sid = sid or _first(sub, "subscription_id")
            lines = order.get("lines") or order.get("items") or [] if isinstance(order, dict) else []
            ids = {"order_id": oid, "ticket_id": tid, "customer": cust, "subscription_id": sid,
                   "week": _first(order, "week") or (weeks[0] if weeks else week),
                   "address": _first(order, "address", "shipping_address"),
                   "sku": next((ln.get("sku") for ln in lines if isinstance(ln, dict) and ln.get("sku")), None)}
        rec["ids"] = ids
        # one write per tool, the argument names the live desk sends (plan.validate builds the same dicts)
        args_for = {
            "note": {"ticket_id": ids.get("ticket_id"), "text": "practice smoke test (factory build)"},
            "orders_update_address": {"order_id": ids.get("order_id"), "address": ids.get("address")},
            "refund": {"order_id": ids.get("order_id"), "amount_cents": 1, "reason": "practice smoke test"},
            "credit": {"customer": ids.get("customer"), "order_id": ids.get("order_id"), "amount_cents": 1,
                       "reason": "practice smoke test"},
            "subscription_skip": {"subscription_id": ids.get("subscription_id"), "week": ids.get("week")},
            "subscription_pause": {"subscription_id": ids.get("subscription_id"), "week": ids.get("week"), "weeks": 1},
            "subscription_swap": {"subscription_id": ids.get("subscription_id"), "week": ids.get("week"),
                                  "to_sku": ids.get("sku")},
            "subscription_cancel": {"subscription_id": ids.get("subscription_id"), "reason": "practice smoke test"},
        }
        for n, logical in enumerate(write_tools(mold), 1):
            a = args_for[logical]
            need = [k for k in a if a[k] in (None, "") and k not in ("week", "to_sku", "address")] or \
                   [k for k in ("address", "to_sku") if k in a and a[k] in (None, "")]
            if need:
                row = {"t": time.time(), "run_id": run_id, "copy": "practice", "logical": logical, "tool": None,
                       "args_shape": _args_shape(a), "ok": False, "error": f"skipped: no practice id for {need}",
                       "finding": "not_tested"}
                rec["writes"].append(row)
                _ledger(run_id, row)
                continue
            await write(n, logical, {k: v for k, v in a.items() if v not in (None, "")})
    finally:
        # always restore the practice copy, whatever the smoke did (also after a failed write or a timeout)
        await step("practice_reset", "practice_reset", {})
        rec["reset"] = rec["steps"][-1]["ok"]
        _ledger(run_id, {"t": time.time(), "run_id": run_id, "copy": "practice", "logical": "practice_reset",
                         "ok": rec["reset"], "error": "" if rec["reset"] else rec["steps"][-1].get("error", "")})
        (config.DOCS / f"practice_smoke_{run_id}.json").write_text(json.dumps(redact(rec), indent=1, default=str))
    ok = sum(s["ok"] for s in rec["steps"])
    wok = sum(x["ok"] for x in rec["writes"])
    log.info("PRACTICE SMOKE %s: reads %d/%d ok, writes %d/%d ok, %d findings, practice_reset %s", run_id, ok,
             len(rec["steps"]), wok, len(rec["writes"]), len(rec["findings"]), "done" if rec["reset"] else "FAILED")
    return rec


async def smoke_bounded(w, run_id: str, tz=None, mold: dict | None = None) -> dict | None:
    try:
        return await asyncio.wait_for(smoke(w, run_id, tz, mold), SMOKE_S)
    except Exception as e:  # noqa: BLE001  (incl. timeout): the build goes on
        log.error("PRACTICE SMOKE %s did not finish: %s", run_id, type(e).__name__)
        try:          # still restore the practice copy
            await asyncio.wait_for(w.call("practice_reset", {}, kind="factory", timeout=10), 12)
        except Exception as e2:  # noqa: BLE001
            log.error("practice_reset after the smoke failed: %s", type(e2).__name__)
        return None

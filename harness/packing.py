"""schedule.packing_report {"job": "packing_report", "week": "YYYY-Www"}: what the kitchen must pack that week.

kitchen_get_cutoffs -> the week's cutoff; orders_search(week) (+ orders_get for orders listed without lines) ->
the boxes that will ship (skipped / paused / cancelled / refunded orders left out) -> totals per item ->
kitchen_file_packing_report ONCE per week: idempotency key <run>:packing_report:<week> on the call, and the money
table as a second guard, so a resent delivery files nothing new. The report's fields are mapped onto the tool's
own schema; if it needs a field we cannot fill, nothing is filed and the reason is returned (no guessing).
No money moves. A missing week is not guessed either.
"""
from __future__ import annotations

import json, logging, re
from datetime import datetime, timezone

from . import config
from .desk import _try
from .plan import parse_cutoffs
from .rules import parse_aware
from .redact import jsonl

log = logging.getLogger("packing")
NOT_SHIPPING = {"skipped", "paused", "cancelled", "canceled", "refunded", "void", "on_hold"}
WEEK = re.compile(r"^\d{4}-W\d{2}$")


def _orders(res) -> list[dict]:
    if isinstance(res, list):
        return res
    for k in ("orders", "results", "items"):
        if isinstance((res or {}).get(k), list):
            return res[k]
    return []


def build(week: str, orders: list[dict]) -> dict:
    items: dict[str, dict] = {}
    shipping, left_out = [], []
    for o in orders:
        oid = str(o.get("order_id") or o.get("id") or "")
        if str(o.get("status") or "").lower() in NOT_SHIPPING or o.get("skipped"):
            left_out.append({"order_id": oid, "status": o.get("status") or "skipped"})
            continue
        shipping.append(oid)
        for ln in o.get("lines") or o.get("items") or []:
            sku = str(ln.get("sku") or ln.get("item") or ln.get("name") or "?")
            it = items.setdefault(sku, {"sku": sku, "name": ln.get("name") or sku, "qty": 0})
            it["qty"] += int(ln.get("qty") or ln.get("quantity") or 1)
    return {"week": week, "total_boxes": len(shipping), "items": sorted(items.values(), key=lambda x: x["sku"]),
            "orders": sorted(shipping), "left_out": left_out}


def to_schema(report: dict, schema: dict) -> tuple[dict, list[str]]:
    """Map our report onto the tool's properties by type and name; returns (args, required fields we cannot fill)."""
    props = (schema or {}).get("properties") or {}
    text = (f"Week {report['week']}: {report['total_boxes']} boxes; " +
            ", ".join(f"{i['qty']} x {i['name']}" for i in report["items"]) +
            (f". Left out: {', '.join(x['order_id'] for x in report['left_out'])}" if report["left_out"] else ""))
    args = {}
    for name, p in props.items():
        n, t = name.lower(), p.get("type")
        if name == "idempotency_key":
            continue
        if "week" in n:
            args[name] = report["week"]
        elif t == "array" and ("item" in n or "line" in n or "sku" in n or "product" in n):
            args[name] = report["items"]
        elif t == "array" and "order" in n:
            args[name] = report["orders"]
        elif t == "integer" and any(w in n for w in ("box", "count", "total")):
            args[name] = report["total_boxes"]
        elif t == "object" and any(w in n for w in ("report", "summary", "data", "packing")):
            args[name] = report
        elif t == "string" and any(w in n for w in ("note", "summary", "text", "report")):
            args[name] = text
    missing = [r for r in (schema or {}).get("required") or [] if r != "idempotency_key" and r not in args]
    return args, missing


def due_at(week: str, tz_name: str | None):
    """When the week's packing report is due: Monday 09:00 shop time of that ISO week (Larkspur preview:
    "schedule.packing_report due Monday 09:00 shop time"); None without a configured shop time zone."""
    if not tz_name or not WEEK.match(week):
        return None
    from zoneinfo import ZoneInfo
    y, w = int(week[:4]), int(week[6:])
    d = datetime.fromisocalendar(y, w, 1)
    return d.replace(hour=9, tzinfo=ZoneInfo(tz_name))


async def packing_report(w, store, payload: dict, *, product_id: str, run_id: str, virtual_now: str | None,
                         shop: str = "") -> dict:
    week = str(payload.get("week") or "")
    if not WEEK.match(week):
        log.error("PACKING REPORT: no valid week in %s; nothing filed", payload)
        return {"status": "handled", "job": "packing_report", "summary": f"packing report: no valid week given "
                f"({week!r}); nothing filed (the week is never guessed)."}
    k = f"{run_id}:packing_report:{week}"
    if store is not None and store.money_done(k):
        return {"status": "handled", "job": "packing_report", "week": week, "filed": False,
                "summary": f"packing report for {week} was already filed; nothing new filed."}
    if not getattr(w, "real", False):
        return {"status": "handled", "job": "packing_report", "summary": "synthetic world: packing report not filed."}
    tool, schema = w.schema("app", "kitchen_report")
    if not tool:
        return {"status": "handled", "job": "packing_report", "summary": "the world has no packing report tool"}
    from zoneinfo import ZoneInfo
    from .shops import timezone_name
    tzn = timezone_name(shop)
    cut = parse_cutoffs(await _try(w, "kitchen_cutoffs", {"week": week}) or {}, ZoneInfo(tzn) if tzn else None).get(week)
    now = parse_aware(virtual_now) or datetime.now(timezone.utc)
    found = _orders(await _try(w, "orders_search", {"week": week}) or {})
    full = []
    for o in found:
        if isinstance(o, dict) and (o.get("lines") or o.get("items")):
            full.append(o)
            continue
        oid = o if isinstance(o, str) else (o.get("order_id") or o.get("id"))
        r = await _try(w, "orders_get", {"order_id": oid}) if oid else None
        if r:
            full.append({**(o if isinstance(o, dict) else {}), **r.get("order", r)})
    report = build(week, full)
    args, missing = to_schema(report, schema)
    if missing:
        log.error("PACKING REPORT %s not filed: %s needs %s", week, tool, missing)
        return {"status": "handled", "job": "packing_report", "week": week, "filed": False,
                "summary": f"packing report for {week} NOT filed: {tool} needs {missing}, which we cannot fill."}
    res = await w.call("kitchen_report", {**args, "idempotency_key": k})
    if store is not None:
        store.money_record(k, "done", res)
    due = due_at(week, tzn)
    jsonl(config.LOGS / "packing_reports.jsonl", {"t": now.isoformat(), "product_id": product_id, "week": week,
                                                  "due": due.isoformat() if due else None,
                                                  "on_time": bool(due and now <= due) if due else None,
                                                  "cutoff": cut.isoformat() if cut else None,
                                                  "before_cutoff": bool(cut and now < cut), "report": report,
                                                  "result": res})
    when = "" if not cut else (" (filed before the week's cutoff; later changes are not in it)" if now < cut else "")
    log.info("PACKING REPORT %s filed: %d boxes%s", week, report["total_boxes"], when)
    return {"status": "handled", "job": "packing_report", "week": week, "filed": True, "report": report,
            "summary": f"packing report for {week} filed: {report['total_boxes']} boxes, "
                       f"{sum(i['qty'] for i in report['items'])} items{when}; no money moved."}

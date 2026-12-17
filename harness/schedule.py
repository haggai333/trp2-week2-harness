"""schedule.* deliveries (PLAN_FINALS step 9). No money ever moves here.

* schedule.daily_summary: a short summary of the desk's last 24 virtual hours, built only from deliveries/<run>.jsonl
  (what this harness recorded; nothing estimated). Posted to team chat only when a channel is known: the delivery's
  payload names one, or discovery found one (mold field summary_channel). Otherwise it is returned in the delivery
  result and logged, never posted to a guessed channel (decision D11).
* any other schedule.<job>: acknowledged, logged, no world call, no money.
"""
from __future__ import annotations

import json, logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config

log = logging.getLogger("schedule")
WINDOW = timedelta(hours=24)


def _when(s) -> datetime | None:
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def summary_rows(run_id: str, virtual_now: str | None) -> list[dict]:
    p = config.DELIVERIES / f"{run_id}.jsonl"
    rows = [json.loads(l) for l in p.read_text().splitlines() if l.strip()] if p.exists() else []
    end = _when(virtual_now)
    if end is None:
        return rows
    keep = []
    for r in rows:
        t = _when(r.get("virtual_now"))
        if t is None or end - WINDOW < t <= end:
            keep.append(r)
    return keep


def daily_summary_text(run_id: str, virtual_now: str | None, shop: str = "") -> tuple[str, dict]:
    rows = [r for r in summary_rows(run_id, virtual_now) if r.get("kind") in ("ticket.created", "ticket_created", "ticket")]
    by = {}
    for r in rows:
        by.setdefault(r.get("ticket_status") or r.get("status") or "unknown", []).append(r)
    paid = sum(int(r.get("amount_cents") or 0) for r in by.get("solved", []))
    versions = sorted({r.get("served_by_version") for r in rows if r.get("served_by_version")})
    figures = {"tickets": len(rows), "solved": len(by.get("solved", [])),
               "waiting_on_customer": len(by.get("waiting_on_customer", [])),
               "waiting_approval": len(by.get("deferred", [])), "with_person": len(by.get("with_person", [])),
               "paid_cents_on_solved": paid, "versions": versions,
               "window": f"24 h to {virtual_now}" if virtual_now else "all recorded deliveries",
               "source": f"deliveries/{run_id}.jsonl"}
    text = (f"{shop + ' ' if shop else ''}returns desk, {figures['window']}: {figures['tickets']} tickets - "
            f"{figures['solved']} solved (${paid / 100:.2f} refunded or credited), "
            f"{figures['waiting_approval']} waiting for approval, {figures['waiting_on_customer']} waiting on the "
            f"customer, {figures['with_person']} with a person. Policy version(s): {', '.join(versions) or '-'}.")
    return text, figures


def summary_channel(product_id: str, payload: dict) -> tuple[str | None, str]:
    ch = payload.get("channel") if isinstance(payload, dict) else None
    if ch:
        return str(ch).lstrip("#"), "delivery payload"
    p = config.MOLDS / product_id / "mold.json"
    if p.exists():
        try:
            from .mold import fields_of
            m = json.loads(p.read_text())
            latest = max(m["versions"], key=lambda v: [int(x) for x in v.split(".")])
            f = fields_of(m, latest).get("summary_channel") or {}
            if f.get("value"):
                return str(f["value"]).lstrip("#"), f"mold {f.get('source')}"
        except Exception as e:  # noqa: BLE001
            log.warning("summary channel: cannot read mold %s: %s", p, e)
    return None, "no channel stated in discovery or the delivery"


async def handle_schedule(w, kind: str, payload: dict, *, product_id: str, run_id: str, virtual_now: str | None,
                          shop: str = "") -> dict:
    job = (kind.split(".", 1)[1] if "." in kind else "") or str((payload or {}).get("job") or "")
    if job != "daily_summary":
        log.info("SCHEDULE %s: no job defined for the refund desk; recorded, nothing done", kind)
        return {"status": "handled", "summary": f"{kind}: no scheduled job defined for the refund desk; recorded, "
                                                "no money moved.", "job": job}
    text, figures = daily_summary_text(run_id, virtual_now, shop)
    channel, why = summary_channel(product_id, payload or {})
    posted = None
    if channel and getattr(w, "real", False):
        key = f"{run_id}:daily_summary:{(virtual_now or 'all')[:10]}"     # one post per virtual day, even on resend
        try:
            await w.call("post", {"text": text, "channel": channel, "idempotency_key": key})
            posted = channel
        except Exception as e:  # noqa: BLE001
            log.error("DAILY SUMMARY POST FAILED (%s): %s", channel, e)
            why = f"post to {channel} failed: {type(e).__name__}"
    log.info("DAILY SUMMARY %s posted=%s (%s): %s", product_id, posted, why, text)
    return {"status": "handled", "job": job, "posted_to": posted, "channel_source": why, "figures": figures,
            "summary": f"daily summary {'posted to ' + posted if posted else 'not posted (' + why + ')'}; no money moved. "
                       f"{text}"}

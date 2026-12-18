"""Model routing records (PLAN_FINALS step 8).

* ledger/model_calls.jsonl: every model call: t, purpose (intent | mold | examiner | plan), model, ok, error, time_s,
                            tokens, list_price_usd (verified list price), billed_usd (free tier = 0) and run_id
                            (the run's budget, harness/budget.py).
* ledger/routing.jsonl:     every routing change: t, from, to, reason (e.g. a 429 puts Groq on cooldown, so traffic
                            goes to Gemini until the reset; the cooldown ends, so traffic goes back to Groq).
* A per-delivery collector (contextvar) sums the calls made while one deliver is handled, for its ledger entry.
RESULTS.md (harness/results.py) measures each change's effect from the calls before and after it.
"""
from __future__ import annotations

import contextvars, json, time

from . import config
from .ledger import billed_usd, list_price_usd

_collector: contextvars.ContextVar[list | None] = contextvars.ContextVar("model_calls", default=None)
_away: dict[str, dict] = {}     # provider -> the change that moved traffic away from it (until its cooldown ends)


def _append(name: str, rec: dict) -> None:
    config.LEDGER.mkdir(parents=True, exist_ok=True)
    with open(config.LEDGER / name, "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def begin() -> list:
    """Start collecting the model calls of the current task (and the tasks it starts)."""
    calls: list = []
    _collector.set(calls)
    return calls


def record_call(purpose: str, model: str, ok: bool, time_s: float, tokens_in: int = 0, tokens_out: int = 0,
                error: str = "") -> dict:
    rec = {"t": round(time.time(), 3), "purpose": purpose, "model": model, "ok": ok, "error": error[:200],
           "time_s": round(time_s, 3), "tokens_in": int(tokens_in), "tokens_out": int(tokens_out),
           "list_price_usd": list_price_usd(model, tokens_in, tokens_out) if ok else 0.0}
    rec["billed_usd"] = billed_usd(model, rec["list_price_usd"]) if ok else 0.0
    from . import budget
    rec["run_id"] = budget.current_run()
    budget.add(rec["run_id"], rec["billed_usd"])
    _append("model_calls.jsonl", rec)
    c = _collector.get()
    if c is not None:
        c.append(rec)
    return rec


def record_change(frm: str, to: str, reason: str, provider: str = "") -> dict:
    mc = config.LEDGER / "model_calls.jsonl"
    n = sum(1 for _ in open(mc)) if mc.exists() else 0
    rec = {"t": round(time.time(), 3), "from": frm, "to": to, "reason": reason,
           "after_call": n}            # calls[:n] came before this change (exact split, no timestamp ties)
    _append("routing.jsonl", rec)
    if provider:
        _away[provider] = rec
    return rec


def back_if_cooled(provider: str, cooling: bool, to: str, frm: str) -> None:
    """Called when choosing a route: if traffic was moved away from `provider` and its cooldown is over, record
    the change back."""
    if provider in _away and not cooling:
        _away.pop(provider)
        record_change(frm, to, f"{provider} cooldown over; back to the first choice")


def summarise(calls: list) -> dict:
    models = sorted({c["model"] for c in calls if c["ok"]})

    def total(k):
        xs = [c.get(k) for c in calls]
        return None if any(x is None for x in xs) else round(sum(xs), 8)
    return {"model": "+".join(models) or "none", "tokens_in": sum(c["tokens_in"] for c in calls),
            "tokens_out": sum(c["tokens_out"] for c in calls), "model_calls": len(calls),
            "model_errors": sum(not c["ok"] for c in calls),
            "list_price_usd": total("list_price_usd"), "billed_usd": total("billed_usd")}

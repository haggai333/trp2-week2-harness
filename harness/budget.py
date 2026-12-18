"""Per-run model budget (config/budget.json, default cap $3.00 per run).

* Every model call is recorded by routing.record_call with the run it belongs to (the run id is set by the front
  door for the task handling an order, a change or a delivery: set_run) and its billed cost from ledger/prices.json.
* spent(run) = the billed total of that run's calls in ledger/model_calls.jsonl (kept in memory, loaded from the
  file the first time, so a worker restart keeps the count).
* allowed(provider): below the cap every provider is allowed. At or above it, a provider whose tier bills more
  than $0 is skipped (once per run and provider the switch is written to ledger/routing.jsonl with the reason);
  free-tier providers stay allowed. Order of fallback: groq -> gemini -> keyword reader / a person.
* A call whose billed cost is unknown (paid tier, no verified price) adds nothing to spent(): see CLAIMS.md.
"""
from __future__ import annotations

import contextvars, json, logging

from . import config

log = logging.getLogger("budget")
PATH = config.ROOT / "config" / "budget.json"
_run: contextvars.ContextVar[str | None] = contextvars.ContextVar("budget_run", default=None)
_last: list[str | None] = [None]
_spent: dict[str, float] = {}
_switched: set[tuple[str, str]] = set()


def conf() -> dict:
    try:
        return json.loads(PATH.read_text())
    except Exception:  # noqa: BLE001
        return {"cap_usd_per_run": 3.0, "chain": ["groq", "gemini", "keywords"]}


def cap() -> float:
    return float(conf().get("cap_usd_per_run", 3.0))


def set_run(run_id: str | None) -> None:
    if run_id:
        _run.set(run_id)
        _last[0] = run_id


def current_run() -> str | None:
    """The run of the current task; if none was set in this task, the run the front door saw last."""
    return _run.get() or _last[0]


def spent(run_id: str | None) -> float:
    if not run_id:
        return 0.0
    if run_id not in _spent:
        total = 0.0
        p = config.LEDGER / "model_calls.jsonl"
        if p.exists():
            for line in open(p):
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("run_id") == run_id and r.get("billed_usd"):
                    total += float(r["billed_usd"])
        _spent[run_id] = total
    return _spent[run_id]


def add(run_id: str | None, billed: float | None) -> None:
    if run_id and billed:
        _spent[run_id] = spent(run_id) + float(billed)


def provider_free(provider: str) -> bool:
    from .ledger import _prices_file
    tier = ((_prices_file().get("billing") or {}).get(provider) or {})
    return tier.get("tier") == "free" and float(tier.get("billed_usd", 0) or 0) == 0


def allowed(provider: str, run_id: str | None = None) -> bool:
    run_id = run_id or current_run()
    s, c = spent(run_id), cap()
    if s < c or provider_free(provider):
        return True
    if (run_id or "", provider) not in _switched:
        _switched.add((run_id or "", provider))
        chain = [p for p in conf().get("chain", ["groq", "gemini", "keywords"])]
        rest = chain[chain.index(provider) + 1:] if provider in chain else ["keywords"]
        nxt = next((p for p in rest if p == "keywords" or provider_free(p)), "keywords")
        from .routing import record_change
        record_change(provider, nxt, f"budget cap ${c:.2f} reached for run {run_id}: ${s:.6f} billed; "
                                     f"{provider} bills on its tier, so it is skipped for the rest of the run")
        log.error("BUDGET CAP %s: $%.6f billed >= $%.2f; %s skipped, next: %s", run_id, s, c, provider, nxt)
    return False


def remaining(run_id: str | None) -> float:
    return round(cap() - spent(run_id), 6)


def reset() -> None:
    """Forget in-memory counters (tests)."""
    _spent.clear()
    _switched.clear()
    _last[0] = None
    _run.set(None)

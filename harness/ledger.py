"""Ledger: one append-only JSONL file per product, ledger/<product_id>.jsonl (PLAN_FINALS step 5).

Every factory step writes one entry:
  seq, t, run_id, product_id, version, change (change order id or null), stage
  (analyse | plan | implement | evaluate | release), issue (number or null), model ("none" for code-only steps),
  tokens_in, tokens_out, cost_usd (null when the model's price is not in ledger/prices.json), time_s,
  commit (product repo sha or null), repo, note, replayed_from (when a recorded model answer was replayed)
Totals are NEVER typed: totals() recomputes them from the entries, and scripts/ledger_check.py checks that every
written totals file and every product commit match the entries.
"""
from __future__ import annotations

import json, time
from pathlib import Path

from . import config

NOT_PRODUCT_LEDGERS = ("model_calls", "routing", "planted_bugs")     # plus gate_<product>: other records in ledger/


def product_ids(root=None) -> list[str]:
    """Product ledgers in ledger/ (everything that is not one of the other records)."""
    from . import config
    return sorted(p.stem for p in (root or config.LEDGER).glob("*.jsonl")
                  if p.stem not in NOT_PRODUCT_LEDGERS and not p.stem.startswith("gate_"))


STAGES = ("analyse", "plan", "implement", "evaluate", "gate", "release", "deliver")
NUMS = ("tokens_in", "tokens_out", "cost_usd", "time_s")


def prices() -> dict:
    """ledger/prices.json: {"<provider/model>": {"in_per_mtok": usd, "out_per_mtok": usd, "source": url, "read": date}}.
    A model missing here gets cost_usd null (never a guessed price)."""
    p = config.LEDGER / "prices.json"
    models = json.loads(p.read_text()).get("models", {}) if p.exists() else {}
    return {m: v for m, v in models.items() if v.get("verified") is True}   # unverified prices are never used


def cost_usd(model: str, tokens_in: int, tokens_out: int) -> float | None:
    if not model or model == "none":
        return 0.0
    pr = prices().get(model)
    if not pr:
        return None
    return round(tokens_in * pr["in_per_mtok"] / 1e6 + tokens_out * pr["out_per_mtok"] / 1e6, 8)


def usage_tokens(meta: dict) -> tuple[int, int]:
    """(in, out) tokens from a model call's meta (Groq 'usage' or Gemini 'usageMetadata')."""
    u = (meta or {}).get("usage") or {}
    tin = u.get("prompt_tokens", u.get("promptTokenCount", 0)) or 0
    tout = u.get("completion_tokens")
    if tout is None:
        tout = (u.get("candidatesTokenCount") or 0) + (u.get("thoughtsTokenCount") or 0)
    return int(tin), int(tout or 0)


class Ledger:
    def __init__(self, product_id: str, root: Path | None = None):
        self.product_id = product_id
        self.path = (root or config.LEDGER) / f"{product_id}.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def entries(self) -> list[dict]:
        if not self.path.exists():
            return []
        return [json.loads(l) for l in self.path.read_text().splitlines() if l.strip()]

    def add(self, *, run_id: str, version: str, stage: str, change: str | None = None, issue: int | None = None,
            model: str = "none", tokens_in: int = 0, tokens_out: int = 0, time_s: float = 0.0,
            commit: str | None = None, repo: str | None = None, note: str = "", **extra) -> dict:
        """cost_usd may be passed (a delivery that used several models sums its calls' costs); else tokens x price."""
        assert stage in STAGES, stage
        cost = extra.pop("cost_usd") if "cost_usd" in extra else cost_usd(model, tokens_in, tokens_out)
        seq = len(self.entries()) + 1
        e = {"seq": seq, "t": round(time.time(), 3), "run_id": run_id, "product_id": self.product_id,
             "version": version, "change": change, "stage": stage, "issue": issue, "model": model,
             "tokens_in": int(tokens_in), "tokens_out": int(tokens_out),
             "cost_usd": cost, "time_s": round(float(time_s), 3),
             "commit": commit, "repo": repo, "note": note, **extra}
        with open(self.path, "a") as f:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
        return e


def _sum(rows: list[dict]) -> dict:
    out = {"entries": len(rows), "tokens_in": 0, "tokens_out": 0, "time_s": 0.0, "cost_usd": 0.0,
           "cost_unknown_entries": 0}
    for r in rows:
        out["tokens_in"] += r.get("tokens_in") or 0
        out["tokens_out"] += r.get("tokens_out") or 0
        out["time_s"] = round(out["time_s"] + (r.get("time_s") or 0), 3)
        if r.get("cost_usd") is None:
            out["cost_unknown_entries"] += 1
        else:
            out["cost_usd"] = round(out["cost_usd"] + r["cost_usd"], 8)
    return out


def totals(entries: list[dict]) -> dict:
    """All, per stage, per version, per change: recomputed from the entries."""
    group = lambda k: {v: _sum([e for e in entries if (e.get(k) or "-") == v])  # noqa: E731
                       for v in sorted({e.get(k) or "-" for e in entries})}
    return {"all": _sum(entries), "per_stage": group("stage"), "per_version": group("version"),
            "per_change": group("change")}


def write_totals(product_id: str, root: Path | None = None) -> Path:
    led = Ledger(product_id, root)
    p = led.path.with_name(f"{product_id}.totals.json")
    p.write_text(json.dumps({"product_id": product_id, "computed_from": led.path.name,
                             **totals(led.entries())}, indent=1) + "\n")
    return p

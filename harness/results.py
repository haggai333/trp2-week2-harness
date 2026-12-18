"""RESULTS.md, generated from the ledger, never typed (PLAN_FINALS step 8).

Inputs: ledger/<product>.jsonl (stages, deliveries), ledger/model_calls.jsonl, ledger/routing.jsonl, and the
per-run budget cap in config/budget.json.
Every table names the file it was computed from. scripts/ledger_check.py re-renders this text and fails if
RESULTS.md differs (a hand-edited figure cannot survive).
"""
from __future__ import annotations

import json
from pathlib import Path

from . import config
from .ledger import Ledger, product_ids, totals

WINDOW = 20     # calls before / after a routing change used to measure its effect


def _rows(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()] if path.exists() else []


def _usd(v) -> str:
    return "unknown" if v is None else f"${v:.6f}"


def _money(group: dict, k: str) -> str:
    unknown = group[k.replace("_usd", "_unknown_entries")]
    if unknown:
        return f"{_usd(group[k])} + {unknown} unknown"
    return _usd(group[k])


def _table(title: str, groups: dict, src: str) -> list[str]:
    out = [f"**{title}** (from `{src}`)", "",
           "| | entries | tokens in | tokens out | time s | list price | billed |", "|---|---:|---:|---:|---:|---|---|"]
    for k, g in groups.items():
        out.append(f"| {k} | {g['entries']} | {g['tokens_in']} | {g['tokens_out']} | {g['time_s']:.3f} | "
                   f"{_money(g, 'list_price_usd')} | {_money(g, 'billed_usd')} |")
    return out + [""]


def _sum_known(xs: list) -> str:
    return "unknown" if any(x is None for x in xs) else f"${sum(xs):.6f}"


def _calls_stats(calls: list[dict]) -> str:
    if not calls:
        return "no calls"
    ok = [c for c in calls if c["ok"]]
    mean_t = sum(c["time_s"] for c in calls) / len(calls)

    def per_call(k):
        xs = [c.get(k) for c in ok]
        return "unknown" if not ok or any(x is None for x in xs) else f"${sum(xs) / len(ok):.6f}/call"
    models = ", ".join(f"{m} {sum(c['model'] == m for c in calls)}" for m in sorted({c["model"] for c in calls}))
    return (f"{len(calls)} calls, errors {len(calls) - len(ok)}/{len(calls)}, mean {mean_t:.2f} s, "
            f"list price {per_call('list_price_usd')}, billed {per_call('billed_usd')} ({models})")


def _prices_section(L: Path) -> list[str]:
    p = L / "prices.json"
    data = json.loads(p.read_text()) if p.exists() else {}
    out = ["## Prices and sources", "",
           "From `ledger/prices.json`. Two figures per call: **list price** = tokens x the provider's published "
           "per-token price (only prices marked verified; otherwise unknown, never estimated); **billed** = what we "
           "are actually charged under our tier.", ""]
    if data.get("verified_by"):
        out += [f"Verified by: {data['verified_by']}.", ""]
    out += ["| model | input $/1M | output $/1M | verified | source | retrieved | note |",
            "|---|---:|---:|---|---|---|---|"]
    for m, v in sorted((data.get("models") or {}).items()):
        f = lambda x: "-" if x is None else f"{x:.2f}"  # noqa: E731
        out.append(f"| {m} | {f(v.get('in_per_mtok'))} | {f(v.get('out_per_mtok'))} | "
                   f"{'yes' if v.get('verified') else 'no (shown as unknown)'} | {v.get('source', '-')} | "
                   f"{v.get('retrieved', '-')} | {v.get('note', '')} |")
    out += ["", "| provider | tier | billed | note |", "|---|---|---|---|"]
    for prov, b in sorted((data.get("billing") or {}).items()):
        out.append(f"| {prov} | {b.get('tier')} | ${float(b.get('billed_usd', 0)):.2f} | {b.get('note', '')} |")
    return out + [""]


def _budget_section(L: Path) -> list[str]:
    """Per run: billed and list-price totals, deliveries, cost per delivery, budget remaining (cap - billed)."""
    from .budget import cap
    c = cap()
    runs: dict[str, list[dict]] = {}
    for pid in product_ids(L):
        for r in Ledger(pid, L).entries():
            runs.setdefault(str(r.get("run_id") or "-"), []).append(r)
    out = ["## Budget per run", "",
           f"From the product ledgers (`ledger/<product>.jsonl`, every entry of the run: factory stages and "
           f"deliveries) and the cap in `config/budget.json` (${c:.2f} per run). Cost per delivery = the run's whole "
           f"cost / its deliveries. Remaining = cap - billed.", ""]
    if not runs:
        return out + ["No runs recorded yet.", ""]
    out += ["| run | entries | deliveries | list price | billed | list price per delivery | billed per delivery | "
            "cap | remaining |", "|---|---:|---:|---|---|---|---|---|---|"]
    for run, rows in sorted(runs.items()):
        lp = [r.get("list_price_usd") for r in rows]
        bd = [r.get("billed_usd") for r in rows]
        n_unknown = sum(x is None for x in lp)
        lp_known = sum(x for x in lp if x is not None)
        billed = None if any(x is None for x in bd) else sum(bd)
        nd = sum(r["stage"] == "deliver" for r in rows)
        lp_txt = f"${lp_known:.6f}" + (f" + {n_unknown} unknown" if n_unknown else "")
        per_lp = "-" if not nd else (f"${lp_known / nd:.6f}" + (" + unknown" if n_unknown else ""))
        per_b = "-" if not nd else _usd(None if billed is None else billed / nd)
        rem = _usd(None if billed is None else c - billed)
        out.append(f"| {run} | {len(rows)} | {nd} | {lp_txt} | {_usd(billed)} | {per_lp} | {per_b} | ${c:.2f} | {rem} |")
    return out + [""]


def render() -> str:
    L = config.LEDGER
    out = ["# RESULTS", "",
           "Generated by `harness/results.py` from `ledger/` (do not edit: `scripts/ledger_check.py` re-renders and "
           "compares). Each cost is given twice: list price (verified provider prices) and billed (our tier: free = "
           "$0). Prices and their sources are listed at the end, from `ledger/prices.json`.", ""]
    for p in [L / f"{pid}.jsonl" for pid in product_ids(L)]:
        rows = Ledger(p.stem, L).entries()
        if not rows:
            continue
        t = totals(rows)
        src = f"ledger/{p.name}"
        out += [f"## {p.stem}", "", f"Total: {t['all']['entries']} entries, {t['all']['tokens_in']} tokens in, "
                f"{t['all']['tokens_out']} tokens out, {t['all']['time_s']:.3f} s, list price "
                f"{_money(t['all'], 'list_price_usd')}, billed {_money(t['all'], 'billed_usd')} (from `{src}`).", ""]
        out += _table("Per stage", t["per_stage"], src)
        out += _table("Per version", t["per_version"], src)
        out += _table("Per change order ('-' = no change order)", t["per_change"], src)
        dl = [r for r in rows if r["stage"] == "deliver"]
        out += [f"**Per delivery** (from `{src}`, stage `deliver`)", ""]
        if not dl:
            out += ["No deliveries recorded in the ledger for this product (built offline or not yet served).", ""]
        else:
            out += ["| version | deliveries | mean time s | max time s | model calls | model errors | tokens in | "
                    "tokens out | list price | billed |", "|---|---:|---:|---:|---:|---:|---:|---:|---|---|"]
            for v in sorted({r["version"] for r in dl}):
                d = [r for r in dl if r["version"] == v]
                out.append(f"| {v} | {len(d)} | {sum(r['time_s'] for r in d) / len(d):.3f} | "
                           f"{max(r['time_s'] for r in d):.3f} | {sum(r.get('model_calls', 0) for r in d)} | "
                           f"{sum(r.get('model_errors', 0) for r in d)} | {sum(r['tokens_in'] for r in d)} | "
                           f"{sum(r['tokens_out'] for r in d)} | {_sum_known([r.get('list_price_usd') for r in d])} | "
                           f"{_sum_known([r.get('billed_usd') for r in d])} |")
            out += [""]
    out += _budget_section(L)
    calls = _rows(L / "model_calls.jsonl")
    changes = _rows(L / "routing.jsonl")
    out += ["## Routing changes and their measured effect", "",
            f"From `ledger/routing.jsonl` (changes) and `ledger/model_calls.jsonl` (every model call). Effect = the "
            f"{WINDOW} calls before the change vs the {WINDOW} calls after it.", ""]
    if not changes:
        out += ["No routing change recorded yet. (Routing decisions made before 17 Dec, listed in DESIGN_NOTES.md, "
                "predate per-call records and have no measured effect.)", ""]
    else:
        out += ["| when (UTC epoch) | from | to | reason | before | after |", "|---|---|---|---|---|---|"]
        for c in changes:
            n = c.get("after_call", sum(x["t"] < c["t"] for x in calls))
            before, after = calls[:n][-WINDOW:], calls[n:n + WINDOW]
            out.append(f"| {c['t']} | {c['from']} | {c['to']} | {c['reason']} | {_calls_stats(before)} | "
                       f"{_calls_stats(after)} |")
        out += [""]
    out += ["## Model calls by purpose", "", f"From `ledger/model_calls.jsonl`.", ""]
    for purpose in sorted({c["purpose"] for c in calls}):
        out.append(f"- {purpose}: {_calls_stats([c for c in calls if c['purpose'] == purpose])}")
    if not calls:
        out.append("- none recorded yet")
    out += [""] + _prices_section(L)
    return "\n".join(out).rstrip("\n") + "\n"


def write_results(path: Path | None = None) -> Path:
    p = path or config.RESULTS_MD
    p.write_text(render())
    return p

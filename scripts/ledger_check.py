"""Check the ledger against itself, the product repos and RELEASES.md (Final 3: "every release commit matches a ledger
entry; every ledger figure adds up").

  .venv/bin/python scripts/ledger_check.py [product_id ...]     (default: every ledger/*.jsonl)

Checks, per product:
 1. seq runs 1..n; numbers are non-negative; list_price_usd = tokens x verified price (null only without one);
    billed_usd follows the provider's billing tier in ledger/prices.json
 2. totals: per-stage, per-version and per-change sums each add up to the overall total; the written
    ledger/<product>.totals.json equals a fresh recomputation
 3. every commit in the product repo appears in an implement entry, and every ledger commit exists in the repo
 4. every tag v<version> points at the commit of that version's release entry, and every release entry has its tag
 5. every RELEASES.md line for the product names a commit that has a release entry
Exit 0 only if everything passes.
"""
from __future__ import annotations

import json, re, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from harness import config, ledger as L  # noqa: E402
from harness.product_repo import ProductRepo  # noqa: E402

KEYS = ("entries", "tokens_in", "tokens_out", "time_s", "list_price_usd", "list_price_unknown_entries", "billed_usd",
        "billed_unknown_entries")


def _close(a, b):
    return abs((a or 0) - (b or 0)) < 1e-6


def check(product_id: str, ledger_root: Path | None = None, products_root: Path | None = None,
          releases_md: Path | None = None) -> list[str]:
    errs: list[str] = []
    led = L.Ledger(product_id, ledger_root)
    rows = led.entries()
    if not rows:
        return [f"{product_id}: ledger is empty"]
    prices = L.prices()
    # 1
    for i, r in enumerate(rows, 1):
        if r.get("seq") != i:
            errs.append(f"seq {r.get('seq')} at position {i}")
        for k in ("tokens_in", "tokens_out", "time_s"):
            if (r.get(k) or 0) < 0:
                errs.append(f"seq {i}: negative {k}")
        single = r.get("model") not in ("none", None) and "+" not in str(r.get("model"))
        if r.get("model") == "none" and (r.get("list_price_usd"), r.get("billed_usd")) != (0.0, 0.0):
            errs.append(f"seq {i}: a code-only step must have list price 0 and billed 0")
        if r.get("list_price_usd") is None and single and r.get("model") in prices:
            errs.append(f"seq {i}: list price missing although {r.get('model')} has a verified price")
        if single and r.get("list_price_usd") is not None:
            want = L.list_price_usd(r["model"], r.get("tokens_in") or 0, r.get("tokens_out") or 0)
            if want is None or not _close(want, r["list_price_usd"]):
                errs.append(f"seq {i}: list price {r['list_price_usd']} != tokens x verified price {want}")
        if single and r.get("billed_usd") != L.billed_usd(r["model"], r.get("list_price_usd")):
            errs.append(f"seq {i}: billed {r.get('billed_usd')} does not follow the provider's tier in prices.json")
    # 2
    t = L.totals(rows)
    for group in ("per_stage", "per_version", "per_change"):
        for k in KEYS:
            s = sum(v[k] for v in t[group].values())
            if not _close(s, t["all"][k]):
                errs.append(f"{group} {k} sums to {s}, total is {t['all'][k]}")
    tf = led.path.with_name(f"{product_id}.totals.json")
    if tf.exists():
        written = json.loads(tf.read_text())
        for part in ("all", "per_stage", "per_version", "per_change"):
            if written.get(part) != t[part]:
                errs.append(f"{tf.name}: '{part}' differs from the entries (stale or typed totals)")
    # 3, 4
    repo = ProductRepo(product_id, products_root, identity=("check", "check@localhost"))
    commits = {c["sha"] for c in repo.commits()}
    if commits:
        impl = {r["commit"] for r in rows if r["stage"] == "implement"}
        for c in sorted(commits - impl):
            errs.append(f"repo commit {c[:12]} has no implement entry")
        for r in rows:
            if r.get("commit") and r["commit"] not in commits:
                errs.append(f"seq {r['seq']}: commit {r['commit'][:12]} is not in the product repo")
        tags = repo.tags()
        rel = {r["version"]: r["commit"] for r in rows if r["stage"] == "release"}
        for v, sha in rel.items():
            if tags.get(f"v{v}") != sha:
                errs.append(f"release v{v} {sha[:12]}: tag v{v} points at {str(tags.get(f'v{v}'))[:12]}")
        for tag, sha in tags.items():
            if rel.get(tag[1:]) != sha:
                errs.append(f"tag {tag} has no matching release entry")
    elif any(r.get("commit") for r in rows):
        errs.append(f"ledger names commits but products/{product_id} has no repo")
    # 5
    md = releases_md or config.RELEASES_MD
    if md.exists():
        rel_commits = {r["commit"] for r in rows if r["stage"] == "release"}
        for line in md.read_text().splitlines():
            if f"product={product_id}" in line:
                m = re.search(r"commit=([0-9a-f]{7,40})", line)
                if not m or not any(c.startswith(m.group(1)) for c in rel_commits):
                    errs.append(f"RELEASES.md line has no matching release entry: {line[:120]}")
    # gate: when gate records exist, every release must have a passing gate record for the same commit
    gp = (ledger_root or config.LEDGER) / f"gate_{product_id}.jsonl"
    if gp.exists():
        gates = [json.loads(l) for l in gp.read_text().splitlines() if l.strip()]
        passed = {(g["version"], g["commit"]) for g in gates if g.get("release")}
        for e in rows:
            if e.get("stage") == "release" and (e.get("version"), e.get("commit")) not in passed:
                errs.append(f"release v{e.get('version')} {str(e.get('commit'))[:10]} has no passing gate record in {gp.name}")
    # deliveries: a delivery served from a repo tag names the released commit of the version it names
    released = {(e.get("version"), e.get("commit")) for e in rows if e.get("stage") == "release"}
    for e in rows:
        if e.get("stage") == "deliver" and e.get("commit") and (e.get("version"), e["commit"]) not in released:
            errs.append(f"delivery {e.get('request_id')} says v{e.get('version')} commit {e['commit'][:12]}, "
                        f"which is not that version's release")
    return errs




def check_results() -> list[str]:
    """RESULTS.md must be exactly what harness/results.py renders from the ledger now."""
    from harness import results
    if not config.RESULTS_MD.exists():
        return ["RESULTS.md missing (run harness/results.py)"]
    return [] if config.RESULTS_MD.read_text() == results.render() else \
        ["RESULTS.md differs from a fresh render of the ledger (stale or edited by hand)"]


def main(argv: list[str]) -> int:
    ids = argv or L.product_ids()
    bad = 0
    errs = check_results()
    print(f"{'OK  ' if not errs else 'FAIL'} RESULTS.md" + "".join(f"\n     - {e}" for e in errs))
    bad += bool(errs)
    for pid in ids:
        errs = check(pid)
        print(f"{'OK  ' if not errs else 'FAIL'} {pid}" + "".join(f"\n     - {e}" for e in errs))
        bad += bool(errs)
    if not ids:
        print("no ledgers")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

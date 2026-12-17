"""Build a product's mold offline from logged files (PLAN_FINALS step 4).

  .venv/bin/python scripts/build_mold.py <run_id> [--shop halden-trail] [--product halden-<run8>]

Reads conversations/<run_id>.jsonl, docs/order_<run_id>.json and docs/change_order_<run_id>.json (if present),
writes molds/<product>/mold.yaml, prints the check result and the DEFAULT fields. Exit 1 if the check fails.
"""
from __future__ import annotations

import argparse, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from harness import config, mold as M  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("run_id")
    ap.add_argument("--shop", default="halden-trail")
    ap.add_argument("--product")
    a = ap.parse_args()
    pid = a.product or f"halden-{a.run_id[:8]}"
    conv = config.CONVERSATIONS / f"{a.run_id}.jsonl"
    co, od = config.DOCS / f"change_order_{a.run_id}.json", config.DOCS / f"order_{a.run_id}.json"
    m = M.build_mold(a.shop, pid, a.run_id, conv, co if co.exists() else None, od if od.exists() else None)
    errs = M.check_mold(m)
    path = M.write_mold(m, config.MOLDS / pid)
    fields = M.fields_of(m, max(m["versions"]))
    defaults = [k for k, f in fields.items() if f["source"] == "DEFAULT"]
    print(f"wrote {path.relative_to(config.ROOT)}: versions {list(m['versions'])}, {len(fields)} fields, "
          f"{len(defaults)} DEFAULT: {', '.join(defaults)}")
    print(f"open questions: {len(m['open_questions'])}")
    print("check: " + ("OK" if not errs else "FAILED\n  " + "\n  ".join(errs)))
    return 0 if not errs else 1


if __name__ == "__main__":
    sys.exit(main())

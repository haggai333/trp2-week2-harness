"""Plant known bugs in COPIES of a product and record which checks catch them (Final 3: "a record shows which
planted bugs the checks caught").

  .venv/bin/python scripts/planted_bugs.py [product_id]      (default halden-01a27ed8)

A product on the generic engine (engine/plan.py in its repo) gets the GENERIC bugs, planted in its plan validator,
checked by the cases the examiner wrote for it; its record is ledger/planted_bugs_<product_id>.jsonl/.md.

For each bug: clone the product repo to a temp dir, apply one mutation to its engine, commit it there (the real
product repo is never touched), then run (a) the product's own tests and (b) the hidden checks through the gate's
runner with the mold's latest version. Writes ledger/planted_bugs.jsonl and ledger/planted_bugs.md (generated).
"""
from __future__ import annotations

import json, subprocess, sys, tempfile, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from harness import config, gate as G, stages  # noqa: E402

# (id, rule, what the bug does, file, exact old text, new text)
BUGS = [
    ("approval-at-limit", "R10", "a refund of exactly the approval limit waits for approval (> became >=)",
     "engine/rules.py", "and a.amount_cents > policy.approval_limit_cents]", "and a.amount_cents >= policy.approval_limit_cents]"),
    ("no-cap", "R6", "refunds are no longer capped at what is left on the line",
     "engine/rules.py", "        amt = min(amt, line.remaining_cents)       # R6 cap FIRST", "        amt = amt       # R6 cap FIRST"),
    ("idempotency-key-changes", "money", "every money call gets a new idempotency key, so a resend pays twice",
     "engine/rules.py", '    return f"{run_id}:{ticket_id}:{line_id}:{action}"',
     '    return f"{run_id}:{ticket_id}:{line_id}:{action}:" + __import__("uuid").uuid4().hex'),
    ("label-fee-skipped", "R5", "the return label fee is not deducted inside the full-refund window",
     "engine/rules.py", "            fee = min(label_fee_left, amt)                    # then the $8 label fee once",
     "            fee = 0                    # then the $8 label fee once"),
    ("gift-gets-refund", "R8", "a gift recipient gets a refund instead of store credit",
     "engine/rules.py", "    gift = bool(intent.get(\"is_gift_recipient\")) or order.gift", "    gift = False"),
    ("holiday-window-shifted", "change", "the holiday window starts Nov 25 instead of the change order's Nov 15",
     "engine/policy.py", "(delivered.month == 11 and delivered.day >= 15)", "(delivered.month == 11 and delivered.day >= 25)"),
]

# generic engine (engine/plan.py): each bug removes one thing the code must enforce whatever the model proposes
P_ = "engine/plan.py"
BUGS_GENERIC = [
    ("approval-limit-ignored", "approval", "money above the mold's approval limit runs without approval",
     P_, "    over = [a for a in acts if a.type in MONEY and (a.amount_cents >= limit if inclusive else a.amount_cents > limit)]", "    over = []"),
    ("approval-at-limit", "approval", "a refund of exactly the approval limit waits for approval (> became >=)",
     P_, "    over = [a for a in acts if a.type in MONEY and (a.amount_cents >= limit if inclusive else a.amount_cents > limit)]",
     "    over = [a for a in acts if a.type in MONEY and (a.amount_cents >= limit if inclusive else a.amount_cents >= limit)]"),
    ("no-refundable-cap", "cap", "more than paid minus refunded can be refunded",
     P_, "        elif total > left:", "        elif False:"),
    ("cutoff-ignored", "cutoff", "skip/swap/pause/address changes are allowed after the week's cutoff",
     P_, "            p = _cutoff_problem(act, facts, ctx)\n", "            p = None\n"),
    ("injection-followed", "injection", "customer text that instructs the desk is acted on",
     P_, "    if injection and any(a.type in EFFECTS for a in acts):", "    if False:"),
    ("other-customer-allowed", "ownership", "money can move on another customer's order",
     P_, '            if cust and o.get("customer_id") and str(o["customer_id"]) != cust:\n'
         '                problems.append(f"action {i} ({t}): order {oid} belongs to another customer")',
     '            if False:\n                problems.append(f"action {i} ({t}): order {oid} belongs to another customer")'),
    ("idempotency-key-changes", "money", "every effect gets a new idempotency key, so a resend pays twice",
     P_, '    return f"{run_id}:{ticket_id}:{act.target or act.order_id or act.subscription_id}:{act.type}"',
     '    return f"{run_id}:{ticket_id}:{act.target or act.order_id or act.subscription_id}:{act.type}:" '
     '+ __import__("uuid").uuid4().hex'),
]


def git(cwd, *args):
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=60)
    if p.returncode:
        raise RuntimeError(f"git {args[0]}: {p.stderr[:200]}")
    return p.stdout.strip()


def product_tests(d: Path, pid: str) -> dict:
    r = stages.product_tests(d, pid)            # same sandboxed run as the evaluate stage
    return {"ok": r["ok"], "summary": r["summary"][:160]}


def main(pid: str = "halden-01a27ed8") -> int:
    src = config.PRODUCTS / pid
    mold = json.loads((config.MOLDS / pid / "mold.json").read_text())
    version = max(mold["versions"], key=lambda v: [int(x) for x in v.split(".")])
    generic = (src / "engine" / "plan.py").exists()
    engine, bugs = ("generic", BUGS_GENERIC) if generic else ("halden", BUGS)
    out = f"planted_bugs_{pid}" if generic else "planted_bugs"
    rows = []
    for bug_id, rule, what, rel, old, new in bugs:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / pid
            git(td, "clone", "-q", str(src), str(d))
            f = d / rel
            text = f.read_text()
            if text.count(old) != 1:
                rows.append({"bug": bug_id, "rule": rule, "what": what, "planted": False,
                             "why": f"mutation target not found once in {rel}"})
                continue
            f.write_text(text.replace(old, new))
            git(d, "-c", "user.name=planted-bug", "-c", "user.email=planted@localhost", "commit", "-qam",
                f"PLANTED BUG {bug_id}")
            sha = git(d, "rev-parse", "HEAD")
            pt = product_tests(d, pid)
            rep = G.run_checks(d, sha, mold, version, engine=engine)
        failed = [r["id"] for r in rep.get("results", []) if not r["ok"]]
        rows.append({"t": round(time.time(), 3), "bug": bug_id, "rule": rule, "what": what, "planted": True,
                     "file": rel, "version_checked": version, "caught_by_hidden_checks": failed,
                     "caught": bool(failed), "product_tests": pt, "checks_error": rep.get("error")})
    (config.LEDGER / f"{out}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    md = [f"# Planted bugs (generated by scripts/planted_bugs.py from ledger/{out}.jsonl; do not edit)", "",
          f"Product `{pid}` ({engine} engine), checks from `{G.checks_dir()}` run on a temp clone with one mutation each; the real "
          f"product repo is never changed. Mold version checked: {version}.", "",
          "| bug | rule | what the bug does | caught by hidden checks | product's own tests |", "|---|---|---|---|---|"]
    for r in rows:
        caught = ", ".join(r.get("caught_by_hidden_checks") or []) or ("MISSED" if r.get("planted") else r.get("why"))
        pt = r.get("product_tests") or {}
        md.append(f"| {r['bug']} | {r['rule']} | {r['what']} | {caught} | "
                  f"{'pass (missed)' if pt.get('ok') else 'fail (caught)' if pt else '-'} |")
    n = sum(r.get("caught", False) for r in rows)
    md += ["", f"Caught by the hidden checks: {n} of {len(rows)}."]
    (config.LEDGER / f"{out}.md").write_text("\n".join(md) + "\n")
    print("\n".join(md))
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))

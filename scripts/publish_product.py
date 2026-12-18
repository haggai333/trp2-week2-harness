"""Publish a product repo to GitHub as the bot, then write its RELEASES.md lines (only after the push succeeded).

  .venv/bin/python scripts/publish_product.py <product_id> [--note TEXT] [--private]

1. secret scan of every file in every commit of the product repo (refuses on a hit)
2. every commit must be authored AND committed by the bot (publish() refuses otherwise)
3. create <bot>/<product_id>, issues with the same numbers, push main + tags (harness/github_remote.py)
4. RELEASES.md: one line per released version, with repo URL, commit and issue (+ note)
5. GitHub check: every release commit exists there, its author and committer are the bot, each tag points at it
"""
from __future__ import annotations

import argparse, re, subprocess, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from harness import config, releases  # noqa: E402
from harness.github_remote import GitHubRemote  # noqa: E402
from harness.ledger import Ledger  # noqa: E402
from harness.product_repo import ProductRepo  # noqa: E402

SECRETS = re.compile(r"gsk_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|ghp_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{20,}|"
                     r"Bearer [A-Za-z0-9._-]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----")


def secret_scan(repo: ProductRepo) -> list[str]:
    text = subprocess.run(["git", "log", "-p", "--all", "--format=commit %H"], cwd=repo.dir, capture_output=True,
                          text=True, check=True).stdout
    return sorted({m.group(0)[:8] + "..." for m in SECRETS.finditer(text)})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("product_id")
    ap.add_argument("--note", default="")
    ap.add_argument("--private", action="store_true")
    a = ap.parse_args()
    repo = ProductRepo(a.product_id)
    hits = secret_scan(repo)
    print("secret scan:", "clean" if not hits else f"REFUSED, found {hits}")
    if hits:
        return 1
    remote = GitHubRemote(private=a.private)
    lines = releases.publish_and_record(a.product_id, remote, note=a.note)
    url = remote.url_for(a.product_id) or f"(private) {remote.gh.login}/{a.product_id}"
    print("pushed:", url)
    print("RELEASES.md lines written:", len(lines))
    for ln in lines:
        print(" ", ln.rstrip())
    ok = True
    for e in Ledger(a.product_id).entries():
        if e["stage"] != "release":
            continue
        c = remote.gh.get_commit(a.product_id, e["commit"])
        au, co = (c.get("author") or {}).get("login"), (c.get("committer") or {}).get("login")
        tag_ok = repo.git("rev-list", "-n", "1", f"v{e['version']}") == e["commit"]
        good = au == remote.gh.login and co == remote.gh.login and tag_ok
        ok &= good
        print(f"GitHub v{e['version']} {e['commit'][:12]}: author {au}, committer {co}, tag {'ok' if tag_ok else 'WRONG'}"
              f" -> {'OK' if good else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

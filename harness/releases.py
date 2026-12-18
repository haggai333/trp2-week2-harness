"""RELEASES.md: one line per product release, written ONLY after the product repo was pushed to a public remote
(Final 3 gate: a RELEASES.md commit that is not in its product repository scores 1 on Build and traceability).

Line format:  - <utc time> run=<run_id> product=<product_id> version=<v> repo=<public url> commit=<sha> issue=#<n>
The commit and issue come from the ledger's release entry; scripts/ledger_check.py checks every line against it.
"""
from __future__ import annotations

from datetime import datetime, timezone

from . import config
from .ledger import Ledger
from .product_repo import ProductRepo, Remote, publish

HEADER = ("# RELEASES\n\nProduct-repo releases only, one line per release, written by the harness after the push "
          "(interim releases without a product repo: INTERIM_RUNS.md).\n\n")


def publish_and_record(product_id: str, remote: Remote, note: str = "") -> list[str]:
    """Push the product repo; for a public remote, add a RELEASES.md line for every release entry not yet listed.
    Returns the lines written."""
    repo = ProductRepo(product_id)
    res = publish(repo, remote)
    if not res["public_url"]:
        return []
    md = config.RELEASES_MD
    text = md.read_text() if md.exists() else HEADER
    pushed = set(res["pushed"])
    lines = []
    for e in Ledger(product_id).entries():
        if e["stage"] != "release" or e["commit"] not in pushed or f"commit={e['commit']}" in text:
            continue
        lines.append(f"- {datetime.now(timezone.utc).isoformat(timespec='seconds')} run={e['run_id']} "
                     f"product={product_id} version={e['version']} repo={res['public_url']} commit={e['commit']} "
                     f"issue=#{e['issue']}" + (f' note="{note}"' if note else "") + "\n")
    if lines:
        md.write_text(text + "".join(lines))
    return lines

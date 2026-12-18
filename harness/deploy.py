"""Blue-green serving of product versions behind the front door (PLAN_FINALS step 7).

* A *slot* is one loaded version: its policy, read from the product repo AT THE RELEASE TAG (`v<version>`,
  `policy/<version>.json`), plus the tag's commit. Loading refuses a tag whose engine files are not byte-identical
  to the engine the harness runs (harness/rules.py, harness/policy.py): the harness never executes product code
  (builder isolation), so it may only serve a tag whose code IS the serving engine; then serving = the tag's code
  with the tag's numbers.
* The product record holds {"slots": {version: slot}, "live": version, "switches": [...]}. A change-over loads the
  new slot BESIDE the old one, checks it, then switches with ONE write of the product record (sqlite: atomic).
  The old slot stays: tickets opened before the change's effective time are still served by it.
* If the factory did not release a tagged version in time, a *builtin* slot (the harness's own policy, with
  discovery overrides) is used instead and recorded with source "builtin" and the reason: a delivery is never
  dropped because a build was slow, and the record never claims a commit that did not serve it.
"""
from __future__ import annotations

import dataclasses, hashlib, json, logging, re, subprocess, time
from pathlib import Path

from . import config
from .policy import Policy

log = logging.getLogger("deploy")
ENGINE = {"engine/rules.py": "rules.py", "engine/policy.py": "policy.py"}
POLICY_FIELDS = {f.name for f in dataclasses.fields(Policy)}


class LoadError(RuntimeError):
    pass


def _git(repo: Path, *args: str) -> bytes:
    p = subprocess.run(["git", *args], cwd=repo, capture_output=True, timeout=30)
    if p.returncode:
        raise LoadError(f"git {' '.join(args)}: {p.stderr.decode()[:200]}")
    return p.stdout


def harness_commit() -> str | None:
    try:
        return _git(config.ROOT, "rev-parse", "HEAD").decode().strip()
    except Exception:  # noqa: BLE001
        return None


def load_slot(product_id: str, version: str, products_root: Path | None = None) -> dict:
    """Load one released version from its tag. Raises LoadError when it cannot be served safely."""
    repo = (products_root or config.PRODUCTS) / product_id
    tag = f"v{version}"
    if not (repo / ".git").exists():
        raise LoadError(f"no product repo {repo}")
    commit = _git(repo, "rev-parse", f"{tag}^{{commit}}").decode().strip()
    here = Path(__file__).resolve().parent
    copied_from = {}
    files = dict(ENGINE)
    try:                                  # a generic-engine product also carries the plan validator: same rule
        _git(repo, "cat-file", "-e", f"{tag}:engine/plan.py")
        files["engine/plan.py"] = "plan.py"
    except Exception:  # noqa: BLE001
        pass
    for path, mine in files.items():
        theirs = _git(repo, "show", f"{tag}:{path}")
        head, _, body = theirs.partition(b"\n")
        m = re.fullmatch(rb"# Copied by the factory from harness/" + re.escape(mine.encode()) +
                         rb" at harness commit ([0-9a-f]{7,40}|unknown)\.", head)
        if not m or hashlib.sha256(body).hexdigest() != hashlib.sha256((here / mine).read_bytes()).hexdigest():
            raise LoadError(f"{tag}:{path} differs from the serving engine harness/{mine}: rebuild the version")
        copied_from[path] = m.group(1).decode()
    data = json.loads(_git(repo, "show", f"{tag}:policy/{version}.json"))
    extra = set(data) - POLICY_FIELDS
    if extra or data.get("version") != version:
        raise LoadError(f"{tag}:policy/{version}.json has unknown fields {sorted(extra)} or wrong version")
    for k, v in data.items():
        if k not in ("version", "policy_id") and not (isinstance(v, int) and not isinstance(v, bool) and v >= 0):
            raise LoadError(f"{tag}:policy/{version}.json {k}={v!r} is not a non-negative integer")
    policy = Policy(**data)
    _probe(policy)
    return {"version": version, "tag": tag, "commit": commit, "source": "repo-tag", "repo": str(repo),
            "engine_copied_from": copied_from,
            "policy": dataclasses.asdict(policy), "loaded_at": time.time()}


def builtin_slot(policy: Policy, reason: str) -> dict:
    return {"version": policy.version, "tag": None, "commit": None, "source": "builtin",
            "harness_commit": harness_commit(), "reason": reason, "policy": dataclasses.asdict(policy),
            "loaded_at": time.time()}


def _probe(policy: Policy) -> None:
    """The loaded slot must decide before it may serve: one refund at the approval limit, one above it."""
    from datetime import date, timedelta
    from .rules import decide, normalize_order
    today = date(2026, 10, 20)
    lim = policy.approval_limit_cents
    for paid, waits in ((lim + policy.label_fee_cents, False), (lim + policy.label_fee_cents + 1, True)):
        if lim <= 0:
            break
        o = normalize_order({"order": {"id": "probe", "delivered_on": str(today - timedelta(days=1)), "lines": {
            "L1": {"line_id": "L1", "sku": "s", "name": "probe", "qty": 1, "paid": paid, "list_price": paid,
                   "final_sale": False, "parts": [], "refunded": 0, "credited": 0, "remaining": paid}}}})
        d = decide(run_id="probe", ticket_id="probe", order=o, intent={"reason": "changed_mind"}, policy=policy,
                   today=today)
        if d.needs_approval != waits:
            raise LoadError(f"probe: refund of {paid - policy.label_fee_cents} {'should' if waits else 'should not'} "
                            f"wait for approval at limit {lim}")


def policy_of(slot: dict) -> Policy:
    return Policy(**slot["policy"])


def install(product: dict, slot: dict, *, effective_from: str | None = None, change_id: str | None = None) -> dict:
    """Return the product record with `slot` loaded beside the others and the live pointer moved to it.
    The caller stores it with ONE put_product (the atomic switch)."""
    s = dict(product.get("serving") or {"slots": {}, "live": None, "switches": []})
    s["slots"] = {**s.get("slots", {}), slot["version"]: slot}
    prev = s.get("live")
    s["switches"] = [*s.get("switches", []), {"t": time.time(), "from": prev, "to": slot["version"],
                                              "commit": slot.get("commit"), "source": slot["source"],
                                              "effective_from": effective_from, "change": change_id}]
    s["live"] = slot["version"]
    if prev and prev != slot["version"]:
        s["previous"] = prev
    s["effective_from"] = effective_from if prev and prev != slot["version"] else s.get("effective_from")
    return {**product, "serving": s, "version": slot["version"]}


def slot_for(product: dict, version: str) -> dict | None:
    return ((product.get("serving") or {}).get("slots") or {}).get(version)

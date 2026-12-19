"""Gate: examiner + hidden checks decide whether a built product version is released (PLAN_FINALS step 6).

* Hidden checks live OUTSIDE the harness and product repos (config/examiner.json: ~/factory-hidden-checks, later a
  private repo). Only this module reads them; it runs them in a subprocess against an exported COPY of the product
  commit. The stage loop (builder) only receives the gate as a callable and never sees the checks.
* Rules come from the logged policy pages (lines that start with a rule id, e.g. "R6 Cap. ..."), plus the change
  order for a change version. Expected values come from the mold, not the product's policy files.
* Examiner model: the first configured model that did not build the mold. It reviews the code fields' citations.
* Record: ledger/gate_<product>.jsonl (checks, runs, coverage, uncovered rules, examiner, decision) + a ledger entry.
"""
from __future__ import annotations

import asyncio, json, logging, os, re, subprocess, sys, tempfile, time
from pathlib import Path

from . import config, mold as M

log = logging.getLogger("gate")
CONF = config.ROOT / "config" / "examiner.json"
NUMBER_KINDS = {"days", "percent", "cents", "count"}


def conf() -> dict:
    return json.loads(CONF.read_text())


def checks_dir() -> Path:
    c = conf()
    return Path(os.path.expanduser(os.environ.get(c["checks_dir_env"]) or c["checks_dir"]))


def outside_builders(d: Path) -> bool:
    """The checks must not be inside the harness repo or any product repo."""
    d = d.resolve()
    return not (d.is_relative_to(config.ROOT.resolve()) or d.is_relative_to(config.PRODUCTS.resolve()))


def rules_of(mold: dict, version: str) -> list[dict]:
    rules, seen = [], set()
    conv = (mold.get("built_from") or {}).get("conversation")
    p = config.ROOT / conv if conv else None
    if p and p.exists():
        for r in M.load_conversation(p):
            if r.get("persona_id") != "policy":
                continue
            for line in r["_text"].splitlines():
                m = M.RULE_ID.match(line)
                if m and m.group(1) not in seen:
                    seen.add(m.group(1))
                    rules.append({"id": m.group(1), "text": line.strip()})
    v = mold["versions"].get(version) or {}
    if v.get("inherits"):
        src = str(v.get("inherits_source") or "")
        cp = config.ROOT / src.split(":", 1)[1] if src.startswith("change_order:") else None
        text = json.loads(cp.read_text()).get("request_text", "") if cp and cp.exists() else \
            " ".join(str(f.get("quote", "")) for f in v.get("fields", {}).values())
        rules.append({"id": f"change-{version}", "text": text})
    return rules


def mold_rules(mold: dict, version: str) -> list[dict]:
    """Every rule a release must be checked against: the policy-page rules (rules_of) plus any other rule id a mold
    field cites (text = the field's quote). With no rule id at all, every sourced field is a rule (named after the
    field). A mold with no rules has nothing to check: UNVERIFIED, or refused when discovery got real answers."""
    rules = rules_of(mold, version)
    have = {r["id"] for r in rules}
    cited: dict[str, list[str]] = {}
    for name, f in M.fields_of(mold, version).items():
        rid = str(f.get("rule") or "").strip()
        if rid and rid not in have and f.get("source") != "DEFAULT":
            cited.setdefault(rid, []).append(f"{name}: \"{f.get('quote', '')}\"")
    rules = rules + [{"id": r, "text": f"{r} " + "; ".join(q)} for r, q in sorted(cited.items())]
    if not rules:
        # no rule ids anywhere (a shop whose pages carry no "R3"-style ids, and an extraction pass that invented none:
        # Larkspur run 01a28f13): every SOURCED field is a rule, named after the field, its quote as the text
        rules = [{"id": name, "text": f"{name} = {json.dumps(f.get('value'), ensure_ascii=False)}: \"{f.get('quote', '')}\""}
                 for name, f in sorted(M.fields_of(mold, version).items()) if f.get("source") not in (None, "", "DEFAULT")]
    return rules


def discovery_answers(mold: dict) -> int:
    """How many real answers from people the mold's conversation holds (not policy pages, not stock lines)."""
    conv = (mold.get("built_from") or {}).get("conversation")
    p = config.ROOT / conv if conv else None
    if not p or not p.exists():
        return 0
    n = 0
    for r in M.load_conversation(p):
        if r.get("persona_id") in (None, "", "policy", "harness"):
            continue
        if (r.get("_text") or "").strip() and not M.stock_answer(r.get("_text") or ""):
            n += 1
    return n


def _export(repo_dir: Path, sha: str, dest: Path) -> None:
    arch = subprocess.run(["git", "archive", "--format=tar", sha], cwd=repo_dir, capture_output=True, timeout=60)
    if arch.returncode:
        raise RuntimeError(f"git archive failed: {arch.stderr[:200]!r}")
    subprocess.run(["tar", "-x", "-C", str(dest)], input=arch.stdout, check=True, timeout=60)


def run_checks(product_dir: Path, sha: str, mold: dict, version: str, cdir: Path | None = None,
               engine: str = "halden") -> dict:
    cdir = cdir or checks_dir()
    expected = {k: f["value"] for k, f in M.fields_of(mold, version).items()}
    with tempfile.TemporaryDirectory() as td:
        copy = Path(td) / "product"
        copy.mkdir()
        _export(product_dir, sha, copy)
        inp = Path(td) / "input.json"
        from . import sandbox
        # the runner loads the checks, then restricts itself to this copy + Python before importing product code
        sb = {"exec": str(sandbox.LAUNCHER), "ro": sandbox.SYSTEM_RO + sandbox.python_paths() + [str(copy)],
              "rw": ["/dev/null"], "required": True}
        inp.write_text(json.dumps({"version": version, "expected": expected, "rules": mold_rules(mold, version),
                                   "sandbox": sb, "engine": engine, "product_id": mold.get("product_id")}))
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": td, "TMPDIR": td, "LANG": "C.UTF-8",
               "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"}       # no API keys reach product code
        p = subprocess.run([sys.executable, str(cdir / "runner.py"), str(copy), str(inp)], cwd=td, env=env,
                           capture_output=True, text=True, timeout=conf().get("timeout_s", 120))
    if p.returncode:
        return {"ok": False, "error": (p.stderr or p.stdout)[-800:], "results": [], "coverage": {}, "uncovered": []}
    return json.loads(p.stdout)


def examiner_models(mold: dict) -> list[str]:
    builders = {e.get("model") for e in mold.get("extracted_by", [])}
    return [m for m in conf()["examiner_models"] if m not in builders]


EXAMINE = """You are an examiner. For each field below, judge ONLY from its quoted source sentence whether the sentence
states that value. Money is in integer cents ($8 = 800). Return JSON:
{"verdicts": [{"name": ..., "verdict": "supports" | "contradicts" | "unclear", "why": short}]}
Fields:
%FIELDS%"""


async def examine(mold: dict, version: str, ask=None) -> dict:
    models = examiner_models(mold)
    if not models:
        return {"model": None, "skipped": "every examiner model also built this mold", "block": False}
    model = models[0]
    kinds = {n: t for n, t, *_ in M.CODE_FIELDS}
    fields = {k: f for k, f in M.fields_of(mold, version).items() if k in kinds and f["source"] != "DEFAULT"}
    if not fields:
        return {"model": model, "skipped": "no cited code fields", "block": False}
    async def ask_models(names, flds):
        lines = "\n".join(f"- {k} = {json.dumps(f['value'])}; quote: \"{f.get('quote', '')}\"" for k, f in flds.items())
        if ask is not None:
            return await ask(names[0], EXAMINE.replace("%FIELDS%", lines))
        from .llm import json_chat
        return await json_chat("You check citations. JSON only.", EXAMINE.replace("%FIELDS%", lines), only=names,
                               purpose="examiner")

    def verdicts_of(data, flds):
        return [v for v in data.get("verdicts") or [] if isinstance(v, dict) and v.get("name") in flds]

    try:
        data, meta = await ask_models(models, fields)
    except Exception as e:  # noqa: BLE001
        return {"model": None, "skipped": f"examiner models {models} unavailable ({str(e)[:120]})", "block": False}
    verdicts = verdicts_of(data, fields)
    contested = {v["name"]: fields[v["name"]] for v in verdicts
                 if v.get("verdict") == "contradicts" and kinds.get(v["name"]) in NUMBER_KINDS}
    out = {"model": meta.get("model", model), "verdicts": verdicts, "block": False, "blocking": [],
           "usage": meta.get("usage") or {}, "elapsed_s": meta.get("elapsed_s")}
    if contested:
        # one model's verdict can be noise: a contradiction blocks only when a second, distinct examiner confirms it
        second = [m for m in models if m != out["model"]]
        if not second:
            out["unconfirmed"] = sorted(contested)
            return out
        try:
            d2, m2 = await ask_models(second, contested)
        except Exception as e:  # noqa: BLE001
            out["unconfirmed"] = sorted(contested)
            out["second_opinion"] = f"unavailable ({str(e)[:100]})"
            return out
        v2 = verdicts_of(d2, contested)
        confirmed = sorted(v["name"] for v in v2 if v.get("verdict") == "contradicts")
        out.update(second_opinion={"model": m2.get("model"), "verdicts": v2}, blocking=confirmed,
                   block=bool(confirmed), unconfirmed=sorted(set(contested) - set(confirmed)))
    return out


async def gate(repo, mold: dict, version: str, sha: str, ledger, change: str | None = None, cdir: Path | None = None,
               ask=None, engine: str = "halden") -> dict:
    """Release only if: every rule of the version has at least one hidden check that RAN, every check passed
    (money checks twice), and the examiner found no confirmed contradiction. A version whose mold has no rules at
    all is released but recorded as UNVERIFIED (nothing to check it against), never as verified, UNLESS discovery got
    real answers from people: then no rules is a bug signal and the version is refused."""
    t0 = time.time()
    cdir = cdir or checks_dir()
    if not outside_builders(cdir):
        raise RuntimeError(f"hidden checks at {cdir} are inside a builder's repo")
    rules = mold_rules(mold, version)
    report = await asyncio.to_thread(run_checks, repo.dir, sha, mold, version, cdir, engine)
    ex = await examine(mold, version, ask)
    uncovered = list(report.get("uncovered") or [])
    if rules and not report.get("results") and not uncovered and not report.get("error"):
        uncovered = [r["id"] for r in rules]
    unverified = "no rules" if not rules and not report.get("error") else None
    answers = discovery_answers(mold) if unverified else 0
    release = bool(report.get("ok")) and not ex.get("block") and not uncovered and not answers
    failed = [r["id"] for r in report.get("results", []) if not r["ok"]]
    why = ("released" + (" UNVERIFIED: no rules in the mold, nothing was checked" if unverified else "")
           if release else
           f"refused: {'checks failed ' + str(failed) + ' ' if failed else ''}"
           f"{'rules without a check ' + str(uncovered) + ' ' if uncovered else ''}{report.get('error', '')[:200]}"
           f"{' examiner contradicts ' + str(ex.get('blocking')) if ex.get('block') else ''}"
           f"{f'no rules in the mold although discovery got {answers} real answers (a bug signal, not a shop without rules)' if answers else ''}").strip()
    try:
        crev = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=cdir, capture_output=True, text=True,
                              timeout=10).stdout.strip() or None
    except Exception:  # noqa: BLE001
        crev = None
    rec = {"t": round(time.time(), 3), "product_id": repo.product_id, "version": version, "commit": sha,
           "checks_dir": str(cdir), "checks_commit": crev, "engine": engine, "release": release, "why": why,
           "unverified": unverified, "rules": [r["id"] for r in rules],
           "results": report.get("results", []), "coverage": report.get("coverage", {}),
           "uncovered_rules": uncovered, "examiner": ex, "error": report.get("error")}
    with open(config.LEDGER / f"gate_{repo.product_id}.jsonl", "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    from .ledger import usage_tokens
    tin, tout = usage_tokens(ex) if ex.get("usage") else (0, 0)
    n_ok = sum(r["ok"] for r in report.get("results", []))
    summary = (("UNVERIFIED: no rules; " if unverified else "")
               + f"{n_ok}/{len(report.get('results', []))} hidden checks passed for {len(rules)} rules, uncovered "
               f"rules {uncovered or 'none'}, examiner {ex.get('model') or ex.get('skipped')}: {why}")
    ledger.add(run_id=mold["run_id"], version=version, stage="gate", model=ex.get("model") or "none",
               tokens_in=tin, tokens_out=tout, time_s=time.time() - t0, commit=sha, repo=str(repo.dir),
               change=change, note=summary[:300])
    (log.error if unverified or not release else log.info)("GATE %s v%s: %s", repo.product_id, version, summary)
    return {"release": release, "summary": summary, "why": why, "record": f"ledger/gate_{repo.product_id}.jsonl"}


def gate_or_none():
    """The gate callable for stages.build_version, or None (logged) when the hidden checks are not available."""
    try:
        d = checks_dir()
    except Exception:  # noqa: BLE001
        return None
    if not (d / "runner.py").exists():
        log.error("GATE UNAVAILABLE: no hidden checks at %s; versions are released on product tests only", d)
        return None
    return gate

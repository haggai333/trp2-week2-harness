"""Step 6: examiner + hidden checks + gate."""
import importlib.util, json, os
from pathlib import Path

import pytest

from harness import config, gate as G, ledger as L, stages
from harness.product_repo import ProductRepo
from tests.test_stages import PID, ROOT, RUN, molds

REAL_CHECKS = Path(os.path.expanduser("~/factory-hidden-checks"))
real = pytest.mark.skipif(not (REAL_CHECKS / "runner.py").exists(), reason="no local hidden checks")


def fake_checks(tmp_path, ok: bool) -> Path:
    d = tmp_path / "checks-outside"
    d.mkdir()
    (d / "runner.py").write_text(
        "import json, sys\n"
        "inp = json.load(open(sys.argv[2]))\n"
        "assert (__import__('pathlib').Path(sys.argv[1]) / 'engine' / 'rules.py').exists()\n"
        f"ok = {ok}\n"
        "cov = {r['id']: ['c1'] for r in inp['rules']}\n"
        "print(json.dumps({'ok': ok, 'results': [{'id': 'c1', 'ok': ok, 'runs': 2, 'money': True}],"
        " 'coverage': cov, 'uncovered': []}))\n")
    return d


async def test_gate_refusal_blocks_release_and_is_recorded(tmp_path, monkeypatch):
    m1, _, _ = await molds()
    monkeypatch.setenv("HIDDEN_CHECKS_DIR", str(fake_checks(tmp_path, ok=False)))
    assert G.gate_or_none() is G.gate
    r = await stages.build_version(product_id=PID, run_id=RUN, version="1.0.0", mold=m1, gate=G.gate)
    assert not r["released"] and not r["gate"]["release"]
    assert "v1.0.0" not in ProductRepo(PID).tags()
    rec = json.loads((config.LEDGER / f"gate_{PID}.jsonl").read_text().splitlines()[-1])
    assert rec["release"] is False and rec["commit"] == r["commit"] and "R10" in rec["coverage"]
    assert rec["examiner"]["block"] is False and "unavailable" in rec["examiner"]["skipped"]   # no model keys in tests
    assert [e for e in L.Ledger(PID).entries() if e["stage"] == "gate"]
    assert not [e for e in L.Ledger(PID).entries() if e["stage"] == "release"]


async def test_gate_pass_releases(tmp_path, monkeypatch):
    m1, _, _ = await molds()
    monkeypatch.setenv("HIDDEN_CHECKS_DIR", str(fake_checks(tmp_path, ok=True)))
    r = await stages.build_version(product_id=PID, run_id=RUN, version="1.0.0", mold=m1, gate=G.gate_or_none())
    assert r["released"] and "v1.0.0" in ProductRepo(PID).tags()


def test_no_checks_means_no_gate_and_checks_inside_the_repo_are_refused(tmp_path, monkeypatch):
    assert G.gate_or_none() is None                                 # conftest points at a missing dir
    assert not G.outside_builders(ROOT / "tests")
    assert not G.outside_builders(config.PRODUCTS / "x")
    assert G.outside_builders(tmp_path / "elsewhere")


async def test_examiner_differs_from_builder_and_a_block_needs_a_second_examiner(monkeypatch):
    _, m2, _ = await molds()
    builders = {e["model"] for e in m2["extracted_by"]}
    models = G.examiner_models(m2)
    assert models and not set(models) & builders
    asked = []

    async def one(model, prompt):
        asked.append(model)
        return {"verdicts": [{"name": "full_refund_days", "verdict": "contradicts"}]}, {"model": model}
    conf = G.conf()
    monkeypatch.setattr(G, "conf", lambda: {**conf, "examiner_models": models[:1]})
    ex = await G.examine(m2, "1.1.0", ask=one)          # only one distinct examiner: never blocks alone
    assert not ex["block"] and ex["unconfirmed"] == ["full_refund_days"] and len(asked) == 1
    monkeypatch.setattr(G, "conf", lambda: {**conf, "examiner_models": models[:1] + ["gemini/other-examiner"]})
    asked.clear()

    def asker(verdict_2):
        async def ask(model, prompt):
            asked.append(model)
            v = "contradicts" if len(asked) == 1 or verdict_2 == "contradicts" else "supports"
            return {"verdicts": [{"name": "full_refund_days", "verdict": v, "why": "x"}]}, {"model": model}
        return ask
    ex = await G.examine(m2, "1.1.0", ask=asker("supports"))
    assert not ex["block"] and ex["unconfirmed"] == ["full_refund_days"] and asked[1] != asked[0]
    asked.clear()
    ex = await G.examine(m2, "1.1.0", ask=asker("contradicts"))
    assert ex["block"] and ex["blocking"] == ["full_refund_days"]


def test_rules_come_from_the_policy_pages_and_the_change_order():
    import asyncio
    _, m2, _ = asyncio.run(molds())
    ids = [r["id"] for r in G.rules_of(m2, "1.1.0")]
    assert ids[:12] == [f"R{i}" for i in range(1, 13)] and ids[-1] == "change-1.1.0"
    assert "45 days" in G.rules_of(m2, "1.1.0")[-1]["text"]


@real
async def test_real_hidden_checks_cover_every_halden_rule_and_pass_both_versions(monkeypatch):
    monkeypatch.setenv("HIDDEN_CHECKS_DIR", str(REAL_CHECKS))
    m1, m2, change = await molds()
    r1 = await stages.build_version(product_id=PID, run_id=RUN, version="1.0.0", mold=m1, gate=G.gate_or_none())
    r2 = await stages.build_version(product_id=PID, run_id=RUN, version="1.1.0", mold=m2, change=change,
                                    gate=G.gate_or_none())
    assert r1["released"] and r2["released"], (r1["gate"], r2["gate"])
    recs = [json.loads(l) for l in (config.LEDGER / f"gate_{PID}.jsonl").read_text().splitlines()]
    assert all(not r["uncovered_rules"] for r in recs)
    assert all(x["runs"] == 2 for r in recs for x in r["results"] if x["money"] and not x.get("skipped"))
    assert "holiday_window" in [x["id"] for x in recs[-1]["results"]]


@real
async def test_planted_bugs_are_caught(monkeypatch):
    monkeypatch.setenv("HIDDEN_CHECKS_DIR", str(REAL_CHECKS))
    m1, m2, change = await molds()
    await stages.build_version(product_id=PID, run_id=RUN, version="1.0.0", mold=m1)
    await stages.build_version(product_id=PID, run_id=RUN, version="1.1.0", mold=m2, change=change)
    (config.MOLDS / PID).mkdir(parents=True, exist_ok=True)
    (config.MOLDS / PID / "mold.json").write_text(json.dumps(m2))
    spec = importlib.util.spec_from_file_location("planted_bugs", ROOT / "scripts" / "planted_bugs.py")
    PB = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(PB)
    PB.main(PID)
    rows = {r["bug"]: r for r in map(json.loads, (config.LEDGER / "planted_bugs.jsonl").read_text().splitlines())}
    for bug in ("approval-at-limit", "no-cap", "idempotency-key-changes"):
        assert rows[bug]["caught"], rows[bug]
    assert "approval" in rows["approval-at-limit"]["caught_by_hidden_checks"]
    assert "cap" in rows["no-cap"]["caught_by_hidden_checks"]


@real
async def test_product_code_run_by_the_hidden_checks_cannot_read_them(monkeypatch, tmp_path):
    """The runner loads the checks, then locks itself to the product copy: product code imported afterwards
    (here an engine that tries to read the checks at import) gets PermissionError, and no API key."""
    monkeypatch.setenv("HIDDEN_CHECKS_DIR", str(REAL_CHECKS))
    monkeypatch.setenv("GROQ_API_KEY", "not-a-real-key-123")
    m1, _, _ = await molds()
    await stages.build_version(product_id=PID, run_id=RUN, version="1.0.0", mold=m1)
    repo = ProductRepo(PID)
    probe = repo.dir / "engine" / "__init__.py"
    probe.write_text(
        "import os\n"
        f"try:\n    open({str(REAL_CHECKS / 'runner.py')!r}).read()\n    LEAK = 'read the checks'\n"
        "except PermissionError:\n    LEAK = None\n"
        "if LEAK or os.environ.get('GROQ_API_KEY'):\n    raise RuntimeError(f'LEAK {LEAK} key={bool(os.environ.get(\"GROQ_API_KEY\"))}')\n")
    import subprocess
    subprocess.run(["git", "add", "-A"], cwd=repo.dir, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "probe"], cwd=repo.dir, check=True)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo.dir, capture_output=True, text=True).stdout.strip()
    rep = G.run_checks(repo.dir, sha, m1, "1.0.0")
    assert rep["ok"], [r for r in rep["results"] if not r["ok"]][:2] or rep.get("error")

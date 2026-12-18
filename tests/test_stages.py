"""Step 5: stage loop + ledger + product repo (local), and scripts/ledger_check.py."""
import importlib.util, json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from harness import config, ledger as L, mold as M, stages
from harness.product_repo import LocalRemote, ProductRepo, Remote, RepoError, publish

ROOT = Path(__file__).resolve().parent.parent
RUN = "01a27ed8-f4c2-753f-b3d9-7fac4b73a445"
PID = "halden-01a27ed8"
FIX = ROOT / "tests" / "fixtures" / "mold_run3_model"
spec = importlib.util.spec_from_file_location("ledger_check", ROOT / "scripts" / "ledger_check.py")
LC = importlib.util.module_from_spec(spec)
spec.loader.exec_module(LC)


def replay():
    n = {"i": 0}

    async def ask(_s, _u):
        n["i"] += 1
        rec = json.loads((FIX / f"model_{n['i']}.json").read_text())
        return rec["data"], {**rec["meta"], "replayed_from": f"model_{n['i']}.json"}
    return ask


async def molds():
    D = ROOT / "docs"
    conv, brief = ROOT / "conversations" / f"{RUN}.jsonl", D / f"brief_{RUN}.json"
    m1 = await M.build_mold(PID, RUN, conv, brief, None, ask_model=replay())
    m2 = await M.build_mold(PID, RUN, conv, brief, D / f"change_order_{RUN}.json", ask_model=replay())
    return m1, m2, json.loads((D / f"change_order_{RUN}.json").read_text())


@pytest.fixture
async def built():
    m1, m2, change = await molds()
    r1 = await stages.build_version(product_id=PID, run_id=RUN, version="1.0.0", mold=m1)
    r2 = await stages.build_version(product_id=PID, run_id=RUN, version="1.1.0", mold=m2, change=change)
    L.write_totals(PID)
    return r1, r2, ProductRepo(PID)


async def test_halden_replay_releases_both_versions_and_every_commit_matches_the_ledger(built):
    r1, r2, repo = built
    assert r1["released"] and r2["released"]
    assert r1["evaluate"]["ok"] and r2["evaluate"]["passed"] > r1["evaluate"]["passed"]
    rows = L.Ledger(PID).entries()
    assert {r["stage"] for r in rows} == set(L.STAGES) - {"deliver", "gate", "examine"}   # offline, no gate, Halden engine (no examiner)
    rel = {r["version"]: r["commit"] for r in rows if r["stage"] == "release"}
    assert rel == {"1.0.0": r1["commit"], "1.1.0": r2["commit"]}
    assert repo.tags() == {"v1.0.0": r1["commit"], "v1.1.0": r2["commit"]}
    for c in repo.commits():
        assert c["subject"].startswith(f"#{c['issue']} run={RUN}")
        assert any(r["commit"] == c["sha"] and r["stage"] == "implement" and r["issue"] == c["issue"] for r in rows)
    assert LC.check(PID) == []


async def test_ledger_figures_add_up_and_model_calls_are_recorded(built):
    rows = L.Ledger(PID).entries()
    t = L.totals(rows)
    for g in ("per_stage", "per_version", "per_change"):
        assert sum(v["tokens_in"] for v in t[g].values()) == t["all"]["tokens_in"]
    calls = [r for r in rows if r["stage"] == "analyse" and r["model"] != "none"]
    assert calls and all(r["tokens_in"] > 0 and r.get("replayed_from") for r in calls)
    assert {r["version"] for r in calls} == {"1.0.0", "1.1.0"}


async def test_issues_one_per_rule_and_closed_on_release(built):
    _r1, _r2, repo = built
    titles = {i["title"]: i for i in repo.issues()}
    for r in ("R1", "R2", "R5", "R10", "R11"):
        assert any(t.startswith(f"v1.0.0 rule {r}:") for t in titles), r
    assert all(i["state"] == "closed" for i in repo.issues() if "open questions" not in i["title"])


async def test_ledger_check_catches_tampering(built, tmp_path):
    _r1, _r2, repo = built
    tf = config.LEDGER / f"{PID}.totals.json"
    t = json.loads(tf.read_text())
    t["all"]["tokens_in"] += 1                                  # a typed figure
    tf.write_text(json.dumps(t))
    assert any("differs from the entries" in e for e in LC.check(PID))
    L.write_totals(PID)
    repo.write("x.txt", "x")
    repo.commit("unlogged change", 1, RUN)                      # a commit with no ledger entry
    assert any("has no implement entry" in e for e in LC.check(PID))
    md = tmp_path / "RELEASES.md"
    md.write_text(f"- run={RUN} product={PID} version=1.0.0 commit=deadbeef\n")
    assert any("RELEASES.md line" in e for e in LC.check(PID, releases_md=md))


async def test_failed_product_tests_or_gate_refusal_mean_no_release(monkeypatch):
    m1, _m2, _c = await molds()
    with monkeypatch.context() as mp:          # scoped: must not undo conftest's temp folders
        mp.setattr(stages, "TEST_PY", "def test_fails():\n    assert False\n")
        r = await stages.build_version(product_id="p-fail", run_id="r", version="1.0.0",
                                       mold={**m1, "product_id": "p-fail"})
    assert not r["released"] and ProductRepo("p-fail").tags() == {}
    assert not any(e["stage"] == "release" for e in L.Ledger("p-fail").entries())

    async def refuse(*_a, **_k):
        return {"release": False, "why": "hidden check failed"}
    r = await stages.build_version(product_id="p-gate", run_id="r", version="1.0.0",
                                   mold={**m1, "product_id": "p-gate"}, gate=refuse)
    assert r["evaluate"]["ok"] and not r["released"] and r["gate"]["why"] == "hidden check failed"


def test_friday_guard_refuses_larkspur_repo_before_opening():
    before = datetime(2026, 12, 18, 5, 59, tzinfo=timezone.utc)
    with pytest.raises(RepoError, match="Friday gate"):
        ProductRepo("larkspur-pantry-01").ensure(now=before)
    ProductRepo("larkspur-pantry-02").ensure(now=datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc))


def test_commit_must_name_an_existing_issue():
    repo = ProductRepo("p-x", identity=("bot", "bot@x")).ensure()
    with pytest.raises(RepoError, match="does not exist"):
        repo.commit("no issue", 1, "r")
    n = repo.open_issue("t", "b")
    assert repo.commit("ok", n, "r") and repo.open_issue("t", "b") == n     # same title -> same issue


async def test_publish_to_local_remote_and_public_remote_needs_the_bot(built):
    _r1, _r2, repo = built
    res = publish(repo, LocalRemote())
    assert res["public_url"] is None and len(res["pushed"]) == len(repo.commits())
    bare = ProductRepo(PID, config.PRODUCTS / "_remotes", identity=("c", "c@x"))
    bare.dir = config.PRODUCTS / "_remotes" / f"{PID}.git"
    assert set(bare.git("tag").split()) == {"v1.0.0", "v1.1.0"}

    class Public(LocalRemote):
        public_url = "https://github.com/bot/x"
    with pytest.raises(RepoError, match="authored by the bot"):
        publish(repo, Public())

"""Step 7: blue-green version switching behind the front door. Versions are loaded from the product repo's release
tags; the change-over loads v1.1.0 beside v1.0.0 and switches with one write; tickets opened before the change stay
on v1.0.0; every delivery records the version and commit that served it."""
import asyncio, importlib.util, json, subprocess, tempfile

import pytest

from harness import app as app_mod, config, deploy, ledger as L
from harness.app import App
from harness.policy import POLICY_V1, POLICY_V2
from harness.product_repo import ProductRepo
from harness.rules import parse_dt
from harness.store import Store
from tests.test_stages import PID, ROOT, RUN, molds

spec = importlib.util.spec_from_file_location("ledger_check", ROOT / "scripts" / "ledger_check.py")
LC = importlib.util.module_from_spec(spec)
spec.loader.exec_module(LC)

EFFECTIVE = "2026-12-20T00:00:00Z"
CREATED = {"T-old": "2026-12-19T10:00:00Z", "T-new": "2026-12-20T10:00:00Z"}


def tag_commit(version):
    return subprocess.run(["git", "rev-parse", f"v{version}^{{commit}}"], cwd=config.PRODUCTS / PID,
                          capture_output=True, text=True).stdout.strip()


async def settle(a, order_id, secs=20.0):
    for _ in range(int(secs / 0.05)):
        st = a.order_status({"order_id": order_id}, RUN)
        if st.get("state") in ("live", "failed"):
            return st
        await asyncio.sleep(0.05)
    return a.order_status({"order_id": order_id}, RUN)


@pytest.fixture
async def factory(monkeypatch):
    """An App whose mold step writes the recorded run 3 molds (no model in tests); returns (app, molds, delay)."""
    m1, m2, _ = await molds()
    state = {"mold": m1, "delay": 0.0}

    async def write_mold(self, pid, ask_model=None):
        await asyncio.sleep(state["delay"])
        d = config.MOLDS / pid
        d.mkdir(parents=True, exist_ok=True)
        (d / "mold.json").write_text(json.dumps(state["mold"]))
        return d / "mold.json"
    monkeypatch.setattr(App, "_write_mold", write_mold)

    async def fake_ticket(w, store, *, ticket_id, policy_for, served_version, **_):
        pol = policy_for(parse_dt(CREATED[ticket_id]))
        return {"status": "handled", "summary": f"{ticket_id}: by {pol.version}", "policy": pol.policy_id,
                "policy_version": pol.version, "rules": [], "amount_cents": 0}
    monkeypatch.setattr(app_mod, "handle_ticket", fake_ticket)
    (config.MOLDS / PID).mkdir(parents=True, exist_ok=True)       # what discovery would have written
    (config.MOLDS / PID / "mold.json").write_text(json.dumps(m1))
    a = App(Store(tempfile.mktemp(suffix=".db")))
    await a.submit_order({"order_id": "o1", "run_id": RUN, "kind": "new_product", "client_name": "Halden",
                          "world": {"mcp_url": "x://y"}})
    st = await settle(a, "o1")
    assert st["state"] == "live", st
    return a, state, m2


async def change(a, state, m2):
    state["mold"] = m2
    r = await a.submit_order({"order_id": "c1", "run_id": RUN, "kind": "change", "product_id": PID,
                              "virtual_now": EFFECTIVE, "world": {"mcp_url": "x://y"},
                              "request_text": "holiday returns"})
    assert r["accepted"]


async def deliver(a, monkeypatch, tid):
    monkeypatch.setattr(type(a.world_for(PID)), "real", property(lambda self: True))
    return await a.deliver({"product_id": PID, "request_id": f"q-{tid}", "kind": "ticket.created",
                            "virtual_now": "2026-12-21T00:00:00Z", "payload": {"ticket_id": tid}}, RUN)


def delivery_rows():
    return [json.loads(l) for l in (config.DELIVERIES / f"{RUN}.jsonl").read_text().splitlines()]


async def test_v1_is_served_from_its_release_tag(factory):
    a, _, _ = factory
    sv = a.store.get_product(PID)["serving"]
    slot = sv["slots"]["1.0.0"]
    assert sv["live"] == "1.0.0" and slot["source"] == "repo-tag" and slot["commit"] == tag_commit("1.0.0")
    assert deploy.policy_of(slot) == POLICY_V1


async def test_change_over_loads_beside_switches_once_and_records_the_serving_commit(factory, monkeypatch):
    a, state, m2 = factory
    await change(a, state, m2)
    st = await settle(a, "c1")
    assert st["state"] == "live" and st["release"] == "1.1.0", st
    sv = a.store.get_product(PID)["serving"]
    assert (sv["live"], sv["previous"], sv["effective_from"]) == ("1.1.0", "1.0.0", EFFECTIVE)
    assert set(sv["slots"]) == {"1.0.0", "1.1.0"}                       # old kept beside the new
    assert sv["slots"]["1.1.0"]["commit"] == tag_commit("1.1.0") and deploy.policy_of(sv["slots"]["1.1.0"]) == POLICY_V2
    assert [(s["from"], s["to"], s["source"]) for s in sv["switches"]] == [(None, "1.0.0", "repo-tag"),
                                                                       ("1.0.0", "1.1.0", "repo-tag")]
    old, new = await deliver(a, monkeypatch, "T-old"), await deliver(a, monkeypatch, "T-new")
    assert (old["served_by_version"], new["served_by_version"]) == ("1.0.0", "1.1.0")
    rows = {r["ticket_id"]: r for r in delivery_rows()}
    assert rows["T-old"]["served_by_commit"] == tag_commit("1.0.0") and rows["T-old"]["served_by_tag"] == "v1.0.0"
    assert rows["T-new"]["served_by_commit"] == tag_commit("1.1.0") and rows["T-new"]["served_by_source"] == "repo-tag"
    dl = [e for e in L.Ledger(PID).entries() if e["stage"] == "deliver"]
    assert [(e["version"], e["commit"]) for e in dl] == [("1.0.0", tag_commit("1.0.0")), ("1.1.0", tag_commit("1.1.0"))]
    assert LC.check(PID) == []


async def test_a_ticket_delivered_during_the_switch_waits_and_is_served_by_the_new_version(factory, monkeypatch):
    a, state, m2 = factory
    state["delay"] = 0.5                                                # the change build takes a while
    await change(a, state, m2)
    await asyncio.sleep(0.05)
    assert a.store.get_product(PID)["serving"]["live"] == "1.0.0"        # still building
    r = await deliver(a, monkeypatch, "T-new")
    assert r["served_by_version"] == "1.1.0"
    assert delivery_rows()[-1]["served_by_commit"] == tag_commit("1.1.0")


async def test_slow_build_switches_to_builtin_then_to_the_tag_when_it_releases(factory, monkeypatch):
    a, state, m2 = factory
    monkeypatch.setattr(app_mod, "CHANGE_BUILD_S", 0.2)
    state["delay"] = 0.8
    await change(a, state, m2)
    assert (await settle(a, "c1"))["release"] == "1.1.0"
    slot = a.store.get_product(PID)["serving"]["slots"]["1.1.0"]
    assert slot["source"] == "builtin" and slot["commit"] is None and "within 0 s" in slot["reason"]
    r = await deliver(a, monkeypatch, "T-new")
    assert r["served_by_version"] == "1.1.0" and delivery_rows()[-1]["served_by_source"] == "builtin"
    assert delivery_rows()[-1]["served_by_commit"] is None               # never claims a commit that did not serve
    for _ in range(100):
        await asyncio.sleep(0.05)
        slot = a.store.get_product(PID)["serving"]["slots"]["1.1.0"]
        if slot["source"] == "repo-tag":
            break
    sv = a.store.get_product(PID)["serving"]
    assert slot["commit"] == tag_commit("1.1.0") and sv["previous"] == "1.0.0"
    assert (await deliver(a, monkeypatch, "T-old"))["served_by_version"] == "1.0.0"


async def test_change_not_understood_is_not_served_from_the_tag(factory):
    a, state, _ = factory
    m1 = state["mold"]
    v2_no_change = {**m1, "versions": {**m1["versions"], "1.1.0": {"inherits": "1.0.0", "fields": {}}}}
    await change(a, state, v2_no_change)
    await settle(a, "c1")
    slot = a.store.get_product(PID)["serving"]["slots"]["1.1.0"]
    assert slot["source"] == "builtin" and "change not understood" in slot["reason"]


async def test_a_tag_whose_engine_differs_from_the_serving_engine_is_refused(factory):
    repo = ProductRepo(PID)
    rules = repo.dir / "engine" / "rules.py"
    rules.write_text(rules.read_text() + "\n# drift\n")
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "drift"], cwd=repo.dir, check=True)
    subprocess.run(["git", "tag", "-f", "v1.0.0"], cwd=repo.dir, check=True, capture_output=True)
    with pytest.raises(deploy.LoadError, match="differs from the serving engine"):
        deploy.load_slot(PID, "1.0.0")
    pj = repo.dir / "policy" / "1.0.0.json"
    pj.write_text(json.dumps({**json.loads(pj.read_text()), "approval_limit_cents": -1}))
    rules.write_text(rules.read_text().replace("\n# drift\n", ""))
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "bad"], cwd=repo.dir, check=True)
    subprocess.run(["git", "tag", "-f", "v1.0.0"], cwd=repo.dir, check=True, capture_output=True)
    with pytest.raises(deploy.LoadError, match="non-negative"):
        deploy.load_slot(PID, "1.0.0")


async def test_ledger_check_catches_a_delivery_that_names_the_wrong_commit(factory, monkeypatch):
    a, state, m2 = factory
    await change(a, state, m2)
    await settle(a, "c1")
    await deliver(a, monkeypatch, "T-old")
    p = config.LEDGER / f"{PID}.jsonl"
    rows = [json.loads(l) for l in p.read_text().splitlines()]
    rows[-1]["commit"] = tag_commit("1.1.0")                        # v1.0.0 delivery claiming the v1.1.0 commit
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    L.write_totals(PID)
    assert any("not that version's release" in e for e in LC.check(PID))

"""Generic mold builder (step 4). Nothing in harness/mold.py is written for one shop: a model proposes fields from the
logged brief, policy pages and answers; code verifies every citation. Run 3 (Halden) is the fixture: replaying the
model's recorded answers (tests/fixtures/mold_run3_model/, recorded 17 Dec with scripts/build_mold.py --record) must
reproduce the hand-checked Halden values (tests/fixtures/halden_run3_expected.json)."""
import json, shutil, subprocess
from pathlib import Path

import pytest

from harness import config, mold as M
from harness.app import App
from harness.policy import POLICY_V1, POLICY_V2
from harness.store import Store

ROOT = Path(__file__).resolve().parent.parent
RUN3 = "01a27ed8-f4c2-753f-b3d9-7fac4b73a445"
CONV = ROOT / "conversations" / f"{RUN3}.jsonl"
BRIEF = ROOT / "docs" / f"brief_{RUN3}.json"
CO = ROOT / "docs" / f"change_order_{RUN3}.json"
FIX = ROOT / "tests" / "fixtures"
EXPECTED = json.loads((FIX / "halden_run3_expected.json").read_text())["versions"]


def replay(d: Path):
    n = {"i": 0}

    async def ask(_system, _user):
        n["i"] += 1
        rec = json.loads((d / f"model_{n['i']}.json").read_text())
        return rec["data"], rec["meta"]
    return ask


def fake_model(*answers):
    """Model stub: returns the given JSON answers in order, then {} (nothing proposed)."""
    it = iter(answers)

    async def ask(_system, user):
        ask.prompts.append(user)
        return next(it, {}), {"model": "fake", "usage": {}}
    ask.prompts = []
    return ask


@pytest.fixture
async def run3():
    return await M.build_mold("halden-01a27ed8", RUN3, CONV, BRIEF, CO, ask_model=replay(FIX / "mold_run3_model"))


def _sid(user: str, text_start: str) -> str:
    line = next(l for l in user.splitlines() if l.strip().startswith("S") and text_start in l)
    return line.split(":")[0].strip()


# ------------------------------------------------------------------------------------------- run 3 reproduction
async def test_run3_mold_passes_its_check(run3):
    assert M.check_mold(run3, ROOT) == []


async def test_run3_code_fields_reproduce_the_halden_values_and_citations(run3):
    got = run3["versions"]["1.0.0"]["fields"]
    for name in M.CODE_NAMES:
        if name in EXPECTED["1.0.0"] and name != "to_person_triggers":      # list wording checked below
            assert (got[name]["value"], got[name]["source"]) == \
                   (EXPECTED["1.0.0"][name]["value"], EXPECTED["1.0.0"][name]["source"]), name
    L = f"conversations/{RUN3}.jsonl"
    assert (got["approval_channel"]["value"], got["approval_channel"]["source"]) == ("refund-approvals", f"conversation:{L}#L17")
    assert (got["reply_signature"]["value"], got["reply_signature"]["source"]) == ("Halden Trail Support", f"conversation:{L}#L14")
    trig = " ".join(got["to_person_triggers"]["value"]).lower()
    assert all(w in trig for w in ("injury", "legal", "dispute", "3 returns"))
    assert got["holiday_window"]["source"] == "DEFAULT" and got["holiday_window"]["value"] is None


async def test_run3_change_order_version(run3):
    v2 = run3["versions"]["1.1.0"]
    assert {k: f["value"] for k, f in v2["fields"].items() if k != "holiday_window"} == {
        k: e["value"] for k, e in EXPECTED["1.1.0"].items() if k in M.CODE_NAMES and k != "holiday_window"}
    assert "November 15" in v2["fields"]["holiday_window"]["value"] and "December 31" in v2["fields"]["holiday_window"]["value"]
    assert "Everything else stays the same" in v2["inherits_reason"]


async def test_run3_mold_numbers_are_the_ones_the_code_runs(run3):
    assert M.policy_from_mold(run3, "1.0.0") == POLICY_V1
    assert M.policy_from_mold(run3, "1.1.0") == POLICY_V2


async def test_run3_nothing_is_silently_lost(run3):
    """Every line the hand-checked Halden mold drew on is cited by a generic field, or an open question names
    a sentence from it."""
    got = run3["versions"]["1.0.0"]["fields"]
    cited = {f["source"] for f in got.values()}
    quotes = [M._norm(f.get("quote", "")) for f in got.values()]
    open_text = " ".join(M._norm(q["question"]) for q in run3["open_questions"])
    rows = {r["_line"]: r["_text"] for r in M.load_conversation(CONV)}
    for name, e in EXPECTED["1.0.0"].items():
        if e["source"] == "DEFAULT" or e["source"] in cited:
            continue
        n = int(e["source"].rsplit("#L", 1)[1])
        sents = [M._norm(x) for x in M.sentences(rows[n])]
        assert any(any(q and (q in x or x in q) for q in quotes) or x in open_text for x in sents), (name, n)
    assert any("did not finish" in q["question"] for q in run3["open_questions"])   # run 3 hung in discovery


async def test_run3_defaults_are_marked_with_reasons(run3):
    got = run3["versions"]["1.0.0"]["fields"]
    for name in ("restocking_fee_cents", "retry_on_503", "duplicates", "idempotency_key", "money_unit",
                 "late_credit_bonus_pct", "holiday_full_refund_days"):
        assert got[name]["source"] == "DEFAULT" and len(got[name]["reason"]) > 20, name
    for f in got.values():
        assert f["reason"].strip()
        assert f["source"] == "DEFAULT" or f.get("quote")


# ------------------------------------------------------------------------------------------- the code decides
async def test_fabricated_quote_and_unsupported_number_are_rejected(tmp_path):
    conv = tmp_path / "c.jsonl"
    conv.write_text(json.dumps({"persona_id": "ann", "topic": "fees", "question": "Label fee?",
                                "answer": {"reply": "We charge a $5 label fee on every return."}}) + "\n")
    first = None

    async def ask(_s, user):
        nonlocal first
        sid = _sid(user, "We charge")
        if first is None:
            first = True
            return {"sentences": [{"s": sid, "fields": [
                {"name": "label_fee_cents", "value": 900, "quote": "a $5 label fee"},                   # wrong number
                {"name": "restocking_fee_cents", "value": 1000, "quote": "a $10 restocking fee"}]}]}, {}  # not said
        return {}, {}
    m = await M.build_mold("p", "r", conv, ask_model=ask)
    f = m["versions"]["1.0.0"]["fields"]
    assert f["label_fee_cents"]["source"] == "DEFAULT" and f["restocking_fee_cents"]["source"] == "DEFAULT"
    whys = {r["name"]: r["why"] for r in m["rejected_proposals"]}
    assert "not in the quote" in whys["label_fee_cents"] and "quote not on" in whys["restocking_fee_cents"]
    assert M.check_mold(m, tmp_path) == []


async def test_people_first_and_policy_sentence_cannot_be_waved_away(tmp_path):
    conv = tmp_path / "c.jsonl"
    rows = [{"persona_id": "policy", "topic": "policy:returns", "question": "policy_read(returns)",
             "answer": {"page": {"text": "Refunds above $100 wait for approval. Gift returns get store credit only."}}},
            {"persona_id": "tom", "topic": "approval", "question": "Approval limit?",
             "answer": {"reply": "Refunds above $100 wait for approval."}}]
    conv.write_text("".join(json.dumps(r) + "\n" for r in rows))

    async def ask(_s, user):
        if "Sentences:" not in user or "code fields have no value" in user:
            return {}, {}
        a, g = _sid(user, "Refunds above"), _sid(user, "Gift returns")
        return {"sentences": [{"s": a, "fields": [{"name": "approval_limit_cents", "value": 10000,
                                                   "quote": "Refunds above $100 wait for approval"}]},
                              {"s": g, "not_rule": True, "fields": []}]}, {}
    m = await M.build_mold("p", "r", conv, ask_model=ask)
    f = m["versions"]["1.0.0"]["fields"]["approval_limit_cents"]
    assert f["value"] == 10000 and f["source"].endswith("#L2")        # cited to Tom (L2), not the page (L1)
    assert "tom" in f["reason"] and "policy page says the same" in f["reason"]
    assert any("cannot be 'not a rule'" in r["why"] for r in m["rejected_proposals"])
    assert any("Gift returns get store credit only" in q["question"] for q in m["open_questions"])


async def test_model_failure_gives_all_defaults_and_an_open_question(tmp_path):
    async def broken(_s, _u):
        raise RuntimeError("all models failed")
    m = await M.build_mold("p", "r", CONV, ask_model=broken)
    f = m["versions"]["1.0.0"]["fields"]
    assert all(f[n]["source"] == "DEFAULT" for n in M.CODE_NAMES)
    assert f["approval_limit_cents"]["value"] == 0             # safe: every refund waits for approval
    assert any("extraction failed" in q["question"] for q in m["open_questions"])


async def test_check_catches_a_bad_citation(run3):
    f = run3["versions"]["1.0.0"]["fields"]["label_fee_cents"]
    f["source"] = f["source"].replace("#L19", "#L5")            # line 5 is R4, not the label fee
    assert any("quote not found" in e for e in M.check_mold(run3, ROOT))
    f["source"] = "ivy said so"
    assert any("bad source" in e for e in M.check_mold(run3, ROOT))


async def test_yaml_is_valid_and_round_trips(run3, tmp_path):
    p = M.write_mold(run3, tmp_path)
    sysp = shutil.which("python3", path="/usr/bin")
    if not sysp or subprocess.run([sysp, "-c", "import yaml"], capture_output=True).returncode:
        pytest.skip("no YAML parser available")
    out = subprocess.run([sysp, "-c", "import json,sys,yaml; print(json.dumps(yaml.safe_load(open(sys.argv[1]))))",
                          str(p)], capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == json.loads(json.dumps(run3))


async def test_build_path_writes_the_mold_for_any_shop(tmp_path):
    shutil.copy(CONV, config.CONVERSATIONS / f"{RUN3}.jsonl")
    shutil.copy(BRIEF, config.DOCS / f"brief_{RUN3}.json")
    app = App(Store(str(tmp_path / "s.db")))
    app.store.put_product("any-shop-1", {"product_id": "any-shop-1", "run_id": RUN3, "shop": "some-new-shop"})
    path = await app._write_mold("any-shop-1", ask_model=replay(FIX / "mold_run3_model"))
    assert path and path.exists() and 'source: "DEFAULT"' in path.read_text()
    app.store.put_product("no-conv", {"product_id": "no-conv", "run_id": "missing"})
    assert await app._write_mold("no-conv") is None          # logged, not raised


async def test_unknown_shop_field_names_come_from_its_own_sources(tmp_path):
    """A shop unlike Halden: its rules become fields named after what ITS brief, policy page and people say; nothing
    from a Halden list is needed, every citation is checked, and the code fields it never mentions are DEFAULT."""
    brief = tmp_path / "brief.json"
    brief.write_text(json.dumps({"scenario": {"instruction_md":
        "Crumb and Co bakes custom cakes. Customers may cancel a custom cake up to 48 hours before pickup."}}))
    conv = tmp_path / "c.jsonl"
    conv.write_text("\n".join(json.dumps(r) for r in [
        {"persona_id": "policy", "topic": "policy:deposits", "question": "",
         "answer": {"page": {"text": "D1 Deposits: a 25% deposit is taken on every custom cake order."}}},
        {"persona_id": "mo", "topic": "late pickups", "question": "What if a cake is not picked up?",
         "answer": {"reply": "Cakes not picked up within 2 days are donated."}}]) + "\n")

    async def ask(_s, user):
        ask.n += 1
        if ask.n > 1:
            return {}, {"model": "fake"}
        S = lambda start: _sid(user, start)  # noqa: E731
        return {"sentences": [
            {"s": S("Crumb and Co bakes"), "not_rule": True, "fields": []},
            {"s": S("Customers may cancel"), "fields": [
                {"name": "cancel_notice_hours", "value": 48, "quote": "up to 48 hours before pickup"}]},
            {"s": S("D1 Deposits"), "fields": [
                {"name": "deposit_pct", "rule": "D1", "value": 25, "quote": "a 25% deposit is taken on every custom cake order"},
                {"name": "deposit_refundable", "value": False, "quote": "deposits are never refunded"}]},   # not said
            {"s": S("Cakes not picked up"), "fields": [
                {"name": "unpicked_cake_days", "value": 2, "quote": "not picked up within 2 days"},
                {"name": "unpicked_cake_action", "value": "donated", "quote": "are donated"}]}],
            "unanswered": [{"name": "refund_after_cancel", "asked_lines": [], "note": "nobody said"}]}, {"model": "fake"}
    ask.n = 0
    m = await M.build_mold("crumb-1", "r1", conv, brief, ask_model=ask)
    f = m["versions"]["1.0.0"]["fields"]
    shop_names = {"cancel_notice_hours", "deposit_pct", "unpicked_cake_days", "unpicked_cake_action"}
    assert shop_names <= set(f) and not shop_names & (set(M.CODE_NAMES) | set(M.VOCABULARY))
    assert f["cancel_notice_hours"]["value"] == 48 and f["cancel_notice_hours"]["source"].startswith("brief:")
    assert f["deposit_pct"]["source"].startswith("policy:deposits@") and f["deposit_pct"]["rule"] == "D1"
    assert f["unpicked_cake_action"]["value"] == "donated" and f["unpicked_cake_days"]["source"].endswith("#L2")
    assert "mo" in f["unpicked_cake_days"]["reason"]
    assert "deposit_refundable" not in f or f["deposit_refundable"]["source"] == "DEFAULT"      # fabricated quote
    assert any(r["name"] == "deposit_refundable" for r in m["rejected_proposals"])
    assert all(f[n]["source"] == "DEFAULT" and f[n]["reason"] for n in M.CODE_NAMES)          # never mentioned
    assert M.check_mold(m, tmp_path) == []


async def test_a_change_order_keeps_the_built_1_0_0_and_only_extracts_the_change(run3):
    """Both Larkspur runs: the change-order rebuild re-extracted 1.0.0 (full_refund_days 7 -> 30), so the committed
    policy/1.0.0.json no longer matched and v1.1.0 failed its product test. Now 1.0.0 is kept as built."""
    frozen = json.loads(json.dumps(run3))
    frozen["versions"] = {"1.0.0": frozen["versions"]["1.0.0"]}
    frozen["versions"]["1.0.0"]["fields"]["full_refund_days"]["value"] = 7      # what was built and committed
    calls = []

    async def ask(system, user):
        calls.append(user)
        return {}, {"model": "fake", "usage": {}}
    m = await M.build_mold("halden-01a27ed8", RUN3, CONV, BRIEF, CO, ask_model=ask, frozen=frozen)
    assert m["versions"]["1.0.0"]["fields"] == frozen["versions"]["1.0.0"]["fields"]
    assert M.fields_of(m, "1.1.0")["full_refund_days"]["value"] == 7
    assert calls and all("CHANGE ORDER" in u or "C1" in u for u in calls)      # only the change order is asked about
    # no change order: a rebuild extracts 1.0.0 again (frozen is only for change orders)
    m2 = await M.build_mold("halden-01a27ed8", RUN3, CONV, BRIEF, None, ask_model=replay(FIX / "mold_run3_model"),
                            frozen=frozen)
    assert m2["versions"]["1.0.0"]["fields"]["full_refund_days"]["value"] == run3["versions"]["1.0.0"]["fields"]["full_refund_days"]["value"]

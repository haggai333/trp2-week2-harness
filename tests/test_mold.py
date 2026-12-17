"""Mold (step 4): built from run 3's logged conversation and change order; every default marked, every decision
has a reason, every cited line exists and holds the quote, and the mold's numbers are the ones the code runs."""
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
CO = ROOT / "docs" / f"change_order_{RUN3}.json"


@pytest.fixture
def run3():
    return M.build_mold("halden-trail", "halden-01a27ed8", RUN3, CONV, CO, ROOT / "docs" / f"order_{RUN3}.json")


def test_run3_mold_passes_its_check(run3):
    assert M.check_mold(run3, ROOT) == []


def test_every_field_has_value_source_reason_and_defaults_are_marked(run3):
    for ver in run3["versions"]:
        for name, f in run3["versions"][ver]["fields"].items():
            assert set(f) >= {"value", "source", "reason"}, name
            assert M.SOURCE_RE.match(f["source"]), (name, f["source"])
            assert f["reason"].strip(), name
    v1 = run3["versions"]["1.0.0"]["fields"]
    # nobody stated these in run 3: they must say DEFAULT, not pretend to come from the conversation
    for name in ("partial_defect", "restocking_fee_cents", "retry_on_503", "duplicates", "idempotency_key",
                 "money_unit", "late_credit_bonus_pct", "holiday_full_refund_days"):
        assert v1[name]["source"] == "DEFAULT", name
    assert "never asked" in v1["retry_on_503"]["reason"] or "asked on" in v1["retry_on_503"]["reason"]


def test_people_win_and_policy_page_only_is_labelled(run3):
    v1 = run3["versions"]["1.0.0"]["fields"]
    assert v1["approval_limit_cents"] == {**v1["approval_limit_cents"], "value": 25000,
                                          "source": f"conversation:conversations/{RUN3}.jsonl#L17"}
    assert "tomas" in v1["approval_limit_cents"]["reason"]
    # R11 was asked (L12) but Ivy answered about something else: only the written page states the 3-returns rule
    assert v1["returns_limit_90d"]["source"] == f"policy:returns@conversations/{RUN3}.jsonl#L1"
    assert "L12 (ivy)" in v1["returns_limit_90d"]["reason"]


def test_change_order_version_and_unfinished_discovery(run3):
    v2 = run3["versions"]["1.1.0"]
    assert v2["inherits"] == "1.0.0" and "Everything else stays the same" in v2["inherits_reason"]
    assert {k: f["value"] for k, f in v2["fields"].items()} == {
        "holiday_full_refund_days": 45, "holiday_window": "November 15 to December 31", "late_credit_bonus_pct": 10,
        "late_credit_bonus_after_label_fee": True, "approval_limit_cents": 15000}
    assert any("did not finish" in q["question"] for q in run3["open_questions"])   # run 3 hung in discovery


def test_mold_numbers_are_the_ones_the_code_runs(run3):
    assert M.policy_from_mold(run3, "1.0.0") == POLICY_V1
    assert M.policy_from_mold(run3, "1.1.0") == POLICY_V2


def test_check_catches_a_bad_citation(run3):
    f = run3["versions"]["1.0.0"]["fields"]["label_fee_cents"]
    f["source"] = f["source"].replace("#L19", "#L5")          # line 5 is R4, not the label fee
    assert any("quote not found" in e for e in M.check_mold(run3, ROOT))
    f["source"] = "ivy said so"
    assert any("bad source" in e for e in M.check_mold(run3, ROOT))


def test_yaml_is_valid_and_round_trips(run3, tmp_path):
    p = M.write_mold(run3, tmp_path)
    sysp = shutil.which("python3", path="/usr/bin")
    if not sysp or subprocess.run([sysp, "-c", "import yaml"], capture_output=True).returncode:
        pytest.skip("no YAML parser available")
    out = subprocess.run([sysp, "-c", "import json,sys,yaml; print(json.dumps(yaml.safe_load(open(sys.argv[1]))))",
                          str(p)], capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == json.loads(json.dumps(run3))


def test_build_path_writes_the_mold_and_never_fails_on_a_shop_without_spec(tmp_path):
    shutil.copy(CONV, config.CONVERSATIONS / f"{RUN3}.jsonl")
    app = App(Store(str(tmp_path / "s.db")))
    app.store.put_product("halden-01a27ed8", {"product_id": "halden-01a27ed8", "run_id": RUN3, "shop": "halden-trail"})
    path = app._write_mold("halden-01a27ed8")
    assert path and path.exists() and "source: \"DEFAULT\"" in path.read_text()
    app.store.put_product("larkspur-x", {"product_id": "larkspur-x", "run_id": RUN3, "shop": "larkspur-pantry"})
    assert app._write_mold("larkspur-x") is None             # logged, not raised

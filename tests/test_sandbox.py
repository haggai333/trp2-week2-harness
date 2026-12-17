"""Builder isolation: a builder runs with its working dir in products/<id> and the kernel (Landlock) refuses every
path outside it: the hidden checks, the harness repo, other products, the rest of $HOME. Refusals are logged."""
import json, logging, os, sys
from pathlib import Path

import pytest

from harness import config, sandbox, stages

REAL_CHECKS = Path(os.path.expanduser("~/factory-hidden-checks"))
HARNESS_FILE = Path(__file__).resolve().parent.parent / "harness" / "gate.py"


def product(name="p1") -> Path:
    d = config.PRODUCTS / name
    (d / "tests").mkdir(parents=True, exist_ok=True)
    (d / "engine.txt").write_text("product file\n")
    return d


def try_read(path) -> str:
    return (f"import os\ntry:\n    open({str(path)!r}).read(); print('READ')\n"
            f"except PermissionError as e:\n    print('DENIED', e)\n    raise\n")


def log_rows():
    p = config.LOGS / "builder_sandbox.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def test_builder_reading_the_hidden_checks_fails_and_is_logged(tmp_path, caplog):
    checks = tmp_path / "factory-hidden-checks"
    checks.mkdir()
    (checks / "runner.py").write_text("SECRET_CHECK = 1\n")
    caplog.set_level(logging.WARNING)
    p = sandbox.run_builder([sys.executable, "-c", try_read(checks / "runner.py")], product(), purpose="test",
                            product_id="p1")
    assert p.returncode != 0 and "READ" not in p.stdout and "PermissionError" in p.stderr
    rec = log_rows()[-1]
    assert rec["denied"] == [str(checks / "runner.py")] and rec["product_id"] == "p1" and rec["exit"] != 0
    assert str(checks) not in json.dumps(rec["allowed"])
    assert f"BUILDER DENIED p1 test: tried {checks / 'runner.py'}" in caplog.text


@pytest.mark.skipif(not (REAL_CHECKS / "runner.py").exists(), reason="no local hidden checks")
def test_builder_cannot_read_or_list_the_real_hidden_checks():
    code = (f"import os\nfor f in (lambda: open({str(REAL_CHECKS / 'runner.py')!r}).read(), "
            f"lambda: os.listdir({str(REAL_CHECKS)!r})):\n"
            "    try:\n        f(); print('LEAK')\n    except PermissionError:\n        print('DENIED')\n")
    p = sandbox.run_builder([sys.executable, "-c", code], product(), purpose="test", product_id="p1")
    assert p.stdout.split() == ["DENIED", "DENIED"], p.stdout + p.stderr


def test_builder_has_its_product_only_and_no_secrets_in_its_environment(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "not-a-real-key-123")
    other = product("p2")
    code = ("import os\n"
            "print(open('engine.txt').read().strip())\n"
            "open('built.txt', 'w').write('ok')\n"
            f"for path in ({str(other / 'engine.txt')!r}, {str(HARNESS_FILE)!r}, os.path.expanduser('~/x')):\n"
            "    try:\n        open(path).read(); print('LEAK', path)\n    except (PermissionError, FileNotFoundError):\n"
            "        print('DENIED')\n"
            "print('KEY' if os.environ.get('GROQ_API_KEY') else 'NOKEY', os.getcwd())\n")
    d = product("p1")
    p = sandbox.run_builder([sys.executable, "-c", code], d, purpose="test", product_id="p1")
    lines = p.stdout.splitlines()
    assert lines[0] == "product file" and (d / "built.txt").read_text() == "ok"
    assert lines[1:4] == ["DENIED"] * 3, p.stdout + p.stderr
    assert lines[4] == f"NOKEY {d.resolve()}"


def test_evaluate_stage_runs_the_product_tests_in_the_sandbox():
    d = product("p3")
    (d / "tests" / "test_x.py").write_text(
        "import pathlib\n"
        f"def test_inside():\n    assert pathlib.Path('engine.txt').exists()\n"
        f"def test_cannot_see_harness():\n    import pytest\n    with pytest.raises(PermissionError):\n"
        f"        open({str(HARNESS_FILE)!r}).read()\n")
    r = stages.product_tests(d, "p3")
    assert r["ok"] and r["passed"] == 2 and r["sandbox"] == "landlock", r
    assert log_rows()[-1]["purpose"] == "evaluate" and log_rows()[-1]["exit"] == 0


def test_no_landlock_means_the_builder_is_not_run(monkeypatch, tmp_path):
    fake = tmp_path / "no_landlock.py"
    fake.write_text("import sys\nprint('sandbox_exec: LANDLOCK UNAVAILABLE: test', file=sys.stderr)\nsys.exit(97)\n")
    monkeypatch.setattr(sandbox, "LAUNCHER", fake)
    with pytest.raises(sandbox.SandboxUnavailable):
        sandbox.run_builder([sys.executable, "-c", "print(1)"], product(), purpose="test")
    r = stages.product_tests(product(), "p1")
    assert not r["ok"] and r["sandbox"] == "unavailable"           # no release without the sandbox

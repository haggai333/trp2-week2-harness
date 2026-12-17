"""Run builder commands confined to their product repo (builder isolation).

Every command the factory runs on a product's behalf (today: the evaluate stage's product tests) goes through
run_builder(). It runs harness/sandbox_exec.py, which turns on Landlock for the child before exec:
  read + write: products/<id>/ (cwd) and a fresh private temp dir (TMPDIR, HOME)
  read + exec : the system (/usr, /lib*, /bin, /etc, /dev, /proc) and the Python install (venv + base)
  everything else is refused by the kernel: ~/factory-hidden-checks, the harness repo and .env, other products,
  the rest of $HOME. The environment is rebuilt from scratch, so no API key or token reaches a builder.
If Landlock is unavailable the builder is NOT run (fail closed): its stage fails and nothing is released.
Each run is logged to logs/builder_sandbox.jsonl; a refused access ("Permission denied: '<path>'") is logged as
BUILDER DENIED with the path.
"""
from __future__ import annotations

import json, logging, os, re, shutil, subprocess, sys, tempfile, time
from pathlib import Path

from . import config

log = logging.getLogger("sandbox")
LAUNCHER = Path(__file__).resolve().parent / "sandbox_exec.py"
SYSTEM_RO = ["/usr", "/lib", "/lib32", "/lib64", "/bin", "/sbin", "/etc", "/dev", "/proc"]
UNAVAILABLE = 97
DENIED = re.compile(r"(?:Permission denied|PermissionError)[^'\"\n]*['\"]([^'\"\n]+)['\"]")


class SandboxUnavailable(RuntimeError):
    pass


def python_paths() -> list[str]:
    return sorted({str(Path(p).resolve()) for p in (sys.prefix, sys.base_prefix, sys.exec_prefix)} |
                  {sys.prefix, str(Path(sys.executable).parent)})


def allowed(product_dir: Path, tmp: Path) -> dict:
    return {"ro": SYSTEM_RO + python_paths(), "rw": [str(Path(product_dir).resolve()), str(tmp), "/dev/null"]}


def run_builder(cmd: list[str], product_dir: Path, *, purpose: str, product_id: str = "", timeout: float = 300,
                ) -> subprocess.CompletedProcess:
    """Run cmd in products/<id> under Landlock. '{TMP}' in an argument is replaced by the private temp dir, which
    also holds an empty pytest.ini (so pytest never climbs into the harness repo for its config)."""
    product_dir = Path(product_dir).resolve()
    tmp = Path(tempfile.mkdtemp(prefix="builder-"))
    (tmp / "pytest.ini").write_text("[pytest]\n")
    try:
        a = allowed(product_dir, tmp)
        args = [sys.executable, str(LAUNCHER)]
        for p in a["ro"]:
            args += ["--ro", p]
        for p in a["rw"]:
            args += ["--rw", p]
        cmd = [c.replace("{TMP}", str(tmp)) for c in cmd]
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(tmp), "TMPDIR": str(tmp), "LANG": "C.UTF-8",
               "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"}
        t0 = time.time()
        p = subprocess.run(args + ["--"] + cmd, cwd=product_dir, env=env, capture_output=True, text=True,
                           timeout=timeout)
        out = (p.stdout or "") + (p.stderr or "")
        denied = sorted(set(DENIED.findall(out)))
        rec = {"t": round(time.time(), 3), "product_id": product_id, "purpose": purpose, "cmd": cmd,
               "cwd": str(product_dir), "allowed": a, "exit": p.returncode, "denied": denied,
               "elapsed_s": round(time.time() - t0, 2)}
        config.LOGS.mkdir(parents=True, exist_ok=True)
        with open(config.LOGS / "builder_sandbox.jsonl", "a") as f:
            f.write(json.dumps(rec) + "\n")
        if p.returncode == UNAVAILABLE and "LANDLOCK UNAVAILABLE" in (p.stderr or ""):
            log.error("BUILDER SANDBOX UNAVAILABLE (%s %s): builder not run: %s", product_id, purpose,
                      p.stderr.strip()[:200])
            raise SandboxUnavailable(p.stderr.strip()[:300])
        for path in denied:
            log.warning("BUILDER DENIED %s %s: tried %s (outside products/%s)", product_id, purpose, path, product_id)
        return p
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

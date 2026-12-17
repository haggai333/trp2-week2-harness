"""Build a product's mold offline from logged files, with the generic builder (harness/mold.py).

  .venv/bin/python scripts/build_mold.py <run_id> [--product ID] [--record DIR | --replay DIR]

Reads docs/brief_<run>.json, conversations/<run>.jsonl, docs/order_<run>.json, docs/change_order_<run>.json,
asks the model (Groq, then Gemini), writes molds/<product>/mold.yaml and prints the check.
--record DIR saves each model answer (data + model/usage/time) to DIR/model_<n>.json; --replay DIR uses them
instead of calling a model (the tests replay run 3's recorded answers). Exit 1 if the check fails.
"""
from __future__ import annotations

import argparse, asyncio, json, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from harness import config, mold as M  # noqa: E402


def recorder(d: Path):
    from harness.llm import json_chat
    d.mkdir(parents=True, exist_ok=True)
    n = {"i": 0}

    async def ask(system, user):
        data, meta = await json_chat(system, user)
        n["i"] += 1
        (d / f"model_{n['i']}.json").write_text(json.dumps({"meta": meta, "data": data}, indent=1, ensure_ascii=False))
        return data, meta
    return ask


def replayer(d: Path):
    n = {"i": 0}

    async def ask(_system, _user):
        n["i"] += 1
        rec = json.loads((d / f"model_{n['i']}.json").read_text())
        return rec["data"], {**rec["meta"], "replayed_from": str(d / f"model_{n['i']}.json")}
    return ask


def paths(run_id: str):
    D = config.DOCS
    opt = lambda p: p if p.exists() else None   # noqa: E731
    return (config.CONVERSATIONS / f"{run_id}.jsonl", opt(D / f"brief_{run_id}.json"),
            opt(D / f"change_order_{run_id}.json"), opt(D / f"order_{run_id}.json"))


async def amain(a) -> int:
    pid = a.product or f"halden-{a.run_id[:8]}"
    conv, brief, co, od = paths(a.run_id)
    ask = recorder(Path(a.record)) if a.record else replayer(Path(a.replay)) if a.replay else None
    m = await M.build_mold(pid, a.run_id, conv, brief, co, od, ask_model=ask)
    errs = M.check_mold(m)
    path = M.write_mold(m, config.MOLDS / pid)
    v1 = m["versions"]["1.0.0"]["fields"]
    defaults = [k for k, f in v1.items() if f["source"] == "DEFAULT"]
    print(f"wrote {path.relative_to(config.ROOT)}: versions {list(m['versions'])}; 1.0.0 has {len(v1)} fields, "
          f"{len(defaults)} DEFAULT: {', '.join(defaults)}")
    if "1.1.0" in m["versions"]:
        print("1.1.0 changes:", {k: f["value"] for k, f in m["versions"]["1.1.0"]["fields"].items()})
    print(f"rejected proposals: {len(m['rejected_proposals'])}; open questions: {len(m['open_questions'])}")
    for r in m["rejected_proposals"]:
        print("  rejected:", r["name"], r["why"])
    print("check: " + ("OK" if not errs else "FAILED\n  " + "\n  ".join(errs)))
    return 0 if not errs else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("run_id")
    ap.add_argument("--product")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--record")
    g.add_argument("--replay")
    return asyncio.run(amain(ap.parse_args()))


if __name__ == "__main__":
    sys.exit(main())

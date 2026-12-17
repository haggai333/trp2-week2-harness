"""Step 8: cost + routing records and RESULTS.md generated from the ledger."""
import importlib.util, json, tempfile
from pathlib import Path

import httpx

from harness import config, intent as I, ledger as L, results, routing
from harness.app import App
from harness.store import Store

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("ledger_check", ROOT / "scripts" / "ledger_check.py")
LC = importlib.util.module_from_spec(spec)
spec.loader.exec_module(LC)


def prices(verified: bool, free: bool = False):
    (config.LEDGER / "prices.json").write_text(json.dumps({"models": {
        "groq/m": {"in_per_mtok": 1.0, "out_per_mtok": 2.0, "verified": verified, "source": "https://example/p"}},
        "billing": {"groq": {"tier": "free", "billed_usd": 0}} if free else {}}))


def test_unverified_prices_are_never_used():
    prices(False)
    assert L.list_price_usd("groq/m", 1_000_000, 1_000_000) is None
    prices(True)
    assert L.list_price_usd("groq/m", 1_000_000, 1_000_000) == 3.0
    assert L.billed_usd("groq/m", 3.0) == 3.0                     # no free tier recorded: billed = list price
    assert L.list_price_usd("none", 5, 5) == 0.0


def test_free_tier_bills_zero_but_the_list_price_is_still_recorded():
    prices(True, free=True)
    rec = routing.record_call("intent", "groq/m", True, 1.0, 1_000_000, 0)
    assert (rec["list_price_usd"], rec["billed_usd"]) == (1.0, 0.0)
    e = L.Ledger("p9").add(run_id="r", version="1.0.0", stage="analyse", model="groq/m", tokens_in=2_000_000)
    assert (e["list_price_usd"], e["billed_usd"]) == (2.0, 0.0)
    L.write_totals("p9")
    assert LC.check("p9") == []
    text = results.render()
    assert "list price $2.000000, billed $0.000000" in text and "https://example/p" in text
    rows = [json.loads(l) for l in (config.LEDGER / "p9.jsonl").read_text().splitlines()]
    rows[0]["billed_usd"] = 2.0                                   # claims we were billed on a free tier
    (config.LEDGER / "p9.jsonl").write_text(json.dumps(rows[0]) + "\n")
    L.write_totals("p9")
    assert any("tier" in x for x in LC.check("p9"))


def test_delivery_entry_sums_its_model_calls_and_time():
    prices(True)
    app = App(Store(tempfile.mktemp(suffix=".db")))
    calls = routing.begin()
    routing.record_call("intent", "groq/m", False, 8.0, error="TimeoutError")
    routing.record_call("intent", "groq/m", True, 1.5, 1000, 500)
    product = {"run_id": "r1", "change": {"order_id": "chg-1"}}
    app._ledger_delivery("p1", product, "1.1.0", "q1", "ticket.created", "handled", calls, 9.7, "TK-1")
    e = L.Ledger("p1").entries()[-1]
    assert (e["stage"], e["version"], e["change"], e["model"]) == ("deliver", "1.1.0", "chg-1", "groq/m")
    assert (e["tokens_in"], e["tokens_out"], e["model_calls"], e["model_errors"]) == (1000, 500, 2, 1)
    assert e["list_price_usd"] == round(1000 * 1 / 1e6 + 500 * 2 / 1e6, 8) and e["time_s"] == 9.7
    assert e["billed_usd"] == e["list_price_usd"]                 # no free tier in this test's prices
    assert LC.check("p1") == []


async def test_intent_call_and_429_are_recorded(monkeypatch):
    monkeypatch.setattr(config, "GROQ_API_KEY", "k")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")
    I.cooldown_until.clear()
    routing._away.clear()
    body = {"choices": [{"message": {"content": json.dumps({"reason": "changed_mind"})}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30}}
    responses = [httpx.Response(429, headers={"retry-after": "30"}, request=httpx.Request("POST", "https://x")),
                 httpx.Response(200, json=body, request=httpx.Request("POST", "https://x"))]

    async def fake_post(name, url, headers, b):
        r = responses.pop(0)
        if r.status_code == 429:
            I.note_429(name, r)
        r.raise_for_status()
        return r
    monkeypatch.setattr(I, "_post", fake_post)
    d, src = await I.read_intent("I changed my mind")           # 429 -> keyword reader, Groq on cooldown
    assert src == "keywords"
    ch = [json.loads(l) for l in (config.LEDGER / "routing.jsonl").read_text().splitlines()]
    assert ch[-1]["from"] == "groq" and "429" in ch[-1]["reason"]
    I.cooldown_until["groq"] = 0                               # reset time passes
    d, src = await I.read_intent("I changed my mind")
    assert src == "groq"
    ch = [json.loads(l) for l in (config.LEDGER / "routing.jsonl").read_text().splitlines()]
    assert ch[-1]["to"] == "groq" and "cooldown over" in ch[-1]["reason"]
    calls = [json.loads(l) for l in (config.LEDGER / "model_calls.jsonl").read_text().splitlines()]
    assert [c["ok"] for c in calls] == [False, True] and calls[-1]["tokens_in"] == 120


def test_results_measure_each_routing_change_and_check_catches_edits():
    prices(True)
    L.Ledger("p2").add(run_id="r", version="1.0.0", stage="plan", note="x")
    for i in range(3):
        routing.record_call("intent", "groq/m", i != 0, 10.0, 100, 10)   # before: 1 error of 3, 10 s
    routing.record_change("groq", "gemini", "429 from groq")
    for _ in range(2):
        routing.record_call("intent", "gemini/x", True, 2.0, 100, 10)    # after: no errors, 2 s
    text = results.render()
    assert "| groq | gemini | 429 from groq | 3 calls, errors 1/3, mean 10.00 s" in text
    assert "2 calls, errors 0/2, mean 2.00 s, list price unknown" in text      # gemini/x has no verified price
    results.write_results()
    assert LC.check_results() == []
    config.RESULTS_MD.write_text(config.RESULTS_MD.read_text().replace("errors 1/3", "errors 0/3"))
    assert LC.check_results()                                   # a hand-edited figure is caught

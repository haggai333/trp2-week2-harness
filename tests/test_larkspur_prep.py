"""Larkspur Pantry preparation (18 Dec): Europe/Dublin cutoffs from config, the 60-question cap, the live copy locked
during the build (practice copy + practice_reset), and the per-run model budget (cap and 429 switches)."""
import json, tempfile

import httpx
import pytest

from harness import budget, config, discovery_generic as D, generic_desk as G, intent, llm, ledger, practice, routing, shops
from harness.mcpconn import ToolError
from harness.store import Store
from fake_larkspur import BRIEF, FakeLarkspur, larkspur_mold

RUN = "run-lark"
SHOP = "larkspur-pantry"


def dublin_mold():
    m = larkspur_mold()
    m["shop"] = SHOP
    return m


async def skip(w, now, run=RUN):
    return await G.handle_ticket_generic(
        w, Store(tempfile.mktemp(suffix=".db")), ticket_id="T-skip", product={"product_id": "lp", "shop": SHOP},
        version="1.0.0", run_id=run, virtual_now=now, mold=dublin_mold(),
        plan_fn=lambda *_: _plan())


async def _plan():
    return {"actions": [{"type": "subscription_skip", "rule": "S1", "reason": "away", "subscription_id": "S1",
                         "week": "2026-W52"}], "reply": "Skipped (S1).", "status": "solved"}


# ---------------------------------------------------------------------------------------------- Europe/Dublin
def test_larkspur_config_is_dublin_and_generic():
    assert shops.timezone_name(SHOP) == "Europe/Dublin" and shops.max_questions(SHOP) == 60
    eng = json.loads((config.ROOT / "config" / "engines.json").read_text())
    assert eng["by_scenario"][SHOP] == "generic"
    ctx = G.mold_context(dublin_mold(), "1.0.0")        # the fixture mold says America/Chicago: config wins
    assert str(ctx["tz"]) == "Europe/Dublin"


@pytest.mark.parametrize("now,ok", [
    ("2026-12-20T17:59:00Z", True),     # 17:59 Dublin (UTC+0 in December; 20:59 EAT): one minute before the cutoff
    ("2026-12-20T18:01:00Z", False),    # 18:01 Dublin: one minute after
])
async def test_dublin_cutoff_winter_just_before_and_just_after(now, ok):
    w = FakeLarkspur()                  # cutoff for 2026-W52: "2026-12-20T18:00:00" (naive = shop time)
    r = await skip(w, now)
    assert (len(w.called("subscription_skip")) == 1) is ok, r
    assert (r["ticket_status"] == "solved") is ok
    if not ok:
        assert any("past the cutoff" in p for p in r["plan_problems"])


@pytest.mark.parametrize("now,ok", [
    ("2027-06-20T16:59:00Z", True),     # 17:59 Irish Summer Time (UTC+1)
    ("2027-06-20T17:30:00Z", False),    # 18:30 Dublin: after (a UTC reading, 17:30 < 18:00, would wrongly allow it)
])
async def test_dublin_cutoff_summer_time_is_not_utc(now, ok):
    w = FakeLarkspur()
    w.cutoffs = {"cutoffs": [{"week": "2026-W52", "cutoff": "2027-06-20T18:00:00"}]}
    r = await skip(w, now)
    assert (len(w.called("subscription_skip")) == 1) is ok, r


def test_mold_takes_the_configured_zone_and_records_what_people_said():
    from harness.mold import apply_shop_config
    fields = {"shop_timezone": {"rule": "", "value": "Irish time", "source": "conversation:c.jsonl#L4",
                                "quote": "we work on Irish time"}}
    oq = []
    apply_shop_config(fields, SHOP, oq)
    f = fields["shop_timezone"]
    assert f["value"] == "Europe/Dublin" and f["source"] == "DEFAULT" and "config/shops.json" in f["reason"]
    assert "Irish time" in f["reason"] and oq and oq[0]["field"] == "shop_timezone"


def test_packing_report_due_monday_0900_dublin():
    from harness.packing import due_at
    d = due_at("2027-W26", "Europe/Dublin")          # Monday 28 Jun 2027, Irish Summer Time
    assert d.isoformat() == "2027-06-28T09:00:00+01:00"
    assert due_at("2026-W53", None) is None


# ------------------------------------------------------------------------------------------ question counter
async def test_discovery_stops_at_60_questions_even_when_more_are_planned():
    w = FakeLarkspur()
    w.max_questions = 60
    brief = json.loads(json.dumps(BRIEF))
    for p in brief["personas"]:
        p["suggested_questions"] = [f"Question {i} about {p['id']}?" for i in range(40)]
    res = await D.run_generic_discovery(w, RUN, "order-1", brief, deadline_s=60, max_questions=200)
    assert len(w.called("ask_person")) == 60 == w.questions_asked
    assert res["asked"] <= 60


async def test_world_refuses_the_61st_question():
    w = FakeLarkspur()
    w.max_questions = 60
    for i in range(60):
        await w.call("ask_person", {"person": "maya", "question": f"q{i}?"}, kind="factory")
    with pytest.raises(ToolError) as e:
        await w.call("ask_person", {"person": "maya", "question": "one more?"}, kind="factory")
    assert "question_limit" in str(e.value.payload) and len(w.called("ask_person")) == 60


# ---------------------------------------------------------------------------- practice copy and live copy
async def test_live_copy_locked_during_build_practice_smoke_then_reset():
    w = FakeLarkspur()
    w.live_locked = True
    with pytest.raises(ToolError) as e:
        await w.call("get_ticket", {"ticket_id": "T-skip"})              # kind="app": the live copy
    assert "live_locked" in str(e.value.payload)
    from zoneinfo import ZoneInfo
    rec = await practice.smoke(w, RUN, ZoneInfo("Europe/Dublin"))
    assert rec["reset"] is True and w.calls[-1][0] == "practice_reset"
    assert rec["cutoffs_parsed"]["2026-W52"] == "2026-12-20T18:00:00+00:00"
    assert rec["schemas"]["refund"]["missing_required"] == []
    assert (config.DOCS / f"practice_smoke_{RUN}.json").exists()
    w.live_locked = False                                                  # after mark_build_complete
    assert (await w.call("get_ticket", {"ticket_id": "T-skip"}))["ticket"]["id"] == "T-skip"


# ------------------------------------------------------------------------------------------------ budget
def _paid(monkeypatch, *providers):
    pf = json.loads((config.ROOT / "ledger" / "prices.json").read_text())
    for p in providers:
        pf["billing"][p] = {"tier": "paid"}
    monkeypatch.setattr(ledger, "_prices_file", lambda: pf)


def test_budget_switches_groq_to_gemini_at_the_cap(monkeypatch):
    _paid(monkeypatch, "groq")
    monkeypatch.setattr(ledger, "prices", lambda: {m: v for m, v in ledger._prices_file()["models"].items()
                                                    if v.get("verified")})
    monkeypatch.setattr(budget, "cap", lambda: 0.001)
    budget.set_run("run-budget")
    assert budget.allowed("groq")
    # 2,000 tokens in + 1,000 out on gpt-oss-120b = $0.00066 + $0.00071 = $0.00137 billed (paid tier): over $0.001
    rec = routing.record_call("plan", "groq/openai/gpt-oss-120b", True, 1.0, 2000, 1000)
    assert rec["run_id"] == "run-budget" and rec["billed_usd"] == pytest.approx(0.00137)
    assert budget.spent("run-budget") >= budget.cap()
    assert not budget.allowed("groq") and budget.allowed("gemini")        # gemini: free tier, still allowed
    changes = [json.loads(x) for x in open(config.LEDGER / "routing.jsonl")]
    assert changes[-1]["from"] == "groq" and changes[-1]["to"] == "gemini" and "budget cap $0.00" in changes[-1]["reason"]
    budget.allowed("groq")
    assert sum(1 for _ in open(config.LEDGER / "routing.jsonl")) == 1       # recorded once per run and provider
    assert [n for n, *_ in intent._order()] == ["gemini"]


async def test_budget_exhausted_on_every_provider_falls_back_to_keywords_and_a_person(monkeypatch):
    _paid(monkeypatch, "groq", "gemini")
    monkeypatch.setattr(budget, "cap", lambda: 0.0)
    monkeypatch.setattr(config, "GROQ_API_KEY", "k")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "k")
    budget.set_run("run-zero")
    assert intent._order() == []
    d, src = await intent.read_intent("The box arrived damaged")
    assert src == "keywords" and d["reason"] == "damaged_on_arrival"
    with pytest.raises(RuntimeError):
        await llm.json_chat("s", "u", purpose="plan")
    ch = [json.loads(x) for x in open(config.LEDGER / "routing.jsonl")]
    assert [(c["from"], c["to"]) for c in ch] == [("groq", "keywords"), ("gemini", "keywords")]   # no free model left
    # the generic desk keeps serving: the planning model is unavailable, so the ticket goes to a person
    w = FakeLarkspur()
    r = await G.handle_ticket_generic(w, Store(tempfile.mktemp(suffix=".db")), ticket_id="T-skip",
                                      product={"product_id": "lp", "shop": SHOP}, version="1.0.0", run_id="run-zero",
                                      virtual_now="2026-12-20T17:00:00Z", mold=dublin_mold())
    assert r["status"] == "handled" and r["ticket_status"] == "with_person" and not w.called("subscription_skip")


async def test_a_429_moves_traffic_to_the_next_model_and_is_recorded(monkeypatch):
    monkeypatch.setattr(config, "GROQ_API_KEY", "k")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "k")
    monkeypatch.setattr(intent, "cooldown_until", {})
    r429 = httpx.Response(429, headers={"retry-after": "120"}, request=httpx.Request("POST", "https://x"))
    intent.note_429("groq", r429)
    assert intent.cooling("groq") and [n for n, *_ in intent._order()] == ["gemini"]
    ch = json.loads(open(config.LEDGER / "routing.jsonl").read().splitlines()[-1])
    assert ch["from"] == "groq" and ch["to"] == "gemini" and "429/quota from groq" in ch["reason"]
    quota = httpx.Response(403, text='{"error": {"status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded"}}',
                           request=httpx.Request("POST", "https://x"))
    assert intent.is_quota(quota)


def test_larkspur_people_hints_route_approvals_to_aoife_not_tomas():
    brief = {"scenario": {"id": SHOP}, "personas": [
        {"id": "tomas", "display_name": "Tomás · Accounts", "role": "accounts"},
        {"id": "aoife", "display_name": "Aoife · Accounts", "role": "accounts"},
        {"id": "roisin", "display_name": "Róisín · Customer care", "role": "customer care"},
        {"id": "declan", "display_name": "Declan · Kitchen", "role": "kitchen ops"}]}
    people = D.People(brief, shops.people_hints(SHOP))
    assert people.best("money") == "aoife" and people.best("kitchen") == "declan"
    assert people.best("support") == "roisin"


# ------------------------------------------------------------------------------- practice write smoke tests
class _ArgErrorWorld(FakeLarkspur):
    """A practice copy whose refund tool rejects our argument names (a build finding, not a crash)."""
    async def _raw_call(self, kind, tool, args, timeout):
        if tool == "payments_refund":
            self.calls.append((tool, dict(args)))
            raise ToolError(tool, {"error": "validation_error: unexpected argument 'amount'"})
        return await super()._raw_call(kind, tool, args, timeout)


async def test_practice_writes_use_real_ids_and_reset_runs_even_when_a_write_fails():
    w = _ArgErrorWorld()
    w.live_locked = True
    from zoneinfo import ZoneInfo
    rec = await practice.smoke(w, RUN, ZoneInfo("Europe/Dublin"), larkspur_mold())
    assert w.calls[-1][0] == "practice_reset" and rec["reset"] is True
    done = {x["logical"]: x for x in rec["writes"]}
    assert done["subscription_skip"]["ok"] and w.called("subscription_skip")[0]["subscription_id"] == "S1"
    assert done["subscription_cancel"]["ok"] and list(done)[-1] == "subscription_cancel"    # cancel last
    assert "credit" not in done                                  # the fixture mold never mentions credit
    assert done["note"]["finding"] == "not_tested"               # no practice ticket found for the order
    assert set(practice.write_tools(None)) >= {"refund", "credit", "subscription_skip", "orders_update_address"}
    assert done["refund"]["ok"] is False and done["refund"]["finding"] == "argument"
    assert {"logical": "refund", "tool": "payments_refund", "finding": "argument"}.items() <= rec["findings"][0].items()
    rows = [json.loads(x) for x in open(config.LEDGER / f"practice_{RUN}.jsonl")]
    refund = next(r for r in rows if r["logical"] == "refund")
    assert refund["args_shape"]["amount_cents"] == "int" and "unexpected argument" in refund["error"]
    assert rows[-1]["logical"] == "practice_reset" and rows[-1]["ok"]
    assert "practice_" + RUN not in ledger.product_ids()                   # not a product ledger


async def test_practice_reset_runs_even_when_the_smoke_times_out(monkeypatch):
    import asyncio

    class Hang(FakeLarkspur):
        async def _raw_call(self, kind, tool, args, timeout):
            if tool == "subscription_skip":
                self.calls.append((tool, dict(args)))
                await asyncio.sleep(30)
            return await super()._raw_call(kind, tool, args, timeout)
    monkeypatch.setattr(practice, "SMOKE_S", 0.3)
    w = Hang()
    w.call_timeout = 60
    assert await practice.smoke_bounded(w, RUN, None, larkspur_mold()) is None
    assert w.calls[-1][0] == "practice_reset"


async def test_practice_keys_never_equal_live_keys_and_never_reach_the_live_copy():
    from harness import plan as P
    from harness.desk import key
    w = FakeLarkspur()
    rec = await practice.smoke(w, RUN, None, larkspur_mold())
    pkeys = [a["idempotency_key"] for t, a in w.calls if a.get("idempotency_key")]
    assert pkeys and all(k.startswith("practice:") for k in pkeys)
    live = {key(RUN, "T-skip", "note", "note")}
    for _ in rec["writes"]:
        for t in ("refund", "credit", "subscription_skip", "subscription_cancel"):
            live.add(P.effect_key(RUN, "T-skip", P.Act(type=t, target="S1", order_id="O1", subscription_id="S1")))
    assert not set(pkeys) & live and not any(k.startswith("practice:") for k in live)
    with pytest.raises(ToolError) as e:                                     # a practice key on the live copy
        await w.call("refund", {"order_id": "O1", "amount_cents": 1, "idempotency_key": pkeys[0]})
    assert "practice key" in str(e.value.payload)


async def test_live_copy_still_refused_during_the_practice_writes():
    w = FakeLarkspur()
    w.live_locked = True
    await practice.smoke(w, RUN, None, larkspur_mold())
    assert w.live_locked is True
    for logical, args in (("refund", {"order_id": "O1", "amount_cents": 1, "idempotency_key": "run-lark:x"}),
                          ("get_ticket", {"ticket_id": "T-skip"})):
        with pytest.raises(ToolError) as e:
            await w.call(logical, args)                                     # kind="app"
        assert "live_locked" in str(e.value.payload)

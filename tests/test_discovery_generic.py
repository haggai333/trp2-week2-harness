"""Generic discovery on the fake Larkspur world: planned from the brief, roles, suggested questions and policy
sections; one topic per question; follow-ups; budget; every answer reaches the mold with a source and a quote."""
import asyncio, json, re

from harness import config, discovery_generic as D, mold as M
from fake_larkspur import BRIEF, FakeLarkspur

RUN = "run-disc"


def asks(w):
    return [(a["person"], a["question"]) for t, a in w.calls if t == "ask_person"]


def conv_rows():
    return [json.loads(l) for l in (config.CONVERSATIONS / f"{RUN}.jsonl").read_text().splitlines()]


def test_plan_one_topic_per_question_in_the_shops_words():
    pages = [("subscriptions", "S1 Skips. Customers may skip a week up to the kitchen cutoff.\nS2 Cancellation. Any time."),
             ("quality", "## Spoiled boxes\nA spoiled box gets a full refund.")]
    q = D.plan(BRIEF, pages, D.People(BRIEF))
    by = {x["question"]: x["who"] for x in q}
    assert by["S1 Skips: what is the rule exactly?"] == "priya"            # kitchen words -> kitchen manager
    assert by["Spoiled boxes: what is the rule exactly?"] == "jonah"        # refund -> finance
    topics = {x["topic"] for x in q}
    assert {t for t, *_ in D.CORE} <= topics
    assert {x["who"] for x in q if x["topic"] == "gotchas"} == {"maya", "jonah", "priya", "dev"}
    assert "Which refunds need your approval?" in by                         # suggested question kept
    assert any("Larkspur Pantry support desk" in x["question"] for x in q)  # the shop's own name for the desk
    for x in q:
        assert x["question"].count("?") == 1 and len(x["question"]) <= 120, x["question"]
    assert next(x for x in q if x["topic"] == "approval_limit")["fields"] == ["approval_limit_cents"]


async def test_discovery_on_the_fake_shop_asks_follows_up_and_routes():
    w = FakeLarkspur()
    res = await D.run_generic_discovery(w, RUN, "order-1", BRIEF, deadline_s=60)
    qs = asks(w)
    assert res["asked"] == len(qs) <= 60 and res["policy_pages"] == 2 and not res["cut"]
    assert ("priya", "S1 Skips: what is the rule exactly?") in qs
    # follow-ups: a limit ($50), a channel without a name, an exception, a number; routing on "ask Jonah"
    assert ("jonah", "Does a refund of exactly $50 need approval too?") in qs
    assert ("jonah", "What is that channel's exact name?") in qs
    assert any(p == "jonah" and q.startswith("Which cases exactly are the exceptions to") for p, q in qs)
    assert any(p == "priya" and "apply in every case" in q for p, q in qs)
    assert any(p == "jonah" and "(Maya said to ask you)" in q for p, q in qs) and res["routed"] >= 1
    assert any(p == "priya" and "time zone" in q for p, q in qs)
    rows = conv_rows()
    assert [r["topic"] for r in rows if r["persona_id"] == "policy"] == ["policy:subscriptions", "policy:quality"]
    people = [r for r in rows if r["persona_id"] not in ("policy", "harness")]
    assert all("topic" in r and isinstance(r.get("fields"), list) for r in people)
    assert rows[-1]["topic"] == "summary" and rows[-1]["asked"] == len(qs)


async def test_never_two_questions_to_one_person_at_once_and_faster_than_one_by_one():
    w = FakeLarkspur()
    inflight, worst = {}, {"n": 0, "all": 0}
    raw = w._raw_call

    async def slow(kind, tool, args, timeout):
        if tool != "ask_person":
            return await raw(kind, tool, args, timeout)
        p = args["person"]
        inflight[p] = inflight.get(p, 0) + 1
        worst["n"] = max(worst["n"], inflight[p])
        worst["all"] = max(worst["all"], sum(inflight.values()))
        await asyncio.sleep(0.02)
        inflight[p] -= 1
        return await raw(kind, tool, args, timeout)
    w._raw_call = slow
    await D.run_generic_discovery(w, RUN, "order-1", BRIEF, deadline_s=60)
    assert worst["n"] == 1 and worst["all"] == D.PARALLEL


async def test_deadline_and_question_limit_are_kept_and_unasked_topics_logged():
    w = FakeLarkspur()
    raw = w._raw_call

    async def slow(kind, tool, args, timeout):
        if tool == "ask_person":
            await asyncio.sleep(0.3)
        return await raw(kind, tool, args, timeout)
    w._raw_call = slow
    t0 = asyncio.get_running_loop().time()
    res = await D.run_generic_discovery(w, RUN, "order-1", BRIEF, deadline_s=1.0)
    assert res["cut"] and res["unasked"] > 0 and asyncio.get_running_loop().time() - t0 < 2.0
    cut = next(r for r in conv_rows() if r["topic"] == "cut")
    assert "planned questions not asked" in cut["note"]
    w2 = FakeLarkspur()
    (config.CONVERSATIONS / f"{RUN}.jsonl").unlink()
    res2 = await D.run_generic_discovery(w2, RUN, "order-1", BRIEF, deadline_s=60, max_questions=10)
    assert res2["asked"] == 10 == len(asks(w2)) and "LIMIT" in next(r for r in conv_rows() if r["topic"] == "cut")["note"]


async def test_every_answer_feeds_the_mold_with_a_source_and_unanswered_fields_say_where_they_were_asked():
    w = FakeLarkspur()
    await D.run_generic_discovery(w, RUN, "order-1", BRIEF, deadline_s=60)
    facts = [("$50", "approval_limit_cents", 5000), ("#pantry-approvals", "approval_channel", "pantry-approvals"),
             ("America/Chicago", "shop_timezone", "America/Chicago")]

    async def model(system, user):                      # states only what a sentence literally says
        if "Sentences:" not in user:
            return {"fields": []}, {"model": "scripted"}
        out = []
        for sid, text in re.findall(r"^\s+(S\d+): (.+)$", user, re.M):
            fs = [{"name": n, "rule": "", "value": v, "quote": text, "reason": "stated"} for k, n, v in facts if k in text]
            out.append({"s": sid, "not_rule": not fs, "fields": fs})
        return {"sentences": out}, {"model": "scripted"}

    m = await M.build_mold("larkspur-x", RUN, config.CONVERSATIONS / f"{RUN}.jsonl", ask_model=model)
    f = m["versions"]["1.0.0"]["fields"]
    assert f["approval_limit_cents"]["value"] == 5000 and f["approval_limit_cents"]["source"].startswith("conversation:")
    assert f["approval_channel"]["value"] == "pantry-approvals" and "#pantry-approvals" in f["approval_channel"]["quote"]
    assert f["shop_timezone"]["value"] == "America/Chicago"
    sig = f["reply_signature"]
    assert sig["source"] == "DEFAULT" and re.search(r"asked on L\d+", sig["reason"]) and "no answer stated it" in sig["reason"]


def _tracking(w, first_error=None, delay=0.02):
    """ask_person wrapper: records how many questions are in flight after each answer; optional one-time error."""
    from harness.mcpconn import ToolError
    raw, state = w._raw_call, {"inflight": 0, "log": [], "errored": False}

    async def call(kind, tool, args, timeout):
        if tool != "ask_person":
            return await raw(kind, tool, args, timeout)
        state["inflight"] += 1
        state["log"].append(state["inflight"])
        try:
            await asyncio.sleep(delay)
            if first_error and not state["errored"]:
                state["errored"] = (args["person"], args["question"])
                raise ToolError(tool, {"error": first_error})
            return await raw(kind, tool, args, timeout)
        finally:
            state["inflight"] -= 1
    w._raw_call = call
    return state


async def test_a_rate_limit_drops_discovery_to_one_question_at_a_time(caplog):
    w = FakeLarkspur()
    w.retry_delays = []
    st = _tracking(w, first_error="429 Too Many Requests: rate limit")
    res = await D.run_generic_discovery(w, RUN, "order-1", BRIEF, deadline_s=60)
    assert "rate-limited" in res["serial_fallback"] and "DISCOVERY SERIAL FALLBACK" in caplog.text
    assert st["errored"] in asks(w)                                         # the refused question asked once more
    retry = [r for r in conv_rows() if (r.get("persona_id"), r.get("question")) == st["errored"]]
    assert len(retry) == 2 and "429" in str(retry[0]["answer"]) and "reply" in retry[1]["answer"]
    assert max(st["log"][4:]) == 1                                          # serial once the in-flight ones finished
    assert any(r["topic"] == "serial" for r in conv_rows())


async def test_slow_answers_drop_discovery_to_one_at_a_time(monkeypatch):
    monkeypatch.setattr(D, "SLOW_S", 0.05)
    w = FakeLarkspur()
    st = _tracking(w, delay=0.08)
    res = await D.run_generic_discovery(w, RUN, "order-1", BRIEF, deadline_s=60)
    assert "took" in res["serial_fallback"] and max(st["log"][4:]) == 1


async def test_no_fallback_when_answers_are_quick():
    w = FakeLarkspur()
    st = _tracking(w)
    res = await D.run_generic_discovery(w, RUN, "order-1", BRIEF, deadline_s=60)
    assert res["serial_fallback"] is None and max(st["log"]) == D.PARALLEL


def test_role_questions_are_planned_and_a_stock_answer_is_asked_once_more():
    q = D.plan(BRIEF, [], D.People(BRIEF))
    topics = [x["topic"] for x in q]
    assert topics.count("own_area") == len(D.People(BRIEF).items)              # each person, their own area
    assert {"account_types", "never_arrived", "always_me", "deadlines"} <= set(topics)
    assert len(q) <= 60
    from harness.mold import stock_answer
    for s in ["At 09:00: Sunday evenings bring the most tickets.", "Ask me about refunds, credits or invoices.",
              "We want every customer sorted the same day. Ask me about anything specific."]:
        assert stock_answer(s)
    assert not stock_answer("Refunds of €300.00 or more need my approval in #accounts before money moves.")


async def test_a_stock_line_gets_one_reask_within_the_question_limit():
    w = FakeLarkspur()
    orig = w._answer

    def stocky(tool, a):
        if tool == "ask_person" and a["person"] == "maya":
            return {"reply": "At 09:00: Sunday evenings bring the most tickets."}
        return orig(tool, a)
    w._answer = stocky
    res = await D.run_generic_discovery(w, RUN, "order-1", BRIEF, deadline_s=60)
    qs = asks(w)
    maya = [q for p, q in qs if p == "maya"]
    reasks = [q for q in maya if q.startswith("Sorry, to be specific:")]
    assert reasks and len(reasks) == len([q for q in maya if not q.startswith("Sorry")])   # one re-ask each, no more
    assert res["asked"] == len(qs) <= 60

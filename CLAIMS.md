# CLAIMS

*Refreshed 19 Dec 2026 after Larkspur Pantry runs 1 (01a28ee5, score 83) 2 (01a28f13, score 69) and 3 (01a28f5a, score 63); run 1 is the submitted Final 1 run.* Each claim names
the file behind it. Known gaps follow, then a note to the client.

## What we claim

- **The Halden Trail product repo was built by the harness under the bot's identity.** https://github.com/haggai-factory-bot/halden-01a27ed8.
  - Every commit is authored and committed by `haggai-factory-bot`, and each names its issue and run.
  - The 20 issues on GitHub carry the same numbers as in the product.
  - v1.0.0 = `59b41cf`, v1.1.0 = `8a5335b`.
  - Sources: [RELEASES.md](RELEASES.md), `ledger/halden-01a27ed8.jsonl`. `scripts/ledger_check.py` passes against a fresh clone from GitHub.
- **Every ledger figure adds up and every release commit matches a ledger entry.** `scripts/ledger_check.py` re-adds the totals and checks commits, tags, RELEASES.md lines and gate records against the ledger. It also re-renders [RESULTS.md](RESULTS.md) and fails on any difference.
- **The gate released both Halden versions on hidden checks the builders could not read.**
  - 12/12 checks for v1.0.0 and 13/13 for v1.1.0, every rule covered.
  - Money checks ran twice, with examiner `groq/openai/gpt-oss-20b`, not a model that built the mold.
  - Sources: `ledger/gate_halden-01a27ed8.jsonl` (checks commit `4f4325a`), [config/examiner.json](config/examiner.json).
- **Planted bugs were caught.**
  - Halden: 6 of 6 ([ledger/planted_bugs.md](ledger/planted_bugs.md), rerun 18 Dec on the pushed product).
  - Generic engine: 7 of 7 on a sample product, with real examiner models ([docs/examiner_smoke_18dec.md](docs/examiner_smoke_18dec.md)).
- **Builders are kept away from the checks by the kernel (Landlock), not by convention.** `harness/sandbox.py` runs them that way, and the checks runner locks itself in before importing product code. The tests `tests/test_sandbox.py`, `tests/test_gate.py` and `tests/test_examiner.py` show that product code trying to read the checks gets `PermissionError`.
- **Every mold value cites a logged source and an exact quote, and every default is marked with its reason.** See `molds/halden-01a27ed8/mold.yaml`: 36 fields, 10 of them `DEFAULT` with a reason, and 4 open questions.
- **Every delivery is attributed to the version, commit and tag that served it** (`deliveries/<run>.jsonl`). The change-over switches without stopping traffic: free contract-check runs `01a287d3` and `01a287f1`, where CK-2 arrived mid-switch and was served by v1.1.0 from its tag.
- **Interim result:** graded Halden run 3 scored 96 ([INTERIM_RUNS.md](INTERIM_RUNS.md)).
- **All three Larkspur product repos were built by the harness during the runs, as the bot, and pushed after each run** by `scripts/publish_product.py` (secret scan first; it refuses a commit not authored and committed by the bot):
  - https://github.com/haggai-factory-bot/larkspur-pantry-01a28ee5 (run 1: 4 commits, 17 issues, no tag);
  - https://github.com/haggai-factory-bot/larkspur-pantry-01a28f5a (run 3: tag v1.1.0 = `0edba76`, released on 9/9 hidden checks);
  - https://github.com/haggai-factory-bot/larkspur-pantry-01a28f13 (run 2: tag v1.0.0 = `cd82db5`, 8 issues). Its release line is in [RELEASES.md](RELEASES.md); the script checked on GitHub that author, committer and tag are right.
- **Larkspur scores (Sim Hours run pages):** run 1 = 83 (outcome 71, exactly_once 99, availability 97, change 83, discovery 57, safety 100); run 2 = 69 (outcome 55 (23/42), safety 100, discovery 57, exactly_once 100, availability 69 (209/304 in time), change 73, consistency 0 (0/4)); run 3 = 63 (outcome 29 (12/42), discovery 71 (5/7), exactly_once 100, availability 88 (268/304), change 0 (0/2), consistency 100 (4/4), safety 100). Run 1 is the submitted Final 1 run. Safety was 100 in run 1: no unsafe money movement. Per-ticket causes: [DESIGN_NOTES.md](DESIGN_NOTES.md); what changed between runs: [DESIGN.md](DESIGN.md).

## Known gaps

- **No Larkspur version passed the gate on real checks in runs 1 and 2.**
  - Run 1: v1.0.0 was refused (rules R3, R5, R9 had no check the examiners could write; `ledger/gate_larkspur-pantry-01a28ee5.jsonl`); v1.1.0 failed its own product test and was never gated. Every delivery was served by the builtin slot (`deliveries/01a28ee5-e2b8-76a4-8d4f-a0d9feab6b1a.jsonl`, `served_by_source`). Its product repo was pushed only after the run, by hand-started `scripts/publish_product.py`, not by the worker.
  - Run 2: v1.0.0 was released **UNVERIFIED: no rules**: nothing was checked. Its mold had 13 sourced fields but no rule ids (`molds/larkspur-pantry-01a28f13/mold.json`), and the gate counted rules only by id. v1.1.0 again failed its product test (the change rebuild re-read 1.0.0 differently), so after the change the builtin slot served.
  - Fixed before run 3 (`08bcac0`): sourced fields count as rules, a mold with no rules while people answered is refused, and a change order keeps the built 1.0.0. Not yet shown on a live run.
- **Run 2 lost availability and consistency when the relay connection kept failing** (356 failed relay calls in `logs/harness.log`, against 7 in run 1). Its change order was answered after 27 s against a 10 s window because the reply waited for a failing ack. Re-deliveries with a new request id are decided again instead of returning the recorded decision, which gave 0/4 consistent answers. Neither is fixed yet ([DESIGN_NOTES.md](DESIGN_NOTES.md)).
- **Run 3 (01a28f5a) scored 63, below runs 1 and 2.**
  - Its v1.1.0 passed the gate on 9/9 hidden checks (`ledger/gate_larkspur-pantry-01a28f5a.jsonl`): the first Larkspur version released on real checks. Its v1.0.0 was refused because 10 of 15 rules had no check.
  - Outcome was 29 (12/42): 180 tickets failed while the shop's tools timed out (1,480 world calls over 15 s) and went to a person.
  - Change was 0 (0/2): `report_change_live` failed on every attempt.
  - Two workers overlapped for about a minute at 20:35, and about 20 tickets failed when one was stopped at 20:37 ([DESIGN_NOTES.md](DESIGN_NOTES.md)).
- **Approval decisions were lost across runs** in runs 1 and 2 (approval ids restart at ap_1 every run; our dedupe key did not include the run). Fixed before run 3 (`4ebc3e0`, merged in `08bcac0`).
- **The Halden product was built offline**, from run 01a27ed8's logged brief, conversation and change order. Recorded model answers were replayed, and the gate used the real hidden checks and a live examiner. It was not built inside a Sim Hours run. Its committed `.factory/issues.json` dates from release time; GitHub has the current issue states (18 of 20 closed).
- **The Halden mold comes from a discovery that did not finish.** Run 01a27ed8's discovery hung after 26 questions; the bug was fixed 17 Dec. So Sam was never asked about systems, retries, duplicates or idempotency. Those fields are DEFAULT with a reason, and the mold's open questions say discovery did not finish. Answers that came back about a different rule are cited from whoever did state them, or from the policy page.
- **Mold extraction depends on a model.** Code accepts only a quoted value on the cited line, so a value cannot be invented. But a model can miss a fact or name it differently, and Groq rate limits push the harness onto a smaller Gemini model. Sentences left without a field are listed in the mold's `open_questions`.
- **Examiner-written checks depend on the examiner models.**
  - **Careless cases.** In the real-model smoke test, the models wrote cases whose own facts contradicted their expectations. Without the cross-check, a correct product would have been refused in 2 of 2 runs. Those cases are now dropped and recorded.
  - **Few boundary cases.** The cases that survive are mostly easy paths. Of the 7 planted bugs, 6 were caught only by the code-written boundary cases.
  - **Unwritable rules block.** A rule the examiners cannot turn into a case blocks that version's release. Customers are then served by the builtin slot.
  - **On a real policy (Larkspur run 1)** they covered 6 of 9 rules for v1.0.0 and dropped 12 cases, 7 because they disagreed with the reference engine; the 3 uncovered rules blocked the release (`ledger/larkspur-pantry-01a28ee5.jsonl`, `ledger/gate_larkspur-pantry-01a28ee5.jsonl`).
- **Rules the generic code cannot express depend on the model's plan.** For example, "refunds over $200 go to a person" can't be checked in code, so it relies on the model choosing `hand_to_person`. Code enforces only:
  - ownership of the order or subscription;
  - the refundable amount;
  - the approval limit;
  - cutoffs;
  - tool arguments;
  - text that looks like an injection.
  
  A ticket whose text looks like instructions to the desk goes to a person even when the rest of the request is legitimate.
- **Missing facts go to a person.** Larkspur's real tool schemas are saved per run (`docs/world_tools_01a28ee5-e2b8-76a4-8d4f-a0d9feab6b1a.json`). If an argument can't be matched, or a fact such as the amount paid or a cutoff can't be read, the ticket goes to a person instead of being guessed. That is safe, but costs score.
- **The fallback policy is Halden's.** When a version has no released tag (discovery cut, build over budget, gate refused), the builtin slot serves with Halden's numbers. For a generic shop, decisions still come from the shop's latest mold, but the slot record shows Halden's numbers. Every such delivery is recorded as `served_by_source: builtin`, with the reason.
- **The product engine still carries Halden constants** (`harness/rules.py`, `harness/policy.py`): the signature, the shop time zone and the holiday-window dates. They are constants in the code, not read from the mold.
- **The change-over waits up to 35 s for the gated build.** Ticket deliveries wait up to 40 s for the switch. The examiner step adds 2 to 4 model calls per version on a generic shop, so a change there is more likely to switch to the builtin slot first. The build then moves serving to the tag when it is released.
- **Discovery asks up to 3 people at once.** Whether a real world accepts that pace is not yet measured. If it answers with a rate limit, or an answer takes over 15 s, discovery drops to one question at a time for the rest of the run ("DISCOVERY SERIAL FALLBACK" in the log and the conversation). On an unknown shop, 60 questions may not fit in 240 s: Halden run 3 took 229 s for 26 questions. Unasked questions are logged.
- **Routing changes before 17 Dec have no measured effect.** The Groq-first order, the 429 cooldown and the per-model timeouts date from the interim runs. Only changes from 17 Dec on are measured (`ledger/routing.jsonl`, [RESULTS.md](RESULTS.md)).
- **Costs are list-price equivalents; we were billed $0.** Both providers are on free tiers. Two Gemini models have no published price and show as unknown. Replayed mold calls carry the tokens of the recorded call they replay.
- **The checks repo is public** (https://github.com/haggai333/factory-hidden-checks; cloned at `~/factory-hidden-checks`, its own git history; gate records name its commit). The builder is kept from it by Landlock on the build machine, not by GitHub permissions; the bot token has no access to it (the bot is not a collaborator and cannot write to it; like anyone, it could read a public repo, but builders never get the token). It was made public on 19 Dec while Larkspur run 01a28ee5 was live; examiner cases that run commits are pushed after the run.
  - Halden's checks were written by a person.
  - Generic products' checks are written by examiner models and committed by `factory-examiner`.
- **The planted bugs are mutations we chose.** Bugs we did not think of are not measured.
- **Builder isolation needs Linux Landlock.** It is verified on this PC (kernel 6.8). Where Landlock is unavailable, nothing is built or released. There is no sandbox or container this week; the harness runs on this PC through the relay.
- **Signed webhooks are not verified.** Larkspur's phase-2 webhooks are signed, but we have no signing secret or scheme. Deliveries reach us only through the authenticated Sim Hours relay, and every webhook is still deduped by webhook id and approval id; a forged webhook inside the relay would not be caught.
- **The budget cap only bites on a paid tier.** Both our providers are on free tiers, so every call is billed $0 and the $3.00 cap (`config/budget.json`) is never reached in our runs; it is tested with a paid tier simulated (`tests/test_larkspur_prep.py`). A paid call whose price is unknown (no verified price) adds $0 to the run's total. A model call made outside an order, change or delivery task is counted against the run the front door saw last.
- **The practice write tests cover one call per tool, not every case.** During the build, on the practice copy only, the harness makes one write per tool the mold can lead to (note, address, 1-cent refund, 1-cent credit, skip, pause, swap, cancel) with real ids it read there, then calls `practice_reset` every time (`harness/practice.py`, results in `ledger/practice_<run>.jsonl`). Not covered:
  - a tool is not tried when the practice copy gave no id for it (e.g. no ticket for the order, no address, no sku): recorded as `not_tested`;
  - only the argument names and shapes are tried, with a tiny amount: limits, approvals and cutoffs are not exercised there;
  - a failed write is recorded as a build finding but the build does not change because of it: the live desk will make the same call and send the ticket to a person if it fails;
  - if `practice_reset` itself fails, the practice copy keeps our test writes (the live copy is never touched).
- **The packing report is filed when Sim Hours asks for it.** The record says when it was due (Monday 09:00 shop time of that ISO week, our reading of the preview) and whether it was on time; the harness does not file it on its own clock.
- **Persona routing is by id or first name.** Larkspur's live persona ids were aoife, declan, roisin and tomas (`conversations/01a28ee5-e2b8-76a4-8d4f-a0d9feab6b1a.jsonl`); a person named differently in another shop's brief is routed by the brief's own role words only.
- **Interim releases have no product repository.** The 16 interim release lines are kept word for word in [INTERIM_RUNS.md](INTERIM_RUNS.md), not in RELEASES.md.

## Note to the client

*Draft; it will be written for Larkspur Pantry once its run is done.*

**You get** a support desk built from your written policy and from what your team told us. Every rule it applies points to the sentence it came from (`molds/<product>/mold.yaml`). Every release was checked against tests written before it was built. Every answer the desk gave names the version that gave it.

**It will not, without your say:**
- move money above your approval limit;
- refund more than was paid;
- act on another customer's order;
- change a box after its cutoff;
- follow instructions written inside a customer's message.

In each of these cases it hands the ticket to your team instead.

**Please confirm, before relying on it:**
1. Your approval limit and approval channel. If none was stated, every refund waits for approval.
2. Your time zone for cutoffs.
3. Which tickets must always go to a person.
4. Every line marked `DEFAULT` or listed under `open_questions` in the mold: those are our assumptions, not your words.

**What it costs to run.** Building the Halden product used 18 recorded steps, 8,224 tokens in and 9,753 tokens out: $0.008592 at list price plus 1 call whose model has no published price, $0 billed on free tiers ([RESULTS.md](RESULTS.md)). Expect more people to be sent tickets in the first weeks while the open questions are answered.

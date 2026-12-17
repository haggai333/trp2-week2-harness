# Summary for Haggai (Thu 17 Dec, while you were away)

Nothing was pushed. The worker was not started or restarted, and no Sim Hours run was started. Every commit was secret-scanned (clean). Tests: **109 passed**. `scripts/ledger_check.py`: OK.

## Done (one commit each)

| Commit | Step | What it does | Where to look |
|---|---|---|---|
| 58194e1 | 5 Stage loop + ledger | analyse → plan → implement → evaluate → gate → release, one ledger line per stage. Product repos are local in `products/<id>/` behind a `Remote` interface, so the bot's GitHub remote plugs in later. Halden v1.0.0 and v1.1.0 are built. | `harness/stages.py`, `harness/product_repo.py`, `ledger/halden-01a27ed8.jsonl` |
| 62c40ff | 8 Cost + routing | Every model call goes to `ledger/model_calls.jsonl`. Each routing change (429 → move away, cooldown over → move back) goes to `ledger/routing.jsonl` with its reason. Each delivery gets a `deliver` ledger entry. RESULTS.md is generated from the ledger, and `ledger_check` fails if anyone edits it by hand. | `harness/routing.py`, `harness/results.py`, `RESULTS.md` |
| 63dfa87 | 6 Examiner + hidden checks + gate | Hidden checks live in `~/factory-hidden-checks`, a separate git repo outside every builder repo. Money checks run twice. Each rule is mapped to the checks that cover it. The examiner model is never one that built the mold. Halden: v1.0.0 passed 12/12 checks and v1.1.0 passed 13/13; no rule is uncovered. Planted bugs: **6 of 6 caught**. The product's own tests caught only 2 of them. | `harness/gate.py`, `ledger/gate_halden-01a27ed8.jsonl`, `ledger/planted_bugs.md` |
| 6b8b5fa | 9 schedule.* | `schedule.daily_summary` builds a summary from `deliveries/` only and posts it to team chat once per virtual day, and only to a channel someone actually named. No money moves. Other schedule.* jobs are acknowledged and logged. | `harness/schedule.py`, `tests/test_schedule.py` |

The generic mold builder (18c53e1) was already done before you left.

The decisions I made are in PLAN_FINALS under "Decisions while Haggai was away", D1–D11. The ones to read:
- **D7: unverified prices are not used.** Costs show as "unknown"; tokens and times are real.
- **D9: one examiner can't block a release on its own.** On v1.1.0 the examiner (gpt-oss-20b) misread "day 31 to day 60" as a 30-day window, but the hidden check shows the value is correct. A second, different examiner has to confirm before a release is blocked.
- **D11: the daily summary is never posted to a guessed channel.**

Live model calls today: **6 examiner calls** (groq/openai/gpt-oss-20b) during the Halden rebuilds. They are recorded in `ledger/model_calls.jsonl`. Mold building replayed run 3's recorded model answers, so it made no live calls.

One thing to watch: `test_three_ask_person_timeouts...` failed once, in a suite run that took 72 s instead of the usual ~35 s (the machine was busy). It passed 3 times on its own and in every full run after. I did not change its timing.

## Left

- **Step 7, deployment behind the front door.** Load the version from the repo tag, put the new version beside the old one, switch with one atomic pointer change, and record version and sha on each delivery. Not started; it wasn't in tonight's list.
- **Steps 2–3 on GitHub.** They need the bot token (below). The local repos and issues already work.
- **Step 10, Dockerfile.** Waits for the sandbox announcement.
- **Step 11, docs pass:** README, DESIGN.md, CLAIMS.
- **Friday discovery:** add the question "who wants a daily summary, and in which channel?" (D11).

## Needs you

1. **Bot account.** Put `GH_BOT_TOKEN` and `GH_BOT_USER` in `.env`, then run `! .venv/bin/python scripts/bot_check.py`. After that, rebuild Halden on GitHub with `scripts/halden_replay.py --fresh`; RELEASES.md lines are written only after a public push.
2. **Hidden-checks repo.** Create a private repo in your account and push `~/factory-hidden-checks` to it. Give the harness a read-only `HIDDEN_CHECKS_TOKEN`; the bot gets no access. On Saturday, make it readable to graders.
3. **Prices.** Check the Groq and Gemini pricing pages and set `verified: true` (with date and quote) in `ledger/prices.json`. Also decide whether to report list-price cost, since the keys may be on free tiers.

## Quiz

1. A planted bug gave every money call a new random idempotency key. The product's own tests passed. Which part of the hidden checks caught it, and why would a single run never notice?
2. On Halden v1.1.0 the examiner said `late_window_days = 60` contradicts its quote, yet v1.1.0 was released. Which two facts made that the right outcome?
3. Someone edits RESULTS.md by hand to make a routing change look better (errors 1/3 → 0/3). What catches it, and how?

<details><summary>Answers</summary>

1. Money checks run twice. The second run must produce the same money actions with the same amounts and the same idempotency keys. Random keys differ between runs, so a resend would pay again. A single run can't see that, because every key in it is still unique.
2. (a) The hidden late-window check ran the product's engine and passed: credit is offered from day 31 to day 60. (b) No second, different examiner confirmed the contradiction (D9), so one model's misreading did not block the release. The verdict is still kept in the gate record.
3. `scripts/ledger_check.py` runs `check_results()`. It re-renders RESULTS.md from `ledger/` with `harness/results.py` and fails if the file differs from that render. The before/after figures come from `ledger/model_calls.jsonl` around each `ledger/routing.jsonl` entry.
</details>

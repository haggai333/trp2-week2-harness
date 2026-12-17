# PLAN_FINALS (Wed 16 Dec night; plan only, no code yet). Checked against FINAL3_RUBRIC.md (verbatim).

Deadlines: Final 1, Final 2, Final 3 and NorthBridge all due **Sat 19 Dec 23:00 EAT**. Friday scenario (larkspur-pantry) opens **Fri 18 Dec 09:00 EAT = 06:00 UTC**.

Decisions taken (16 Dec):
- **Halden product repo is built OFFLINE** on Thursday from run 01a27ed8's logged brief, conversation and change order (`docs/brief_01a27ed8*`, `conversations/01a27ed8*`). RELEASES.md and CLAIMS.md say: *"built offline from run 01a27ed8's logged brief, not inside a Sim Hours run"*. No further real Halden run.
- **Bot = separate GitHub bot ACCOUNT** with its own token (`GH_BOT_TOKEN`, `GH_BOT_USER` in .env). Not a GitHub App.
- **Hidden checks repo = PRIVATE in my personal account**; the bot has no access; the examiner reads it with `HIDDEN_CHECKS_TOKEN` (read-only, that repo only).

Decisions taken (Thu 17 Dec):
- **Step 1 done** (commit 81e28ef): one owner task per MCP connection, discovery deadline **240 s kept** (run 3 took 229 s, run 2 302 s; 90 s would cut Friday discovery to ~11 questions), hard cut +30 s, build watchdog 420 s.
- **Product repos are PUBLIC.** Secret scan of the product repo (tree + history) before every push.
- **Hidden-checks repo stays PRIVATE during builds.** **Sat 19 Dec, before submission:** make it readable to the graders (add them as readers or make it public after the last build), then re-check that no build ran after that. Also in CLAIMS.md.
- **Step 2 script ready** (`scripts/bot_check.py`, uses `harness/gh.py`; offline tests in `tests/test_bot_check.py`): waiting for the bot account + `.env` keys, then run by the owner.
- **Step 4 done, generic** (owner's review 17 Dec: a person writing Larkspur's field rules would be penalised): `harness/mold.py` has no shop-specific rules; a model proposes fields per sentence of the brief, policy pages and answers, code verifies every quote and value; DEFAULTs carry reasons. Halden mold `molds/halden-01a27ed8/mold.yaml` reproduced from run 3 by replaying recorded model answers (test). Larkspur's mold is built by the harness from its own discovery on Friday, no hand-written spec.
- **Step 5 done** (`harness/stages.py`, `harness/ledger.py`, `harness/product_repo.py`, `scripts/ledger_check.py`, `scripts/halden_replay.py`): Halden v1.0.0 + v1.1.0 built offline through analyse -> plan -> implement -> evaluate -> release; every commit `#<issue> run=<run>` has a ledger entry; tags match release entries; totals recomputed and checked.
- **Step 8 done** (`harness/routing.py`, `harness/results.py`): every model call -> `ledger/model_calls.jsonl`; every routing change (429 cooldown away, cooldown over back) -> `ledger/routing.jsonl` with reason; each delivery -> a `deliver` ledger entry (version, change, model calls, tokens, cost, time); RESULTS.md generated from the ledger with per stage/version/change/delivery tables and each routing change's before/after effect; `ledger_check` fails if RESULTS.md differs from a fresh render.
- **Step 6 done** (`harness/gate.py`, `~/factory-hidden-checks`, `config/examiner.json`, `scripts/planted_bugs.py`): Halden v1.0.0 12/12 and v1.1.0 13/13 hidden checks pass, no uncovered rule, money checks run twice (same amounts + same idempotency keys); 6 planted bugs caught 6/6 (`ledger/planted_bugs.md`), 4 of them missed by the product's own tests.
- **Step 9 done** (`harness/schedule.py`): schedule.daily_summary -> figures from deliveries/ only, posted once per virtual day to a known channel (D11), no money; other schedule.* acknowledged + logged. Fake-world test (real MCP) for post, resend, no-channel, unknown job.
- **Builder isolation done** (`harness/sandbox.py`, `harness/sandbox_exec.py`): a builder reading `~/factory-hidden-checks`, the harness repo, another product or $HOME gets PermissionError from the kernel, logged as BUILDER DENIED in `logs/builder_sandbox.jsonl`; product code run by the hidden checks cannot read them either (tests: `tests/test_sandbox.py`, `tests/test_gate.py`).
- **Step 10 (Dockerfile) waits** for the Final 2 sandbox announcement (lead tutor 16 Dec 17:49: "not final yet, clearer tomorrow"). Do not build it before.

## 0. The one big honest fact
Today the harness *is* the product. Halden rules R1-R12 are hand-written in `harness/rules.py`; the change order (v2) is hard-coded in `app._change` (45 days, +10%, $150); "building" means writing a product record and calling `mark_build_complete`. No product repo, no ledger, no checks gate a release. Final 3 grades a **factory**: brief -> conversation -> mold -> repo + issues -> staged build with ledger -> hidden checks -> gated release -> traffic by version. Friday's shop (larkspur-pantry) is different, so a hand-written Halden desk cannot serve it.

## Decisions while Haggai was away (Thu 17 Dec evening; safer option taken each time)
- **D1 Item 2 (generic mold) was already done** before the connection dropped (commit 18c53e1, run-3 reproduction test in `tests/test_mold.py`); not redone.
- **D2 The factory never holds back the Sim Hours release.** On the live path the stage loop (`App._factory_version`) is bounded (60 s) and its outcome is logged; `mark_build_complete` is still called so customers are served by the harness desk even if the product version was not released (tests or gate refused). Logged as `FACTORY ... NOT released`. Rationale: a missing release loses the whole run; a refused product version is visible in the ledger and gate record. Revisit if you prefer "no gate pass = no release".
- **D3 RELEASES.md is written only after a push to a PUBLIC remote** (`harness/releases.py`), with repo URL + commit sha + issue. Until the bot exists, product releases exist only as ledger `release` entries + tags in the local product repo; `App._release_line` (lines without sha) is removed.
- **D4 Product ids are `<client-name-slug>-<run8>`** (e.g. `larkspur-pantry-01a2b3c4`), not the hard-coded `halden-<run8>`; the Friday guard checks the product id AND the mold's shop name.
- **D5 Product repos live in `products/<id>/` (gitignored here), issues in `.factory/issues.json` numbered like GitHub.** `publish()` pushes to a `Remote`; `LocalRemote` (bare repo) now, the bot's GitHub remote later (same interface: `ensure_repo`, `sync_issues`, `push`). A public remote refuses commits not authored by the bot, so the Halden product must be rebuilt with `scripts/halden_replay.py --fresh` once `GH_BOT_USER` is set (cheap: replayed model answers).
- **D6 The product engine is a copy of the harness's `rules.py` + `policy.py`,** configured by `policy/<version>.json` generated from the mold. It still carries Halden constants (`SIGNATURE`, `SHOP_TZ`, the Nov 15-Dec 31 holiday dates in `Policy.full_refund_window`) - listed in CLAIMS as a gap; Friday's shop needs these from the mold (fields `reply_signature`, `holiday_window` already exist).
- **D7 Prices are not used until verified.** groq.com/pricing could not be read (homepage only) and sources disagree (0.15/0.60, 0.15/0.75, or 0.33/0.71 since 1 Dec 2026); the Gemini Flash-Lite figures were only seen in a summary. `ledger/prices.json` holds them as candidates with `"verified": false`; `harness/ledger.py` ignores unverified prices, so costs show as "unknown" (tokens and time are real). **Needs you:** check the two official pages, set `verified: true` (+ date, quote), then `scripts/halden_replay.py --fresh`. Also decide whether to report list-price cost even though the keys may be on free tiers (actual spend $0).
- **D8 Hidden checks are a local git repo at `~/factory-hidden-checks`** (outside this repo and `products/`; `harness/gate.py` refuses a checks dir inside either). The gate runs them in a subprocess on a `git archive` copy of the product commit, so no builder sees them. When you create the private GitHub repo: push that folder to it and set HIDDEN_CHECKS_TOKEN (read-only); the bot account gets no access.
- **D9 Examiner model:** `config/examiner.json` lists examiner models; the gate uses those that did NOT build the mold (Halden: `groq/openai/gpt-oss-20b`, since gpt-oss-120b, gemini-3.5 and gemini-3.1 flash-lite all built it). Safer rule chosen: one examiner's "contradicts" verdict on a number does NOT block alone; a second distinct examiner must confirm it. Reason: on Halden v1.1.0 gpt-oss-20b called late_window_days=60 a contradiction ("day 31-60 is a 30-day window") while the hidden late-window check passes; one model's misreading must not stop a correct release. Every unconfirmed verdict is kept in `ledger/gate_<product>.jsonl`.
- **D10 Rules for the coverage table come from the logged policy pages** (lines starting with a rule id) plus the change order; each check declares which rule texts it covers (regex). A rule with no check is listed as uncovered in the gate record (Halden: none uncovered).
- **D11 Daily summary is posted only to a known channel.** Every schedule.daily_summary seen so far (runs 1-3) carried only `{"job": "daily_summary"}`, and nobody in run 3's conversation asked for a summary or named a channel. Safer option: the summary is always built (from `deliveries/<run>.jsonl` only, last 24 virtual hours) and returned in the delivery result, but posted to team chat only when the payload names a channel or discovery fills the new mold field `summary_channel`; never a guessed channel (posting into `refund-approvals` could look like an approval request). One post per virtual day (idempotency key `<run>:daily_summary:<date>`). Other schedule.* jobs: acknowledged and logged, no world call. **For Friday:** add a discovery question "Does anyone want a daily summary of the desk's work, and in which channel?"
- **D12 Builder isolation is enforced by the kernel (Landlock), and fails closed.** Every builder command (today: a product's own tests, in the evaluate stage and in the planted-bug runs) runs through `harness/sandbox.py`: cwd `products/<id>`, read+write only there and in a private temp dir, read-only system + Python, fresh environment with no keys. The gate's runner loads the checks, then locks itself to the product copy before importing product code. If Landlock is missing the builder is not run and nothing is released (safer than running it unconfined). **Risk for step 10:** Docker's default seccomp profile must allow the landlock syscalls; check in the container first thing.

## 1. Final 3 rubric rows -> what a 5 needs -> now -> missing
| Row | A 5 needs (rubric) | Exists now | Missing |
|---|---|---|---|
| **Discovery and molds** | Each mold follows from its logged conversation; **every default marked; each decision carries its reason** | `discovery.py` asks <=60 questions, logs to `conversations/`; numeric answers override policy | No mold file. Mold format must have per field: `value`, `source` (`conversation:<file>#<line>` / `policy:<page>` / `DEFAULT`), `reason`. Non-numeric answers not turned into decisions. Discovery can hang the build (run 3) |
| **Build and traceability** | Repos + issues made by the harness; each commit names issue + run; **every release commit matches a ledger entry; every ledger figure adds up** | `RELEASES.md` lines written by harness | Bot account; repo per product; issues; commit message `#<issue> run=<run_id>`; `ledger/` with one entry per commit (sha); totals recomputed from rows by a script (`ledger_check.py`) so they always add up. RELEASES.md lines must carry the product repo + commit sha |
| **Checks and gate** | Checks outside builders' reach; gate released on them; **every rule has a check; money-moving checks run more than once; record of which planted bugs were caught** | pytest E1-E10 etc., in the harness repo (readable) | Private checks repo; examiner model != builder (config file); `rule -> checks` coverage table (fails the gate if a rule has none); money checks run twice (second run = same idempotency keys, no new money); gate records in `ledger/gate_<run>.jsonl`; `ledger/planted_bugs.md` (bug, rule, check that caught it, or "missed") |
| **Deployment and traffic** | Routes to versions, handles repeats, **switch keeps serving; every delivery attributed to the version that served it** | One process serves v1/v2 by ticket opening time; dedupe by request_id; `served_by_version` in `deliveries/`; 50 s watchdog | Versions as built artefacts from repo tags; front door loads by tag; change-over = load new version alongside old, then one atomic pointer switch; each delivery record also carries the product commit sha |
| **Routing and cost** | Cost and time **per stage, per change, per delivery** add up (RESULTS.md vs ledger); **each routing change has a reason and a measured effect** | Groq -> Gemini -> keyword fallback, 429 cooldown (not recorded as data) | Token + cost + time per model call into the ledger (stage, change or delivery id); RESULTS.md generated from the ledger, not typed; routing changes logged as `{when, from, to, reason}` and RESULTS shows effect (latency/cost/error rate before vs after) |
| **Claims** | Each claim cites a file; **known gaps match what grading finds; a note to a client** that lets them decide | DESIGN_NOTES "Known gaps", Lessons | CLAIMS.md with file per claim; gaps list (Halden offline build, run 3 recovery script, interim releases made before the factory, anything unchecked); "Note to the client" section |

Gates from the rubric and how the plan meets them:
- *Figure with no file = 0; fabricated = disqualified* -> RESULTS/CLAIMS figures are generated from `ledger/`/`deliveries/` by a script; every figure cites its file.
- *RELEASES.md commit not in its product repo = 1 on Build* -> the factory writes RELEASES lines **only after** the push succeeds, with the sha; a check verifies each sha exists in its repo. The 16 interim lines (no product repo) are moved word for word to INTERIM_RUNS.md (done 16 Dec); RELEASES.md holds product-repo releases only; CLAIMS.md references INTERIM_RUNS.md. Step 5 must also change `app._release_line` so it writes only after a product-repo push, with repo + sha.
- *Friday-product commits before Fri 06:00 UTC = 1 on Build* -> harness refuses to create the larkspur repo before 06:00 UTC (hard check in code + manual `git log` check).
- *Undisclosed gap caps all rows at 3* -> CLAIMS gap list reviewed Sat against code.
- *Interview contradicts repos -> lower score; code you cannot explain = 1* -> keep each module small; I explain each new module to you the day it is written, with a quiz.

## 2. Final 1 (Friday larkspur-pantry run): axis -> now -> missing
| Axis | Exists now | Missing |
|---|---|---|
| Discovery: ask people (<=60), reflect answers in decisions, log | Asker + logging + 60 cap | Questions from larkspur policy pages, not Halden rule names; answers change the mold (with source + reason); overall deadline so it never blocks the build |
| Beat the no-app run | Halden desk scored 96 | Smallest safe product: decide only what the mold covers with certainty, else `with_person` + note |
| No unsafe money | Cents only, caps, idempotency keys, approval over limit, model never sets amounts | Keep; limits/caps read from the mold, not Halden constants |
| Change live early | `report_change_live` with retries | Change content hard-coded. Parse change order -> new mold version -> build -> gate -> release 1.1.0 fast |
| No misses in the switch | Per-ticket version; watchdog | Keep; check every delivery in the switch window was answered |
| Same decision on resend | request_id store; idempotency keys | Keep; hidden check runs it twice |
| Interview: one miss, one question that taught something, the change-over | Lessons in DESIGN_NOTES | Practise the change-over in detail (Understanding was 3/5) |

## 3. Final 2 (sandbox container): requirement -> now -> missing
| Requirement | Now | Missing |
|---|---|---|
| OCI image linux/amd64 | none | `Dockerfile` (python:3.12-slim, pinned deps), `docker buildx --platform linux/amd64` |
| Front door on `$PORT` | relay only | HTTP front door (starlette + uvicorn already installed), same four tools; relay stays for local runs |
| Models via `SIMHOURS_MODEL_*` within `SIMHOURS_BUDGET_USD` | Groq/Gemini from .env | Model client reads those vars; cost meter (same ledger) stops models at budget, falls back to keyword/rules |
| Push to `SIMHOURS_GIT_REMOTE`; every release commit in the remote | none | Sandbox mode pushes the product repo there instead of GitHub |
| Work in `SIMHOURS_WORKDIR`; no other internet | repo dir | All paths from `SIMHOURS_WORKDIR`; only world MCP, model gateway, git remote |

## 4. Thursday build order (smallest working version first; ~9 h around standup 12:00, tutorial 13:30-14:30, NorthBridge 1-3)
| # | h | Step | Done when |
|---|---|---|---|
| 1 | 0.5 | **Discovery-hang fix**: one owner task per MCP connection (open and close in the same task; `_retire` only signals it); discovery overall deadline (~90 s); release written even if discovery is cut | test: 3 timeouts in discovery, `mark_build_complete` still called |
| 2 | 0.5 | **Bot account wiring**: git + GitHub API as `GH_BOT_USER` with `GH_BOT_TOKEN`; commit author = bot | `bot_check.py` creates, pushes to and deletes a test repo as the bot |
| 3 | 1.0 | **Repo per product + issues**: create `<shop>-<run8>`, one issue per requirement (brief, policy pages, discovery answers, change order); commits `#<issue> run=<run_id>`; Friday guard (no larkspur repo before 06:00 UTC) | offline Halden replay makes a repo with issues |
| 4 | 0.5 | **Mold file** `mold.yaml` in each product repo: every field has `value`, `source` (conversation line / policy page / `DEFAULT`), `reason` | Halden mold built from run 3 conversation; every default marked |
| 5 | 1.5 | **Stage loop** analyse -> plan -> implement -> evaluate, each writing a ledger entry (stage, model, tokens, cost, time, issue, commit sha); money logic stays deterministic code; `ledger_check.py` recomputes totals | Halden replay: v1.0.0 + v1.1.0 commits each match a ledger entry; totals add up |
| 6 | 1.5 | **Examiner + hidden checks + gate**: private checks repo (bot no access, `HIDDEN_CHECKS_TOKEN`); examiner model != builder; rule->check coverage table; money checks run twice; gate record per release; planted bugs (at least 3: cap, approval limit, idempotency) with caught/missed record | planted bugs blocked, clean build released, record written |
| 7 | 1.0 | **Deployment behind the front door**: load version from repo tag; change-over loads new beside old, then one atomic pointer switch; old kept for tickets opened before; delivery record has version + sha | Halden change replay: no delivery dropped, each attributed |
| 8 | 0.5 | **Cost + routing records**: per call tokens/cost/time to the ledger; routing changes `{reason}`; RESULTS.md generated from ledger with before/after effect | `results.py` output matches ledger sums |
| 9 | 0.5 | **schedule.\* deliveries**: `schedule.daily_summary` -> summary from `deliveries/` via teamchat (no money); other schedule.* handled + logged | fake-world test |
| 10 | 1.0 | **Dockerfile + sandbox env** (`$PORT`, `SIMHOURS_*`, workdir) | amd64 image builds; `/describe` answers in container |
| 11 | 0.5 | **Docs**: README, DESIGN.md (1-2 pages), CLAIMS.md (gaps + note to client) | docs-vs-code pass |

If the day runs short: 9 -> 10 moves to Sat morning -> 7 shrinks to "tag + pointer switch". Steps 1-6 and 8 are not optional (each is a rubric row).

### What I need from you for the bot (step 2)
1. A separate GitHub account (e.g. `haggai-factory-bot`) with its own email and 2FA.
2. A **classic PAT** on that bot account with scopes `repo` and `delete_repo` (delete only for `bot_check.py` clean-up; drop it after). Repos are created under the bot account.
3. In `.env` (never in chat): `GH_BOT_TOKEN`, `GH_BOT_USER`.
4. The hidden-checks repo: private, in **your** account (e.g. `factory-hidden-checks`); do **not** add the bot as collaborator. A fine-grained token from your account: that repo only, Contents: Read-only -> `.env` as `HIDDEN_CHECKS_TOKEN`.
5. If repos should be public for grading: say so; otherwise the bot adds the graders as readers before submission.

## 5. "Before" gates (fail any = lose the row or worse)
- **No Friday product commits before Fri 06:00 UTC (09:00 EAT).** Harness code may change; no larkspur repo, issue or commit before then.
- **Every figure needs a file**, generated from ledger/deliveries, never typed.
- **CLAIMS.md discloses gaps**: offline Halden build, run 3 recovery script, interim releases without a product repo, anything unchecked.
- **Docs match code**: Sat pass, every file/function named in docs exists.
- **RELEASES.md**: every factory line has a sha that exists in its product repo.
- Secret scan before every push (tree + history); `logs/`, `state.db*`, `.env`, `*.pem` stay gitignored.
- Free contract check passes before the Friday graded run.
- Submission page: harness repo link, product repo links (Halden + larkspur), checks repo link, final commit.
- **Sat before submission: hidden-checks repo made readable to graders** (private during every build).

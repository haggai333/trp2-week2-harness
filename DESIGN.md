# DESIGN

How the factory turns an order into a served, gated, traceable product. *First draft, 18 Dec 2026.* File and
function names are the places to check each statement; decisions D1-D17 with their reasons are in PLAN_FINALS.md.

## 1. Front door

- **No public server.** Sim Hours reaches us through its relay. `harness/relay.py` keeps `RELAY_POLLERS` long-polls open (default 3: the platform allows 4 waiting polls). Acks and replies go over a second session, so they never wait behind a poll (a health reply once waited 16.7 s behind 4 polls on one session). Each message runs in its own task and is answered with `endpoint_reply`.
- **The contract tools** are in `harness/app.py`: `describe`, `submit_order`, `order_status`, `deliver`, plus relay webhooks such as `approval.decided`.
- **Repeats are safe:**
  - a `deliver` is keyed on its request id: the first result is stored before replying and returned for every repeat (`Store.put_deliver`);
  - an in-flight repeat waits for the first;
  - webhooks are deduped on webhook id and approval id;
  - every write to the shop's systems carries an idempotency key, and the money table refuses a second payment for the same key.
- **The shop's tools** are reached through `harness/world.py`. It resolves our logical names (for example "refund") to the world's real tool names, maps our argument names onto each tool's schema, and retries 503s after 1, 2, 4 and 8 s with the same key.

## 2. Discovery and the mold

- **One topic per question** (`harness/discovery_generic.py`, D17). Halden runs 2-3 showed that people answer short, one-topic questions in the shop's own words. Questions are planned in this order:
  1. one per policy section, in the page's words, sent to the person whose role fits what the section says;
  2. the topics every desk needs: approval limit and channel, what goes to a person, cutoffs and time zone, refunds and credits, success measure, reports and where they go, errors and retries, duplicates, test mode, signature; role questions (to every person: how they handle requests in their area, with the exceptions; then other account types, orders that never arrived, what must always come to the approver, deadlines with day, time and time zone); and to every person "anything a new system usually gets wrong here?". A canned answer ("Ask me about…", "At 09:00: …") is asked once more in other words, within the question limit;
  3. each person's suggested questions.
- **Follow-ups come next:** "ask X" sends the question to X; an amount at a limit, a time without a time zone, an unnamed channel, an exception or a number each get one follow-up.
- **Shop facts known in advance** (`config/shops.json`): for Larkspur Pantry the time zone Europe/Dublin, role hints for Roisin, Declan, Aoife and Tomas, and 60 questions. The configured time zone wins over what the mold read.
- **Budget:** at most 60 questions (counted in the world client, which refuses the 61st) and 240 s (+30 s hard cut). Up to 3 questions are in flight, never two to one person. A rate-limit answer, or an answer slower than 15 s, drops discovery to one question at a time. Unasked questions are logged.
- **Halden keeps its hand-tested question list** (`harness/discovery.py`, D17).
- **Everything is logged** to `conversations/<run>.jsonl`.
- **The mold** (`harness/mold.py`):
  - A model reads the policy pages, every answer and the brief one sentence at a time, and proposes fields.
  - Code accepts a field only if its quote is on the cited line and its value is in the quote, so a model cannot invent a value.
  - Fields the code needs but no source states become `DEFAULT`, with a reason. When a question was asked for a field and no answer stated it, the reason names that line.
  - A change order becomes version 1.1.0, which inherits 1.0.0. The built 1.0.0 is kept as it is; only the change order is extracted (`build_mold(frozen=…)`).
  - Output: `molds/<product>/mold.yaml`.

## 3. Stages, ledger and routing

- **One version at a time** (`harness/stages.py`):
  - `examine` (generic engine only: hidden checks written first, see §4)
  - `analyse`: the mold becomes issues in the product repo
  - `plan`: the files each issue needs
  - `implement`: one commit per issue, each starting `#<issue> run=<run_id>`
  - `evaluate`: the product's own tests, run in the sandbox
  - `gate`
  - `release`: tag `v<version>`
- **The ledger.** Every stage writes one entry to `ledger/<product>.jsonl`: model, tokens, time, list price, billed, commit and issue. Totals are recomputed and never typed. `RESULTS.md` is rendered from the ledger, and `scripts/ledger_check.py` fails if any figure, commit, tag, RELEASES line or gate record disagrees with it.
- **Product repos** are created and pushed by the bot account (`harness/github_remote.py`). The issues get the same numbers as in the product, and `publish()` refuses any commit not authored by the bot.
- **Models read and propose; code decides.** Routing is Groq `gpt-oss-120b` first, then Gemini.
  - That order was set during the interim runs, before calls were measured (DESIGN_NOTES.md; gap in CLAIMS.md).
  - A 429 puts a model on cooldown until its reset time and traffic moves to the next model, so no call is wasted on a model known to refuse.
  - **Budget per run** (`config/budget.json`, $3.00): billed cost per call from `ledger/prices.json`. At the cap, providers that bill more than $0 are skipped: Groq, then Gemini, then the keyword reader or a person. Serving never stops.
  - Every change, with its reason, goes to `ledger/routing.jsonl`. RESULTS.md measures its effect from the 20 calls before and after, and shows each run's billed and list-price cost, cost per delivery and budget remaining.
  - The two switches measured so far (18 Dec) did not make calls slower: mean 1.78 s before and 1.42 s after, then 1.68 s and 1.36 s. Errors went up: 0/18 to 2/16, and 1/20 to 1/7 (RESULTS.md).
- **Engines** (`config/engines.json`):
  - Halden's tickets use deterministic rules (`harness/rules.py`); a model only classifies the customer's intent.
  - Any other shop uses the generic engine. A model proposes a plan from a fixed list of actions, each citing a mold rule, and `plan.validate()` checks it before anything runs:
    - the order or subscription belongs to this customer;
    - money is whole cents, names one order line, and is no more than that line's price x quantity minus what was already paid out on it (and no more than paid minus refunded on the order);
    - an order without lines is priced only from an explicit per-meal price (subscription or a policy page we read; the source is recorded), else a person; a fee line, a customer asking for the whole box or saying it never arrived: a person (amounts a customer names are claims, not facts);
    - a refund under a rule whose resolution is store credit is refused;
    - the same line already has money on an earlier ticket: the ticket is merged into that one and nothing is paid; money keys are order + line + action;
    - above the mold's approval limit ("or more": at the limit too), one approval request first;
    - cutoffs are compared with the virtual time in the shop's time zone (Larkspur: Europe/Dublin, from config);
    - the tool exists and its required arguments are present;
    - customer text that looks like instructions blocks every action with an effect.
  - Anything invalid sends the whole ticket to a person.

## 4. Hidden checks, and how builders are kept out

- **Where the checks live:** a separate git repo, https://github.com/haggai333/factory-hidden-checks, cloned at `~/factory-hidden-checks` on the build machine. Builders are kept from it by Landlock on that machine, not by GitHub permissions; the bot token has no access to it (the bot is not a collaborator and cannot write to it; like anyone, it could read a public repo, but builders never get the token). `gate.outside_builders` refuses a checks directory inside the harness or any product repo.
- **Builders are locked in by the kernel.** Builders are the product tests and anything run on a product's behalf. `harness/sandbox.py` runs them under Linux Landlock:
  - read and write only to the product repo and a private temp directory;
  - read the system and Python;
  - everything else is refused: the hidden checks, the harness and `.env`, other products, the rest of `$HOME`;
  - the environment is rebuilt, so no key reaches them;
  - without Landlock, nothing is built.
- **The checks runner locks itself in too.** It loads the checks, then applies Landlock to itself before importing product code. Product code it runs cannot read the checks (`tests/test_gate.py`, `tests/test_examiner.py`).
- **Who writes the checks:**
  - **Halden products:** checks written by hand (`checks/*.py`).
  - **Generic products** (`harness/examiner.py`, D16): before the build, an examiner model that did not build the mold writes cases per rule (a situation, a plan, the expected outcome). Code then:
    - checks each case's shape;
    - runs each through the harness's own validator and mold, and drops disagreements, recording them;
    - adds boundary cases from the mold's values (exactly the limit and one cent over, paid plus one, another customer, injection, a cutoff one minute before and at).
    
    A second, different model then reviews each case. The cases are committed to the checks repo, and the stage loop sees only counts.
- **The gate** (`harness/gate.py`). A version is released only if:
  - every rule has at least one check that ran;
  - every check passed, and money checks ran twice with the same amounts and idempotency keys;
  - no confirmed examiner contradiction was found (a block needs a second examiner, D9).
  
  Zero checks with rules means refused. When no rule ids exist at all, every sourced mold field is a rule named after the field (`gate.mold_rules`). A mold with no rules is released as `UNVERIFIED: no rules` only when discovery got no real answers; if people did answer, no rules is a bug signal and the version is refused. Records are in `ledger/gate_<product>.jsonl`.
- **Planted bugs** are recorded in `ledger/planted_bugs*.md`. They run automatically after a generic product is released.

## 5. Deployment and traffic

- **Blue-green slots** (`harness/deploy.py`). A slot is one released version, loaded from its release tag (its policy file and the tag's commit).
- **Which code is served.** The harness never runs product code. A tag is served only if its engine files are byte-identical to the harness's engine (D14), so serving means the tag's code with the tag's values.
- **Every delivery is attributed.** `deliveries/<run>.jsonl` names the `served_by_version`, commit, tag and source (`repo-tag` or `builtin`) for each delivery.
- **The fallback.** If a version has no released tag (discovery cut, build over budget, gate refused), the harness's builtin slot serves, and the record says so with the reason.
- **Engine-specific serving.** The generic desk reads the served tag's `mold.json`.

- **Practice before live.** During the build only the practice copy (factory token) is used: app-token calls are refused until `mark_build_complete`. Generic shops get smoke tests on the practice copy: reads, then one write per tool the mold uses, with real ids and `practice:` keys; failures are recorded as build findings in `ledger/practice_<run>.jsonl`; `practice_reset` always runs afterwards (`harness/practice.py`).

## 6. Change-over

1. A change order starts the 1.1.0 build: mold, then stages, then gate.
2. The switch waits up to 35 s for it (`CHANGE_BUILD_S`, D13), then loads the new slot beside the old one and moves the live pointer in one write.
3. Tickets arriving meanwhile wait up to 40 s for the switch.
4. Tickets opened before the change's effective time are still served by 1.0.0, and all later ones by 1.1.0.
5. If the build takes longer, the builtin 1.1.0 slot serves at once. When the build releases, a second switch moves serving onto the tag (`_late_slot`).
6. `report_change_live` is sent after the switch.

Traffic never stops. The longest wait for a delivery is the switch wait.

## Larkspur runs 1 and 2: what changed and why

Scores are from the Sim Hours run pages; causes are from the runs' own files (details in [DESIGN_NOTES.md](DESIGN_NOTES.md)).

| between | change (commit) | why (run file) |
|---|---|---|
| run 1 → run 2 | money priced from the order's lines; duplicates merged and paid once; "€300.00 or more" read as an inclusive limit; credit-only rules refuse refunds; subscription lookup built from the real schema (`16abb82`, `8f6064b`, merged `53fb1ce`) | run 1 paid a whole box for one meal (LK-10), paid a duplicate twice (LK-15/16) and called `orders_get_subscription` with `{}` because the schema needs `subscription_id` (`deliveries/01a28ee5-e2b8-76a4-8d4f-a0d9feab6b1a.jsonl`, `docs/world_tools_01a28ee5-e2b8-76a4-8d4f-a0d9feab6b1a.json`) |
| run 2 → run 3 | approvals deduped per run (`approval:<run>:<id>`); "never arrived" = one order-level refund (`4ebc3e0`) | run 1 recorded this run's ap_1..ap_5 as "already processed" (9 deliveries), run 2 did it again for ap_1 (2 deliveries) (`deliveries/` of both runs) |
| run 2 → run 3 | with no rule ids, every sourced mold field is a rule; no rules while people answered is refused, not released UNVERIFIED (`0d3f37f`) | run 2 released v1.0.0 "UNVERIFIED: no rules" with 13 sourced fields (`molds/larkspur-pantry-01a28f13/mold.json`) |
| run 2 → run 3 | a change order keeps the built 1.0.0 (`3de698d`) | in both runs the rebuild re-read `full_refund_days` as 30 (built: 7), so v1.1.0 failed its own product test and was never gated (product repos on GitHub: `142cf8b`→`fb8ea54`, `b070620`→`46cc24c`) |
| run 2 → run 3 | watchdog answers "deferred" at 40 s instead of 50 s; a rule cited by its sentence maps to its field (LK-32); role questions and one re-ask on canned answers (`0d3f37f`) | run 1: 10 endpoint timeouts in the post-change burst, replies took 11-15 s; discovery 57 with 16 of 20 answers canned (`conversations/01a28ee5-e2b8-76a4-8d4f-a0d9feab6b1a.jsonl`) |

All merged in `08bcac0` before run 3.

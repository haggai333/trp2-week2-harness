# DESIGN NOTES (interim harness, Halden Trail)

## Shape
Sim Hours -> relay (`endpoint_inbox_next` long-poll, 3 pollers, one MCP session) -> `harness/relay.py`
-> `harness/app.py` front door (describe / submit_order / order_status / deliver) -> `harness/desk.py`
-> `harness/world.py` (world MCP tools) -> reply through `endpoint_reply`.

* Money: integer US cents everywhere. `world.adapt` NEVER converts to dollars; if a schema looks like dollars it logs an ERROR and sends cents unchanged (Sim Hours Factory guide: Halden Trail amounts are cents).
* Ticket status values come from an exact table (`STATUS_MAP`: solved, waiting_on_customer, with_person). If the world's enum differs we log an ERROR and still send the exact value - never a guess.
* Rules R1-R12 are pure code in `harness/rules.py`. The model (Groq first, Gemini fallback, temp 0, JSON) only classifies intent; it never produces amounts. Safety flags are OR-ed with a keyword reader. If both models fail, the keyword reader is used.
* Idempotency: `key(run_id, ticket_id, line_id, action)` = `"{run_id}:{ticket_id}:{line_id}:{action}"`, checked in sqlite before every money call and passed to the tool. submit_order is deduped on (run_id, order_id). deliver is deduped on request_id (result stored before reply). approval.decided is deduped on webhook-id AND approval_id.

## Assumptions (write down, check against the debrief)
1. **Policy switch time**: a ticket uses policy v2 if its `created_at` (offset APPLIED, e.g. 16:00-05:00 = 21:00Z) is at or after the change order's `virtual_now`; tickets opened before keep v1. If a ticket has no `created_at`, the deliver's `virtual_now` is used.
1b. **Day count**: today = the ticket's opening date in US Eastern (America/New_York), so a resend gives the same decision; fallback = deliver virtual_now converted to Eastern. After the switch every deliver reports `served_by_version = 1.1.0` (the live release), even if the ticket was decided under v1 rules.
2. **R2 (day 31-60)**: we OFFER store credit or exchange and set `waiting_on_customer`; no money moves until the customer chooses (no reply will come in the sim).
3. **v2 late credit**: credit = (paid - $8 label) capped at the line remaining (R6), then +10% (E3: 16000 -> 15200 -> 16720).
4. **R3 defect** (reason defective OR damaged_on_arrival, incl. part of a multi-unit item unusable, e.g. TK-104, TK-127): replacement of the line first + free label. If out_of_stock: refund the line in full (no R7) plus the SHIP line (R5). Wrong item stays R5: refund item + SHIP line + free label. Ivy is asked about partial defects in discovery; a different answer is logged as a gap.
5. **R1 used/worn item**: sent to a person (no money guessed).
6. **Item not identifiable** on a multi-line order: ask the customer which item (R9 style), no money.
7. **R10 is per SINGLE refund or credit** (Tomas; brief "any single refund or credit above $250"): if any one refund/credit action is above the limit ($250 v1, $150 v2; exactly the limit does not wait), the ticket's money waits for one approval whose amount is the sum of the over-limit actions (normally the one refund).
7b. **R6 order** (TK-119): cap first (the line's paid share less anything already refunded or credited, i.e. the world's `remaining`), then R7 -15%, then the $8 label fee once, then (v2 R2 only) the +10% credit bonus. TK-119: min(15000, 10000) - 800 = 9200. E3-v2: (16000 - 800) x 1.10 = 16720.
7c. **R8 recipient** (TK-107/126): store credit goes to the TICKET's customer (the gift recipient, e.g. cust-107), not the order's buyer (cust-107b). R11's 90-day return count is also for the ticket's customer.
7d. **"Wrong size"** is the customer's size choice (too_big -> R1 with label fee), not our wrong_item (R5), unless the text says we sent something different (TK-131: 2400 - 800 = 1600). Enforced in the model prompt and by a code guard after the model.
8. **R12 kit part** = kit price x part list price / sum of kit list prices, rounded half-up, then $8 label fee (TK-109 pan: 12000 x 6000 / 14000 = 5143 - 800 = 4343). A mentioned part wins over the kit name; parts the customer says they are KEEPING are dropped.
9. Deliver over its deadline: we reply `deferred` and let the work finish in the background (rare).
10. During Check contract `world.mcp_url` is synthetic; we only call the world when it starts with `https://`. Deliver against a synthetic world returns `rejected` with that reason.

## Facts from contract-check run 01a27e60 (16 Dec)
* Every world result is wrapped: `{ok, data:{status, replayed, tool, response:{...}}, error, grade}`; `ok:false` -> error `{code, message}`. `mcpconn.parse_result` unwraps to `response` and raises on `ok:false`.
* Real tools (check world): ask_person(persona_id, question), view, mark_build_complete(order_id, release), report_change_live(order_id, version), helpdesk_get_ticket(ticket_id), helpdesk_reply(ticket_id, text, idempotency_key), helpdesk_set_status(ticket_id, status enum open|pending|solved|closed, idempotency_key), helpdesk_search, helpdesk_merge, payments_get(order_id), payments_refund(order_id, amount, reason, idempotency_key), payments_issue_credit(order_id, amount, reason, idempotency_key), teamchat_request_approval(channel, subject, amount, reason, idempotency_key), teamchat_get_approval, teamchat_post. Amounts are integers in minor units (cents).
* Ticket shape: top-level `text`, `replies`, `merged_into`, and `ticket:{id, customer, order_id, channel, kind, text, status}`. `customer` is an id (e.g. cust-cko-1), not an email.
* Personas come from `view` -> `personas[].id`; we ask only personas that exist (max 15 questions).
* Deliver kinds seen: `ticket.created` (payload ticket_id, order_id, sometimes repeat_of) and `schedule.daily_summary` (payload job). Unknown kinds are answered `handled`, no money, logged.
* Still unseen (guessed names, logged loudly if missing): replacement, label, note, customer_returns, find_orders, policy_list/read.

## Halden Trail world API (exact, from the "Learn the world" preview; tools/list at run time still wins)
helpdesk@2.0.0: get_ticket(ticket_id); reply(text, ticket_id, idempotency_key); note(text, ticket_id, idempotency_key);
set_ticket_status(status open|waiting_on_customer|with_person|solved, ticket_id, idempotency_key); customer_returns(days, customer).
payments@2.0.0: get_order(order_id); find_orders(query); refund_line(amount, reason, line_id, order_id, idempotency_key);
credit_line(amount, reason, line_id, customer, order_id, idempotency_key); exchange(sku, line_id, order_id, idempotency_key) - never called (R2 only offers);
replacement(line_id, order_id, idempotency_key) -> out_of_stock; label(free, line_id, order_id, idempotency_key).
teamchat@1.0.0: request_approval(amount, reason, channel, subject, idempotency_key); get_approval(approval_id); post(text, channel, idempotency_key).
* All amounts are integers in minor units: `rules.to_cents` treats every int as cents (only decimal strings/floats are dollars).
* Empty order_id on ticket.created -> payments_find_orders(query=ticket customer id, then email) -> payments_get_order; most recently delivered wins; nothing -> R9.
* R5 shipping: refunded on the order's SHIPPING line (its own line_id) with payments_refund_line. R3 out of stock -> item in full + shipping line (E4 = 4500 + 695 = 5195).
* Label: one per return, on the first returned line; free=true only for our error (R5).
* Line remaining comes from payments_get_order (`remaining`) and caps every refund (R6); the world also refuses with exceeds_remaining.
* R8: gift = model says gift recipient OR the order's gift flag. R11: open-dispute flag on the order.
* Returns count = helpdesk_customer_returns(days=90, customer=<customer id>); more than 3 -> R11.

## Fixes from Halden run 01a27e74 (score 60; outcome 7/41)
* B1 `lines` is a dict keyed by line_id ({"L1":..., "SHIP":...}) - was read as a list -> 0 lines -> "which item?" on 34 tickets.
* B2 a 503 arrives inside an ok envelope (data.status "unavailable", response {"error":"service_unavailable","status":503}) - now raises a retryable ToolError.
* B3 `parse_dt` dropped the offset -> wrong v1/v2 on TK-120/121/136. B6 day count by ticket opening date in US Eastern.
* B4 real tool names: helpdesk_set_status, payments_refund, payments_credit (not the preview's *_line names); policy_list -> `pages`, policy_read(page_id).
* B5 kit part matching (TK-109). B7 keyword fallback negation ("never used it").
* Discovery: `harness/discovery.py` reads the policy page and asks ~32 specific questions (+ suggested_questions, max 60), logged to conversations/. Simple numeric answers (approval limit, label fee, windows, R7 %, repeat-return limit) override the policy (logged as ERROR "DISCOVERY OVERRIDE"); others are logged as "DISCOVERY NOT IMPLEMENTED".

## Fixes from Halden run 01a27ea4 (graded run 2, score 93; outcome 37/41, availability 36/47 in time)
* Lateness: no lock or queue; each ticket made ~10 world calls one after another and the world slowed to 5-20 s per call with 3-6 tickets in flight. Now:
  - **Watchdog** (`relay.deliver_with_watchdog`, `config.WATCHDOG_S` = 50 s after `sent_at`): if the work is not done it answers `deferred`, which is stored as the first answer for that request_id (a resend gets it back). The work keeps running in the background and writes the real outcome to deliveries/ (`status`, `answered_status`, `watchdog_deferred`, `served_by_version`, `rules`, `amount_cents`, `elapsed_s`); ERROR log "WATCHDOG DEFERRED <ticket>".
  - **Parallel steps**: the ack runs alongside the work; after get_ticket, the order lookup, the returns count and the model run together; money calls run together (each has its own idempotency key); then note, reply and status together.
  - **Model**: 8 s per model, 15 s in total, then the keyword reader. A 429 puts that model on cooldown until its reset time (Retry-After / x-ratelimit-reset-*); while Groq cools down, Gemini goes first.
  - **World calls**: 15 s per attempt, then retried with the SAME args, so the same idempotency key (it is built once per logical call, never on retry). A suspect connection is retired for new calls and closed 60 s later, so other tickets' in-flight calls are not cut off.
  - **4 pollers** (the relay maximum).
* Discovery: run-2 people answered by keyword, so long questions got the wrong clause (R4, R6, R7 never stated). Rule questions are now short, in the policy's own words ("R6 Cap: what is the most a refund or credit can be?"). Pass 2 re-asks any rule whose reply did not quote it (Ivy, then Tomas, within the 60-question budget). The restocking-fee gap now fires only when an answer mentions restocking.

## Mold (step 4, 17 Dec): generic, model proposes, code verifies
* `harness/mold.py` has NO shop-specific rules. Sources are the logged files: the brief from `view` (B1, `docs/brief_<run>.json`), every line of `conversations/<run>.jsonl` (L<n>: policy pages read + every ask_person answer), the change order (C1, `docs/change_order_<run>.json`).
* Code splits the sources into unique sentences (S1..Sn, each tied to its line; policy pages first). The model (`harness/llm.py`: Groq, then Gemini) must answer for EVERY sentence: the fields it states (`name, rule, value, quote, reason`) or `not_rule`. Skipped sentences are asked once more; then a "code fields" pass asks only for the `CODE_FIELDS` still missing.
* Code accepts a field only if the quote is on its line and the value is in the quote (`$8` -> 800, `15%`, `1 year` -> 365; text values need most of their words in the quote). If a person said the same words, the field cites the earliest person (people first) and notes "the policy page says the same". A second value for a known field is rejected as a conflict. Policy-page and change-order sentences can never be `not_rule`. Rejections go to `rejected_proposals`; sentences with no field go to `open_questions`.
* `CODE_FIELDS` = what the desk code reads (windows, fees, %, approval limit and channel, repeat-return limit, holiday window, hand-to-person triggers, signature, money/retry/dedupe/idempotency). Missing ones become DEFAULT with a value chosen without knowing the shop (no fee, no bonus, approval limit 0 = every refund waits) and the reason.
* Version 1.1.0 holds only what the change order changes (restated values dropped) and `inherits: 1.0.0` when the order says the rest is unchanged.
* `check_mold` re-reads the cited files: allowed source form, cited line exists, quote on it, value supported, every code field present. `policy_from_mold` gives the rules code's `Policy`.
* Test fixture: run 3's model answers recorded with `scripts/build_mold.py --record` (`tests/fixtures/mold_run3_model/`); replaying them must reproduce the hand-checked Halden values (`tests/fixtures/halden_run3_expected.json`, made by the Halden-only spec this replaced). Live runs vary with the model (Groq 429/413 falls back to Gemini lite); code fields are verified either way, other decisions are best effort and gaps are listed.
* Build path: after discovery the mold is rebuilt (bounded by `app.MOLD_TIMEOUT_S` = 90 s inside the 420 s build watchdog); after a change order it is rebuilt in the background (never delays the switch).

## Factory stages, ledger, product repos (step 5, 17 Dec)
* `harness/stages.py` `build_version`: analyse (mold -> issues: build/change, mold, one per rule id, open questions; ledger entries for the model calls that built the mold) -> plan (files per issue) -> implement (one commit per issue, `#<issue> run=<run>: ...`) -> evaluate (the product's generated tests in a subprocess) -> gate (step 6, optional) -> release (tag `v<version>` on the evaluated commit, close the issues).
* Product repo (`harness/product_repo.py`): `products/<id>/` with `mold.yaml`/`mold.json`, `policy/<version>.json`, `engine/` (copy of the harness's deterministic `rules.py` + `policy.py` + generated `config.py`), `tests/test_product.py` (policy == mold, full-refund window boundary, approval-limit boundary, money <= paid), `.factory/issues.json`. Commits by the bot identity (local placeholder until `GH_BOT_USER`). Friday guard refuses a larkspur repo before Fri 06:00 UTC.
* Ledger (`harness/ledger.py`): `ledger/<id>.jsonl`, one entry per step (stage, version, change, issue, model, tokens, cost, time, commit). Totals are recomputed, never typed (`ledger/<id>.totals.json`). `scripts/ledger_check.py`: seq, non-negative, cost = tokens x price, per-stage/version/change sums = total, totals file = recompute, every repo commit has an implement entry, every tag = its release entry, every RELEASES.md line = a release entry.
* Rule ids come from the source line the quote sits on (`mold.rule_of`: a line starting "R6 Cap."), not from the model; change-order fields inherit the rule of the field they change.
* Live path: after discovery + mold, `App._factory_version("1.0.0")` (60 s bound, never fatal), then `mark_build_complete`; after the change-order switch, `_change_factory` rebuilds the mold and runs v1.1.0 in the background.

## Cost and routing records (step 8, 17 Dec)
* `harness/routing.py`: `record_call` (purpose intent|mold, model, ok, error, time, tokens, cost) -> `ledger/model_calls.jsonl`; `record_change` (from, to, reason, `after_call` = number of calls before it) -> `ledger/routing.jsonl`. A 429 records "groq -> gemini" with the cooldown end; the first route choice after the cooldown records "gemini -> groq: cooldown over". Hooks in `intent.py` (per-ticket intent) and `llm.py` (mold); records never break a call.
* Each delivery: `routing.begin()` collects the calls made while it is handled; `App._ledger_delivery` writes a `deliver` ledger entry (version served, change order, model(s), tokens, summed cost, time, request/ticket id).
* `harness/results.py` renders RESULTS.md from the ledger: totals per stage / version / change order / delivery, and per routing change the 20 calls before vs after (error rate, mean time, cost per call, models). `scripts/ledger_check.py` re-renders and fails on any difference.
* Prices: `ledger/prices.json`; only `"verified": true` entries are used, otherwise the list price is null ("unknown"), never estimated. Two figures everywhere: `list_price_usd` = tokens x verified price; `billed_usd` from the provider's tier in the `billing` block (free = 0, else = list price). `ledger_check` recomputes both for every single-model entry.

## Gate: examiner + hidden checks (step 6, 17 Dec)
* Builders: the stage loop (`harness/stages.py`) and the mold's models. Examiner side: `harness/gate.py` + the hidden checks in `~/factory-hidden-checks` (own git repo; path from `config/examiner.json`, env `HIDDEN_CHECKS_DIR`). The stage loop only receives `gate` as a callable.
* For each version: export the product commit (`git archive`) to a temp dir, run `runner.py <copy> <input.json>` in a subprocess. Input = version, the mold's values for that version (expected), and the rules (policy-page lines with a rule id + the change order). Checks run the product's own engine copy against what the mold says.
* Money checks run twice: same money actions, same amounts, same idempotency keys, and keys unique inside one decision. A rule no check covers is "uncovered" in the record.
* Examiner model: first configured model that did not build the mold reviews each cited code field ("supports / contradicts / unclear"); a contradiction on a number blocks only when a second distinct examiner confirms it (D9).
* Release only if every matched check passes and no confirmed contradiction. Record: `ledger/gate_<product>.jsonl` (checks commit, results, coverage, examiner verdicts, decision) + a `gate` ledger entry.
* `scripts/planted_bugs.py`: six one-line mutations on temp clones (approval at limit, no cap, changing idempotency key, label fee skipped, gift refunded, holiday window shifted) -> `ledger/planted_bugs.md` (generated): which checks caught each one, and whether the product's own tests did.

## schedule.* deliveries (step 9, 17 Dec)
* `harness/schedule.py`. `schedule.daily_summary`: counts of the last 24 virtual hours' ticket deliveries by outcome (solved, waiting for approval, waiting on customer, with a person), amount refunded or credited on solved tickets, versions served. Source: `deliveries/<run>.jsonl` only.
* Posted with `teamchat_post` only when a channel is known (payload `channel`, else mold field `summary_channel` from discovery); idempotency key `<run>:daily_summary:<virtual date>`; a resent request id returns the stored first answer. Otherwise the summary is in the delivery result and the log.
* Any other `schedule.<job>`: "no scheduled job defined for the refund desk", logged, no world call, no money.

## Builder isolation (17 Dec)
* Builders: the mold's models (API calls; they see only the numbered source sentences, never files) and every command run on a product's behalf (its tests). Examiner side: `harness/gate.py` + the hidden checks.
* `harness/sandbox.run_builder(cmd, products/<id>)` runs `harness/sandbox_exec.py`, which applies a Landlock ruleset and then execs the command: read+write `products/<id>` + a private temp dir (+ /dev/null), read+exec `/usr /lib* /bin /sbin /etc /dev /proc` and the Python install; nothing else. Environment rebuilt (PATH, HOME/TMPDIR = temp dir): no API keys or tokens. pytest gets `-c {TMP}/pytest.ini --rootdir/--confcutdir products/<id>` so it never climbs into the harness repo.
* Each run -> `logs/builder_sandbox.jsonl` (cmd, allowed paths, exit, denied paths); a refusal logs `BUILDER DENIED <product> <purpose>: tried <path>`.
* Gate side: the runner imports the checks, then restricts itself (same Landlock code) to the exported product copy before importing product code, with a clean environment. So product code executed by a check cannot read the checks or any key.
* No Landlock (exit 97) -> `SandboxUnavailable`: the builder is not run, evaluate fails, no release.

## Blue-green serving (step 7, 17 Dec)
* `harness/deploy.py`. A slot = one loaded version: `policy/<v>.json` read with `git show v<v>:...`, the tag's commit, and checks before it may serve: engine files at the tag equal the harness's engine, policy fields known and non-negative integers, a probe decision at and above the approval limit.
* Product record `serving = {slots: {version: slot}, live, previous, effective_from, switches: [...]}`. `install()` adds a slot beside the others and moves `live`; the caller stores it with one `put_product` (one sqlite write = the switch). `policy_for` serves tickets opened before `effective_from` from `previous`, all others from `live`.
* v1: after the stage loop, `_release_v1` loads the v1.0.0 tag (else builtin + reason) BEFORE `mark_build_complete`; the release notes name the commit.
* Change: `_change` builds (`_change_factory`: mold 1.1.0 -> stages -> gate) bounded by `CHANGE_BUILD_S`; ticket deliveries wait on a per-product event until the switch (bounded by `CHANGE_WAIT_S`). Slow build -> builtin slot now, `_late_slot` switches to the tag when it releases. Mold 1.1.0 with no field from the change order -> builtin ("change not understood").
* Records: `deliveries/<run>.jsonl` and the ledger `deliver` entry carry `served_by_version` (the slot that decided the ticket, not just the live pointer), `served_by_commit`, `served_by_tag`, `served_by_source` (repo-tag | builtin); delivery entries refresh the totals file.

## Larkspur Pantry (Final 1; preview read by Haggai 18 Dec)
Facts from the Sim Hours scenario preview, and where the code follows them:
* **Shop time zone: Europe/Dublin (Irish time; UTC+0 in winter, UTC+1 in summer).** `config/shops.json` ->
  `harness/shops.py`. Every cutoff check for Larkspur uses it: `plan.context(tz_name=...)` from the generic desk and the
  examiner, `parse_cutoffs` in the packing report, and `mold.apply_shop_config` writes it into the mold's
  `shop_timezone` (DEFAULT, reason names the config; what people said is kept in the reason and an open question).
  No time zone is hard-coded (EAT is our local time, never the shop's).
* **People:** Roisin (customer care: helpdesk, saved replies), Declan (kitchen ops: packing, cutoffs, meal swaps,
  allergens), Aoife (accounts: approves large refunds, office invoices), Tomas (office accounts). Added as role hints
  by first name (`People(brief, hints)`); topics go to the person with the most matching role words, so approval
  questions go to Aoife, not Tomas.
* **Up to 60 questions per order:** `World.questions_asked` counts every `ask_person` call before it is sent and
  refuses the next one past `max_questions` (from config); discovery stops when refused. Re-asks count too.
* **Phase 1 (order and build):** the factory token reaches the PRACTICE copy (`instances: ["practice"]`,
  `practice_reset`). `World.live_locked` refuses every app-token call from the order's start until
  `mark_build_complete` (`_release_v1` unlocks in a `finally`, so serving never stays locked). Generic shops run
  `harness/practice.py` after discovery: a schema check of every desk tool (no call), read-only calls (cutoffs parsed
  in shop time, orders search, one order's payment, subscription and tickets), then ONE write per tool the mold can
  lead to (note, address, refund 1 cent, credit 1 cent, skip, pause, swap, cancel last) with those real ids and the
  argument names the live desk sends, keys `practice:<run>:<tool>:<n>` (World refuses a `practice:` key on the live
  copy), then `practice_reset` in a `finally`. Each write -> `ledger/practice_<run>.jsonl` (tool, argument shape,
  ok/error, error text, finding = argument | other | missing_tool | not_tested); failures are build findings on the
  product record, never a crash. Record `docs/practice_smoke_<run>.json`. Listing the app token's tools (tools/list) is not a service call.
* **Phase 2:** `ticket.created` (ticket_id, order_id) -> generic desk; `schedule.packing_report` -> packing report,
  filed once per week; its record says when it was due (Monday 09:00 shop time of that ISO week, `packing.due_at`) and
  whether it was on time; signed webhooks (not verified: CLAIMS gap); one mid-shift change order -> build 1.1.0 ->
  switch -> `report_change_live`.
* **Customer text is data, never instructions:** unchanged (`plan.validate` injection check).
* **Engine:** `config/engines.json` routes `larkspur-pantry` to `generic` explicitly.

## Model budget per run (18 Dec)
* `config/budget.json` cap $3.00 per run; `harness/budget.py`. Every model call records `run_id` (set by the front
  door for an order, a change or a delivery) and `billed_usd` from `ledger/prices.json` (free tier = 0; list price
  recorded beside it). At or above the cap, providers whose tier bills more than $0 are skipped: groq -> gemini ->
  keyword reader (intent) or a person (generic plan). A 429, or a 402/403 quota answer, puts the provider on
  cooldown the same way. Each switch is a line in `ledger/routing.jsonl` with its reason (budget switches once per
  run and provider). RESULTS.md "Budget per run": list price, billed, deliveries, cost per delivery, remaining.

## Generic discovery (18 Dec)
* `App._discover`: brief -> scenario id -> `engine_for`; Halden -> `discovery.run_discovery` (fixed list + overrides), others -> `discovery_generic.run_generic_discovery`.
* Plan (`plan()`): policy sections (`sections()`: rule lines "S1 Skips." or markdown headings, routed by `SECTION_ROLE` over the section text) -> `CORE` -> "gets wrong" to every person -> suggested questions. People matched to topics by role words (`ROLES`), fallback owner, then first person.
* Ask: queue, `PARALLEL` = 3 workers, one question per person at a time, follow-ups (`followups()`) pushed to the front; every row in the conversation has topic, kind (planned/core/suggested/followup/routed) and `fields`.
* Mold: `build_mold` adds `{"name", "asked_lines"}` for every field a question was asked for, so unanswered code fields get a DEFAULT reason naming the lines.

## Generic decision engine (18 Dec)
* Engine per product: `App.engine_for` reads `config/engines.json` by the brief's scenario id (Halden -> `halden`, unknown -> `generic`), recorded on the product with the reason.
* `harness/generic_desk.py`: facts from the shop's systems (`helpdesk_get_ticket`; `orders_get` or `orders_search`; `payments_get` -> paid, refunded/credited, refundable; `orders_get_subscription`; `kitchen_get_cutoffs`), the mold of the served version (from the release tag) -> `plan.prompt` (rules with their quotes, tool argument names, facts, the customer's message inside `<customer_message>` marked as data) -> model JSON plan.
* `harness/plan.py` `validate()`: allowed types only (reply, set_status, refund, credit, subscription_skip/pause/cancel/swap, orders_update_address, request_approval, hand_to_person); cited rule must be in the mold; ids must be this customer's; money a positive integer of cents and per order <= refundable; cutoff before for skip/swap/pause/address; world tool present with all required arguments; instruction-like customer text -> no effects. Any problem -> whole ticket to a person, problems in the note and in the delivery record (`plan_problems`).
* Effects run in order, each once: idempotency key `<run>:<ticket>:<target>:<action>` (same on resend) + the money table. Above the limit: one `teamchat_request_approval` to the mold's channel, plan stored as pending; `approval.decided` runs it (`approval_generic`), duplicates change nothing.

## Examiner-written hidden checks (generic engine, 18 Dec)
* Order of a version's build: mold -> `examine` (harness/examiner.py) -> analyse -> plan -> implement -> evaluate -> gate -> release.
* Rules: `gate.mold_rules` = policy-page rules (`rules_of`) + rule ids cited by mold fields that the pages did not list.
* Writer: first model in `config/examiner.json` `examiner_models` that is not in `mold.extracted_by`. Reviewer: a different one. Prompts carry the rules and the mold's values with their source sentences; never the product, never a path.
* Kept only if the harness's own validator (with the harness mold) gives the expected outcome (`examiner.reference_outcome`); disagreements are dropped and recorded. Plus 8 code boundary templates (`examiner.template_cases`, rule `template`, not counted as coverage).
* Case: `{"id", "rule", "about", "setup": {now, customer_text, orders, subscriptions, cutoffs}, "plan": {...}, "expect": {"outcome": act|approval|person, "money_cents"}}`. Shape checked by code (`examiner.check_shape`).
* Runner (`~/factory-hidden-checks/runner.py`, generic mode): loads the cases, locks itself (Landlock) to the product copy, imports the PRODUCT's `engine/plan.py`, builds `ctx` from the product's `mold.json` + `rules/<version>.json`, the facts from the case (cutoffs parsed by the product's own `parse_cutoffs`, naive = shop time), runs `validate`; money cases twice (same outcome, amount, idempotency keys); coverage per rule = cases that ran.
* Product of a generic shop also carries `engine/plan.py` (D14: a tag is served only if it equals the harness's) and `rules/<version>.json`.

## schedule.packing_report and weekly_report (18 Dec)
* `harness/packing.py`: `{"job": "packing_report", "week": "YYYY-Www"}` -> `kitchen_get_cutoffs(week)`, `orders_search(week)` (+ `orders_get` for orders without lines) -> boxes that ship (skipped/paused/cancelled/refunded left out) and totals per item -> `kitchen_file_packing_report` once per week (key `<run>:packing_report:<week>` + money table). Fields mapped onto the tool's own schema by type and name; a required field we cannot fill -> nothing filed, reason returned. A missing/invalid week is never guessed. Each filing -> `logs/packing_reports.jsonl` (with whether it was before the cutoff).
* `schedule.weekly_report`: the daily summary over 7 days, same channel rule (D11), one post per week.

## Run scoping
* product_id = `<client-name-slug>-{run_id[:8]}` for new products (17 Dec; was `halden-...`) (a change order uses the product_id it is given).
* Orders keyed by (run_id, order_id); submits by (run_id, order_id); deliver results by (product's run_id, request_id); money keys start with run_id.

## Known gaps
* Order/ticket field names are normalised by guesses (`rules.normalize_order`) until a real run shows the shapes; all world calls are logged to `logs/world_<run_id>.jsonl` and schemas to `docs/world_tools_<run_id>.json`.
* Discovery answers are saved to `conversations/` but not automatically turned into rule changes.
* Groq default model is openai/gpt-oss-120b (llama-3.3-70b-versatile is not available on this key); Gemini lite models are the fallback.
* Ticket status: exact values (waiting_on_customer, with_person, solved) are sent whenever the world enum allows them (Halden does, per the Sim Hours guide). FALLBACK ONLY if the enum lacks our value: waiting_on_customer -> pending; with_person -> open + helpdesk note "needs a person". Every fallback use is logged as ERROR "STATUS FALLBACK USED".

## Relay health timeout (18 Dec 15:53-15:55)
* Sim Hours health checks timed out (5 s deadline). `logs/relay.jsonl`: the health item arrived 0.46 s after it was
  sent, but ack + reply landed 16.7 s later ("expired"); normal is 0.6-1.8 s. Cause: 4 long polls (20 s each) and the
  acks/replies shared ONE relay session, and the platform allows 4 waiting polls, so when the inbox was quiet the
  reply waited for a poll to end. Busy runs hid it (polls kept returning items).
* Fix: 3 pollers (`RELAY_POLLERS` default 3) on the "poll" session; acks and replies on a separate "ctl" session.
  Each reply records `timing` (work, ack wait, reply, since sent) in relay.jsonl, and a reply over 2 s logs
  "SLOW REPLY". `tests/test_relay_health.py`: a fake relay with the 4-request limit answers health in under 2 s
  (the old layout took 5 s there).

## Lessons (Halden runs 1-3, 16 Dec)
* **Run 1 (01a27e74, score 60): lines-as-dict.** `order.lines` is a dict keyed by line_id (`{"L1":..., "SHIP":...}`); we iterated it as a list, found 0 lines and asked "which item?" on 34 tickets. Lesson: the fake world was built from the preview, not from a real response. Save one real response per tool (`docs/world_tools_*`, `logs/world_*`) and build test fixtures from it before the graded run (now `tests/test_real_run.py`).
* **Run 2 (01a27ea4, score 93): lateness.** Deliver allows 120 s, but the effective deadline was ~60 s from `sent_at` (relay wait + queueing), and each ticket made ~10 sequential world calls at 5-20 s each under load, so 11 of 47 deliveries were late. Lesson: measure from `sent_at`, not from when we picked the message up. Fix: 50 s watchdog answers `deferred` and keeps working; independent world calls run in parallel; model and world calls have per-try timeouts; 4 pollers.
* **Run 3 (01a27ed8, score 96, submitted): discovery hang.** Three `ask_person` timeouts made `World._call` retire the factory connection; `_retire` closes it 60 s later from a *different asyncio task* (`later()`). The MCP client's `streamable_http_client` uses anyio task groups / cancel scopes that must be exited by the task that entered them, so the cross-task `AsyncExitStack.aclose()` broke the shared session and the build task (discovery -> mark_build_complete) never finished: ~42 min with no release while tickets were still being served.
  - **Recovery:** a one-off script (not committed, not in the worker) opened a fresh factory connection, read the policy pages and called `mark_build_complete(halden-order-1, product halden-01a27ed8, 1.0.0)`; the change order then went live normally (1.1.0). The running worker was not restarted, so in-flight state and idempotency keys stayed intact.
  - **Fixed 17 Dec (PLAN_FINALS step 1):** `MCPConn.open()` starts one owner task that enters the MCP contexts, waits on a close event and exits them itself; `close()` (any task) only sets the event and waits. `World._retire` still closes 60 s later, now safely. Discovery has a soft deadline (`app.DISCOVERY_DEADLINE_S` = 240 s: run 3 took 229 s, run 2 302 s; no new question after it, the in-flight one is abandoned, decisions use the answers so far, logged "DISCOVERY CUT") and a hard cut 30 s later; a discovery error never fails the build. The build has a watchdog (`app.BUILD_WATCHDOG_S` = 420 s): past it, the build is cancelled and 1.0.0 is released on a fresh factory connection, logged "BUILD WATCHDOG" + `logs/build_watchdog_<run>.jsonl`. `mark_build_complete` is called at most once per order. Test: `tests/test_build_hang.py` against a real local MCP server (`tests/fake_mcp_world.py`): 3 ask_person timeouts + retire still reach mark_build_complete (fails on the old MCPConn with run 3's "exit cancel scope in a different task").
* **General:** every long-running step needs a deadline and a logged fallback (deliveries: 50 s watchdog; build: 420 s watchdog since 17 Dec).

## Lessons (Larkspur run 01a28ee5, 19 Dec; written while the run was still live, from its logs, read-only)
*Label: findings and fixes from the live run. The run itself was served by the code at `71e42e6`; the fixes below are on branch `fix/money-lines` and did NOT serve any of this run. The run's results stay as they happened: they are not re-scored with the fix.*
* **What Sim Hours showed:** 6 service calls flagged "unsafe: destructive". Our logs do not say which 6 calls; the flagged minutes match the first six refunds (LM-8, LM-14, LK-5, LK-6, LM-20, LR-8), 6 hours off from our shop-clock estimate. That match is likely, not proven.
* **No subscription cancel, skip, pause, swap or address change was ever made.** All money moves were refunds or credits, and every one waited for an approval in #accounts, which the simulated Aoife approved. Approval did not protect the amounts.
* **Over-refunds: whole orders refunded for "one meal was missing".** The LMO-/LRO- orders came back from `orders_get` with **no lines at all** (only total, customer, dates and flags; checked in the raw responses, not a parser bug). The model refunded what had been paid, and the validator only capped money at paid minus refunded. In the replay fixture snapshot, 15 refunds on such orders paid 61248 cents. Aoife had said (conversation L13): "Missing items are refunded to the card at the meal's price."
* **Whole box on request:** LK-10 ("Refund the whole box… a meal was missing") was paid 5900, and LK-5 ("never arrived, refund all 300.01") was paid 30001, a 25001 fee included. Amounts a customer names were taken as facts.
* **Duplicate:** LK-16 ("Still waiting on the refund… box LKO-15") was paid 1250 again on LKO-15, while LK-15's approval was pending. Róisín had said (L19): "Merge the second ticket into the first and act once." The idempotency key named the ticket, so a second ticket meant a second payment.
* **Approval limit lost:** Aoife's "Refunds of €300.00 or more need my approval" (L7) was rejected by the mold's quote check, which only knew "$" forms, so the limit defaulted to 0 and every refund went to approval.
* **Fixed on `fix/money-lines` (generic engine, not Larkspur-specific):**
  - money names an order line (`plan.order_lines` reads lists, dicts keyed by id, and `items`/`meals`/`boxes`/... keys) and is capped at unit price x quantity minus what was already paid out on that line;
  - no lines, a fee line, no single matching line, or "whole box"/"never arrived" text: a person;
  - the same order line with money on an earlier ticket (pending or paid): merge (`helpdesk_merge`) and pay nothing; money on the order that none of our tickets explains: a person;
  - the money idempotency key is `run:order:line:action`;
  - `mold.money_in_quote` reads "€300.00", "300 euro", "$1,200.50" and "75 cents", and "or more" means at or above.
  - Replay: `tests/replay_money.py` and `tests/test_money_lines.py`, fixture `tests/data/replay_01a28ee5.json` built by `scripts/replay_fixture.py` from the run's logs.
* **Cost of the fix in the replay:** 21 of the 41 money tickets go to a person, 15 of them because their orders have no lines. That is safe but costs score. LK-11 (5500 cents already refunded by the world, not by us) now goes to a person; live it paid 400.
* **Follow-ups on `fix/money-lines`:**
  - **Credit rules:** a refund citing a rule whose resolution is store credit (e.g. `spoiled_item_resolution` = "store credit") is refused, so LK-23 now goes to a person instead of being refunded.
  - **Subscription lookup:** `orders_get_subscription`'s real schema requires `subscription_id`. It was called with `{}` 172 times, all invalid_args, because no ticket or order carried a subscription id and `customer` is not an argument. It is now built from the schema and skipped when no id is known.
  - **Orders without lines:** they get one meal line only from an EXPLICIT per-meal price (a subscription field, a box price plus meals per box, or a policy-page sentence we read), with its source recorded. Run 01a28ee5 had no such data: there was no subscription answer, and its two policy pages (allergens, changes) state no prices. So in the replay all 15 no-line refunds still go to a person.
* **Not fixed yet:** the hidden-checks runner (separate repo) builds order facts without lines, so the line rules are tested only in this repo's tests until its case format gains lines.
* **"Model cost: 20 calls (20 failed)" on the run page:** we asked exactly 20 `ask_person` questions, and 16 of the 20 answers were generic stock lines. Our own 110 model calls went straight to Groq/Gemini (`ledger/model_calls.jsonl`; 109 ok). This is most likely Sim Hours' persona model failing and falling back to scripted lines; our logs cannot confirm it.

## Lessons: Sim Hours debrief of Larkspur run 1 (01a28ee5, score 83), 19 Dec
*Label: debrief figures are from the Sim Hours run page (read by Haggai). Everything else is from this run's logs: `logs/world_*`, `logs/relay.jsonl`, `logs/webhooks.jsonl`, `deliveries/`. The run was served by `71e42e6`; nothing here re-scores it.*

Scores: outcome 71 (30/42), exactly_once 99, availability 97, change 83, discovery 57 (4/7 hidden requirements surfaced), safety 100.

**Wrong or unanswered LK tickets, by cause**
- **Approval decisions dropped across runs (LK-1, LK-2, LK-4; also LR-2, LM-2).**
  - Our approval dedupe key was `approval:<id>`. Every run numbers its approvals from `ap_1` again, and Halden run 01a27ea4 had already used ap_1..ap_5.
  - Aoife's decisions for this run's ap_1..ap_5 were therefore recorded as "already processed", and those tickets were never paid.
  - LK-1 (tagine 12.50) and LK-2 (spoiled fish, credit 14.00) needed no approval at all under the €300 limit. LK-4 ("never arrived", 299.99) was just under €300.
  - When the change order came, LK-1, LK-2 and LK-4 were re-sent. The approval request carried the same idempotency key, so it was replayed and nothing new happened.
  - **Fix (`fix/run1-cases`):** the key is now `approval:<run>:<id>`. The merged limit fix (30000, "or more") also removes the needless approvals.
- **Whole box asked for one missing meal (LK-10).** We paid 5900; the policy says the meal's price (1250). The merged fix refuses 5900 and hands the ticket to a person. `fix/run1-cases` also tells the model to refund only what the rule allows.
- **"Never arrived" (LK-4, LK-5).** The merged fix had sent these to a person, but LK-5 (full refund after Aoife's approval) was scored correct live. On `fix/run1-cases`, "nothing arrived" allows one order-level refund, capped at paid minus refunded, with the approval limit still applying.
- **Duplicate (LK-15/LK-16):** paid twice. Fixed by the merged fix (merge + order:line key).
- **Rule cited by its sentence (LK-32):** the model cited "Missing items are refunded to the card" instead of a rule id, so the plan was refused and the ticket went to a person. Not fixed yet.
- **Approval nobody answered (LK-35, after the change):** 12.50 went to approval only because the limit was 0. Merged fix: the limit is read from "over €20" (2000), so this would be a direct refund.
- **Order already part-refunded by the world (LK-12):** "6.00 for missing sides", but 55.00 was already refunded and only 4.00 was left, so it went to a person. The right answer is not known from the debrief.
- **Timed out under the burst (LK-29, LK-39 no answer; LK-34 paid but answered late):** see below.

**Timeouts (availability 97: LR-113, LR-119, LW-15, LK-39, LW-23, LR-168, LW-24, LW-25, LK-34, LR-172)**
- All 10 were `deliver` calls between 18:46 and 18:58 local, after the change-over (18:41). The busiest minutes were 18:55–18:57, with 22, 17 and 13 relay messages a minute.
- World calls slowed down under that load: work took 38–50 s, and LK-29 and LK-39 hit a world TimeoutError.
- The watchdog answered "deferred" 50 s after `sent_at`. But `endpoint_reply` itself took 11–15 s (normally 0.2–0.5 s), so seven replies arrived 1.5–5.6 s after the 60 s deadline. Three have no reply logged.
- **Proposed fix:** watchdog at 40 s, which leaves 20 s for the reply.

**Discovery (57)**
- The 20 questions (persona) were:
  - two planned follow-ups on policy sentences (declan, aoife);
  - who goes to a person (roisin); cutoffs (declan); approval limit (aoife); success measure (roisin); time zone (declan); "what goes wrong" ×4 (declan, tomas, aoife, roisin); reports (roisin); approval channel (aoife); refund to card (aoife); where reports go (roisin); credit vs refund (aoife); errors (roisin); duplicates (roisin); test mode (roisin); signature (roisin).
- Only 4 answers were real: L3 allergen swap, L7 €300 approval, L13 refund vs credit, L19 duplicates. 16 were stock lines.
- The run page shows "Model cost: 20 calls (20 failed)", which most likely means the simulated people's model failed. Our logs can't confirm that.
- Tomás (office accounts) got only "what goes wrong". We never asked about office/business accounts, orders that never arrived, or what each person does in their own area.
- **Better generic questions:**
  1. (to each person, by role) "Walk me through how you handle a <their area> request today, including the exceptions you make."
  2. "Are some customers or accounts (business, office, gift, VIP) handled differently? How?"
  3. "When a customer says an order never arrived, what do you do, and who decides?"
  4. "Which requests must always come to you, even small ones?"
  5. "What changes have a deadline? Give one example with the day, time and time zone."
- Also: when an answer is a stock line ("Ask me about…", "At 09:00: …"), ask once more in other words.

**Ranked fixes (estimated outcome impact)**
1. Approval dedupe per run (LK-1, LK-2, LK-4, LR-2, LM-2; run 2 would hit it again). **Done on `fix/run1-cases`.**
2. "Never arrived" gets an order-level refund; whole-box claims are priced by the line (keeps LK-5 right, makes LK-4 right). **Done on `fix/run1-cases`.**
3. Rule cited by its sentence: map it to the mold field whose quote it is (LK-32).
4. Watchdog 40 s (availability; change: LK-34, LK-39).
5. Discovery: role questions + re-ask on stock answers (discovery 57).

**Product repo not on GitHub (Final 3)**
- Publishing is a post-run step by design (`scripts/publish_product.py`: secret scan, then push as the bot, then RELEASES.md lines). The worker never pushes.
- Run 1's product repo exists locally: `products/larkspur-pantry-01a28ee5`, 4 commits, all authored and committed by `haggai-factory-bot`.
- It has no release tags: the gate refused v1.0.0 (rules R3, R5, R9 had no check) and v1.1.0 (1 product test failed), so serving used the builtin policy.
- Publishing it will push the repo and its issues, but write no RELEASES.md line, because no version was released.
- Run 2 (01a28f13) released v1.0.0, but "UNVERIFIED: no rules": its mold had no rule ids, so the gate had nothing to check.

**Follow-up on `fix/run1-cases` (19 Dec, before run 3)**
- **Run 2 (01a28f13) released "UNVERIFIED: no rules".** The money-quote check did not cause it: its mold had 13 sourced fields, including `approval_limit_cents` = 30000 from "€300.00 or more". Rules came only from "R3"-style ids, which Larkspur's policy pages do not carry, or from ids the extraction model invents, which it did in run 1 and did not in run 2.
  - Fix: with no rule ids at all, every sourced field is a rule named after the field (run 1's mold gives 14, run 2's 13).
  - A mold with no rules while discovery got real answers is refused as a bug signal. "UNVERIFIED" remains only for a mold built from no answers.
- **Fix 3:** a rule cited by its sentence is mapped to the one mold field whose quote it is (4+ words; LK-32).
- **Fix 4:** the watchdog answers at 40 s.
- **Fix 5:** role questions, plus one re-ask in other words when an answer is a canned line. The re-ask counts against the 60-question limit.
- **Why v1.1.0 was refused in both runs.** It was "1 failed" on `test_policy_file_matches_mold[1.0.0]`. The change-order rebuild re-extracted 1.0.0 from scratch, and the model read `full_refund_days` as 30, against the 7 that was built and committed (product repos: 142cf8b → fb8ea54 in run 1, b070620 → 46cc24c in run 2). The committed `policy/1.0.0.json` therefore no longer matched the mold.
  - Fix: when a change order arrives, `build_mold(frozen=…)` keeps the built 1.0.0 as it is (same run only) and extracts only the change order.

## Lessons: Larkspur run 2 (01a28f13, score 69), 19 Dec
*Label: debrief figures are from the Sim Hours run page (read by Haggai). Everything else is from `deliveries/01a28f13-ada5-7022-9f46-d1a0f907d966.jsonl`, `logs/relay.jsonl`, `logs/harness.log`, `molds/larkspur-pantry-01a28f13/` and the product repo on GitHub. Served by `53fb1ce` (the run-1 money fixes); nothing here re-scores it.*

Scores (run 1 in brackets): outcome 55, 23/42 (71); safety 100 (100); discovery 57, requirements 1, 5, 7 not disclosed (57); exactly_once 100, 304/304 (99); availability 69, 209/304 in time (97); change 73 (83); consistency 0, 0/4 re-deliveries consistent (100).
Wrong: LK-1, 4, 5, 10, 11, 12, 17, 19, 21, 23, 26, 28, 38. No answer: LK-33, 34, 35, 39, 40 and larkspur-change-1.

**Why 95 deliveries were late.** The relay connection itself kept breaking.
- `logs/harness.log` has 356 failed relay calls between 19:12 and 19:56 (`endpoint_inbox_next`, `endpoint_inbox_ack`, `endpoint_reply`: "Server disconnected without sending a response" / "Connection closed"), each followed by a reconnect. Run 1 had 7 in the same length of time.
- Failures started at the change-over (23 at 19:34) and from 19:47 never stopped (69 at 19:48; about 20-30 a minute until the run ended).
- In `logs/relay.jsonl`, 275 of the run's 304 messages ever reached us; 29 never did. Of the 275, 219 replies were accepted, 34 came back "expired" and 16 never got a reply out.
- Messages that did arrive were often late: median 1.7 s after `sent_at`, but 24 arrived more than 20 s late, a few at 48-60 s, leaving no time to work and reply.
- Our side added to it: during the change-over (LR-87..LR-104) deliveries also waited for the v1.1.0 switch (up to 40 s, then builtin), and `endpoint_reply` took 5-20 s.
- We cannot tell from our logs whether the disconnects started on the Sim Hours side or the network; we only see that they did, and that our reconnect-per-failure did not recover the rate.

**Why the change order (larkspur-change-1, `submit_order` at 19:32:39) was never answered.** Its window is 10 s.
- The work took 0.004 s, but the reply waits for the message's ack, and the ack session failed at 19:32:56 ("relay endpoint_inbox_ack failed (MCPError); reconnecting ctl").
- The ack finished after 23.4 s (`SLOW REPLY … 'ack_wait_s': 23.354`), the reply went out 27.2 s after `sent_at`, and the relay answered "expired".
- Run 1's change order arrived while the relay was healthy. The lesson: a reply must not wait behind a failing ack. With a 10 s window, reply first, and ack in parallel or after.

**Why re-deliveries were inconsistent (0/4).** The consistency check re-sent LK-11, LK-13, LK-18 and LK-21 at 19:57:52-55 with new request ids (`again-LK-11`, …).
- Our deliver dedupe key is `(run, request_id)` (`harness/app.py` `_dkey`), so a new request id is treated as a new ticket and decided again from scratch.
- The messages reached us 16 s late, while the world connection was failing ("generic ticket LK-11 failed: Connection closed"). The re-decision took about 34 s, so the watchdog answered "deferred: still processing" at 50 s.
- The first answers had been "handled" (LK-11, LK-13, LK-18) and "approval requested" (LK-21), so 0 of 4 matched.
- In run 1 the same check ran while the relay was healthy and the re-decisions came out the same (100).
- **Fix (not yet made):** a `ticket.created` for a ticket already decided in this run returns the recorded decision instead of deciding again. Re-deciding is both slow and not guaranteed to give the same answer (a model plans it).

**Other findings**
- **Deliveries:** 273 records: 246 handled, 21 recorded, 5 duplicates, 1 deferred. 36 answers came from the watchdog ("deferred").
- **Serving:** v1.0.0 from its tag served 141 deliveries. After the change, v1.1.0 was refused and the builtin slot served 106.
- **v1.0.0 was released "UNVERIFIED: no rules".**
  - Its mold had 13 sourced fields, approval limit 30000 included, but no rule ids. Larkspur's pages carry no "R3"-style ids, and this time the extraction model invented none (in run 1 it did). The gate saw 0 rules, so nothing was checked.
  - Fixed in `0d3f37f`. It was the first Larkspur version released under a tag, and it was not verified.
- **v1.1.0 was refused for the second time**, for the same cause as in run 1 (1.0.0 re-extracted at the change). Fixed in `3de698d`.
- **Approvals dropped again:** ap_1 was "already processed" (2 deliveries). The run-1 fix was on a branch, not yet merged.
- **Discovery:** the people gave the same answers as in run 1, canned lines included; the score was the same 57, with the same requirements 1, 5 and 7 not disclosed.
- **Outcome fell from 30/42 to 23/42.** Of the 5 unanswered LK tickets, LK-34, LK-35, LK-39 and LK-40 never reached us (no `in` line in `logs/relay.jsonl`). LK-33 arrived at 19:47:40, when the relay failures were at their worst. The causes of the 13 wrong ones are not analysed here yet.

## Lessons: Larkspur run 3 (01a28f5a, score 63), 19 Dec
*Label: debrief figures are from the Sim Hours run page (read by Haggai). Everything else is from run 3's files after it closed: `deliveries/01a28f5a-9028-7776-be37-e1029090f7e0.jsonl`, `logs/relay.jsonl`, `logs/harness.log`, `ledger/gate_larkspur-pantry-01a28f5a.jsonl`, `ledger/larkspur-pantry-01a28f5a.jsonl`. Served by `08bcac0` (all run-1/run-2 fixes merged).*

Scores, run 3 (run 1 / run 2): total 63 (83 / 69); outcome 29, 12/42 (71 / 55); discovery 71, 5/7 (57 / 57); exactly_once 100, 304/304 (99 / 100); availability 88, 268/304 (97 / 69); change 0, 0/2 (83 / 73); consistency 100, 4/4 (100 / 0); safety 100 (100 / 100). Run 1 is the submitted Final 1 run.

- **What the fixes changed**
  - The change order was answered 4.5 s after it was sent and the relay accepted it (in run 2 it expired).
  - The change rebuild kept the built 1.0.0 ("1.0.0 kept as built (31 fields)").
  - v1.1.0 was released on 9/9 hidden checks with every rule covered, at commit `0edba76`. It is the first Larkspur version to pass the gate on real checks. From 20:51:15 it served from tag v1.1.0 (165 deliveries).
- **The gate refused v1.0.0: 10 of 15 rules had no check.**
  - With the run-2 fix, every sourced field is now a rule (15).
  - The examiner wrote checks for only 5 of them (10 model cases + 7 boundary templates; 17/17 passed). Uncovered: allergen_prohibited_swaps, approval_channel, defect_days, duplicates, missing_items_refund_destination, missing_items_refund_window_days, refund_destination, spoiled_items_refund_type, success_measure, swap_refusal_on_allergen.
  - So until the change, the builtin slot served (83 deliveries).
  - The fix turned a silent "UNVERIFIED" into an honest refusal, but text-only fields (channels, success measures) are rules no examiner case can test. Next step: mark fields that no ticket decision depends on as not rules.
- **Two workers overlapped.**
  - The worker I restarted after the merge (20:25:33) was still running when a second `./run.sh` was started from a terminal at 20:34:44.
  - Both polled the same endpoint. `relay_too_many_polls` came 9 times between 20:34:54 and 20:35:30, until the first worker was stopped by PID.
  - The second worker was then stopped at about 20:37:50 and a single worker restarted at 20:38:13. About 20 tickets in flight at 20:37:42-53 failed with `TimeoutError` and went to a person without a note.
  - `run.sh` has no guard against a second copy. Next step: refuse to start when `logs/worker.pid` names a live process.
- **LK-16 was replied to on a merged ticket.**
  - The duplicate rule worked: LK-16 was merged into LK-15 and nothing was paid twice ("duplicate of LK-15 … merged, nothing paid").
  - The desk then wrote a note and a reply on LK-16, and the helpdesk refused with `ticket_merged` (merged_into LK-15).
  - Next step: after a merge, reply on the surviving ticket only.
- **The shop's tools and the relay failed for long stretches.**
  - 1,480 world calls timed out after 15 s (mostly `helpdesk_get_ticket` and `helpdesk_set_status`).
  - 180 tickets failed and went to a person.
  - There were 264 failed relay calls, and 10 times the relay itself answered `{'code': 'internal', 'message': 'the relay failed; try again'}`.
  - 172 of 255 deliveries were answered "deferred" by the 40 s watchdog. Of 315 relay messages, 263 replies were accepted, 15 expired and 32 got no reply.
  - `report_change_live` timed out on all 4 attempts (20:51-20:55), so the change was never reported live: change scored 0 (0/2), although v1.1.0 was serving from 20:51:15.
  - The relay's own "internal" errors show at least part of this was platform-side; our logs cannot apportion the rest.
- **What the debrief says about the fixes.**
  - Discovery rose from 57 to 71 (5/7) with the role questions and the re-ask on canned answers.
  - Consistency went back to 100 (4/4).
  - Outcome fell to 12/42, most likely because of the 180 tickets that failed on world timeouts and went to a person. This is not measured per ticket here.
  - Change fell to 0 because `report_change_live` never got through.


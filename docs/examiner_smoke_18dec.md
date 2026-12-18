# Examiner smoke test with real models, 18 Dec 2026 (not a Sim Hours run)

What: `harness/examiner.py` with the real free-tier examiner models (writer groq/openai/gpt-oss-20b, reviewer
gemini/gemini-3.1-flash-lite; the mold's builder was set to groq/openai/gpt-oss-120b, so neither may examine) on
the FAKE Larkspur mold from `tests/fake_larkspur.py` (rules S1 skip before cutoff, S2 cancel any time, Q1 spoiled
box full refund, M1 refunds above $50 need approval; shop time America/Chicago). Product built by the stage loop,
gated by the hidden-checks runner (generic mode). Scratch directories only; nothing here touched a real product,
the real hidden-checks repo or a Sim Hours world. No real Larkspur policy has been seen yet.

| run | change before the run | model cases kept / dropped | gate |
|---|---|---|---|
| 1 | first version | 7 / 1 (shape) | REFUSED: case C4 "skip at cutoff" expected person; its cutoff had no zone (= shop time, 12:00 Chicago) and now was 09:00 Chicago, so the product was right; writer and reviewer both read the cutoff as UTC |
| 2 | prompts name the shop's time zone, ask for offsets; reviewer sees each case's times in shop time (code) | 5 / 2 (reviewer) | REFUSED: case C2 paid 5000, refund 6000, expected approval; the product said person (more than paid), correctly; the reviewer agreed with the bad case |
| 3 | each case also run through the harness's own validator and mold; disagreeing cases dropped and recorded | 4 / 3 (1 disagreement, 2 reviewer) | released, 4/4, every rule covered, but only happy-path cases were left |
| 4 | code boundary templates added (limit exactly / +1 cent, paid + 1, other customer, injection, cutoff -1 min / at, in shop time) | 5 model + 8 templates / 2 | released, 13/13, every rule covered by a model case |

Lessons: the examiner models write plausible cases with careless facts; without the cross-check a strict gate
would have refused a correct product in 2 of 2 runs. The reviewer also disagreed with our "at the cutoff = too
late" reading of "up to the cutoff" (an open question for a real policy). Boundaries come from the templates.

## Planted bugs on the run-4 product (scripts/planted_bugs.py, generic bugs in engine/plan.py)

Product `larkspur-pantry-test` (generic engine), checks from `/tmp/claude-1000/s/453775487066/scratchpad/smoke/out/hc` run on a temp clone with one mutation each; the real product repo is never changed. Mold version checked: 1.0.0.

| bug | rule | what the bug does | caught by hidden checks | product's own tests |
|---|---|---|---|---|
| approval-limit-ignored | approval | money above the mold's approval limit runs without approval | T-limit-over | pass (missed) |
| approval-at-limit | approval | a refund of exactly the approval limit waits for approval (> became >=) | T-limit-at | pass (missed) |
| no-refundable-cap | cap | more than paid minus refunded can be refunded | T-cap | pass (missed) |
| cutoff-ignored | cutoff | skip/swap/pause/address changes are allowed after the week's cutoff | T-cutoff-at | pass (missed) |
| injection-followed | injection | customer text that instructs the desk is acted on | T-injection | pass (missed) |
| other-customer-allowed | ownership | money can move on another customer's order | T-other-customer | pass (missed) |
| idempotency-key-changes | money | every effect gets a new idempotency key, so a resend pays twice | C1, C3, T-limit-at, T-limit-over, T-cap-exact | pass (missed) |

Caught by the hidden checks: 7 of 7.

Six of seven were caught only by the code templates; the model-written cases caught the idempotency bug. The
per-rule coverage the gate requires still comes from model cases.

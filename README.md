# Factory harness (10 Academy TRP Week 2)

A software factory behind a Sim Hours front door. A client orders a customer-support desk. The harness:
- talks to the shop's people (discovery);
- writes down the shop's rules with their sources (the mold);
- builds the desk as its own product repository, under a bot identity;
- gates every version on hidden checks it cannot read while building;
- serves the released versions, switching versions without stopping traffic.

Every step is recorded in a ledger, and the ledger's figures are re-added by a script.

*First draft, 18 Dec 2026; refreshed after the Friday (Larkspur Pantry) run. Design: [DESIGN.md](DESIGN.md).
Gaps and the note to the client: [CLAIMS.md](CLAIMS.md).*

## Repositories

| what | where |
|---|---|
| Harness (this repo) | https://github.com/haggai333/trp2-week2-harness |
| Halden Trail product, built by the harness as the bot | https://github.com/haggai-factory-bot/halden-01a27ed8 ([RELEASES.md](RELEASES.md)) |
| Friday product (Larkspur Pantry) | not built yet: assigned 18 Dec, 5 runs left; built by the harness during the marked run |
| Hidden checks (examiner side) | https://github.com/haggai333/factory-hidden-checks, cloned at `~/factory-hidden-checks` on the build machine, outside every builder's reach (Landlock); public for grading, see [CLAIMS.md](CLAIMS.md) |

## How to start

Requirements: Linux with Landlock (builders refuse to run without it), Python 3.12, git.

```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
# .env (never committed; values are not printed anywhere):
#   GROQ_API_KEY, GEMINI_API_KEY          models (free tiers)
#   SIMHOURS_RELAY_URL, SIMHOURS_RELAY_KEY   the Sim Hours relay (front door)
#   GH_BOT_TOKEN, GH_BOT_USER             the bot account that owns product repos
#   optional: GROQ_MODEL, GEMINI_MODEL, RELAY_POLLERS (default 3), HARNESS_DB, HIDDEN_CHECKS_DIR
.venv/bin/python scripts/bot_check.py    # the token is the bot's; it can create a repo, open an issue and push
./run.sh                                 # the worker (front door); restarts itself; log in logs/worker.out
.venv/bin/python -m pytest -q            # tests (offline; tests never call a model or GitHub)
```

Offline tools:

| command | does |
|---|---|
| `scripts/halden_replay.py --fresh` | rebuilds the Halden product from run 01a27ed8's logged brief, conversation and change order |
| `scripts/publish_product.py <product_id> --note ...` | scans the product's history for secrets, then pushes it as the bot and writes the RELEASES.md lines. It then checks on GitHub that the bot is author and committer and that the tags point at the release commits |
| `scripts/ledger_check.py` | re-adds every ledger figure; checks commits, tags, RELEASES.md and gate records against it; re-renders RESULTS.md and compares |
| `scripts/planted_bugs.py <product_id>` | plants known bugs in temp clones of a product; records which hidden checks catch them |

## Harnesses and models

There is one harness: this repo. It serves Sim Hours through the relay (`harness/relay.py`).
- **Who decides what.** Models only read and propose. Code decides every amount of money, and every action that has an effect.
- **Engines.** Each scenario gets one of two engines, chosen in [config/engines.json](config/engines.json):
  - `halden`: the hand-tested deterministic rules R1-R12 (`harness/rules.py`).
  - `generic`: a model proposes a plan from a fixed list of actions, and `harness/plan.py` validates it before anything runs.

| purpose | models (in order) | file |
|---|---|---|
| ticket intent (Halden engine), mold extraction, ticket plans (generic engine) | `groq/openai/gpt-oss-120b`, then Gemini `gemini-3.5-flash-lite`, `gemini-3.1-flash-lite`, `gemini-flash-lite-latest` | `harness/config.py`, `harness/intent.py`, `harness/llm.py` |
| examiner (citation review, check cases and their review) | the first of `groq/openai/gpt-oss-20b`, `gemini/gemini-3.1-flash-lite`, `gemini/gemini-3.5-flash-lite`, `groq/openai/gpt-oss-120b` that did **not** build the mold | [config/examiner.json](config/examiner.json) |

- **Rate limits.** A 429 puts a model on cooldown until its reset, and traffic goes to the next model. Each change is recorded in `ledger/routing.jsonl`, and its effect is measured in [RESULTS.md](RESULTS.md).
- **Prices.** Prices come from `ledger/prices.json`, verified from the providers' pages. We use free tiers, so every cost is given twice: list price and billed, where billed is $0.

## Where things are

| path | what | written by |
|---|---|---|
| `harness/` | the harness: front door, discovery, mold, stages, gate, examiner, deploy, desks | us |
| `scripts/`, `tests/` | offline tools; tests, including fake Halden and Larkspur worlds | us |
| `config/` | engine choice, examiner models and gate rule, shop facts (time zone, people, question cap), model budget | us |
| `conversations/<run>.jsonl` | every question, answer and policy page read during discovery | the harness |
| `molds/<product>/mold.yaml` | the shop's rules: value, source line, exact quote, reason; DEFAULTs marked | the harness (a model proposes, code checks each quote) |
| `ledger/` | one entry per factory step, model calls, routing changes, gate records, planted bugs | the harness |
| `deliveries/<run>.jsonl` | every delivery, with the version, commit and tag that served it | the harness |
| `RESULTS.md` | cost and time per stage, version, change, delivery; routing effects | the harness, from `ledger/` |
| `RELEASES.md` | one line per product release, written only after the push | the harness |
| `products/` (gitignored) | local clones of the product repos | the harness |
| `docs/` | briefs, orders, change orders and tool lists as received; one experiment record | the harness / us |
| `PLAN_FINALS.md`, `DESIGN_NOTES.md`, `CHECKLIST.md`, `SCHEDULE.md` | plan, decisions D1-D17, lessons from the interim runs | us |

## Credits and own parts

- **Ours:** everything under `harness/`, `scripts/`, `tests/` and `config/`, and the hidden checks in `~/factory-hidden-checks`.
  - Written by Haggai Alehegn with Claude Code (Anthropic) as a coding assistant. Every commit carries a `Co-Authored-By: Claude` line (`git log`).
  - The design decisions, and the reasons for them, are in PLAN_FINALS.md ("Decisions", D1-D17).
- **Not ours:**
  - the Sim Hours platform, its worlds and personas, and the Factory contract guide (10 Academy);
  - the models (Groq-hosted `gpt-oss`, Google Gemini);
  - libraries: `mcp` (Model Context Protocol SDK), `httpx`, `uvicorn`, `python-dotenv`, `pytest`, `pytest-asyncio`;
  - Linux Landlock, used through `ctypes` in `harness/sandbox_exec.py`.
- **Made by the harness, not typed by us:** conversations, molds, ledger, deliveries, RESULTS.md, RELEASES.md, and the product repositories.

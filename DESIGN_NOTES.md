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
1. **Policy switch time**: a ticket uses policy v2 if its `created_at` is at or after the change order's `virtual_now`; tickets created before keep v1. If a ticket has no `created_at`, the deliver's `virtual_now` is used. After the switch every deliver reports `served_by_version = 1.1.0` (the live release), even if the ticket was decided under v1 rules.
2. **R2 (day 31-60)**: we OFFER store credit or exchange and set `waiting_on_customer`; no money moves until the customer chooses (no reply will come in the sim).
3. **v2 late credit**: credit = (paid - $8 label) capped at the line remaining (R6), then +10% (E3: 16000 -> 15200 -> 16720).
4. **R3 defect**: replacement first + free label. If the replacement is out of stock, refund the item in full (no R7 deduction). The original shipping fee (R5) is refunded only when a refund/credit is issued at decision time.
5. **R1 used/worn item**: sent to a person (no money guessed).
6. **Item not identifiable** on a multi-line order: ask the customer which item (R9 style), no money.
7. **Approval amount** = total money leaving on the ticket (refunds + credit + shipping refund). `> limit` waits; `== limit` does not.
8. **R12 kit part** = kit price x part list price / sum of kit list prices, rounded half-up, then $8 label fee (E9 fixture -> 4343).
9. Deliver over its deadline: we reply `deferred` and let the work finish in the background (rare).
10. During Check contract `world.mcp_url` is synthetic; we only call the world when it starts with `https://`. Deliver against a synthetic world returns `rejected` with that reason.

## Known gaps
* Order/ticket field names are normalised by guesses (`rules.normalize_order`) until a real run shows the shapes; all world calls are logged to `logs/world_<run_id>.jsonl` and schemas to `docs/world_tools_<run_id>.json`.
* Discovery answers are saved to `conversations/` but not automatically turned into rule changes.
* Groq key currently returns 401 (invalid key) - Gemini is doing the work until it is replaced.

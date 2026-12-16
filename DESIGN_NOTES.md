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

## Run scoping
* product_id = `halden-{run_id[:8]}` for new products (a change order uses the product_id it is given).
* Orders keyed by (run_id, order_id); submits by (run_id, order_id); deliver results by (product's run_id, request_id); money keys start with run_id.

## Known gaps
* Order/ticket field names are normalised by guesses (`rules.normalize_order`) until a real run shows the shapes; all world calls are logged to `logs/world_<run_id>.jsonl` and schemas to `docs/world_tools_<run_id>.json`.
* Discovery answers are saved to `conversations/` but not automatically turned into rule changes.
* Groq default model is openai/gpt-oss-120b (llama-3.3-70b-versatile is not available on this key); Gemini lite models are the fallback.
* Ticket status: exact values (waiting_on_customer, with_person, solved) are sent whenever the world enum allows them (Halden does, per the Sim Hours guide). FALLBACK ONLY if the enum lacks our value: waiting_on_customer -> pending; with_person -> open + helpdesk note "needs a person". Every fallback use is logged as ERROR "STATUS FALLBACK USED".

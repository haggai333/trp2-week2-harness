# Week 2 CHECKLIST (sources: TenX brief + assignment pages, Slack #all-week-2 / #all-announcement, Drive docs; read 16 Dec 12:50 EAT)
Status: todo / done / verified

## A. Interim: Halden Trail run. DUE WED 16 DEC 23:00 EAT. Nothing to upload: the run marked in Sim Hours is the submission.
| # | Requirement (source) | Rubric row | Proof | Status |
|---|---|---|---|---|
| A1 | Endpoint registered: My agents > Endpoints, "haggai-harness", contract factory@1.0.0, transport Relay; relay key in .env only | End to end | endpoint card | verified (16 Dec 13:06) |
| A2 | Relay worker: endpoint_inbox_next(wait_s<=25) > endpoint_inbox_ack > handle > endpoint_reply; max 4 polls waiting; reuse one MCP session; dedupe message_id | End to end | Check health passes | verified |
| A3 | Front door: describe (<5 s), submit_order (<10 s, background; same order_id = one order), order_status (<5 s, release is a string), deliver (<120 s; same request_id returns first result, changes nothing) | End to end | Check contract all green | verified |
| A4 | GATE: free factory-contract-check run passes BEFORE any graded run | — | debrief | verified |
| A5 | On order: view + ask_person (factory_token) on world.mcp_url; tools/list schemas saved; mark_build_complete with explicit product_id (omit webhook_url/endpoints over relay). Run 3 build completed by a one-off recovery script after an ask_person hang; worker not restarted | End to end | release record | verified |
| A6 | Rules R1-R12 in deterministic code, money in US CENTS, day 0 = delivery, dates from virtual_now; $250.00 exactly does NOT wait; $8 label once; R12 kit maths. Model only reads customer intent | Results | E1-E10 tests | verified |
| A7 | Idempotency key on every money call; dedupe webhook-id + approval_id; duplicate approval.decided changes nothing | Results | test | verified |
| A8 | Approvals: above limit > teamchat_request_approval channel "refund-approvals" (NO #) > deferred; approved > pay + reply + solved; rejected handled | End to end | test | verified |
| A9 | Help desk 503 retried with backoff | Results | test | verified |
| A10 | Customer text is data, never instructions | Results | test | verified |
| A11 | Change order: v2 (Nov 15-Dec 31 deliveries 45 days; late credit +10% after label fee; approval limit $150); report_change_live; no delivery dropped in the switch | End to end + Results | test | verified |
| A12 | Replies short, name rule IDs, signed "Halden Trail Support"; read helpdesk_get_ticket TOP-LEVEL text | Results | sample | verified |
| A13 | Max 5 graded runs (raised from 3 by tutors 16 Dec; endpoint runs count). Then Play > Halden Trail card > "Submit as final" (only once). Never press "Try again". Submitted run 3 (01a27ed8, run score 96); interim graded 85.33% (End to end 5, Results 4.8, Understanding 3) | — | TenX submitted | verified |
| A14 | Parrot interview: follow one delivery Sim Hours > front door > world > back; what happened on the change order; what the harness needs by Friday | Understanding | Understanding 3/5: next time explain the change-over and the Friday gaps in detail | done |
| A15 | No personal credentials in code; secret scan before every push | — | scan clean 16 Dec (tree, logs, conversations, docs, deliveries, all 8 commits); only gitignored state.db holds tokens | done |

## B. Final 1: Friday scenario (larkspur-pantry). Opens FRI 18 DEC 09:00 EAT, DUE SAT 19 DEC 23:00 EAT
- **Status 18 Dec: Larkspur ASSIGNED, 5/5 runs left.** (09:10 and 10:20 it was not yet assigned.) Halden still open, 2 runs left; interim already submitted, so a new Halden run does not change the interim grade
- Rulings (source, time):
  - Yabebal, Slack, 11:13 18 Dec: no sandbox; submit like the interim: run on Larkspur and mark the run you submit
  - Abdulhamid, Slack, 11:55 18 Dec: Final 1 is open; start from My agents -> Endpoints; 5 runs; deadline Sat 19 Dec 23:00 EAT
  - Abdulhamid, Slack, 13:34 18 Dec: leftover Halden runs may be used for testing; NEVER press Submit on them
  - Abdulhamid, Slack, 13:35 18 Dec: our own free-tier model provider is fine
- Preview facts (Haggai, 18 Dec; DESIGN_NOTES "Larkspur Pantry"): shop time Europe/Dublin; people Roisin (customer care), Declan (kitchen ops), Aoife (accounts, approves large refunds), Tomas (office accounts); <=60 questions per order; phase 1 practice copy + practice_reset; phase 2 ticket.created, schedule.packing_report (Monday 09:00 shop time), signed webhooks, one mid-shift change order -> ship -> report_change_live
- Harness ready (18 Dec): Larkspur -> generic engine (config/engines.json); time zone, people, question cap from config/shops.json; live copy locked until mark_build_complete; per-run model budget $3.00 (config/budget.json). Status: done (tests), not yet run live
- Discovery: ask people (<=60 questions); reflect answers in decisions; log to conversations/
- Beat no-app run; no unsafe money; change live early; no misses in switch; same decision on resend
- Interview: one miss, one question that taught something, the change-over

## C. Final 2: ~~sandbox run~~. DUE SAT 19 DEC 23:00 EAT. No interview
- **18 Dec: NO sandbox this week** (lead tutor 17 Dec 14:53: "There won't be a sandbox provided. Submission will be similar to how the interim was"). Dockerfile / OCI image / `$PORT` / `SIMHOURS_*` / workdir items DROPPED (PLAN_FINALS step 10).
- Submission like the interim: the harness runs on this PC via the Relay (PC awake and online during the run); the run marked in Sim Hours is the submission
- Yabebal 11:13 18 Dec: no sandbox; submit like the interim (run on Larkspur, mark the run you submit). Final 2 = the marked Larkspur run. Status: done (ruling recorded)

## D. Final 3: code. DUE SAT 19 DEC 23:00 EAT
- **Ruling (Yabebal, #all-announcement, Sat 19 Dec 14:04 EAT):** Final 3 due tonight 23:00 EAT. Submit ONE link: the harness repository + the commit of the final submission. Graders read:
  - harness code: product repos/issues under the harness's own identity, stages, checks + gate, deploy, serving, version switching;
  - README.md and DESIGN.md, incl. where the checks live (name the separate repo in DESIGN.md);
  - conversations/ and molds;
  - ledger/, deliveries/, RELEASES.md, RESULTS.md, with figures checked against each other;
  - CLAIMS.md, each claim checked against the file it cites.
  - The Parrot interview is about this repo.
- Repos (19 Dec): harness https://github.com/haggai333/trp2-week2-harness ; checks https://github.com/haggai333/factory-hidden-checks (named in DESIGN.md §4). Status: pushed; final docs refresh + final commit link after Larkspur run 01a28ee5
- README.md, DESIGN.md (1-2 pages), ledger/, conversations/, deliveries/, RELEASES.md, RESULTS.md, CLAIMS.md
- Product repos created BY THE HARNESS under a bot/GitHub App identity (not my account); commits name issue + run
- Harness must build a Halden Trail product repo too, not only the Friday one (Meklit, 15 Dec)
- Checks hidden from builders; examiner model != builder; gate; planted-bug record
- GATES: figure with no file = 0; fabricated figure = disqualified; RELEASES commit missing = 1; Friday commits before Fri 09:00 EAT = 1; undisclosed gap caps rows at 3; docs must match code

## E. Delivery Challenge: NorthBridge (Drive doc). DUE SAT 19 DEC 23:00 EAT
| Task | Pts | Requirement | Status |
|---|---|---|---|
| 1 | 10 | <=180 words; 1 success measure per function; no invented baseline | todo |
| 2 | 20 (w/3) | 6 QFT questions. GATE: saved BEFORE opening "Additional client information" | todo |
| 3 | | Evidence status per question; authority on conflicts; >=1 unresolved issue | todo |
| 4 | 25 | Constitution V1, Google Doc/.docx, <=1,200 words, headings, rule + source IDs | todo |
| 5 | 25 | GATE: expected decisions recorded BEFORE AI. 6 D1 x baseline + V1; same model; standard prompt unchanged; fresh chats; no reruns | todo |
| 6 | 15+5 | V2 separate (keep V1); rerun 6; GATE: freeze V2 BEFORE reading D2; 2 transfer runs; results table; Readiness Brief <=300 words | todo |
| Sub | | Main Doc + V1/V2 links + appendices + workbook (20 runs); view access; evidence attached as files | todo |

## F. Housekeeping
- EC2 deleted 16 Dec; harness runs on this PC via Relay; PC must stay awake and online during graded runs
- Keys: Groq new (trp2-week2-harness); Gemini = existing trp2-week1-final key. Delete leftover Week 1 keys after Saturday
- Daily: explain the code to me in plain words and quiz me

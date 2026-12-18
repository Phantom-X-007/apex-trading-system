# The Hyperliquid order path as a state machine

Written 2026-12-09 from the code as it is (`apex/desk/execution.py`, `apex/live/order_gate.py`, `apex/live/inflight.py`,
`apex/live/reconcile.py`, `apex/live/hl_core_exec.py`, `apex/live/stack_exec.py`, `apex/live/mainnet.py`). It states what the code
does. Each transition and invariant names the test that proves it; where a test found the code doing otherwise it is listed under
Counterexamples with the input that shows it.

- `tests/test_w70_oms_state_machine.py` (SM): the real `mainnet.one_pass` on the stateful fake venue, with faults injected.
- `tests/test_w70_oms_incident_properties.py` (IP): each past incident as a property over seeded random inputs.

Neither needs a network or a key. The fake venue fills a repeated client id again (the real one refuses it), which makes it a
detector: a blind resend shows up as two fills under one id.

## 1. One order, by client id

The id is fixed before anything is sent: `sha256(cycle | coin | leg)[:32]` (`execution._cloid`), a sliced order's children
`sha256(parent id | k)[:32]`, and on mainnet the machine's tag in front (`mainnet.order_cloid`). The cycle id is one per hour for the
scheduled pass and one per minute for a flatten or a limit pass (`hl_core_exec.cycle`).

| state | meaning | where it is recorded |
|---|---|---|
| PLANNED | planned from an approved RiskDecision and the positions actually held | in memory |
| SKIPPED | the venue cannot take it (under its minimum, nothing on its book, not open to new positions) | journal `skipped`, a SKIP ticket |
| BLOCKED | the order gate removed it (an opening, or a malformed or repeated order) | `tickets.log`, journal `gate.blocked` |
| PASSED | the gate passed it; it is in the day's and the minute's count | `order_gate.json`, written before the first order goes |
| REFUSED | a check at the venue stopped it before anything was signed | the Fill's error, journal `fills` |
| OPEN | its open line is on disk (fsync) and the request has gone, or is about to | `sent_cloids.jsonl` / `inflight.jsonl` |
| FILL, REJECT, CANCEL | the venue's answer established it | close line |
| REST | accepted and resting: it may still trade (not terminal) | close line |
| UNSENT | a batch's action proven never to have reached the book, or refused by the guard before it was signed | close line |
| ABSENT | reconcile asked the venue by client id after the grace time: no order, no fill | testnet: close line; mainnet: `reconcile.json` `resolved` |

### Transitions

| # | from | to | condition | proved by |
|---|---|---|---|---|
| T1 | PLANNED | SKIPPED | the venue's own look drops it, or the plan does (below minimum, no price, not listed) | existing `tests/test_order_gate.py`, `tests/test_testnet_min_order.py` (not re-proved here) |
| T2 | PLANNED | BLOCKED or PASSED | `OrderGate.check` | IP `test_reductions_pass_the_gate_whatever_its_state`, `test_nothing_opens_on_a_number_the_gate_cannot_trust` |
| T3 | PASSED | REFUSED | not armed; HALT (openings); lookup-first (the id is already recorded, or an unanswered order on the coin); a stale price (openings) | SM `test_t3_an_order_is_refused_before_anything_is_signed`, `test_fault_stale_book_...` |
| T4 | PASSED | OPEN | every check passed and the open line is on disk | SM `test_t4_the_open_line_is_on_disk_before_the_request_leaves` |
| T5 | OPEN | FILL, REJECT, CANCEL, REST | the answer establishes it | SM `test_t4_...` (FILL); IP `test_a_record_is_closed_only_on_an_answer_that_establishes_what_happened`, `test_a_timeout_a_rate_limit_or_a_dropped_connection_is_never_read_as_the_exchanges_refusal` |
| T6 | OPEN | OPEN | no answer, a timeout, a dropped connection, a crash: nothing is written and nothing is sent again | SM `test_fault_disconnect_after_the_venue_took_the_order_...`, `test_fault_nothing_arrives_...`, `test_fault_crash_mid_send_...` |
| T7 | OPEN | FILL or ABSENT | `reconcile.resolve` after `GRACE_S` | the same three SM tests (FILL when the venue took the order, ABSENT when it did not) |
| T8 | OPEN | UNSENT | batch only: the action is proven dead on the venue's own clock | existing `tests/test_batch_orders.py` (not re-proved here) |

No transition leaves FILL, REJECT, CANCEL, UNSENT or ABSENT, and none returns to PLANNED under the same id.

## 2. Invariants

| # | invariant | proved by |
|---|---|---|
| I1 | A request leaves only after its open line is on disk. (A reduction whose line could not be written still goes, unrecorded.) | SM `test_t4_...`; every SM fault test (`one_fill_per_id`: each fill's id was recorded) |
| I2 | A client id in the record is never sent again, opening or close. | SM `test_t3_...`, `test_fault_nothing_arrives_...`, `test_fault_crash_mid_send_...` (6 cases) |
| I3 | No new opening on a coin while an order on it has no terminal outcome; reconcile's verdict releases it. | SM `test_t3_...`, `test_fault_nothing_arrives_...` |
| I4 | A reduce-only order is never held: by the gate, another order's record, HALT or a stale price. | IP `test_reductions_pass_the_gate_whatever_its_state`; SM `test_t3_...`, `test_fault_stale_book_...`, `test_fault_nothing_arrives_...` |
| I5 | Ids are a pure function of the plan: a restart inside the hour works out the same ids; a cycle takes new ids only once its own are closed and none is unanswered; a flatten is never held to an unanswered id. | IP `test_a_cycle_keeps_its_ids_...`, `test_an_order_and_its_slices_have_ids_of_their_own_fixed_by_the_plan`; SM crash tests |
| I6 | An opening further than the price band from the decision's mid, or priced from a value that is not a number, is not sent. | IP `test_an_opening_priced_outside_the_band_...`. The wire size and price being the venue's own rounding is pinned by the bench's order digest (`tests/test_w70_hl_order_path_bench.py`), not here. |
| I7 | NaN, Inf, zero or negative equity, target or limit never produces an opening; a flatten still plans every close it can size. | IP `test_a_flatten_plans_every_close_...`, `test_a_target_that_is_not_a_finite_number_never_becomes_an_order`, `test_nothing_opens_on_a_number_the_gate_cannot_trust` |
| I8 | A fill is counted once whatever order, duplication or paging the venue lists it in. | IP `test_a_fill_is_counted_once_...`, `test_fills_read_page_by_page_...` |
| I9 | The gate's count holds every passed order before the first goes; a release never undercounts. | IP `test_the_days_count_holds_every_passed_order_...` |
| I10 | HALT stops openings only; a restart on boot comes back under HALT; a trip holds until cleared by hand. | SM `test_t3_...`, `test_fault_crash_mid_send_...`; IP `test_a_tripped_limit_stays_tripped_...` |

Two defences stand behind "no order twice", and the tests show each working alone: the record (I2) refuses a repeated id, and the
plan starts from the positions actually held, so an order the venue took is not planned again even when its answer was lost.

## 3. Faults injected (SM)

| fault | how | what holds |
|---|---|---|
| crash mid-send | the process dies inside its 1st, 5th or 12th order request, before or after the venue took it | the open line is on disk; after `restart_on_boot` the loop is under HALT and sends nothing; after HALT is lifted in the same hour no id fills twice and no coin passes its target; reconcile says FILL or ABSENT |
| disconnect, order taken | the venue executes and the answer is lost | 9 records stay OPEN, two further passes send nothing, reconcile resolves all 9 as FILL |
| disconnect, nothing arrives | every request fails after the third order | the same hour's pass refuses each as already recorded or unanswered; a new id is refused too until reconcile says ABSENT; a reduction is never held |
| partial fill | a book of $100 against a $250 order | the Fill and the position carry what traded; the next scheduled pass sends only the rest |
| duplicate ack | the same fills again, late, reversed, over several readings and pages | each counted once (IP) |
| stale book | prices older than `MID_MAX_AGE_S` and none readable | the opening is skipped (`STALE_SKIP`, nothing sent); the reduction goes at the price it has |
| restart on boot | `restart_on_boot.on_restart` with an order in flight | HALT written, the owner told, nothing opens |

A mutation check was run by hand: with `mainnet.lookup_first` made to answer "" always, 5 of the 12 SM tests fail.

## 4. Counterexamples found

**CX-1 (code, fixed in its own Lane B PR): the Executioner sends an order the gate blocked as a repeated client id.**
`Executioner.execute` re-selects the gate's answer from the plan with `[o for o in original if o in allowed]`. Two planned orders
that are equal (same coin, side, size, mid and client id) are both `in allowed` when the gate passed one and blocked the other as
"duplicate: client id already in this cycle". Input: a plan holding the same reduce-only BTC close twice; the gate reports
`passed 1`, the venue is given 2. `Executioner.plan` emits one order per coin and leg, so no pass produces this today, and on
mainnet lookup-first refuses the second; the gate's verdict is simply not what the Executioner enforces.

**CX-2 (design, in PR #862's own history): a stat-only "unchanged" test misses a same-size rewrite inside one clock tick.**
The first version of the no-read-back append vouched for a file on (identity, size, time). On a file system whose clock ticks
every 4 ms a same-size in-place rewrite in the same tick keeps all three. `tests/test_mainnet_latency_pilot.py` already demands
that such a rewrite of the sent record is seen. The shipped version sets the file's time back one step after its own append, so
any later write shows.

**Observations, not defects.** A partly filled opening is a success (`ok`), so the rest waits for the next scheduled pass (up to
20 h, or new targets); a partly filled reduction is due again the next hour (`stack_exec.reduce_skips`). An order that never
reached the venue cannot go again under its id inside the same hour even after reconcile says ABSENT (the id stays in the record);
a flatten is not affected, since its ids carry the minute.

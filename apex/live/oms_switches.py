"""The order-path and guardrail switches of the 2026-11-21 audit (docs/audit/AUDIT_REPORT.md, docs/OMS_REVIEW_2026-11-20.md,
docs/DST_FINDINGS_2026-11-20.md, GO_LIVE_CHECKLIST.md): one place for the switch and the value of each, read at call time, so a test or the
owner's agent changes them here and nowhere else.

With all switches False every order, close, stop and target is exactly what it was before (handover rule 4); every switch shipped OFF until
the owner's launch sign-off of 2026-12-01 (docs/TUESDAY_GO_LIVE_RUNBOOK.md section 2.1). That posture turns 19 of the 21 on: the 18 critical
switches apex/tuesday_golive_preflight.py requires, plus FOREIGN_HALT_REDUCE (a reduce-only pass), which drill DR5 requires. STAGGER_FULL_PASS
(one host; the owner's call) and TESTNET_HALT_PER_ORDER (testnet only) stay off. A switch arms nothing: mainnet still needs the owner's
state/mainnet/ARMED. Turning any switch back off, and each value below, is the owner's call; the values are the reviews' proposals, with the
evidence beside each."""
from __future__ import annotations

# ---------------------------------------------------------------------------------------------------- M1: no order priced off an old mid
# MainnetVenue keeps one allMids read for a whole pass; the pass reads the account, confirms a trip (CONFIRM_S) and checks margin before and
# between its orders, so its last orders were priced from a mid about 2 minutes old (mainnet.py's own note, 2026-11-17: a 70-order first
# pass). A market order is an IOC limit MAX_SLIPPAGE (0.5 %) from that mid, and the 100 bp price band is measured against the same mid, so
# neither sees the age: in a fall of more than 0.5 % since the read, a close does not fill at all. On: before an order, a mid older than
# MID_MAX_AGE_S is read again and the order priced from the new one. An opening is then held to the price band against the mid it was
# planned at (the band's own meaning), and skipped as a venue skip when no new price can be read; a reduction goes at the new price, or at
# the old one when none can be read. 10 s is the OMS review's figure (docs/OMS_REVIEW_2026-11-20.md, M1): one allMids read is weight 2 of
# 1,200 a minute and about 0.2 s from the PC; orders run 1.3-5.9 s apart (loop.log), so a pass re-reads every 2-8 orders.
# The re-read waits at most FRESH_READ_TIMEOUT_S (info()'s own is 15 s), and after a failed one the kept prices are used for MID_MAX_AGE_S
# without another try, so a hung feed costs one short wait, not one per close of a 50-leg flatten.
FRESH_MID = True
MID_MAX_AGE_S = 10.0
FRESH_READ_TIMEOUT_S = 2.0

# ---------------------------------------------------------------------------------------------------- exit band for the kill switch only
# Mainnet's closes are IOC within 0.5 % of the mid (desk.execution.MAX_SLIPPAGE); a market maker who pulls quotes past 50 bp makes a
# drawdown flatten or an operator FLATTEN fill nothing, and it is retried every 5 minutes at the same band (RISK_COMMITTEE_2026-11-20
# section 1.3, guardrail 5). The testnet copy, whose closes have filled, already pays up to 2 % and escalates to 5 % (stack_testnet
# CLOSE_SLIP_MAX, STUCK_STEPS), so its record is not evidence for mainnet's band (audit E12). On: from a flatten's first pass, each
# EXIT_BAND_WINDOW_S in which less than EXIT_BAND_FILL of the book's gross still open at the window's start was closed moves its closes one
# step along EXIT_BAND_STEPS, and never back while the flatten lasts. Only a flatten's reduce-only closes; openings and every other
# reduction keep MAX_SLIPPAGE. Steps and window are the committee's: under half in 15 minutes, 2 % then 5 % (the testnet's 5 % reasoning is
# in stack_testnet.py beside STUCK_STEPS).
EXIT_BAND = True
EXIT_BAND_STEPS = ("0.005", "0.02", "0.05")
EXIT_BAND_WINDOW_S = 15 * 60.0
EXIT_BAND_FILL = 0.5

# ---------------------------------------------------------------------------------------------------- the funding stop at the carry's leverage
# The funding stop (stack_exec.FUNDING_STOP_RATE, 0.1 %/h against for two prints) was chosen on a 1x book (HL_EDGE, stack_exec's note). At
# a carry multiplier k a leg is k times larger, so the same rate drains k times the equity: at 5x a book can lose about 5 % a day under it
# (risk committee: 0.095 %/h for 3 days, 15.5 % on the testnet book; audit section 5: 0.05 %/h on every leg for a week, 19.3 % at 5x with no
# stop firing). On: the threshold (and with it the release, half of it) is FUNDING_STOP_RATE divided by the pass's carry multiplier after
# its throttle, never below 1x: what the 1x backtest stopped, in equity terms. It applies to every leg the stop covers, so the bayes_band
# and other unlevered legs are stopped earlier than before (stricter). The fast watch uses the threshold the last hourly pass recorded.
FUNDING_STOP_BY_LEVERAGE = True

# ---------------------------------------------------------------------------------------------------- E09: transfer-adjusted risk baseline
# A deposit or withdrawal moves equity without a trading P&L: a 3 %+ withdrawal used to trip the mainnet day/drawdown stop and flatten the
# book, and a deposit masked a real trading loss. On: mainnet.one_pass reads userNonFundingLedgerUpdates once per pass and adjusts peak and
# day_start in risk.json via apex.risk_guardrails.adjust_risk_for_transfers (sticky tripped is never cleared).
TRANSFER_ADJUST = True

# ---------------------------------------------------------------------------------------------------- E17 + L3: watermark foreign-fill audit
# mainnet._foreign_fills looked back only FILLS_LOOKBACK_H (6 h) from now and silently returned [] on read error, leaving >6 h PC outages
# unguarded and allowing new openings while blind. On: uses apex.risk_guardrails.foreign_fills_watermark with durable last_ok_ms in
# state/mainnet/foreign_check.json, applies measured PC clock skew (OMS L3), pages past 2,000 fills, and fails closed (limits_only, no new
# openings) when fills are unreadable. Composes with V03 KEY_GUARD / MANUAL.
FOREIGN_WATERMARK = True
FOREIGN_WATERMARK_SLACK_MS = 60_000

# ---------------------------------------------------------------------------------------------------- OMS M2: margin ceiling includes order
# MainnetVenue.submit and StackTestnetVenue._geared_submit / _submit_batch checked current margin share against MARGIN_MAX / REAL_MARGIN_MAX
# before adding the order's own margin. On: checks current_use + order_margin <= ceiling before sending any opening order.
MARGIN_INCLUDE_ORDER = True

# ---------------------------------------------------------------------------------------------------- OMS M7: sub-$10 after rounding is skip
# MainnetVenue.submit returned "below venue minimum 10" when venue rounding took an opening under $10, which counted as a failed order rather
# than a venue skip. On: returns execution.VENUE_SKIP for sub-$10 rounded openings.
SUBMIN_VENUE_SKIP = True

# ---------------------------------------------------------------------------------------------------- E10: foreign-fill HALT reduce & stagger
# Two armed machines running at :25 double the book, and HALT then froze it doubled. On:
# - FOREIGN_HALT_REDUCE runs an only_reduce target-reduction pass when HALT was triggered by foreign fills, bringing doubled legs back to
#   target without opening anything (reductions only, guarded both by cycle only_reduce and MainnetVenue HALT).
# - STAGGER_FULL_PASS offsets each host's full-pass minute deterministically by host tag within [LOOP_MINUTE, LOOP_MINUTE + STAGGER_WINDOW_MIN).
FOREIGN_HALT_REDUCE = True
STAGGER_FULL_PASS = False
STAGGER_WINDOW_MIN = 20

# ---------------------------------------------------------------------------------------------------- DST-1: save_owned late-fill retry
# Hyperliquid testnet can list own fills 1-30 s late, causing save_owned to refuse and mark the pass unsnapshotted. On: retries check_owned
# up to OWNED_RETRY_TRIES times (OWNED_RETRY_WAIT_S apart) strictly when every mismatched coin had an owned cloid sent this pass.
OWNED_RETRY = True
OWNED_RETRY_TRIES = 3
OWNED_RETRY_WAIT_S = 2.0

# ---------------------------------------------------------------------------------------------------- OMS M6: prune old accounted_fill_ids
# stack_testnet._check_owned kept accounted_fill_ids forever (growing owned.json to >5,000 entries). On: prunes fill ids strictly older than
# at_ms while keeping ids at >= at_ms (since userFillsByTime startTime is inclusive).
PRUNE_ACCOUNTED_FILLS = True

# ---------------------------------------------------------------------------------------------------- OMS L2: testnet HALT checked per order
# On: StackTestnetVenue._geared_submit and _submit_batch check (self.state / "HALT").exists() before every opening order, matching mainnet.
TESTNET_HALT_PER_ORDER = False

# ---------------------------------------------------------------------------------------------------- DST-4: cycle id suffix on closed cloids
# A second intended pass in the same UTC hour (start + :20, partial retry, handoff, readmit) reused the hour's cycle_id and cloids. On:
# suffixes cycle_id (-2, -3, ...) when planned cloids are already closed (fill/rest/reject/cancel) in inflight/SENT, keeping base id only
# for unconfirmed crash-restart deduplication.
CYCLE_ID_SUFFIX = True

# ---------------------------------------------------------------------------------------------------- OMS M5: due exits allowed on turnover hold
# hl_core_exec.cycle ran the due-exit cut path only on stale targets, so a turnover hold blocked due exits (weekend fade, funding stop).
# On: takes the due-exit cut path on any non-paused hold (preserving the hold reason).
TURNOVER_ALLOW_EXITS = True

# ---------------------------------------------------------------------------------------------------- OMS L1: flatten without HYPE price
# hl_core_exec.cycle / watch returned "no HYPE price" before checking FLATTEN or a trip, blocking flattens on unhedged books (mainnet) if
# HYPE is missing from allMids. On: allows FLATTEN and unhedged halt/flatten without a HYPE quote.
FLATTEN_WITHOUT_HYPE = True

# ---------------------------------------------------------------------------------------------------- OMS L7: trip in risk.json.bak is sticky
# write_durable writes .bak first; a crash or locked replace before risk.json leaves the trip in risk.json.bak only. On: hl_core_exec._load
# (and mainnet.risk_tripped) treat a tripped risk.json.bak as tripped even when risk.json itself reads untripped.
BAK_TRIP_STICKY = True

# ---------------------------------------------------------------------------------------------------- the day stop across a PC outage
# hl_core_exec.check_halt took the first reading of a new UTC day as that day's start, so what was lost while the PC was off was never
# judged: $5,000 on the last pass of 22 Nov and $4,700 on the first of 23 Nov (6 % in 12.5 h) did not trip the 3 % day stop. The PC is off
# about 13:00-01:30 UTC most nights (ledger gaps of 10.9-16.5 h on five of six nights, 17-23 Nov; review, 2026-11-23). On: each reading is
# kept (risk.json "last", "last_at", the runner's own clock), and when the day rolls over with that reading less than DAY_GAP_MAX_H old the
# loss since it is also judged against the day limit ("day loss 6.0% across a 12.5 h gap"); the new day still starts at its first reading.
# A loss spread over less than a day is a day's loss; one over 24 h or more is not pinned to a day and is left to the drawdown stop.
# Across midnight with the PC on, the last reading is minutes old, so a normal day change adds nothing. A transfer after the last reading
# moves it (risk_guardrails.adjust_risk_for_transfers, with TRANSFER_ADJUST). Every runner whose limits go through hl_core_exec.cycle and
# watch: the mainnet pilot (10 % / 3 %), the testnet copies and the paper stack runners (their own day limits).
# It acts only with TRANSFER_ADJUST on as well: without it a withdrawal made while the PC was off reads as a loss across the gap and trips
# the book (review of #122, 2026-11-23).
DAY_STOP_ACROSS_GAP = True
DAY_GAP_MAX_H = 24.0

# ---------------------------------------------------------------------------------------------------- B6: carry net dollar & alt caps
# stack_exec.net_caps capped only added sleeves and fade, leaving carry net exposure uncapped (-0.56 at 5x). On: applies
# apex.risk_guardrails.enforce_carry_net_caps to carry weights in stack_exec.run before fit_margin.
CARRY_NET_CAPS = True
CARRY_MAX_NET_DOLLAR = 0.25
CARRY_MAX_NET_ALTS = 0.25

# ---------------------------------------------------------------------------------------------------- B8: stepped re-entry under turnover cap
# After a flatten or cold start, full-book turnover can exceed limits.max_turnover and hold the book flat indefinitely. On: applies
# apex.risk_guardrails.stepped_reentry_weights in stack_exec.run to scale the move inside max_turnover * STEPPED_REENTRY_MARGIN.
STEPPED_REENTRY = True
STEPPED_REENTRY_MARGIN = 0.95

# ---------------------------------------------------------------------------------------------------- S10: canonical spot & basis depeg guard
# hl_shadow.refresh_pairs picked each token's highest-volume USDC spot pair without checking isCanonical or spot-perp basis (XMR1 Wagyu.xyz
# crashed -99.86 % on 2026-11-20). On: filters pairs via apex.risk_guardrails.filter_canonical_spot_pairs before extending spot-perp data.
CANONICAL_SPOT_ONLY = True
SPOT_MAX_BASIS_ABS = 0.05

# ---------------------------------------------------------------------------------------------------- a flatten past a failed side read
# mainnet.account_read made five info reads and raised on any one, and one_pass then held before any close: an HTTP 500 on extraAgents
# alone, or on the builder dex alone, left the owner's FLATTEN unsent and a 20 % fall untripped (review, 2026-11-23). On: the main
# clearinghouseState and userAbstraction are still required, and so is the spot read in a unified account (its equity is the spot USDC).
# The approved-agents list, the builder dex and, outside a unified account, the spot read may fail: the account is read without them,
# what was not read is named, and the pass holds (limits only, nothing opens) while a FLATTEN or a trip closes what the main dex holds.
# With the builder dex unread its positions are not seen: they are closed at the next pass that reads them (FLATTEN and a trip both stay),
# the owner is told, and the exchange stops are neither cancelled nor synced until the account is read in full.
PARTIAL_ACCOUNT_READ = True

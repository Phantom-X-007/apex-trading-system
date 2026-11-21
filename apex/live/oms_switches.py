"""The order-path switches of the 2026-11-21 audit's top-15 #13 (docs/audit/AUDIT_REPORT.md): a mid's age (OMS M1), the kill switch's exit
band (risk committee guardrail 5, audit E12) and the funding stop at the carry's leverage (guardrail 3). One place for the switch and the value
of each, read at call time, so a test or the owner's agent changes them here and nowhere else.

Every switch ships OFF: with all three False every order, close and stop is exactly what it was before (handover rule 4). Turning one on,
and each value below, is the owner's call; the defaults are the reviews' proposals, with the evidence beside each."""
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
FRESH_MID = False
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
EXIT_BAND = False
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
FUNDING_STOP_BY_LEVERAGE = False

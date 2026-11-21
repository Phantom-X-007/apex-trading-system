# OMS review fixes left for the order-send lines (docs/OMS_REVIEW_2026-11-20.md)

These touch the lines in mainnet.py and stack_testnet.py where orders are sent, which the reconcile agent is changing, so they are written
here to be merged by hand. Each is stricter than today. Each has an xfail test in tests/test_oms_review.py: remove the mark once it lands.

## M2: the margin ceiling includes the order's own margin
mainnet.py `MainnetVenue.submit`, after `amount` is known (move the margin check below the `amount`/`price` lines):

    lev = self.leverage(o.coin)
    use = self.margin_use()
    add = amount * o.mid / lev / self._use_eq if self._use_eq > 0 else float("inf")
    if not math.isfinite(use) or use < 0 or use + add > MARGIN_MAX:
        return Fill(o.coin, False, error=f"{MARGIN_SKIP}: ...")

stack_testnet.py `_geared_submit` (line ~953) and `_submit_batch` (line ~1271): compare `share + amount*mid/lev/value` against
REAL_MARGIN_MAX, in the same way. Update tests/test_mainnet.py::test_the_margin_reading_is_shared_for_a_few_seconds_and_can_only_run_high:
its 0.70 to 0.90 order is refused after the fix.

## M6: drop fill ids that can never be read again
stack_testnet.py `_check_owned`, return value (line ~1532): keep only the ids of fills at or after the new `at_ms`. Record the time with
each id (`f"{coin}:{tid}:{time}"`, or a dict) and filter on `time >= at_ms`. userFillsByTime's startTime is inclusive, so the fills at
exactly `at_ms` must stay.

## M7: a sub-minimum opening after rounding is a venue skip
mainnet.py line ~1214: `return Fill(o.coin, False, error=f"{VENUE_SKIP}: ${amount * o.mid:.2f} after the venue's rounding")`. Import
VENUE_SKIP from ..desk.execution. A reduce-only order under $10 that is not a whole close still goes as today.

## L2: HALT read per order on the testnet copy
stack_testnet.py `_geared_submit` (and the top of `_submit_batch`'s loop): `if (self.state / "HALT").exists() and not o.reduce_only:
return Fill(o.coin, False, error="halted: HALT refuses opening orders, reductions only")`, as MainnetVenue.submit does.

## L4: the mainnet signer requires this machine's id on every plain order
mainnet.py `make_exchange.check`, for `kind == "order"`: every entry whose `t` is a plain limit must have `c` starting with
`ORDER_PREFIX + xs.host_tag()`; trigger entries already need an own stop id (trigger_refusal). Otherwise raise
"refusing an order without this machine's client id".

## Audit top-15 #13 (M1, the kill switch's exit band, the funding stop at 5x): in code, OFF

Not drafted here before; the audit row pointed here. Each is now in code behind its switch in `apex/live/oms_switches.py` (values and evidence
beside each), with tests in `tests/test_oms_fresh_exit_funding.py`. With the three switches False nothing changes. Turning one on is the owner's go.
- `FRESH_MID` (M1): `MainnetVenue.fresh` re-reads allMids for an order whose mid is older than `MID_MAX_AGE_S` (10 s), counted from the read itself,
  and prices it there; an opening keeps the 100 bp band against its planned mid; no new price: an opening is a `STALE_SKIP`, a close goes as before.
- `EXIT_BAND` (guardrail 5, E12): `stack_exec.exit_band` for a flatten's closes on mainnet: 0.5 %, then 2 %, then 5 % for each 15 minutes that
  closes under half of what was open; record `exit_band.json` in the book's folder.
- `FUNDING_STOP_BY_LEVERAGE` (guardrail 3): the funding stop's threshold over the pass's carry multiplier (0.02 %/h at 5x, 0.033 %/h at 3x).

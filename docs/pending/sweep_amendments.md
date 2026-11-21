# Sweep amendments to docs/HL_EDGE.md (2026-11-20; quant sweep of every passing, candidate and forward book; no new trial)

For the main agent to merge. Each removes a bug from a forward record or a recorder. **None changes a rule, a bar, a date, a holdout or the
trial count.** Every record is append-only: each fix applies to days stored from the next run on; stored days stay as they were. Written in
the cloud, which has no data: no figure below was re-run. Tests: `tests/test_causality_sweep.py` (each named test failed on the code before
the fix; the parametrized sweep covers 35 book families with a mutate and an arrive check each).

## Amendment to cluster 50, `rotation_calm` (forward record, apex/hl_search2.py rotation_book, apex/fund/hl_shadow.py run)

**The bug.** Eligibility needed tomorrow's spot and perp price (`S.shift(-1).notna()`), the research way of closing before a delisting. The
newest day has no tomorrow for any coin, so every position was closed on it. Each forward day was stored when it was newest, so each stored
day paid the exit of the whole book (up to 5 legs at 1/7.5 of capital, 15.5 to 27.5 bp a leg: about 13 bp a day at most), and the next run,
re-read with one more day, held the book again with no entry cost. The xyz books already drop their newest day for the same reason
(`xyz_shadow.NEEDS_NEXT_DAY`); this one did not.
**The fix.** `rotation_book(live=True)`: the newest day uses its own prices, as `hl_edge.delist_mask` does. hl_shadow passes it. Research
(`live=False`) is unchanged on every day before its last. **Test:** `test_rotation_calm_newest_day_charges_no_exit_it_never_made` and the
sweep case `hl_search2.rotation_book ...` (arrive). **Verdict:** the forward record from 2026-11-05 has understated returns; it is
`verdict_yield` at 12 weeks, so a FAILED on return before this fix is not evidence. Note beside the record: "days before 2026-11-21 carry a
daily exit charge that was not traded". No development rerun: the backtest is unaffected (cluster 50 failed on trade count and DSR).

## Amendment to cluster 78, `xs_ml_net` (forward record, apex/hl_quant.py neutral_weights(live=True), apex/fund/hl_shadow.py score_ml)

**The bug.** The HL_EDGE 95 delisting fault, left in this book: in live mode the weight on the day before a coin's data stopped was zeroed
with hindsight (`P.shift(-1).notna()` except on the newest row). That day was already frozen, so the exit was never charged anywhere.
**The fix.** Live mode holds only on what is known that day (`P.notna()`); `carry_score` (delist_exit) books the exit at the last price plus
`DELIST_PENALTY_BP`, as for the carry and trend sleeves. **Test:** sweep case `hl_quant.neutral_weights(live=True) ...` (the newest-day
rows failed). **Verdict:** forward only; expected sign down, small (delistings among the 50 largest are rare). No rerun.

## Amendment to section 43 (wallet book) and section 60 (vault book): a snapshot filed under an hour it finished after

**The bug.** A snapshot is filed under the hour it started in and read as known at that hour's close. fwd_desk runs last in the fund tick,
so a snapshot can start late in the hour; 300 wallet reads with the shared rate limit and 15 to 60 s back-offs can finish after the close.
Its 10:00 row then held positions read after 11:00. It feeds every wallet and vault cell, the whale_* and lever_fade desk books, the
learner, copy_book and whale_exit. kronos_fwd.run already refuses this case.
**The fix.** `wallet_book.snap` and `vault_book.record` store nothing when the reads finish in a later hour ("ran past the hour, nothing
stored", the kronos wording), and record `finished`. The registered design (stored under floor(start), known at its close) is now true by
construction. **Tests:** `test_wallet_snapshot_that_runs_past_its_hour_is_not_filed_under_it`, `test_vault_snapshot_...`. **Verdict:** no
look has been read; nothing to rerun. Hours already stored have no `finished` and cannot be checked.

## Amendment to section 47, `twap_ahead` / `twap_follow` (apex/declared_flow.py scheduled)

**The bug.** `seen` is the clock taken before the feed is read, so an order placed while the read was in flight carried a `seen` before its
own start, and counted in an hour's row that closed before the order existed.
**The fix.** An order is known from max(seen, start). **Test:** `test_twap_order_is_not_known_before_it_starts`. **Verdict:** forward only,
no look read, nothing to rerun.

## Checked on the coordinator's lead, not changed: the 00/08/16 funding clock

`hl_flow.window_book` (cluster 189, failed) reads Binance's funding for BTCUSDT and ETHUSDT, both 8-hour coins, so its clock is right for
its data. `edges.funding_clock` failed before HL_EDGE's numbering and is not in any runner (`crypto_book.SLEEVES` is xs_carry, xs_mom,
ts_trend). The forward users of apex/edges.py (live crypto_book, fund.py pods, allocator) charge funding through `run_edge`, every
settlement on the bar that ends at it, whatever the interval; `xs_carry`'s "15 of 21 settlements" is only a floor and passes on hourly
data. Pinned by `test_forward_desk_sources_on_hyperliquid_never_use_an_eight_hour_funding_clock`. No passing or forward book scores through
an 8-hour clock, so no amendment and no rerun.

## Clusters to rerun (development only)

None. Every fix is in a forward record or a recorder; no development period of any cluster read the changed code paths
(`rotation_book(live=False)` and `neutral_weights(live=False)` are unchanged).

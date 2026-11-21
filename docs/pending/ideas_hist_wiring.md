## Wiring for the ideas_hist studies (owned by the main agent: apex/research_jobs.py, apex/trials.py, docs/HL_EDGE.md)

Four registrations, each one cluster and one trial: `docs/pending/fade_cross_only.md`, `fade_residual.md`, `fade_index_hedged.md`, `dispersion_rev.md`.
Merging all four takes the trial count from 302 to 306. Each module reads `trials.REGISTRY_TRIALS` when it runs, so the DSR uses the count on that day.
None places an order, reads a key or writes a file a book, runner or the mainnet loop reads. Outputs: `reports/<name>_<time>.json` (the fade studies) or
`reports/dispersion_rev.json`; on an opening, one line in `reports/<name>_holdout_opened.txt` written before the record is read, and
`reports/<name>_verdict.json` / `reports/dispersion_rev_holdout.json`, which a later run does not overwrite.

### 1. Research queue (`apex/research_jobs.py`, `RESEARCH`), one line each

```python
    "fade_cross_only": (["-m", "apex.fade_cross_only", "run"], ["--open-holdout"]),      # HL_EDGE <n>, cluster <n>: weekend fade on the pilot's cross-margin builder markets, forward weekends from 2026-11-29
    "fade_residual": (["-m", "apex.fade_residual", "run"], ["--open-holdout"]),          # HL_EDGE <n>, cluster <n>: weekend fade on the move net of BTC's beta, forward weekends from 2026-11-29
    "fade_index_hedged": (["-m", "apex.fade_index_hedged", "run"], ["--open-holdout"]),  # HL_EDGE <n>, cluster <n>: stress-sized fade, US-stock net hedged in XYZ100 instead of the 0.10 cap, forward
    "dispersion_rev": (["-m", "apex.dispersion_rev", "run"], ["--open-holdout"]),        # HL_EDGE <n>, cluster <n>: one-day reversal of the 30 largest Binance perps on high-dispersion days
```

`command()` builds `... run --open-holdout <name>` from `"<name> holdout <name>"`; every module accepts that form (and `--open-holdout` alone).

### 2. What to queue, and when

- **`fade_cross_only` once before Sunday 2026-11-29.** Its first run freezes the cross list into `reports/fade_cross_only_universe.json`; it must be
  fixed before the first counted weekend. It also prints the NOT EVIDENCE restatement on the seen dates (risk-off use only, see the registration). If you
  judge that the restatement itself breaks HL_EDGE 11's commitment, change the call to `run(restate=False)` (not exposed on the command line).
- **`fade_residual` and `fade_index_hedged`:** a `run` any time for the build check and the forward counts. If a build check fails, the verdict refuses.
- **The three fade verdicts** (`"<name> holdout <name>"`): queue them weekly from about 2027-05-24 (26 weekends after 2026-11-29); before 26 counted weekends
  with 15 traded they refuse, record nothing and read no return, so an early queue entry is harmless.
- **If you merge after 2026-11-28,** set `apex/fade_forward.FORWARD_FROM` to the first Sunday after the merge before the first run and write that date in
  HL_EDGE (one constant shared by the three fade studies).
- **`dispersion_rev`:** `dispersion_rev` (development), then `dispersion_rev holdout dispersion_rev`, which refuses unless development passed.

Run time has not been measured. The fade studies loop over about 60 seen and up to 52 forward weekends with 200 control draws at the verdict, each weekend a
vectorised `fade_event`; expect minutes. `dispersion_rev` runs about 140 replays of `_net`'s arithmetic on the 858-perp daily panel per period, with the
slippage table computed once; expect minutes. If either nears `TIMEOUT_S`, add it to `LONG`.

### 3. Data each needs (all already refreshed on the PC)

- fade studies: `data/hl/xyz/{universe.json,d1,h4,funding}` (hourly builder-bar step); `fade_residual` also `data/live_hl/BTC_1h.parquet` (the crypto paper
  tick's feed). If the crypto book stops, BTC goes stale and `fade_residual` stops counting weekends (it never fills).
- `dispersion_rev`: `data/universe/*.parquet` (ends 2026-09).

### 4. Shared-code change to note in HL_EDGE

`apex/hl_xyz.fade_event` gained optional `move=None` and `legs_out=None`. Left out they change nothing: `weekend_fade`, `holiday_fade`, `xyz_shadow` and
`stack_exec` call it as before (tests/test_hl_xyz.py, test_holiday_fade.py, test_xyz_shadow.py, test_stack_exec.py pass; tests/test_fade_forward.py checks
equality on every traded weekend of a synthetic record). No trial count change for that.

### 5. Not built (the candidates dropped, for HL_EDGE if you want them recorded)

- `audit_carry_maker24`: needs at least 8 Monday rebalances on the tape (2 exist: 2026-11-09 and 11-16), the per-Monday carry trade lists from state files
  whose format is not in this checkout, and a 24-hour resting policy maker_exec does not have (it re-quotes each minute and crosses within 15). Register it on
  the PC once 8 Mondays exist, so its loader is written against the real journal.
- `audit_carry_rebuild_4h` (measurement): needs hourly Binance premium history; the PC holds only hl_shadow's cache (about the last four weeks), and
  `data/funding_raw` ends 2026-10, so the overlap is about a week. Needs a monthly `premiumIndexKlines` download first.
- `audit_idle_yield` (measurement): phase A is the venue's rules and an account's replies, not history; the USDC rate record starts 2026-11.
- `funding_cap_decay`: its "cap" of 0.05 % is Binance's 8-hour interest clamp, not the cap; the event is `funding_spike` (81, 131) and, at the real cap,
  `cap_switch` (111, failed development, t 1.13); a 4-hour hold needs hourly prices we do not hold for most perps.
- `perp_launch_cap` / `listing_funding_revert`: rest on a 24-hour zero-funding holiday for new Binance perps that the repo does not establish (checkable from
  `data/funding_raw`'s first settlements of each new symbol, which would settle the premise without a trial); the listing family is covered by 48, 108,
  197 and 246, and at daily resolution this is `funding_spike` on young coins.
- `builder_ex_div`: no dividend dates on disk.
- `q_end_oi_cap`: at most about 11 quarter ends in development; month-end `tom` (79) failed; open interest only for 30 coins chosen later (cluster 84's
  survivorship).
- Round-number ideas (`round_oi_revert`, `round_anchor_fade`, `margin_tier_fade`): hourly BTC/ETH rules at taker cost have failed repeatedly (184 to 189,
  241); the effect sizes in the literature are a few bp, under a 13 bp round trip.
- The rest of both queues: tested families (listing, delisting, unlock, funding interval, Upbit, ETF, macro, Wikipedia, COT, lead-lag) or data not held
  (dated futures, Launchpool, vault flows, stablecoin supply, maintenance and tick-size notices).

# W61 A12: H6/H8 replay harnesses, Meme Shield 24 h outcome label, M8 listing recorder, flow-calendar receipt stamp

- **Date:** 2026-12-04. **Wave 61, track A12**, Pure Lane A, paper only. Follows the "still open (Lane A)" list in `W61_MEME_DETECTIVE_GAP_AUDIT.md` (E4, E6, E7, B1c, B9).
- **Status: proposal only.** Nothing here is registered. `docs/HL_EDGE.md` and `apex/trials.py` (`REGISTRY_TRIALS = 320`) are untouched. The owner/main agent moves the three trial proposals below into HL_EDGE before any real-data verdict (blocker B-REG).
- **No real-data result was produced.** Synthetic fixtures in the tests prove mechanics only. The only real-data command run was `python -m apex.detective_funding_replay --census` (coverage counts, no outcomes).
- Hard line 1 held: every item trades against fakers or measures public information speed. Nothing creates volume, bundles supply or pushes a price.

## 1. What was built

| Item | Module | Tests (`tests/test_w61_a12_replay_outcomes_listings.py`) |
|---|---|---|
| H6 schedule-mismatch replay | `apex/detective_funding_replay.py` `replay_h6_schedule_mismatch`, `h6_decision_prefix_sha256` | hand-computed P&L, planted edge PASS vs noise, shortened interval + censoring, prefix hash vs future mutation and input shuffle, bad inputs refused |
| H8 first-hours listing replay | same, `replay_h8_listing_carry`, `h8_decision_prefix_sha256`, `infer_listings_from_archive`, `infer_listings_from_caches` | listing inference + censoring, mechanics + mature-window control, no-depth skip, prefix hash, CLI refusal without registration, local-cache loader + census |
| Meme Shield 24 h label + 1,000-mint floor | `apex/meme_desk/shield_outcomes.py` (`label_dead_at_24h`, `calibration_rows_from_recorder`, `calibrate_dead_at_24h`, `prove_label_causality`); `meme_shield.calibrate_survival_monotonicity` now returns `verdict` with the floor | every death reason, every undetermined case, determinism (dupes, order, later `as_of`), causality proof, floor withholds rates, PASS/FAIL/band floor, recorder read with torn tail |
| M8 listing recorder | `apex/meme_desk/listing_recorder.py` | 5 parsers, fail-closed parsing, network off by default, receipt vs publication stamps, dedupe, resume after torn line, corrupt row refused, latency rows, all sources with fakes |
| Flow-calendar receipt stamp | `apex/detective_h1_h16.FlowCalendarEntry.received_at_ms`, `known_at_ms`, `receipt_latency_ms`; `UnifiedFlowCalendar.latency_to_act`, `latency_report`; `listing_recorder.to_flow_calendar_entry` | visibility gated on receipt, latency split, causality proof with stamps, recorder row to calendar |

## 2. Trial proposals (register before running)

### P1: H6 schedule-mismatch carry, replay on recorded settlements

- **Data:** Binance settlement prints (`data/funding/binance_*USDT`, `data/funding_raw/*USDT`) as leg A; HL hourly prints (`data/funding/hyperliquid_*`, `data/hl/funding_recent`) as leg B. Census 2026-12-04: 82 overlap coins, 334,152 leg-A settlements, 174,330 of them on an inferred interval under 8 h (includes symbols whose default is 4 h, not only cap-driven shortening).
- **Rule:** schedule the next leg-A settlement from the last print and its causal interval; decide 10 min before it with the last settled leg-A rate and the newest HL print (<= 2 h old) through the pre-registered `evaluate_h6_schedule_mismatch_carry` (maker gate, 5 bp minimum net); hold to 10 min after; book the prints actually settled in `(entry, exit]`.
- **Costs:** 4 legs at base fees (Binance 2.0/5.0, HL 1.5/4.5 bp), registered 2 bp basis haircut (basis is not recorded; charged, not measured), 2x-cost stress.
- **Controls:** 200 seeded random-direction draws on the same events; forecast one settlement late.
- **Bar (fixed):** >= 100 trades, mean net maker > 0, at 2x cost > 0, late > 0, z vs control >= 2, daily Sharpe >= 0.75, DSR (firm trial count) >= 0.90 -> PASS. Gross z >= 2 with net <= 0 -> REAL_BUT_UNTRADEABLE. < 30 trades -> INSUFFICIENT_SAMPLE.
- **Known weakness:** Binance publishes a live *predicted* rate; the replay uses the last settled rate (weaker forecast). If P1 fails, the coupling to try is the premium-index forecast once a recorder stores it, not a looser bar.
- **Holdout:** propose the dev/holdout split at registration (suggest 2026-07-01 onward as holdout, matching the HL bulk split's spirit).

### P2: H8 first-hours listing carry, replay

- **Data:** HL listings inferred from the first print in a cache that started >= 7 days before it (8 inferable on this PC, 7 with a Binance hedge series). **Blocker:** this is below the 30-trade floor almost surely, and no listing-hour depth is recorded. Unblock: LB10 in `W61_MEME_LANE_B_GAPS.md` (HL `fundingHistory` + `meta` backfill for every listing, and a listing-hour `l2Book` depth recorder). Until then any run returns INSUFFICIENT_SAMPLE or skips (`DEPTH_NOT_RECORDED`); `--assume-depth-usd` is available but labels the report `depth_assumed: true`.
- **Rule:** each HL settlement in the first 72 h after the listing is known: pre-registered `evaluate_h8_new_listing_carry` (taker gate, 25 bp minimum, depth/borrow/hyperp gates), hold 12 h (or to the window end), non-overlapping per coin.
- **Costs:** 2 x (HL + hedge taker), 6 bp slippage, hyperp haircut, plus a 10 bp listing basis haircut (charged, not measured), 2x stress.
- **Controls:** random direction (200 draws); same rule 72 h to 30 d after listing (the edge must be the *first hours*); entry one hour late.
- **Bar (fixed):** >= 30 trades, mean net taker > 0, 2x cost > 0, late > 0, z >= 2, DSR >= 0.90, listing window beats the mature window -> PASS; otherwise as P1.

### P3: Meme Shield calibration on rule `dead_at_24h.v1`

- **Label (exact):** horizon `H = launch source time + 24 h`; only rows received by `H`. Reference = last liquidity snapshot received by `T0 + 120 s`; terminal = last liquidity snapshot received by `H` with source time in the last hour. DEAD if terminal real liquidity <= 10 % of reference (or zero), terminal FDV <= 10 % of reference (price down >= 90 %), a terminal holder snapshot shows < 10 non-excluded holders, or (only with a producer-asserted gapless tape) no trade in the last 6 h. Otherwise ALIVE. UNDETERMINED (not counted) when the horizon has not passed, there is no reference or terminal liquidity, or reference FDV is zero.
- **Score:** the last recorded shield score decided within `T0 + 120 s` (`Recorder` `ScoredSnapshot` rows, written by `feed_frame_bridge.score_feed`).
- **Bar (fixed):** >= 1,000 determinate mints (below that the verdict is INSUFFICIENT_SAMPLE and band rates are withheld), >= 30 per band (low 0-7, mid 8-10, high 11-12), death rate non-increasing and low > high, label-permutation p <= 0.05 (200 seeded draws) -> PASS; else FAIL.
- **Blockers:** B-FEED (no live launch tape on this PC) and LB11 (relay must emit a pool-state probe near `T0 + 24 h`, else most dead mints stay UNDETERMINED).
- **Known risk:** curve-to-pool migration moves liquidity; the producer must report the active pool's real liquidity.

## 3. M8 latency measurement (forward measurement, not a trial)

- Rows hold `published_ms` (venue clock) and `received_ms` / `request_sent_ms` (receipt clock) in separate fields; the recorder never subtracts them. `latency_rows` forms the cross-clock difference only for non-backlog rows and can drop rows after a recorder outage (`max_poll_gap_ms`).
- Sources: Binance CMS catalog 48, Upbit announcements (category trade), Bybit v5 `new_crypto`, OKX `announcements-new-listings`, Coinbase `/products` (new ids; no publication time, so no latency). Response shapes are pinned by test fixtures from the venues' public docs/pages and **not yet confirmed by a networked poll on this PC**: the first run with `--network` confirms them (a mismatch writes nothing and reports `ListingParseError`).
- Polling interval is the latency floor; scheduling the recorder is LB8 (protected launchers).
- `UnifiedFlowCalendar` now gates on `received_at_ms` when present (`known_at_ms`), and `latency_to_act` splits publication->receipt (cross-clock) from receipt->action (same clock). Entries without a receipt stamp behave exactly as before (replay of official timestamps).

## 4. Exact commands and results (this PR)

- `python -m pytest -q tests/test_w61_a12_replay_outcomes_listings.py` -> 30 passed.
- `python -m apex.detective_funding_replay --census --data-root <PC data>` -> coverage above. No `--run` was executed (refused without `--registration-ref` by design).
EOF
echo done
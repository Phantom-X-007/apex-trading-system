# W61 A8: Track C gap audit (Rate desk R1-R3, Liquidation & Oracle desk O1-O4)

- **Date:** 2026-12-04. **Lane:** pure Lane A (no Lane B, protected, app static or server file touched).
- **Scope:** `docs/APEX_MASTER_STRATEGY.md` section 10 (R1-R3), section 11 (O1-O4), section 15 Track C.
- **Method:** read every module matching rate / box / liquidat / oracle / manipulation, checked for stubs, assumed or
  hard-coded data in non-test paths, missing recorder persistence, missing causal proof or realistic costs, missing
  shadow mode and missing tests. One live public smoke (read-only, 2026-12-04) checked the new parsers against the
  real endpoints.
- **Lane B / sealed needs** found by this audit are in `docs/pending/W61_LIQ_LANE_B_GAPS.md`.

Status key: **DONE** (built, tested, records real data), **PARTIAL** (engine exists, a named piece missing),
**ENGINE ONLY** (pure math on fixtures; never fed real data), **BLOCKED** (needs an account, key or owner act),
**FIXED IN THIS PR**.

## Summary table

| Item | Module(s) | Status | Exact gap |
|---|---|---|---|
| R1 rate map engine | `apex/rates/usd_rate_map.py` | DONE | Exact-Decimal box pricing (European/linear only), ladders, box-stress gate, sealed snapshot. No gap in the engine. |
| R1 recorder: Deribit box, Aave/Morpho/Kamino, sUSDe, HL + Binance funding/basis, SOFR, T-bill | `apex/live_recorders_suite.py` `record_usd_rate_map`, `scripts/run_master_recorders.py` | DONE (with flagged assumptions) | Persists `state/paper/usd_rate_map.json` (atomic) + `data/recorders/usd_rate_map.jsonl` (append, sealed manifests). Assumed, not measured: Binance `available_liquidity_usd` hard-coded to 25,000,000 (funding) and 10,000,000 (basis), Bybit 10,000,000; every `exec_cost_apr_pct` (HL 0.60, Binance 0.75, Bybit 0.65) is a constant. Contract drift: the pending spec says `state/rates/usd_rate_map_YYYYMMDD.jsonl`, the recorder writes `data/recorders/usd_rate_map.jsonl`. |
| R1 OKX funding | `apex/rates/r1_supplement_feeds.py` (new) | **FIXED IN THIS PR** | OKX was a launch venue absent from the map. Now fetched (public `funding-rate`), interval from `nextFundingTime - fundingTime`, source clock `ts` kept apart from receipt; fed through the recorder's own `extra_rate_quotes`. Live smoke 2026-12-04: BTC/ETH/SOL-USDT-SWAP parsed, 8 h. Not yet wired into `scripts/refresh_live_master_app.py` (one-line swap, listed below). OKX OI not measured (`available_liquidity_usd = 0`, flagged). |
| R1 SPX box via IBKR | none | BLOCKED | No IBKR account or market-data subscription. Nothing in the repo reads SPX options. Unblock: owner opens IBKR (portfolio margin, non-US resident) + OPRA data; or approves a delayed public source (Cboe delayed quotes) as a research-only stand-in. Without an SPX box the stress gate falls back to the Deribit box. |
| R1 Control Center table | `apex/app/data.py` `_sanitize_master_desks_board` reads `usd_rate_map` rows; feed TTL 900 s | PARTIAL | Wired for the recorder's snapshot. The R2 paper book and the O3 recorder outputs (below) are new JSON files with no app reader yet (endpoints listed below). |
| R1 schedule | `deploy/compose.yml` `frontier-refresh` (every 30 min) and the app's auto public refresh | PARTIAL | Runs on the server compose stack, which is not deployed yet (hosting gap). The spec asks for 14 continuous days of hourly recording; that clock has not started on a server. |
| R2 rate-arb decision | `usd_rate_map.evaluate_rate_arbitrage`, `evaluate_deribit_box_vs_hl_funding` | ENGINE ONLY until this PR | One snapshot at a time; nothing ran it through time. Pairs cheapest borrow with best carry without modelling the delta-neutral hedge capital a perp-carry leg needs (a funding leg ties up spot + margin). Box-free maps always block (fails closed: no box means no stress read). |
| R2 paper book | `apex/rates/r2_paper_book.py` (new) | **FIXED IN THIS PR** (paper engine) | Runs the decision through recorded history with the pending spec's stresses (double cost, 1-snapshot lag, both) and a random-entry control that keeps block count and lengths. Accrues only on interval-start rates; unobserved gaps and missing legs accrue zero. Reports `registration_status = PENDING_NOT_IN_HL_EDGE`, `verdict = UNREGISTERED_NO_VERDICT` until the code owner merges `docs/pending/rate_desk_r1_r3.md`. |
| R2 registration | `docs/pending/rate_desk_r1_r3.md` | PENDING | Not in `docs/HL_EDGE.md`; trial count unchanged at 320. Owner/main-agent merge needed before any real-history verdict. |
| R3 financing | `usd_rate_map.allocate_sleeve_financing` | ENGINE ONLY | 50 % borrow cap, auto-cut under 2 %, Deribit 25 % counterparty cap, all exact. No sleeve has passed its forward record, so nothing to finance; real borrowing is an owner act (hard line 2/3). |
| O1 liquidator scorer | `apex/liq_desk/o1_liquidator_shadow.py` | ENGINE ONLY | Exact EV (close factor, bonus, flash fee, swap fee + impact, gas, tip) and causality proof, but every candidate is fixture data. Latency win probability uses ASSUMED latencies (`our_latency_ms = 80`, `competitor_median_latency_ms = 120` defaults), never measured. No Lane A reader of any real underwater-position feed. |
| O1 real position feeds | `apex/fund/hyperlend_liquidation_indexer.py` (HyperEVM, read-only), `apex/mev_liquidation_queue.py`, `apex/felix_cdp_liquidation_watcher.py` | PARTIAL | HyperLend indexer is real and read-only (scheduled from `scripts/run_master_all_stacks.py`); Felix/queue engines are pure. Solana (Kamino/MarginFi/Save) and Aave/Morpho/Euler/Spark position discovery live only in Lane B bots. No shadow log anywhere of "liquidations that actually happened on chain vs. would our tx have landed first, and at what net bonus" - the section 11 verification step. |
| O1 live bots (Solana first, EVM, flash loans) | `sol_jito_bot/`, `mev_bot/`, `keepers_evm/`, `evm_hidden_edges_bot/` | Lane B / sealed | Read-only here. Needs listed in `W61_LIQ_LANE_B_GAPS.md`. |
| O2 HL liquidation map engine | `apex/liq_desk/cascade_and_radar.py`, `o2_o4_cascade_and_radar.py` | ENGINE ONLY | Bucket density map, front-run-magnet and ride-chain rules, random-level control, causality proof: fixture-fed only. |
| O2 forward map recorder | `scripts/hl_liq_map.py` + `apex/strategies/liq_map.py` | PARTIAL | Real public snapshots (tape addresses -> `clearinghouseState` -> positions by liquidation price, addresses not stored) and an evaluator against mirrored/random levels. Not scheduled anywhere; its snapshots are never converted into the liq_desk engine's `PublicLeveragedPosition` input. (`apex/strategies/*` belongs to another agent; adapter not built here.) |
| O2 two registered trials | `docs/pending/liq_cascade_o2_o4.md` (+3 trials), `docs/pending/inefficiency_liquidation_cascades.md` (Study 2) | PENDING | Neither is in `docs/HL_EDGE.md`. Two overlapping pending registrations for the same cascade idea: the code owner should merge one cluster, not both. |
| O3 oracle-lag analyzer | `apex/liq_desk/o3_oracle_lag_analyzer.py` | ENGINE ONLY until this PR | Never saw real data. Conceptual gap found on real data: it scores "buy from / sell to the protocol at the oracle price" for every consumer, including lending markets (Aave, Kamino, MarginFi), where no such fill exists (a stale oracle there moves liquidation timing). Also mixes clocks: `lag_ms = now_ms - oracle_publish_ts_ms` with no clock-domain field. |
| O3 measurement per feed and protocol | `apex/liq_desk/o3_oracle_lag_recorder.py` (new) | **FIXED IN THIS PR** (Chainlink live; Pyth BLOCKED) | Records real oracle-vs-CEX observations: Chainlink ETH/USD and BTC/USD read on chain at one block (lag on the chain clock only), Pyth via Hermes (flagged cross-clock), Coinbase -> Kraken -> Binance (USDT, flagged) executable bid/ask. Append-only sealed rows, atomic sealed snapshot with the analyzer's report + history distribution, `fill_model_applies` per consumer kind, network off by default. Live smoke 2026-12-04: Chainlink ETH 684 s old and 49.2 bp off Coinbase (under its 50 bp band); **Pyth Hermes answered HTTP 401** (now needs an API key): blocker recorded, not routed around. |
| O3 legacy rebase/oracle engines | `apex/oracle_lag_and_rebase_arb_engine.py`, `apex/oracle_lead.py` (C275), `apex/oev_oracle_engine.py`, `apex/live_public_feeds.py` | ENGINE ONLY / PARTIAL | The rebase engine is fixture-only (ERC-4626 / Pendle / LST / CDP). `oracle_lead` is a registered study on HL builder-market tape. `live_public_feeds` reads Pyth for the OEV quorum and will now fail the same 401. |
| O4 manipulation radar | `cascade_and_radar.evaluate_o4_manipulation_radar` | ENGINE ONLY | Detectors need spot depth at 2 %, perp market cap, top-account OI share and lending collateral concentration; no Lane A feed produces any of them from real data. |
| O4 self-defence rule live | `apex/live/order_gate.py` reads `APEX_MANIPULATION_ALERT_PATH` (opt-in, alert must be <= 30 s old) | PARTIAL (no producer) | The Lane B consumer exists, but no process writes a fresh alert file. Without a producer every runner runs with O4 off. Producer design below; it is Lane A but needs the data the radar lacks. |

## What this PR builds (all Lane A, paper/shadow, network off by default)

1. `apex/liq_desk/o3_oracle_lag_recorder.py`: O3 per-feed / per-protocol lag and no-mid-fill edge measurement.
   - Files: `data/recorders/o3_oracle_lag.jsonl`, `state/paper/o3_oracle_lag.json`, `state/paper/o3_oracle_lag_status.json`.
   - `python -m apex.liq_desk.o3_oracle_lag_recorder --allow-network --samples 360 --interval-s 10` gives an hour of 10 s
     samples; hourly `--once` gives the age-at-observation distribution.
2. `apex/rates/r1_supplement_feeds.py`: OKX funding into the R1 map through the recorder's `extra_rate_quotes`.
3. `apex/rates/r2_paper_book.py`: R2 paper book with the registered stresses and a block-preserving random-entry control.
   - `python -m apex.rates.r2_paper_book --history data/recorders/usd_rate_map.jsonl --out state/paper/r2_paper_book.json`.
4. Tests: `tests/test_w61_track_c_recorders.py` (47 tests: fail-closed parsing, request guard, clock separation,
   no-future dependence, sealing/tamper, network-off default, stresses, control determinism).

## Wiring wanted (not done here; owner/other agents)

- `scripts/refresh_live_master_app.py` `_refresh_live_master_recorders`: replace `recorders.record_usd_rate_map` with
  `apex.rates.r1_supplement_feeds.record_usd_rate_map_with_supplements` (same signature for the arguments it passes;
  the explicit transport keeps the network choice there). This puts OKX into the live map.
- A scheduler entry (server compose or Windows task) for `o3_oracle_lag_recorder --allow-network --once` every 5-15
  minutes and for `r2_paper_book` hourly after the R1 recorder.
- App endpoints (owner-gated as the other desks are; server.py is Lane B):
  - `GET /api/desk/o3_oracle_lag` -> `state/paper/o3_oracle_lag.json` `history.per_feed`, `history.by_feed_protocol_asset`,
    `latest_poll.summary` (viewer-safe: no addresses, no feed ids).
  - `GET /api/desk/r2_paper_book` -> `state/paper/r2_paper_book.json` (`variants.*` without `pnl_curve_tail` for
    viewers, `registration_status`, `verdict`).
  - The existing `usd_rate_map` table picks OKX rows up automatically once the refresh swap above lands.

## Blockers named exactly

| Blocker | Unblocks | Who |
|---|---|---|
| Pyth Hermes now returns 401 without a key | O3 Pyth rows; the OEV quorum's Pyth source in `live_public_feeds` | Owner: obtain a Hermes API key through Pyth's official path; then add an authenticated transport (Lane B review since it carries a credential). |
| No IBKR account / OPRA data | R1 SPX box, the primary stress-gate input | Owner: open IBKR with portfolio margin + options data; or approve Cboe delayed quotes as a research stand-in. |
| No server running the compose stack | R1 14-day continuous record, O3 sampling cadence | Owner: provision the VPS (deploy kit already tested). |
| R2, O2 (x2) and O4 registrations pending | Any verdict on real data | Code owner merges `rate_desk_r1_r3.md` and one of the two O2 cascade registrations into `docs/HL_EDGE.md` and raises `REGISTRY_TRIALS`. |

## Next Lane A gaps, ranked (not built here)

1. **O4 alert producer** (`state/paper/o4_manipulation_alert.json`, format the order gate already reads:
   `{"now_ms": int, "o4_vetoed_tokens": [...]}`, refreshed at least every 30 s). Needs: per-coin HL `l2Book` depth at 2 %
   (public), perp market cap (DeFiLlama/coingecko public), top-account OI share (from the `hl_liq_map` snapshot
   positions: largest single position / OI, no address kept), and the HL oracle-vs-spot pump over the window. Without
   the market-cap and top-account inputs, detector (ii) cannot fire; do not fill them with zeros.
2. **O2 adapter** from `state/liq_map/*.json.gz` to `cascade_and_radar.PublicLeveragedPosition` + a schedule for
   `scripts/hl_liq_map.py snapshot` (coordinate with the `apex/strategies` owner, since `liq_map.py` lives there).
3. **O1 realized-liquidation shadow log** (Lane A reader): public chain events of actual liquidations (Aave
   `LiquidationCall`, Morpho `Liquidate`, Kamino/MarginFi liquidation instructions) with block time, bonus and the
   liquidator's tx position, joined with what our scorer would have done. That is the section 11 "would we have won"
   evidence; it needs only public RPC reads.
4. **Measured costs**: replace the constant `exec_cost_apr_pct` and the hard-coded Binance/Bybit liquidity in the R1
   recorder with measured spread/depth (public order books) and measured OI.
5. **O3 analyzer fix**: carry a consumer kind into the analyzer itself (this PR annotates scored rows outside it) and
   a clock-domain field on `lag_ms`.

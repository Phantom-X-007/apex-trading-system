# VENUE and cost-rejected idea families, re-triaged under the 2026-11-28 operating stance (2026-11-29)

Track F #9 (`docs/APEX_MASTER_STRATEGY.md` section 14C-E, "Re-triage the VENUE class now" and "REJECT: re-read only those rejected for cost"). Input: `docs/IDEA_TRIAGE.md` and
`docs/idea_triage.csv` (written 2026-11-21: 530 queued entries, 98 families). **Nothing here was built or run, and no price or return was read.** This is a routing table: where each
family now goes, what unblocks it, and what it must not become. Registrations, if any, are separate pages in `docs/pending/`.

## Rules this page follows

- The stance moves in play are **(3) unblock** (an account, a server, data), **(5) fix execution** (maker-only), **(6) re-route** (to the venue or desk where the counterparty actually is).
  It never re-scores an old result with a looser bar. A family whose own measured result was negative stays negative; it is only re-pointed at a mechanism that was not tested.
- **Legal and venue risk is flagged once, in one line, and the owner decides** (stance, "Do" 1). Accounts are the owner's act (hard line 2): where a row says "needs the Binance account",
  that is the blocker named exactly, not a reason to park the family.
- A VENUE row says what it was waiting for in the 2026-11-21 triage, whether that blocker has moved (owner approvals of 2026-11-26/28, `docs/SWEEP_14C_LIVE_DELTA_2026-11-29.md`), and the desk
  it now belongs to (section 9 desk map).
- Hard line 1 (no price-pushing, no creator-side deception) is untouched by every row.

## A. The nine VENUE families (9 families, 25 names, 47 queued entries)

| Family (names) | Waiting for (2026-11-21) | Has it moved? | Desk it now belongs to | Next step (one registration or one recorder, not a build-out) | Must not become |
|---|---|---|---|---|---|
| `kimchi_arb_upbit` (upbit_premium_revert, korea_night_isolation, krw_parity_spread, upbit_settle, basis_vol_regime, listing_kimchi_delay, upbit_q4_tax) | An Upbit KRW account and cross-border KRW settlement ("a legal and venue decision"); C194-196 failed as signals on Binance | The traded form still needs the account (legal flag, once: Korean bank-linked KRW rails). The **measurement** form does not: Upbit's public hourly bars are free | **H13** Korea premium and Upbit listings (feeds M8 CEX-listing sniper) | Record Upbit KRW hourly bars against a USDT reference; register H13's premium-as-sentiment-signal and the listing pop (`listing_kimchi_delay`) as one study on recorded data | A KRW settlement trade built before the premium is shown to carry information net of the withdrawal path |
| `product_yield_hedged` (stable_earn_hedge, supply_yield_spike, launchpool_hedge, lp_staking_yield) | Binance Earn/Launchpool or staking access; "'short the stablecoin perp' does not hedge anything" | Binance account is being opened; the rate-map recorder (R1) is the owner-approved route | **R2** rate arbitrage (R1 recorder first; R3 finances proven sleeves) | Fold the four names into R1's table: yield leg priced from Aave/Morpho/Kamino/Earn APRs, hedge leg from perp funding. One R2 registration once R1 has two weeks | A "risk-free" claim: the triage's own reasons stand (smart-contract and issuer risk, rewards in a different token) |
| `delist_basis_binance` (delist_basis_drift, spot_delist_spread, delist_spot_drift, future_delist_convergence) | A Binance spot + futures account; both legs Binance, thin dying books | Same blocker (account). Master strategy already gives the counterparty: CEX spot delistings force selling while the HL perp keeps trading | **H10** delisting announcements; `delist_peers` (286) | Register H10 as the *spot-delist vs HL-perp* form, distinct from the failed `futures_delist` (140, t -1.09), once the notice recorder (`apex/data/notices.py`) has events. The Binance-only basis legs stay an optional second leg | The last-minutes form (`delist_last_minutes`, section B) |
| `stable_peg` (stable_spread_hedge, stable_gap, stable_basis_roll) | Binance spot, or HL spot USDT0/USDC history (not recorded) | Partly: HL spot pair history can be recorded now with no account | **I2 distressed** ("depeg with redemption"; Flow desk) | Record USDT0/USDC on HL spot; register the "buy under 0.97 with an on-chain redemption at 1.00 within N days" study (Track A item 3). Mint/redeem edge is a few bp, so the depeg tail is the whole trade: size to it | A peg-scalp at taker cost on a few-bp edge |
| `staked_discount` (staked_premium) | Binance spot or DeFi (HyperEVM) access; LST price history | The HyperEVM version (kHYPE/stHYPE) is reachable with the keeper stack (`mev_bot`, `keepers_evm`), read-only first | **I2 distressed** (LST discount) + **H15** cross-chain/on-chain gaps | Record LST price vs underlying NAV on HyperEVM; register once there are enough discount episodes. HL_EDGE s47 found the HYPE unstaking queue under 10 events a month: expect few | An unhedged discount long with smart-contract risk uncounted |
| `token_migration` (token_swap_arb, contract_swap_basis) | Binance spot; migration announcements (catalog, free) | Announcements are free now; the trade needs the account | **H15** (+ `delist_peers`/`dex_twins` schedule) | Build the dated announcement list first (data, no trial); register after it has 10 or more events. Convergence is forced by the swap contract, which is why it is worth the list | Trading before the list exists: a few events a year cannot support a bar |
| `binance_spot_basis` (basis_flip_signal, spot_perp_depth) | A Binance spot leg | As a directional signal it is dead (C203 basis_low; C205/206 depth fail). The account does not revive that | **H5-H7** funding/basis loops and `cross_venue` (270) once Bybit/OKX data lands (Track F #8, `scripts/fetch_bybit_okx_archives.py`) | No new registration: it is a data column for `cross_venue`/H7. Close the directional form | A basis-flip timing rule (its own measured result is negative) |
| `okx_binance_gap` (binance_okx_fade) | OKX data and account, unreachable from this PC (DNS sinkhole to 202.3.218.137) | The blocker is legal, not technical: counsel's written answer on whether the owner/entity may use OKX comes first. The Tokyo VPS (approved in principle 2026-11-28) is for latency on venues the owner may legally use, never a way to reach a blocked one; never route around the block from the PC or a server | **H15** + `cross_venue` (270), `venue_twins` (272) | Only after counsel's answer: fetch OKX/Bybit funding and hourly klines (Track F #8). The 3-day 0.5 % gap form usually means two tokens, not a mispricing (triage); check identity first, as `checked_market` does for HL vs Binance | A gap fade without a same-instrument identity check |
| `cfd_triple_swap` (ic_swap_wed) | IC Markets MT5 **trading** (read-only then) | **Moved:** owner decision 2026-11-28 allows MT5 **demo** trading on an IC Markets demo account (live stays read-only; a live order needs a separate go) | **MT5 demo** (with V1 ROC-reset and the Session desk) | Verify the swap weekday and hour from the demo account's own symbol specification (GROUND_TRUTH 1.2 says unverified), then register one demo forward record | Any live MT5 order; a "priced cost is not a forced trade" caveat from the triage still holds: measure swap vs the Wednesday move, do not assume it |

## B. REJECT families rejected for cost: what the maker-only logic can and cannot do

The 39 REJECT families were rejected for several reasons. Reading the 39 reason lines in `docs/IDEA_TRIAGE.md`, seven name cost (a "13 bp" round trip, "below cost", "cost and slippage", "the cost wall")
as a reason; the other 32 were rejected on mechanism, rule misreadings, too few events or missing counterparties, and cost is irrelevant to them. Rereading the seven, with today's `lead_lag` maker re-run as the calibration:

> **Calibration (lead_lag_maker_c243, run 2026-11-29, `docs/pending/lead_lag_maker_c243.md`).** A real, positive gross edge (test gross Sharpe +0.56) had a break-even fee of **4.44 bp a side**, essentially
> the taker fee. Dropping to the 1.5 bp maker fee bought +0.37 Sharpe and still failed every bar; on 2026 the break-even was negative, so no fee helps. **A maker-only re-run helps only a family whose gross edge
> per side is already well above 1.5 bp and does not depend on fills arriving at the worst moment.** Measure gross first (free, no trial): `apex.lead_lag_maker_study.breakeven_side_bp` is the yardstick.

| Family (names) | Rejected because (triage) | Cost the real reason? | Verdict now |
|---|---|---|---|
| `round_numbers` (round_number_trap, round_anchor_fade, round_oi_revert, market_cap_rounding) | "1-24 h holds against 13 bp for an effect of a few bp at best; no forced counterparty" | **Yes, mainly** | **The one genuine maker-only candidate.** Fading a level is a resting limit order by nature (post-only at the level, 1.5 bp), so the 13 bp round trip was a taker assumption. Register one study: levels fixed before reading prices, post-only entries *and* exits, fill conditional on price arriving (the adverse case is the test). Counterparty is real: stop and liquidation clusters sit at round numbers, which is the O2 map's subject; fold the result into O2 |
| `cme_settlement` (cme_settlement_convergence) | Mis-states the contract; the real window (15:00-16:00 London) is "a one-hour trade on BTC at 13 bp" | Partly (the premise was also wrong) | **Fold into the Session desk (S3):** the 15:00-16:00 London hour is one bucket of S3's hour-of-day decomposition, with the maker-only entries `hour_season` already gets. No separate registration |
| `contract_spec_changes` (tick_size_widen, tick_step_signal, tick_vol_ratio, contract_basis_drift, contract_spec_fade, quote_swap, trading_fee_hike) | "Administrative changes with no forced counterparty; effects are below cost; notices not parsed" | No: no counterparty | Stays closed. If H8/H7 recorders already parse notices, log these events there at no extra cost; do not register |
| `volume_jam` (traffic_density, traffic_bottleneck, silence_duration_long) | Compression breakouts with 4-12 h holds; kill list shows PF 0.36-0.93 for the nearest rules | **No:** the nearest rules lose gross | Stays closed. Cheaper fills do not fix a profit factor under 1 before cost |
| `higher_moments` (seismic_stress, kurtosis_shock, skew_collapse) | C185 `hour_skew` fails dev (-0.64); "hourly forms add the cost wall" | No: the weekly test already failed | Stays closed |
| `aftershock_decay` (omori_tail, omori_decay) | "An analogy, not a mechanism; 4-12 h holds at 13 bp" | No | The usable half is already routed: cascades continue (C244) is **O2 cascade-follow** (Track F #6). Stays closed as a standalone |
| `delist_last_minutes` (delisting_liquidation_recovery) | "A 1-hour trade on a dying book; cost and slippage take any bounce, and a halted market cannot be exited" | Partly | Stays closed: a maker order needs a queue and a dying book has none; the forced-seller trade is **H10** (section A) |

`hour_season` (241) and `lead_lag` (C243) were not REJECT families; they are the first two maker-only re-runs of Track F #7. `lead_lag` is done and **fails** (this PR). `hour_season` is next and is
a separate registration.

## C. What changes in the generator

The triage found 56 % of generated entries re-propose settled questions (14C section F, "Idea generator"). For the families above, add to the generator's closed list: `volume_jam`,
`higher_moments`, `contract_spec_changes`, `delist_last_minutes`, the directional form of `binance_spot_basis`, and `lead_lag` at any fee under k = 3, H = 6. Point it at the desks in this table
(H13, H10, H15, R2, I2, S3, O2, MT5 demo) so new entries arrive already routed.

## D. Order of work (by what is cheapest to unblock)

1. `okx_binance_gap`/`binance_spot_basis` data: `scripts/fetch_bybit_okx_archives.py` from the Tokyo VPS (this PR ships the fetcher; running it needs the VPS and, for OKX, nothing else: public data).
2. `cfd_triple_swap`: verify the swap schedule on the MT5 demo (no new account).
3. `stable_peg`: record HL spot USDT0/USDC (no account).
4. `round_numbers` maker-only registration (existing hourly data).
5. `kimchi_arb_upbit` measurement recorder; `token_migration` announcement list.
6. Everything that needs the Binance account (`delist_basis_binance` legs, `product_yield_hedged`, `token_migration` trade) waits on the owner opening it; the blocker is named, not a verdict.

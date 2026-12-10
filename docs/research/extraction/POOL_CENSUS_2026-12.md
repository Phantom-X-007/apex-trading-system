# Extraction and market-structure pool census (2026-12-09)

*Measured on 2026-12-09 from public data only: Hyperliquid info API, Bybit and OKX public REST, data.binance.vision, and the full-rate recorder's own tape. No keys, no signing, no orders. Rules and bars were registered first in `docs/pending/extraction_pool_census_2026_12.md` (R1–R3 at 04:14Z, R4/R5 at 04:40Z, R6 at 05:05Z). Each was fixed before it was run.*

## Bottom line

- **The big legal pools that APEX captures none of are funding and HLP. They pay pro rata to capital, not to speed.**
  - **HL main-dex funding.** Longs pay shorts **$0.91M a day net ($1.50M gross)** at today's open interest, and 54 % of coin-hours sit at the 0.00125 %/h floor (≈ 11 %/yr to a short).
  - **HIP-3 funding** (xyz/io/para, $3.74B of OI) moves **$2.66M a day gross**.
  - **HLP** paid its depositors **$63k a day** over the last 12 months (9.6 %/yr; 4.9 %/yr over the last 6 months). That includes HyperCore's backstop liquidations: $2.42M in the last 30 days and $76M all-time, which third parties cannot bid for.
- **Every speed or spread route measured today fails its registered bar:**
  - HIP-3 cross-dex crossed books: +$66/day base; negative at double fees. The median fill at the touch is $99.
  - HL vs CEX funding spreads: negative one day late and at double cost.
  - HIP-3 vs CEX TradFi funding spreads: negative.
  - HL-internal funding spreads: negative.
  - HL-only spot-hedge carry: −$834/day, from thin spot books.
- **What APEX can actually take** is about $300/day per $1M on hedged carry (built, $0 live) plus about $130–260/day per $1M in HLP (built here, disarmed). Both scale with capital, and both are the owner's call: arming and funds.
- **A daily target of $20–30k** would need about $25–35M in these two pools. No speed route measured here changes that.

## Ranked census

Reproduce with `python -m apex.pool_census table`, which reads the committed snapshot `data_2026-12-09/`.

Rows marked "cited" or "could not check" were not measured today. Their APEX figure is the earlier study's judgment. A rule that fails its registered bar ranks at $0, with its base read kept in the row.

| # | Pool | Whole pool | Who takes it (competition) | APEX $/day | At | Our edge | Built in APEX | Claim |
|---|---|---|---|---|---|---|---|---|
| 1 | HL main-dex funding stream to hedged shorts | $905,728 net / $1,496,315 gross a day (longs to shorts) | Every short. 54 % of coin-hours sit at the floor, so hedged-short capital (basis funds, HLP) earns ≈ 11 %/yr. | 300 | $1M at ~$30/day per $100k (cited carry yield) | None needed: pro rata. The hedge leg (HL spot HYPE/UBTC, Binance spot) is the constraint. | Carry book CC_HL/CC_BX on paper (PR #142); testnet pair executor `apex/carry_exec` (Lane B); $0 live | verified (pool); not verified (yield, cited) |
| 2 | HLP: HyperCore backstop liquidations + MM | $63,385/day trailing 12 m ($24,204 last 6 m) on $141M TVL | Every depositor, pro rata. No race; 0 % leader commission. | 263 | $1M deposited (0.7 % of TVL) at the 12-month rate | None needed. The 4-day lockup and crash drawdowns are the cost. | **Built in this work:** `apex/pool_census/hlp.py` (replay + plan) and the Lane B disarmed deposit path (PR #856) | verified |
| 3 | Sui DEX arb | $18k/day (Oct 2024, second-hand) | 8–15 searchers (vendor claim) | 100 | Full node near validators | Fewer competitors, if true | `sui_mev_bot` wired W68-T2 (disarmed) | could not check |
| 4 | Solana atomic / long-tail arb | Inferred $55–75k/day net (from Jito tips) | Top address ~12 % (2025); stake and shreds win | 75 | With $2–6k/month infra | None today | `sol_jito_bot` (disarmed) | could not check |
| 5 | HyperEVM atomic DEX-DEX arb | $1.28k gross / $0.82k net a day, ~70 bots | Top 3 take 79 % | 25 | Kit v2.1, measured reachable $15–34 | Priority-fee bid policy only | Sealed MEV kit v2.1 (disarmed) | not verified (cited 2026-11-26) |
| 6 | Base cyclic arb (post-Denim) | $24.9k/day Jan–Aug 2026 (Bitquery) | 2 searchers send > 80 % of spam | 10 | Node near the sequencer | None | None | could not check |
| 7 | HyperEVM ↔ HyperCore hedged arb | Public claim $20–50k/day (2025, self-reported) | Wintermute and one bot | 5 | Inventory on Core | None | None | not verified (cited: 0 of 1,792 samples profitable) |
| 8 | HyperCore Liquidator vaults (inside HLP) | $2,423,914 in the 30 days to 2026-12-09 (a crash month); $76.0M all-time | HLP only: third parties cannot bid at any latency | 0 (reached only through row 2) | — | — | — | verified |
| 9 | HIP-3 cross-dex crossed books (21 names), R1 | 415,111 crossing episodes in 4.0 recorded days | Closed within minutes. Median replay hold 1.6 min; median size $99. | 0 (base read $66) | Top of book, 300 ms | Growth-mode 0.9 bp fees; reachable from this PC | Twin rules registered (HL_EDGE 104) | verified: fails at 2× fees (−$201) |
| 10 | HIP-3 funding stream (xyz/io/para) | $236,373 net / $2,659,218 gross a day; OI $3.74B | The receiving side, unhedged or hedged on CEX TradFi perps | 0 | R4 and R6 both fail | None found | None | verified |
| 11 | Cross-venue perp funding spread, HL vs Bybit/OKX/Binance, R2 | $11,440/day at 1 % of HL OI (hindsight) | Transient | 0 (base read Bybit $118 on $55M) | — | None | Paper engine `apex/fund/cross_venue_funding_arb_engine.py` | verified: fails |
| 12 | HIP-3 vs CEX TradFi perp funding spread, R4 | $14,305/day at 1 % OI (hindsight) | Transient | 0 | — | None | None | verified: fails |
| 13 | HL-internal funding spread: xyz:GOLD vs PAXG, and twins, R5 | $1,201/day at 5 % OI (hindsight) | Transient | 0 | — | None | None | verified: fails |
| 14 | HL-only spot-hedge carry, R6 (UZEC, HXMR, USOL, UETH, XAUT0, NVDAX) | Funding on ZEC/XMR/gold/NVDA perps | HL spot books are thin: HXMR costs 168 bp of impact at $100k; XAUT0 is $8k deep | 0 | — | None | CC_HL holds HYPE/UBTC only | verified: fails |
| 15 | HL vs Binance spot price gaps | Windows under 200 ms net of USDC/USDT | Co-located takers | 0 | — | None | None | not verified (cited) |

**Excluded:**
- Lending liquidations and OEV auctions (Aave, Morpho, Compound v3, Kamino, Chainlink SVR/Atlas). These belong to the other orchestrator, in PRs #830–#844.
- Sandwiching, front-running user orders or public TWAPs, and pushing an oracle or its source markets. These are hard line 1 and are never built.

## Replay results (all registered before running)

Proof for every row: `python -m apex.pool_census run > census.json`. It reads `docs/research/extraction/data_2026-12-09/*.json.gz`, the inputs fetched on 2026-12-09 for the 30-day window ending 2026-12-09T04:10:22Z (`end_ms` 1796789422640). `python -m apex.pool_census fetch --out <dir> --end-ms <ms>` re-downloads a window.

| Rule | Net $/day | 1 day / 1 s late | Double cost | Control | Pass? |
|---|---|---|---|---|---|
| R1 `hip3_cross_touch` (4.0 recorded days, 3,802 trades, 3,786 closed) | +66 (+$264 total) | +$106 total at 1 s | −$201 total | −$1,896 total | **no** |
| R2 HL vs Bybit perp funding (29.8 d) | +118 (Sharpe 2.64) | −116 | −170 | −734 ± 108 | **no** |
| R2 HL vs Binance (21.7 d, November archive) | +69 | −189 | −138 | −458 ± 126 | **no** |
| R2 HL vs OKX | −65 | −64 | −183 | −276 ± 32 | **no** |
| R4 HIP-3 vs CEX TradFi perps (11 pairs) | −303 | −219 | −814 | −1,000 ± 166 | **no** |
| R5 HL-internal (7 pairs with data) | −43 | −25 | −56 | −21 ± 17 | **no** |
| R6 UZEC / HXMR / USOL / UETH / XAUT0 / NVDAX | −6 / −302 / 0 / −14 / −490 / −22 | all negative but NVDAX (+$29 total) | all negative | — | **no** |

### Notes on each rule

- **R1.**
  - The tape is the full-rate recorder's BBO and ctx for 2026-11-29..12-09: 96 recorded hours, gapped while the PC was off.
  - At double fees the gross ($1,611) no longer covers the fees ($1,772).
  - Relaxing the 2 s quote-staleness rule to 60 s changes little (+$233).
  - The R1 summary is committed as `r1.json.gz`. The tape itself (438 MB extracted) rolls off the recorder after 10 days. To recompute, use the replay functions in `apex/pool_census/hip3_cross.py` on `data/fullrate/hl` before 2026-12-18.
- **R2.** The pool is real, about $10–11k/day at 1 % of OI with hindsight, but it is transient. 72 hours of persistence does not predict the next day well enough to pay 28 bp to flip.
- **R6.**
  - UZEC came closest: funding +$651, basis +$368, cost −$1,219 over 26 held days.
  - The HL spot books are what kill it: at $100k, HXMR costs 168 bp of impact; XAUT0 is $8k deep; NVDAX is $75k deep.

## Built: HLP sleeve, end to end and disarmed (pool #2)

- **Detector and plan (Lane A, `apex/pool_census/hlp.py`).**
  - `portfolio` / `nav` rebuild the depositor NAV from `vaultDetails`. Windows under $1M of TVL or under half a day are dropped, and non-finite data is refused.
  - `plan()` sizes a deposit toward the target, capped at 1 % of HLP TVL.
  - It refuses a withdrawal inside the 4-day lockup, caps a withdrawal at the vault's live `maxDistributable`, and refuses non-finite inputs or a vault closed to deposits.
- **Replay on real history (verified, committed snapshot).**

  | Window | Annualised | Worst ~2-week window | $/day per $100k |
  |---|---|---|---|
  | 12 months | 9.59 % | −0.51 % | 26.3 |
  | 6 months | 4.90 % | — | 13.4 |

  - Every 30-day hold started daily over the last 12 months (335 starts): median +0.11 %, worst −0.49 %, and 21 % of holds negative. HLP pays mostly in crash windows. The 2026-01-21..02-04 window alone was +7.0 %.
  - The correlation of 2-week HLP returns with HL short-carry funding was +0.55 (n = 18), so HLP is **not** a crash hedge for the carry book in this sample.
  - Cross-check against depositors: the 100 largest listed depositors earned a median 7.3 %/yr (equity-weighted 9.0 %) on cost basis.
- **Execution (Lane B, PR #856).**
  - `apex/live/hlp_vault_transfer.py` builds the exact `vaultTransfer` action for the HLP parent address only. It sends only when the owner arms it.
  - It journals before sending, looks up first (re-reads vault equity) before any resend, and never blocks a withdrawal on a cap.
  - Signing is injected: a `HyperliquidL1Signer`-compatible `sign_action`. No key is read or held.

## Owner-gated steps to go live

1. **HLP.**
   - Decide the amount; production plan #11 said "No for now" on 2026-11-26.
   - Confirm on a funded account that `vaultTransfer.usd` is integer micro-USDC. The SDK source says so; it has not been checked on a funded account here.
   - Wire the owner's signer into `hlp_vault_transfer.execute(...)` and create `state/hlp/ARMED`.
   - A deposit locks the funds for 4 days.
2. **Carry book live.** Arm the existing carry path: carry_exec is testnet-only; a mainnet spot leg is PR #158. Then fund the hedge leg. Capacity is $1–5M on HYPE/UBTC and $1M+ on Binance spot.
3. **The CEX perp legs in R2/R4** need a server abroad and venue counsel (AGENT_HANDOFF blocker 4). The data says they don't pay yet, so there is no rush.
4. **Re-measure Sui, Solana 2026 and post-Denim Base** before any arming there. Rows 3, 4 and 6 are not measurements.

## Claims and their status

| Claim | Status |
|---|---|
| HL funding stream $0.91M/day net (45 coins = 97 % of OI, 30 d rates) | verified. The OI used is today's (no OI history exists): not verified for past days. |
| 54 % of coin-hours at the floor | verified |
| HIP-3 funding stream $236k net / $2.66M gross a day | verified. Same OI caveat. |
| HLP 9.59 %/yr (12 m), 4.90 % (6 m); $63k/day pool; 0 % commission | verified |
| Liquidator vaults: $2.42M in 30 d, $76M all-time | verified |
| HLP is not a carry crash hedge (corr +0.55) | verified, n = 18 (weak) |
| R1–R6 results above | verified (committed inputs; R1 from the summary) |
| Binance perp funding history | verified for November only (`data.binance.vision`); `fapi.binance.com` does not connect from here and was not worked around |
| Bybit and OKX public data reachable from this PC | verified (direct, no VPN exit node). Trading there remains the owner's venue-counsel call. |
| HIP-3 growth-mode fee 0.9 bp taker | not verified at the venue (GROUND_TRUTH 1.1 cites trade.xyz docs; `deployerFeeScale` = 1.0 read from `meta`) |
| `vaultTransfer.usd` unit is micro-USDC | not verified (SDK source only) |
| Carry yield ~$30/day per $100k | not verified today (cited: research D and the production re-score) |
| Sui, Solana, Base pools | could not check (cited second-hand) |
| HyperEVM arb $1.28k/day | not verified today (cited 2026-11-26 census) |

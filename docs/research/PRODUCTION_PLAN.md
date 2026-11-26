# APEX production plan: what is real, what to build, what the owner decides (2026-11-26)

The owner's brief was to find every way to extract value (MEV, flash loans, arbitrage, neutral carry, every venue, every business
model), to assume production servers rather than this PC, and to build the best live setup. This page condenses about thirty
measured studies and reviews from that day into one plan. Each claim links its source; a figure marked *est.* has not been measured.

## 1. Bottom line

- **The steady, scalable money is direction-neutral carry**, about 8–11 % a year, and it scales with capital. Everything
  "MEV-like" is small, lumpy and contested. At best it is a cheap option that pays on crash days.
- **Servers buy uptime and exchange-side safety, not edge.** All four venues sit in AWS Tokyo. Hyperliquid takes about 0.2 s
  median to complete an order however close we are, and inside a HyperEVM block the highest burned priority fee wins 99 % of the
  time. So speed is not the bottleneck: bid policy and staying up are.
- **Nothing has passed a forward verdict yet.** The mainnet pilot's true paper twin, `pilot_core`, has +1.0 % over about four
  days. Plan on 4–15 % a year, not on any backtest or projection.

## 2. What is real, ranked

| # | Route | Evidence | $ | Capacity | Status |
|---|---|---|---|---|---|
| 1 | HYPE cash-and-carry on Hyperliquid (spot + short perp) | measured (D; production re-score) | ~$29–31/day per $100k | $1–5M | Paper carry book running hourly (PR #142/#144). Mainnet has **no spot leg**: a Lane B build is needed |
| 2 | Long Binance spot + short HL perp | measured (D) | ~$17–21/day per $100k | $1M+ | Paper book running. Live needs a Binance spot client and a pair executor (Binance spot drops 2 connections in 5 from this PC) |
| 3 | Hedged leveraged LST loop (5× wstHYPE/kHYPE on HyperLend + HL short) | measured rates (G), *est.* yield | 11–14 %/yr | ~$1M (WHYPE utilisation kink at 80 %) | Paper sleeve next. Live needs a reviewed loop path |
| 4 | Backstop liquidations on HyperEVM (Morpho, HyperLend) via the sealed kit | measured (F, production re-score) | $46–92/day normal, $415–829/day in a crash month | lumpy | **Kit v2.1 built and merged** (Morpho scanner, 24 pools, 30 % bid rule). Needs deploy: private RPC/node, Tokyo server, wallets, higher gas budget |
| 5 | HyperEVM atomic arbitrage (expanded pools) | measured (C, production re-score) | $15–34/day | small | In kit v2.1 |
| 6 | Hold short HL perp / long Binance perp | measured October (production re-score) | +$10–15/day per $100k | — | Paper test; needs Binance futures (server abroad) |
| 7 | Stake HYPE (hedged) for the fee tier | measured (D) | ~11 %/yr + 15–20 % off every HL fee | $85k–820k | Owner's go |
| 8 | Felix CDP liquidation keeper | *est.* (G) | $15–45/day, contested | — | Small kit addition (sealed, needs consent) |
| 9 | RedStone Atom auction searcher | *est.* (G, RedStone study) | $25–60/day after bids give back 75–88 % | — | Needs RedStone's approval (owner contact) |

Candidates, **estimates until registered and measured** (`docs/research/venues/STRUCTURE_MAP.md`):
- BNB Earn plus Launchpool/airdrops hedged with a short BNB perp (*est.* 10–21 %/yr; needs a Binance account);
- hedged delisting and new-listing funding trades;
- reverse carry (short Binance margin spot + long HL perp on deeply negative HL funding);
- HIP-3 off-hours convergence (growth-mode fees 0.3/0.9 bp);
- the funding-cap squeeze spread (HL capped at 0.5 %/h while Bybit paid 2 %/h on MOVE);
- cascade continuation as a taker over ~60 s;
- a +5 bp drift after HL's hourly settlement (seen on 22 days only).

## 3. Measured dead ends (don't spend on these)

| Route | Why | Source |
|---|---|---|
| HyperCore vs HyperEVM pools (CEX-DEX) | $1–5/day even at production fee tiers | `mev/A_*`, `production/` |
| HL vs Binance price gaps | ≈ $0 at production latency; half the "gaps" were this PC's 285 ms delay; the rest is the USDC/USDT basis | `mev/E_*`, `production/` |
| HL–Binance funding switch | lost in October | `production/` |
| Funding-settlement capture; Binance cap/1 h switches | predictable but public, below cost | `inefficiency/FUNDING.md` (PR #153) |
| Resting orders into liquidation cascades | cascades continue; Binance −48.5 bp per fill | `inefficiency/CASCADES.md` (PR #153) |
| Stop-grid video EA (NAS100) | loses on every venue; doubling only fattens the tail | `stopgrid/REPORT.md` |
| Gold SAR video EA | the "edge" is the MT5 tester filling stops at the trigger tick (+$280k at 0 ms, −$73k at 50 ms) | `gold_sar/REPORT.md` |
| Pendle, vault-NAV arbitrage, refinancing-as-a-service, our own OEV/oracle, JIT, hedged LP, points farming, deploying a HIP-3 market | measured or structurally closed | `mev/G_*`, solvers/industry studies |
| Pure taker latency arbitrage | the largest wallet doing it nets ~0 after fees | industry study |

## 4. Build order

**Done 2026-11-26:**
- MEV kit v2 → v2.1 (PRs #132, #145, #146);
- the paper carry book plus its hourly keepalive tick (#142, #144);
- the measured MEV panel on the dashboard (#138);
- the MT5 demo-only order guard (#149);
- the GROUND_TRUTH funding-cap correction (#151);
- the production architecture, re-score and venue tape collectors (#152);
- research A–G (#141, #143).

**Week 1** (owner inputs marked ◆):
- ◆ Tokyo server(s).
- Tape collectors for HL and all CEX legs on the server.
- The liquidation map running always-on (`scripts/hl_liq_map.py`).
- Deploy kit v2.1:
  - ◆ cold owner and treasury;
  - ◆ hot wallet with HYPE;
  - ◆ private RPC or own node;
  - raise `APEX_MAX_DAILY_GAS_HYPE` to ~5;
  - ◆ `setWhitelistedBatch` for the new pools.
- ◆ Arm the mainnet pilot small, as a fills-and-funding measurement.
- ◆ Stake 1,001 HYPE (hedged).

**Weeks 2–4:**
- The mainnet HYPE spot leg (Lane B, reviewed).
- The Binance spot client and pair executor.
- The leveraged-LST loop on paper.
- Register and paper-test the top candidates from section 2.
- Fence the legacy Binance/Bybit futures order path in `apex/execution/brokers.py`.

**Months 2–3:**
- Read the paper verdicts.
- If the legal side clears, add the Binance futures, Bybit and OKX legs from the server.
- Grow volume toward better fee tiers.

## 5. Production infrastructure (`docs/research/production/ARCHITECTURE.md`)

- **Region:** AWS Tokyo for all four venues: HL, Binance, Bybit (moved 2026-11-12) and OKX (moved in August).
- **Keys:** cold owner; per-venue hot keys with no withdrawal rights.
- **Uptime and safety:** exchange-resting stops, HALT/FLATTEN/disarm.
- **Cost:** about $1.7–1.9k/month full; ~$600/month lean is possible.
- **What it fixes:** this PC drops out for 11–16 h a night.
- **Legal:** the owner made the legal call to run venues from servers abroad. This PC never tunnels around the national filter.

## 6. Risk findings

| Finding | State |
|---|---|
| MT5 live-order path could trade any logged-in account | **Fixed:** demo-only guard (#149) |
| HL funding cap is 0.5 %/h, so `EMERGENCY_RATE` 1 %/h in `stack_exec.py` can never fire | GROUND_TRUTH fixed (#151). **Lowering the rule is the owner's call** (suggested 0.4 %/h) |
| Legacy Binance/Bybit futures order path (`apex/execution/brokers.py`) has no duplicate-order protection | Open: fence it (Lane A guard plus test) |
| The mainnet arm check needs a live testnet copy of `stack_core`, retired 2026-11-25 | Open: re-point the testnet copy, or a reviewed waiver using the paper twin |
| The app's "$419.59/day cross-venue" figure comes from one-off Bybit spikes | Don't rely on it |
| `hl_core`'s +2.4 % includes the HYPE hedge that mainnet never holds | Judge the pilot by `pilot_core` only |

## 7. Owner decisions (one page)

| # | Decision | Recommendation |
|---|---|---|
| 1 | Servers: lean (~$600/mo) or full (~$1.7–6k/mo) | Lean Tokyo now, scale with the books |
| 2 | Company and lawyers for venue access (UAE or BVI shortlisted) | Your call |
| 3 | Mainnet pilot cap and arming | $5,000 as a measurement; arming is yours |
| 4 | Testnet gate: re-point the testnet copy, or the paper-twin waiver | Either; the waiver is faster |
| 5 | `EMERGENCY_RATE` 1 %/h → ~0.4 %/h | Yes |
| 6 | Build the mainnet HYPE spot leg (Lane B) | Yes |
| 7 | Deploy kit v2.1 (wallets, RPC, gas budget ~5 HYPE, whitelist) | Yes, as a crash-day option |
| 8 | Add the Felix keeper to the sealed kit | Yes, small |
| 9 | Stake HYPE (hedged) | 1,001 HYPE first |
| 10 | Contact RedStone for Atom | Not yet |
| 11 | HLP deposit | No for now |
| 12 | Trial registration: stop grid +1, gold SAR +1, funding +29, cascades +36 (protected `apex/trials.py` / `docs/HL_EDGE.md`) | Yes |

## 8. Sources

- `docs/research/mev/README.md`: A–G (HyperEVM, CEX-DEX, census, carry, dislocations, Morpho, flash-loan round 2).
- `docs/research/production/`: architecture, re-score, collectors.
- `docs/research/venues/STRUCTURE_MAP.md`: four-venue mechanics (Gemini; estimates flagged).
- `docs/research/inefficiency/`: funding and cascade studies (PR #153).
- `docs/research/stopgrid/`, `docs/research/gold_sar/`: the video EAs.
- `docs/AGENT_HANDOFF.md`: 2026-11-26 entries.

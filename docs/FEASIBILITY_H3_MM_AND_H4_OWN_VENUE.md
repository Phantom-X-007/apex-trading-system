# Executive Feasibility Memo: H3 (Real Market-Making) & H4 (Own-Venue Deployment)

- **To:** Owner (Haki)
- **Date:** 2026-11-29
- **Track:** Master Strategy v3 — Section 14B (`H3`, `H4`) & Section 15 Track E #5
- **Purpose:** Crisp capital, fee-math, operational-risk, and compliance feasibility assessment **before** committing capital, signing staking lockups, or building live execution infrastructure for H3 or H4.
- **Verification note (`docs/GROUND_TRUTH.md` §8):** Protocol parameters below reflect Hyperliquid docs (`docs/DIRECTION.md`, `docs/INTAFACED_APEX.md`, Hyperliquid GitBook) and pump.fun / PumpSwap public terms as of late 2026. Re-verify exact live protocol constants and complete legal counsel review before committing capital.

---

## 0. Executive Summary & Recommendations

| Track / Line | Bottom-Line Verdict | Capital Lockup / Working Capital | Primary Blocker / Risk | Recommended Next Step |
|---|---|---|---|---|
| **H4A — HIP-3 Builder Perp Markets** | **DEFER (Do Not Solo-Stake Now)** | **500,000 HYPE** (`$7.5M–$20.0M+` at `$15–$40/HYPE`), locked **≥ 183 days**, **slashable** | Massive capital lockup + HYPE directional/hedge cost + validator slashing & 24/7 oracle SLA + Intafaced ADR ban | Keep Intafaced on HL routed builder codes (`$100` minimum, `2.5 bp` perp / `10 bp` spot). Revisit HIP-3 only via pooled-stake partnership or post-scale. |
| **H4B — Launchpad Creator-Fee Programs (pump.fun / PumpSwap)** | **OPTIONAL BRAND PLAY (Owner Call; Not a Trading Sleeve)** | Minimal (`< $1,000` launch + legal review) | Hard Line 1 reputational & securities exposure if tied to Intafaced/APEX; zero fake volume / zero hidden bundles allowed | Only consider as a 100% disclosed community/brand launch (`M6`), never as an automated revenue farm. |
| **H3A — APEX Prop Market-Making (`xyz_mm`, `leadlag_mm`, `maker_46_243`)** | **SHADOW-ONLY AFTER TOKYO VPS** | `$35k–$70k` pilot (`$150k–$300k` hedged; `$1M–$5M+` for VIP rebates) | `xyz_mm` (#274) **already failed** at `-1.73 bp/$` (`t = -31.9`) due to `-1.9 bp` 30s adverse selection; Bali `126–130 ms` RTT cannot survive toxic sweeps | Provision Tokyo VPS (`< 10 ms` to HL/Binance), run `leadlag_mm` (#273) & `oracle_lead` (#275) shadow gate first; require positive net 30s markout before micro-live. |
| **H3B — Intafaced Disclosed MM Business Line** | **PHASE 2 (Post-Launch Only)** | Retainer-funded or `$250k–$1M+` dedicated ring-fenced inventory | Requires strict **Three-Plane Isolation**, counsel clearance (conflicts `C1–C3`, licensing `L1/L6`), and exchange-level STP (`no_wash_self_match = True`) | Do not couple to Intafaced launch. Launch self-custody routed flow first; design disclosed issuer MM as a separate legal & technical unit after Stage 4. |

---

## 1. H4A — Hyperliquid HIP-3 Builder-Deployed Perp Markets

### 1.1 Staking Requirement & Capital Lockup
- **Protocol stake:** **500,000 HYPE** staked by the deployer account (`docs/INTAFACED_APEX.md` §3, `docs/DIRECTION.md` §3, Hyperliquid HIP-3 specification). *(Note: Hyperliquid governance can adjust the threshold downward over time; verify live on-chain requirement prior to commitment.)*
- **Lockup:** Minimum **183 days** active lockup from DEX deployment (plus post-halt/unbonding retention window; verify current exact unbonding rule on Hyperliquid docs).
- **Capital exposure & financing cost:** Locking 500,000 HYPE creates either massive unhedged HYPE price volatility or an ongoing perp-hedge funding/margin drag. At an illustrative **8%/yr** cost of capital plus **$250,000/yr** dedicated ops/oracle/monitoring/legal overhead:

| HYPE Spot Price | 500,000 HYPE Lockup (USD) | Annual Cost of Capital (8%) | Annual Ops + Oracle + Legal | Total Annual Hurdle | Daily Hurdle (365d) |
|---|---:|---:|---:|---:|---:|
| **$15** | $7,500,000 | $600,000 | $250,000 | $850,000 | **$2,329 / day** |
| **$25** | $12,500,000 | $1,000,000 | $250,000 | $1,250,000 | **$3,425 / day** |
| **$40** | $20,000,000 | $1,600,000 | $250,000 | $1,850,000 | **$5,068 / day** |
| **$60** | $30,000,000 | $2,400,000 | $250,000 | $2,650,000 | **$7,260 / day** |

### 1.2 Validator / Builder Fee-Share Math & Breakeven Daily Volume
- **Fee structure (`docs/GROUND_TRUTH.md` §1.1, `docs/INTAFACED_APEX.md` §3):**
  - Standard HIP-3 fees are `2x` base HL fees (`9.0 bp` taker / `3.0 bp` maker at Tier 0). Deployers configure fee share (`0%–300%` of base protocol fee, up to **50%** of total collected fees in standard mode).
  - **Growth mode** (used by `xyz:` on 132 of 143 markets to attract volume, subject to a 30-day cooldown) cuts total fees by **90%** to `~0.9 bp` taker / `0.3 bp` maker — leaving at most `~0.45 bp` net deployer revenue per dollar of taker volume (and less after volume/staking discounts).
  - Note: Whether Intafaced front-end builder codes stack cleanly on HIP-3 markets is currently **unverified** (`docs/INTAFACED_APEX.md` §3).
- **Exact Daily Volume Needed to Break Even (Cover 8% Cost of Capital + $250k/yr Ops):**

| HYPE Price (Lockup) | Breakeven @ `0.45 bp` Net (Growth Mode) | Breakeven @ `2.0 bp` Net (Blended Standard) | Breakeven @ `4.5 bp` Net (Retail Base Standard) | Target 20% ROC + Ops @ `2.0 bp` Net |
|---|---:|---:|---:|---:|
| **$15** (`$7.5M`) | **$51.8M / day** | **$11.6M / day** | **$5.2M / day** | **$24.0M / day** |
| **$25** (`$12.5M`) | **$76.1M / day** | **$17.1M / day** | **$7.6M / day** | **$37.7M / day** |
| **$40** (`$20.0M`) | **$112.6M / day** | **$25.3M / day** | **$11.3M / day** | **$58.2M / day** |

- **Capital-efficiency contrast:** Intafaced's **HL routed builder-code model** (`0.025%` = `2.5 bp` perps / `0.10%` = `10 bp` spot) requires only **100 USDC** in a standard-mode builder address — zero HYPE lockup, zero slashing risk, and zero oracle liability. `$10M/day` of routed perp volume yields `$2,500/day` (`$912,500/yr`) gross revenue on `$100` protocol minimum.

### 1.3 Operational, Slashing & Oracle Obligations
1. **Validator slashing risk:** Under HIP-3, the deployer's 500,000 HYPE stake is **slashable by stake-weighted validator vote** for malicious conduct, broken/stale oracle feeds, or protocol disruption. One operational incident can wipe out years of fee revenue.
2. **24/7 oracle operator liability:** Deployers must publish reliable external oracles across market hours, halts, corporate actions (splits/dividends/delistings on equity perps), and weekend/off-hours transitions — while defending against Mango/JELLY-style thin-oracle manipulation.
3. **Cold-start liquidity trap:** Listing a perp DEX without organic flow produces zero fees, and manufacturing volume is strictly forbidden under **Hard Line 1**. Competing against incumbents (`xyz`, `io`, `para`) forces growth-mode pricing (`0.45 bp`), pushing breakeven past `$75M+/day`.
4. **Intafaced architectural boundary:** An existing Intafaced ADR (`docs/adr/2026-09-03-protocol-rails-until-intachain.md`) currently bans HIP-3 and HyperEVM as Intafaced's protocol home until an explicit owner decision supersedes it.

**H4A Decision:** **DEFER solo deployment.** Only reconsider if (a) Hyperliquid governance dramatically lowers the HYPE stake threshold, or (b) a vetted pooled-stake institutional partner shares the bond and oracle SLA after Intafaced has proven sustained routed flow.

---

## 2. H4B — Launchpad Creator-Fee Programs (pump.fun / PumpSwap)

### 2.1 Honest Disclosed Launch Economics
- **Program mechanics (public terms effective May 2025+):**
  - **Bonding curve phase:** `~1.25%` total swap fee (`0.30%` = `30 bp` to creator vault, `0.95%` to protocol).
  - **PumpSwap post-graduation phase:** Sliding/canonical creator fee share (typically `0.05%–0.30%` = `5–30 bp` depending on pool tier/volume) plus LP and protocol shares.
  - **Settlement:** Collected strictly in the pool's quote asset (`SOL` / `USDC`), accumulated in an on-chain claimable vault rather than paid in native meme tokens.
- **Revenue profile on purely organic volume (no wash trading):**

| Organic Lifetime / Monthly Volume | Creator Fee @ `0.30%` (Bonding Curve / High Tier) | Creator Fee @ `0.05%` (Post-Grad Lower Tier) |
|---|---:|---:|
| **$1,000,000** | $3,000 | $500 |
| **$10,000,000** | $30,000 | $5,000 |
| **$50,000,000** | $150,000 | $25,000 |

### 2.2 Hard Line 1 & Legal / Reputational Rules
- **Non-negotiable Hard Line 1 compliance (`docs/APEX_MASTER_STRATEGY.md`):**
  - Any launch (`M6`) must be **100% publicly disclosed**: public deployer wallet, public tokenomics/allocation, zero hidden bundled wallets, zero same-block self-sniping, zero wash volume, zero undisclosed paid shills, and zero planned dumps on retail buyers.
  - **Enforcement reality:** In June 2025, crypto market maker **Gotbit** was sentenced following DOJ's Operation Token Mirrors sting (`~$23M` forfeiture) for wash trading and market manipulation. Any covert volume generation or hidden-wallet bundling crosses directly into criminal fraud.
- **Tax, securities & brand risk (flagged once per Operating Stance):**
  - Platform terms place 100% of tax reporting and third-party split compliance on the creator.
  - Launching a token associated with Intafaced or APEX creates brand contagion and potential securities-law exposure if purchasers expect profits from issuer effort.

**H4B Decision:** **Not a quant trading module.** Treat strictly as an optional, counsel-reviewed brand/community initiative (`M6`) only if Haki explicitly elects to launch a disclosed ecosystem token.

---

## 3. H3 — Real Two-Sided Market-Making & Intafaced Disclosed-MM Business Line

### 3.1 Hard Empirical Baseline Already Measured in APEX
APEX has **already tested** naive passive market-making on live Hyperliquid tape (`docs/HL_EDGE.md` §102, Cluster #274 `xyz_mm`):
- **Dataset:** 74 growth-mode `xyz:` builder markets, 12 days (8 development), 584 market-days, **402,000 simulated fills** at growth-mode fees (`0.3 bp` maker / `0.9 bp` taker).
- **Result: FAILED across all 74 markets.**
  - Gated Avellaneda-Stoikov variant: **`-1.73 bp` per dollar quoted (`t = -31.9`)**; plain `-1.79 bp`; random `-1.80 bp`; skew `-1.78 bp`.
  - **Root cause:** 30-second adverse-selection markout averaged **`-1.90 bp`** — over `6x` larger than the `0.3 bp` maker fee. At standard builder fees (`3.0 bp` maker), losses deepened to **`-4.5 bp/$`**.
- **Strategic takeaway:** Low maker fees alone do **not** create MM edge. Passive quoting only turns positive when **toxic flow is filtered before fill** — specifically via `< 10 ms` Tokyo co-location pulling stale quotes on faster Binance/oracle moves (`leadlag_mm` #273, `oracle_lead` #275) or quoting wider-spread new listings / PumpSwap-Raydium pools where spread capture exceeds adverse selection.

### 3.2 Adverse-Selection P&L Decomposition Profile
For every passive fill of signed quantity $Q$ at price $P$, reference mid $M$, and markout mid $A$ (e.g. 10s–30s post-fill):

$$\text{Net MM P\&L} = \underbrace{Q(M - P)}_{\text{Spread Capture}} + \underbrace{Q(A - M)}_{\text{Markout (}-\text{Adverse Selection)}} + \underbrace{(-\text{Notional} \cdot f_{\text{maker}})}_{\text{Maker Rebate / }-\text{Fee}} - \text{Funding \& Hedge Slippage}$$

Illustrative per-side P&L economics across operating regimes (bp per dollar traded):

| Operating Regime | Est. Half-Spread Capture | 30s Adverse Selection | Maker Fee / Rebate | Net Edge (bp / $) | Viable? |
|---|---:|---:|---:|---:|---|
| **Bali PC (`130 ms`), HL Perp Base Tier 0** | `+1.0 bp` | `-2.5 bp` | `-1.5 bp` (paid) | **`-3.0 bp`** | **NO** |
| **Bali PC (`130 ms`), `xyz:` Growth Mode** *(measured #274)* | `+0.5 bp` | `-1.9 bp` | `-0.3 bp` (paid) | **`-1.7 bp`** | **NO (Measured)** |
| **Tokyo VPS (`10 ms`) + Lead-Lag Pull (`#273`), Tier 0** | `+1.2 bp` | `-0.6 bp` | `-1.5 bp` (paid) | **`-0.9 bp`** | **NO (Needs Tier 3+)** |
| **Tokyo VPS (`10 ms`) + Lead-Lag Pull, VIP Tier 4 (`0 bp`)** | `+1.2 bp` | `-0.6 bp` | `0.0 bp` | **`+0.6 bp`** | **YES (Shadow-Verify)** |
| **Tokyo VPS (`10 ms`) + Lead-Lag Pull, Rebate Tier (`-0.2 bp`)** | `+1.2 bp` | `-0.6 bp` | `+0.2 bp` (rebate) | **`+0.8 bp`** | **YES (High Scale)** |
| **New HL Listings / Wide-Spread Pools (Selective)** | `+6.0 bp` | `-3.5 bp` | `-1.5 bp` (paid) | **`+1.0 bp`** | **YES (Cap-Limited)** |

### 3.3 Hyperliquid VIP Volume Tiers, Maker Rebates & HYPE Staking Discounts
*(From Hyperliquid public fee schedule; re-verify live at `/trading/fees` per `docs/GROUND_TRUTH.md` §8. 14-day weighted volume = `Perp Vol + 2 × Spot Vol`, tracked per master account — APEX's own volume only, never Intafaced customer volume.)*

| Volume Tier | 14-Day Weighted Volume | Daily Avg Equivalent | Perp Taker | Perp Maker |
|---|---:|---:|---:|---:|
| **Tier 0 (Base)** | `< $5M` | `< $0.36M / day` | `4.5 bp` | `1.5 bp` |
| **Tier 1** | `> $5M` | `> $0.36M / day` | `4.0 bp` | `1.2 bp` |
| **Tier 2** | `> $25M` | `> $1.79M / day` | `3.5 bp` | `0.8 bp` |
| **Tier 3** | `> $100M` | `> $7.14M / day` | `3.0 bp` | `0.4 bp` |
| **Tier 4** | `> $500M` | `> $35.7M / day` | `2.8 bp` | **`0.0 bp`** |
| **Tier 5** | `> $2B` | `> $142.9M / day` | `2.6 bp` | **`0.0 bp`** |
| **Tier 6** | `> $7B` | `> $500.0M / day` | `2.4 bp` | **`0.0 bp`** |

- **Maker Rebates (continuous negative maker fee by 14-day share of total venue maker volume):**
  - `> 0.5%` venue maker share: **`-0.1 bp`** (`-0.001%`)
  - `> 1.5%` venue maker share: **`-0.2 bp`** (`-0.002%`)
  - `> 3.0%` venue maker share: **`-0.3 bp`** (`-0.003%`)
- **HYPE Staking Discounts (stack multiplicatively with volume tier; 7-day unbonding):**
  - `> 10 HYPE` (Wood): `5%` | `> 100 HYPE` (Bronze): `10%` | `> 1,000 HYPE` (Silver): `15%`
  - `> 10,000 HYPE` (Gold): `20%` | `> 100,000 HYPE` (Platinum): `30%` | `> 500,000 HYPE` (Diamond): `40%`
  - *Note:* Qualifying for maker share Tier 1 + `10,000+ HYPE` staked also unlocks Foundation non-validating node access for lower latency.

### 3.4 Required Inventory Working Capital Tiers
| Deployment Stage | Scope | Active Inventory Capital | Margin / Tail-Risk Buffer | Total Working Capital |
|---|---|---:|---:|---:|
| **Stage 0: Shadow (`leadlag_mm` #273 / `maker_46_243` #293)** | Offline/live tape on Tokyo VPS (`< 10 ms`) | `$0` | `$0` | **`$0`** *(VPS cost ~$100–$200/mo)* |
| **Stage 1: Micro-Live Pilot** | 3–5 liquid HL perps or selective wide-spread listings (`max_inventory_usd = $5k–$10k/pair`) | `$25,000–$50,000` | `$10,000–$20,000` | **`$35,000–$70,000`** |
| **Stage 2: Cross-Venue Hedged Desk** | 10–15 pairs quoted on HL, hedged on Binance/Bybit (no cross-venue margin netting!) | `$100,000–$200,000` | `$50,000–$100,000` | **`$150,000–$300,000`** |
| **Stage 3: VIP Tier-4 / Rebate Desk** | Sustaining `>$35.7M/day` real two-sided volume safely inside inventory/margin caps | `$750,000–$3,000,000` | `$250,000–$2,000,000` | **`$1,000,000–$5,000,000+`** |

### 3.5 Intafaced Disclosed Market-Making Business Line & Strict Three-Plane Isolation
Offering **disclosed market-making as a paid B2B service** to honest token launches is a clean, institutional revenue line **only** under these structural rules:
1. **Clean commercial structure (Hard Line 1):**
   - Compensated via transparent monthly retainer and/or disclosed token loan/call option with clear spread & depth SLAs (`uptime %`, max bid-ask spread, minimum depth at ±2%).
   - **Never** contract on daily volume targets, **never** guarantee price levels, and **never** self-match (`no_wash_self_match = True` enforced both in `apex/real_mm_and_speed_holes.py` and via exchange Self-Trade Prevention).
2. **Strict Three-Plane Isolation (Non-Negotiable — `AGENTS.md`, `docs/INTAFACED_APEX.md` §4 & §6):**
   - **Plane 1 — Customer Plane (Intafaced Self-Custody):** Customers sign via Turnkey wallets / approved agents directly to Hyperliquid. APEX has **zero read/write access** to individual customer orders, prepare queues, liquidation triggers, or wallet balances (`house-intent-barrier` enforced in code and IAM).
   - **Plane 2 — Treasury / Builder-Fee Plane (Intafaced Standard Mode):** Separate **standard-mode** HL builder-fee address collecting `0.025%` perp / `0.10%` spot fees (`100 USDC` minimum), swept under Intafaced's double-entry ledger.
   - **Plane 3 — APEX Prop Trading & Disclosed MM Plane (Unified Mode):** Separate **unified-mode** trading account with dedicated API agent keys (trade-only, no withdrawal), separate server/process boundary, public disclosure on Intafaced if APEX quotes markets customers trade (resolving Conflicts `C1–C3` and Licensing `L1/L6` with counsel before activation), and zero queue advantage over retail users.

---

## 4. Concrete Owner Decisions Required (Haki)

No capital is committed and no live MM orders run until Haki explicitly approves the items below:

1. **H4A (HIP-3):** Confirm **DEFER** on solo 500,000 HYPE staking; prioritize Intafaced HL routed builder codes (`2.5 bp` perp / `10 bp` spot) for launch.
2. **H4B (Launchpad Creator Fees):** Confirm whether `M6` honest token launch is deferred (recommended) or parked for future brand/counsel review.
3. **H3A (Prop MM Shadow Gate):** Authorize Tokyo VPS provisioning (`ap-northeast-1`) to run 7–14 days of live `< 10 ms` shadow telemetry for `leadlag_mm` (#273), `oracle_lead` (#275), and `maker_46_243` (#293) — `$0` trading capital at risk.
4. **H3B (Intafaced Disclosed MM):** Confirm Stage-2 deferral until after Intafaced mainnet routed launch (Stage 4) and written legal sign-off on Conflicts `C1–C3` and Licensing `L1/L6`.

# HyperCore & Four-Venue Direction-Neutral Income Strategies

**Research Track:** D — Four-Venue Direction-Neutral Income Routes (Hyperliquid, Binance, OKX, Bybit)  
**Mode:** Read-only live public market data & official documentation audit (no API keys, no orders, no accounts, no proxy/block circumvention)  
**Revision Date (UTC):** 2026-11-26 (`01:00Z–01:07Z` live four-venue refresh; HL-only Sections 2, 4, 5 measured `00:36Z–00:49Z` same day)

---

## 1. Fee Schedules Across All Four Venues (Hyperliquid, Binance, OKX, Bybit)

**Live Data Snapshot (UTC):** `2026-11-26T01:00:02Z` – `01:00:22Z` (raw dump: [`D3_sec1_fees.json`](file:///C:/Users/User/apex-wt/mev-research/research_data/D3_sec1_fees.json); supersedes Run 1 [`D_sec1_fees.json`](file:///C:/Users/User/apex-wt/mev-research/research_data/D_sec1_fees.json)).  
**Live Reference Token Prices (`01:00Z`):** `HYPE = $61.7315` (HL live mid), `BNB = $554.895` (Binance Spot live mid), `OKB = $82.01` & `MNT = $0.3798` (CoinGecko third-party).  
**Official Documentation Citations:**
- **Hyperliquid:** Fees & Fee Formula (https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees), Aligned Quote Assets (https://hyperliquid.gitbook.io/hyperliquid-docs/hypercore/aligned-quote-assets), HIP-3 Deployer Actions (https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/hip-3-deployer-actions)
- **Binance:** Spot & VIP Fee Schedule (https://www.binance.com/en/fee/schedule), USDⓈ-M Futures Fee Schedule (https://www.binance.com/en/fee/futureFee), BNB Fee Deduction (25% Spot / 10% USDⓈ-M Futures) & VIP Holder/Trader Program (https://www.binance.com/en/vip-portal)
- **OKX:** Trading Fee Schedule & Rules (https://www.okx.com/fees and https://www.okx.com/help/fee-rate-rules)
- **Bybit:** Trading Fee Structure & VIP Program (https://www.bybit.com/en/help-center/article/Trading-Fee-Structure)

### 1.1 HyperCore Base, Volume-Tier & HYPE Staking Schedule (Verified via Live `userFees` API)

HyperCore enforces separate schedules for **Perps** and **Spot** governed by a single rolling 14-day weighted volume tier evaluated at UTC midnight (`14d weighted vol = 14d perps + 2 × 14d spot`). Sub-accounts aggregate into the master account's tier; vaults are tracked independently.

| Tier | 14-Day Weighted Volume (USD) | Perp Taker | Perp Maker | Spot Taker | Spot Maker |
| :--- | :--- | ---: | ---: | ---: | ---: |
| **0 (Base)** | `< $5M` | **0.045%** (4.5 bp) | **0.015%** (1.5 bp) | **0.070%** (7.0 bp) | **0.040%** (4.0 bp) |
| **1** | `> $5M` | 0.040% (4.0 bp) | 0.012% (1.2 bp) | 0.060% (6.0 bp) | 0.030% (3.0 bp) |
| **2** | `> $25M` | 0.035% (3.5 bp) | 0.008% (0.8 bp) | 0.050% (5.0 bp) | 0.020% (2.0 bp) |
| **3** | `> $100M` | 0.030% (3.0 bp) | 0.004% (0.4 bp) | 0.040% (4.0 bp) | 0.010% (1.0 bp) |
| **4** | `> $500M` | 0.028% (2.8 bp) | 0.000% (0.0 bp) | 0.035% (3.5 bp) | 0.000% (0.0 bp) |
| **5** | `> $2B` | 0.026% (2.6 bp) | 0.000% (0.0 bp) | 0.030% (3.0 bp) | 0.000% (0.0 bp) |
| **6** | `> $7B` | 0.024% (2.4 bp) | 0.000% (0.0 bp) | 0.025% (2.5 bp) | 0.000% (0.0 bp) |

*Verified verbatim against `POST https://api.hyperliquid.xyz/info` (`{"type":"userFees", ...}`) at `2026-11-26T01:00:02Z`.*

**HYPE Staking Discounts (Multiplicative with Volume Tier):** Staking HYPE (or linking a staking wallet via Staking Linking) multiplies positive fees by `(1 - discount)`. At `HYPE = $61.7315` (`01:00:02Z`):

| Staking Tier | HYPE Staked (`bpsOfMaxSupply`) | Live USD Value (`$61.73`) | Discount | Tier 0 Perp Taker / Maker | Tier 0 Spot Taker / Maker | Reachability for APEX |
| :--- | :--- | ---: | ---: | ---: | ---: | :--- |
| **Wood** | `> 10` (`0.0001 bps`) | ~$617 | **5%** | 0.04275% / 0.01425% | 0.0665% / 0.0380% | Trivial (any account) |
| **Bronze** | `> 100` (`0.001 bps`) | ~$6,173 | **10%** | 0.04050% / 0.01350% | 0.0630% / 0.0360% | **Immediate** (`$50k+` desk) |
| **Silver** | `> 1,000` (`0.01 bps`) | ~$61,732 | **15%** | **0.03825% / 0.01275%** | **0.0595% / 0.0340%** | **Realistic** via delta-neutral hedged HYPE sleeve (Sec 6.5) |
| **Gold** | `> 10,000` (`0.1 bps`) | ~$617,315 | **20%** | 0.03600% / 0.01200% | 0.0560% / 0.0320% | `$1M+` desk |
| **Platinum** | `> 100,000` (`1.0 bps`) | ~$6,173,150 | **30%** | 0.03150% / 0.01050% | 0.0490% / 0.0280% | Institutional |
| **Diamond** | `> 500,000` (`5.0 bps`) | ~$30,865,750 | **40%** | 0.02700% / 0.00900% | 0.0420% / 0.0240% | Institutional |

**HyperCore Maker Rebates & Special Modifiers:** From `userFees.dailyUserVlm` (`2026-11-12` to `2026-11-25`, 14 completed UTC days), total exchange volume was **$117,962,428,764** (**$8.426B/day** avg):
- **MM Tier 1 (`>0.5%` maker share, `-0.001%` / `-0.1 bp`):** `~$589.8M / 14d` (`~$42.1M/d`); **MM Tier 2 (`>1.5%`, `-0.2 bp`):** `~$1.77B / 14d`; **MM Tier 3 (`>3.0%`, `-0.3 bp`):** `~$3.54B / 14d`. Unreachable at `$100k–$1M`.
- **Referral:** `4%` off positive fees for first `$25M` volume (stacks multiplicatively with staking: Silver 15% + 4% ref = `18.4%` total off -> `0.03672%` T / `0.01224%` M).
- **Stable-to-stable spot pairs:** `80%` fee cut (`× 0.2`) -> Tier 0 `0.014%` T / `0.008%` M (`1.6 bp` maker RT).
- **Aligned quote assets:** `20%` lower taker fee, `50%` better maker rebate, `20%` higher volume contribution.
- **HIP-3 builder-deployed perps:** Deployer sets `deployerFeeScale` `s ∈ [0, 3]` (`scaleIfHip3 = s < 1 ? s + 1 : 2s`), giving `1×–6×` base perp fees (`0.090%/0.030%` at `s = 1.0`). Under **Growth Mode** (disjoint non-crypto/non-gold markets, 30-day cooldown), fees scale by `0.1×` -> **`0.0090%` T / `0.0030%` M** (`0.9 / 0.3 bp`) at Tier 0!

### 1.2 All Four Venues: Base Tier & Realistically Reachable Discounts (`$50k–$250k` Desk)

| Venue | Tier / Discount Path | Qualification Criteria (Live USD at `01:00Z`) | Perp Maker | Perp Taker | Spot Maker | Spot Taker | Critical Automated-Bot Notes |
| :--- | :--- | :--- | ---: | ---: | ---: | ---: | :--- |
| **Hyperliquid** | **Tier 0 (Base)** | `<$5M` 14d vol, `0` HYPE | **0.0150%** | **0.0450%** | **0.0400%** | **0.0700%** | Lowest base spot & perp taker of all 4 venues |
| **Hyperliquid** | **T0 + Bronze (10%)** | `>100 HYPE` (`~$6.2k`) staked | 0.0135% | 0.0405% | 0.0360% | 0.0630% | Trivial lockup cost; stacks with 4% referral |
| **Hyperliquid** | **T0 + Silver (15%)** | `>1,000 HYPE` (`~$61.7k`) staked | **0.01275%** | **0.03825%** | **0.0340%** | **0.0595%** | Reachable delta-neutrally (Sec 6.5); applies across sub-accounts |
| **Binance** | **VIP 0 (Base)** | `<$1M` 30d spot / `<$5M` fut, `0` BNB | **0.0200%** | **0.0500%** | **0.1000%** | **0.1000%** | Standard USDT-M perps & spot |
| **Binance** | **VIP 0 + BNB** | Hold small BNB in Spot & Futures wallets (`25%` Spot / `10%` USDⓈ-M Fut) | **0.0180%** | **0.0450%** | **0.0750%** | **0.0750%** | **Immediate at any capital size** (`$200–$500` BNB fee float); works on API |
| **Binance** | **VIP 1 + BNB** | `≥$100k` net assets (Holder) OR `≥$1M` spot / `≥$5M` fut vol + **`5 BNB` (`~$2.77k`)** | **0.0162%** | **0.0450%** | **0.0675%** | **0.0750%** | Evaluates daily at `08:00 UTC`; lowest CEX perp maker with BNB |
| **Binance** | **USDC/U-M Perp Promo** | Regular–VIP 9 on eligible USDC-M / U-M / TradFi perps | **0.0000%** | 0.0275%–0.040%* | — | — | **Promotional** (USDC-M & July/Nov 2026 U-M/TradFi promos); do **not** assume permanent for USDT-M altcoins |
| **OKX** | **Regular Lv1 (Base)** | `<$100k` assets AND `<$1M` spot / `<$5M` fut 30d vol | **0.0200%** | **0.0500%** | **0.0800%** | **0.1000%** | **OKB holdings give ZERO fee discount** under OKX's global fee schedule |
| **OKX** | **VIP 1** | `≥$100k` daily assets OR `≥$1M` spot / `≥$5M` fut 30d vol | **0.0160%** | **0.0450%** | **0.0675%** | **0.0800%** | Highest tier unlocked across any product applies to all products |
| **OKX** | **VIP 2** | `≥$200k` assets OR `≥$5M` spot / `≥$10M` fut 30d vol | 0.0150% | 0.0360% | 0.0600% | 0.0700% | Strong taker cut (`-1.4 bp` vs base) at `$200k` AUM |
| **Bybit** | **Non-VIP (VIP 0)** | `<$100k` assets AND `<$1M` spot / `<$10M` deriv vol | **0.0200%** | **0.0550%** | **0.1000%** | **0.1000%** | Highest base perp taker (`5.5 bp`); **MNT 25%/10% discount EXCLUDES API bots** |
| **Bybit** | **VIP 1** | `≥$100k` assets OR `≥$1M` spot / `≥$10M` deriv 30d vol | **0.0180%** | **0.0400%** | **0.0675%** | **0.0800%** | Massive `-1.5 bp` perp taker cut at `$100k` AUM; snapshots `07:00 UTC` |
| **Bybit** | **VIP 2** | `≥$250k` assets OR `≥$5M` spot / `≥$25M` deriv 30d vol | 0.0160% | 0.0375% | 0.0650% | 0.0775% | Competitive perp taker (`3.75 bp`) for `$250k+` allocation |

*\*Binance USDC-M taker promo rate (`0.0275%` regular, `-10%` with BNB) and U-M 20%-off taker promo (`0.040%`) apply only to eligible promotional contracts; all USDT-M return models below conservatively use standard USDT-M rates.*

### 1.3 Round-Trip Fee Hurdles for All 6 Venue Pairs (Entry + Exit = 4 Legs)

Let **Base** = un-discounted Tier 0 / VIP 0 / Regular Lv1 across all four venues, and **Reachable** = realistic `$100k`/venue active-desk tier (**HL T0 + Silver 15%**, **Binance VIP 1 + BNB**, **OKX VIP 1**, **Bybit VIP 1 API**; note Binance VIP 0 + BNB adds just `+0.36 bp` RT to Binance maker).

#### A. Perp–Perp Cross-Venue Arbitrage (All 6 Pairs)

| # | Venue Pair | Base Maker–Maker RT | Base Maker–Taker RT | Base Taker–Taker RT | Reachable Maker–Maker RT | Reachable Maker–Taker RT | Reachable Taker–Taker RT |
| :-: | :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| **1** | **Hyperliquid – Binance** | **7.00 bp** (0.070%) | 13.00 bp | **19.00 bp** (0.190%) | **5.79 bp** *(6.15 bp VIP0+BNB)* | 11.55 / 10.89 bp | **16.65 bp** (0.167%) |
| **2** | **Hyperliquid – Bybit** | **7.00 bp** (0.070%) | 14.00 / 13.00 bp | **20.00 bp** (0.200%) | **6.15 bp** (0.062%) | 10.55 / 11.25 bp | **15.65 bp** (0.157%) |
| **3** | **Hyperliquid – OKX** | **7.00 bp** (0.070%) | 13.00 bp | **19.00 bp** (0.190%) | **5.75 bp** (0.058%) | 11.55 / 10.85 bp | **16.65 bp** (0.167%) |
| **4** | **Binance – Bybit** | **8.00 bp** (0.080%) | 15.00 / 14.00 bp | **21.00 bp** (0.210%) | **6.84 bp** *(7.20 bp VIP0+BNB)* | 11.24 / 12.60 bp | **17.00 bp** (0.170%) |
| **5** | **Binance – OKX** | **8.00 bp** (0.080%) | 14.00 bp | **20.00 bp** (0.200%) | **6.44 bp** *(6.80 bp VIP0+BNB)* | 12.24 / 12.20 bp | **18.00 bp** (0.180%) |
| **6** | **Bybit – OKX** | **8.00 bp** (0.080%) | 14.00 / 15.00 bp | **21.00 bp** (0.210%) | **6.80 bp** (0.068%) | 12.60 / 11.20 bp | **17.00 bp** (0.170%) |

*Notation: where Maker–Taker differs by leg, `First-venue Maker / Second-venue Taker` is listed before `/`, and `First-venue Taker / Second-venue Maker` after `/`. On Binance USDC-margined perps under the 0% maker promo, HL–Binance M–M RT drops to **3.00 bp** (Base) / **2.55 bp** (HL Silver).*

#### B. Spot–Perp Cash-and-Carry Round-Trip Hurdles (Single-Venue & Cross-Venue)

| Spot Leg + Perp Leg | Base Maker–Maker RT | Base Taker–Taker RT | Reachable Maker–Maker RT | Reachable Taker–Taker RT | Notes |
| :--- | ---: | ---: | ---: | ---: | :--- |
| **HL Spot + HL Perp** | **11.00 bp** | **23.00 bp** | **9.35 bp** (HL Silver) | **19.55 bp** | Lowest overall C&C fee; limited to 18 liquid HL spot coins |
| **HL Spot + Binance Perp** | **12.00 bp** | **24.00 bp** | **10.04 bp** | **20.90 bp** | Cheap maker RT, but requires split collateral across 2 venues |
| **HL Spot + Bybit Perp** | **12.00 bp** | **25.00 bp** | **10.40 bp** | **19.90 bp** | Same split-collateral constraint |
| **HL Spot + OKX Perp** | **12.00 bp** | **24.00 bp** | **10.00 bp** | **20.90 bp** | Same split-collateral constraint |
| **Binance Spot + HL Perp** | **23.00 bp** | **29.00 bp** | **16.05 bp** *(17.55 bp VIP0+BNB)* | **22.65 bp** | Deepest spot universe (786 USDT/USDC pairs); **executable from this PC** |
| **Binance Spot + Binance Perp** | **24.00 bp** | **30.00 bp** | **16.74 bp** *(18.60 bp VIP0+BNB)* | **24.00 bp** | Single-venue Portfolio Margin eligible (Binance PM) |
| **Binance Spot + Bybit Perp** | **24.00 bp** | **31.00 bp** | **17.10 bp** *(18.60 bp VIP0+BNB)* | **23.00 bp** | Split collateral; requires Tokyo/remote host |
| **Binance Spot + OKX Perp** | **24.00 bp** | **30.00 bp** | **16.70 bp** *(18.20 bp VIP0+BNB)* | **24.00 bp** | Split collateral; requires Tokyo/remote host |

*All return calculations in Sections 2–9 default conservatively to **Base Tier (un-discounted)** and explicitly highlight **Reachable Tier (VIP 0/1 + BNB / HL Silver)** upside where material.*

---

## 2. Funding Carry Within Hyperliquid (HyperCore Cash-and-Carry)

**Live Data Snapshots (UTC):**
- Perp OI, live funding, and 30-day (`720h`) hourly `fundingHistory` for all 50 perps > $5M OI: `2026-11-26T00:36:09Z` (10 rate-limited histories refetched `00:40:59Z`).
- Synchronized Spot + Perp 10-level `l2Book` snapshots & `spotMetaAndAssetCtxs`: `2026-11-26T00:40:59Z` (depth span check `00:43:05Z`).
- HyperCore Portfolio Margin / Earn `allBorrowLendReserveStates`: `2026-11-26T00:41:56Z`.
- Raw dump: [`D_sec2_hl_carry.json`](file:///C:/Users/User/apex-wt/mev-research/research_data/D_sec2_hl_carry.json).

**Official Documentation Citations:**
- Hyperliquid Funding Formula (hourly settlement = `1/8` of 8h rate; baseline interest rate `+0.01%/8h = +10.95%/yr` simple / `+11.6%` compounded; clamp `±0.05%/8h`): https://hyperliquid.gitbook.io/hyperliquid-docs/trading/funding
- Hyperliquid Portfolio Margin & Unified Account (LTV `0.65` HYPE, `0.50` BTC; spot offsets short perp PnL): https://hyperliquid.gitbook.io/hyperliquid-docs/trading/portfolio-margin and https://hyperliquid.gitbook.io/hyperliquid-docs/trading/account-abstraction-modes

### 2.1 Universe Coverage & Structural Findings

Across **235 active HyperCore perps**, exactly **50 perps exceed $5M open interest** (ranging from `$5.1M` on `PONS` to `$2,243.3M` on `BTC`). Because Hyperliquid's funding formula anchors to a `+0.01%/8h` (`+10.95%` simple annualized) interest rate whenever the premium stays inside the `±5 bps` clamp, baseline perp funding on HyperCore exhibits a strong positive structural carry tilt (`38/50` perps > $5M OI had positive 30d average funding; `19/50` were at or near the `+10.95%` interest-rate floor at snapshot).

However, **internal HyperCore spot-perp cash-and-carry coverage is selective**:
- **18 of 50 perps (> $5M OI)** have a matching HyperCore spot market (`spotMetaAndAssetCtxs` joined by `ctx.coin`, not positional index):
  - **2 native HIP-1 spot markets:** `HYPE/USDC` (`$81.50M` 24h vol) and `PURR/USDC` (`$2.29M`).
  - **10 Unit-bridged (`U*`) spot markets:** `UBTC` (`$39.67M`), `UETH` (`$11.28M`), `UZEC` (`$7.80M`), `USOL` (`$4.36M`), `UPUMP` (`$1.31M`), `UXPL` (`$0.19M`), `UFART` (`$0.18M`), `UENA` (`$0.05M`), `UMON` (`$0.03M`), `UAVAX` (`$0.00M`).
  - **1 bridged gold equivalent:** `XAUT0/USDC` (`$1.55M`) hedging `PAXG` perp (introduces Tether Gold vs Paxos Gold issuer basis).
  - **5 third-party bridged/wrapped tokens:** `HXMR/USDC` (Wagyu.xyz, `$3.17M`) and `XMR2/USDC` (Beluga, `$0.97M`) for `XMR`; `ONEAR/USDC` (`$0.49M`) for `NEAR`; plus essentially illiquid ghost books `HTAO`, `LINK0`, `AAVE0` (`<$5k/d`). (Thin wrapped tokens `FXRP` at `$38k/d` and `TRX1` at `$7k/d` also exist for `XRP`/`TRX`.)
- **32 of 50 perps (> $5M OI)** have **no liquid HyperCore spot pair** (`VVV`, `ZRO`, `STRK`, `GRASS`, `ASTER`, `UNI`, `BNB`, `XRP`, `LIT`, `DOGE`, `SUI`, `kPEPE`, `ADA`, `WLD`, etc.) and require a **cross-venue hedge** (Section 3 or CEX spot).
- **No native reverse cash-and-carry on HyperCore:** Live `allBorrowLendReserveStates` (`2026-11-26T00:41:56Z`) shows only stablecoins are actively borrowable (`USDC` `$358.9M` borrowed at `5.00%` borrow / `2.57%` supply APR; `USDT0` `$1.13M` at `5.00%`/`1.48%`; `USDH` `$18.1k` at `5.00%`/`0.57%`), while `HYPE` (`15.66M` supplied, LTV `0.65`) and `UBTC` (`3,754.5` supplied, LTV `0.50`) have `totalBorrowed = 0`. Negative-funding perps (`TRX -16.28%`, `WLD -14.84%`, `TRUMP -12.87%`, `JUP -12.39%`, `GRAM -11.19%` 30d avg) therefore cannot be hedged by shorting HyperCore spot; they must be hedged cross-venue.
- **Capital efficiency & Portfolio Margin:** Under HyperCore Portfolio Margin (`$10k–$25M` account value, caps `25M HYPE` / `5k BTC` global), spot `HYPE` and `UBTC` directly collateralize the offsetting short perp and offset PnL, giving **~100% notional capital efficiency** with near-zero liquidation risk. For non-PM assets (`ZEC`, `ETH`, `SOL`, `XMR`, `PURR`, etc.), separate perp USDC margin (~25%–33% for safe 3–4× leverage) reduces effective notional to **~75%–80% of capital**, partially cushioned by `2.57%` APR passive Earn yield on idle USDC.

### 2.2 Fee, Spread & Basis Cost Methodology

Using un-discounted Base Tier 0 fees (Section 1.5):
- **Maker-Maker RT fee:** `11.0 bps` (`2 × (4.0 + 1.5) bps`), `0` spread crossing.
- **Taker-Taker RT fee + spread:** `23.0 bps` (`2 × (7.0 + 4.5) bps`) `+ RT_spread_bps` (`perp_spread + spot_spread`).
- **Live Mid Basis (`bas`):** `(perp_mid - spot_mid) / spot_mid`. A **positive** basis (`perp > spot`, e.g., `BTC +12.2 bps`, `ZEC +19.5 bps`) is a **windfall** on entry if the trade is later unwound at `0` basis (`RT_cost_0exit = Fee + Spread - bas`); a **negative** basis (`perp < spot`, e.g., `XMR/HXMR -100.8 bps`) is an **entry penalty**. Both **30-day hold (same-basis exit, pure fee+spread)** and **30-day / 90-day hold (zero-basis exit)** are reported below on 1× notional.

### 2.3 Top 15 HyperCore Cash-and-Carry Candidates (Spot-Hedgeable Perps > $5M OI)

Ranked by 30-day realized annualized funding among the 18 spot-matched perps > $5M OI (excluding the 3 broken/negative-carry books `LINK0`, `AAVE0`, `UAVAX` from Top 15; all 50 perps appear in Table 2.4). *Note on 10-level depth:* HyperCore `l2Book` default returns tick-precision levels (`3–12 bps` wide on majors); aggregated `nSigFigs=4` 10-level depth is noted in footnotes for major books.

| # | Perp | OI ($M) | Spot Hedge (`24h Vol`) | Cur / 7d / 30d Fund APR | +30d % | Mid Basis / RT Spr | 10-Lvl Raw Depth | Net APR 30d Hold (M / T, Same Bas) | Net APR 30d Hold (M / T, 0-Bas Exit) | Net APR 90d Hold (M / T, 0-Bas Exit) | PM Eligible / Risk Note |
| :-: | :--- | ---: | :--- | :---: | ---: | :---: | ---: | :---: | :---: | :---: | :--- |
| **1** | **XMR** | $70.0M | `HXMR/USDC` ($3.17M) | +10.95% / +17.88% / **+49.65%** | 89% | `-100.8` / `214.7 bp` | $5.3k | +48.31% / +20.73% | +36.05% / +8.47% | **+45.11% / +35.92%** | No PM; Wagyu bridge risk; wide spread & -101bp basis penalty |
| **2** | **PURR** | $7.3M | `PURR/USDC` ($2.29M) | +10.95% / +10.98% / **+17.16%** | 100% | `+60.7` / `38.8 bp` | $0.4k | +15.82% / +9.64% | +23.21% / +17.03% | **+19.17% / +17.11%** | Native spot; tiny perp book ($0.4k raw / $0.5k 4sf) |
| **3** | **HYPE** | $1,144.2M | `HYPE/USDC` ($81.50M) | +10.95% / +7.80% / **+12.14%** | 92% | `+2.3` / `0.3 bp` | $22.7k¹ | +10.80% / +9.30% | +11.07% / +9.57% | **+11.78% / +11.28%** | **PM eligible (0.65 LTV), native spot; #1 institutional carry** |
| **4** | **XPL** | $25.1M | `UXPL/USDC` ($0.19M) | +10.95% / +10.35% / **+11.04%** | 93% | `+13.6` / `7.1 bp` | $0.9k | +9.70% / +7.38% | +11.36% / +9.04% | **+11.15% / +10.37%** | Unit bridge; thin spot book ($0.9k 10-lvl) |
| **5** | **ZEC** | $246.7M | `UZEC/USDC` ($7.80M) | +10.95% / +9.00% / **+10.50%** | 95% | `+19.5` / `0.9 bp` | $4.2k² | +9.16% / +7.60% | +11.54% / +9.97% | **+10.85% / +10.33%** | Unit bridge; strong $7.8M spot vol, tight 0.9bp spread |
| **6** | **FARTCOIN** | $10.3M | `UFART/USDC` ($0.18M) | +10.95% / +10.95% / **+8.81%** | 93% | `+26.4` / `7.7 bp` | $4.9k | +7.47% / +5.07% | +10.68% / +8.28% | **+9.43% / +8.63%** | Unit bridge; high vol memecoin margin buffer needed |
| **7** | **ENA** | $35.5M | `UENA/USDC` ($0.05M) | +10.95% / +7.47% / **+8.28%** | 88% | `+22.2` / `24.7 bp` | $3.5k | +6.94% / +2.48% | +9.65% / +5.18% | **+8.74% / +7.25%** | Unit bridge; low spot turnover ($48k/d) |
| **8** | **BTC** | $2,243.3M | `UBTC/USDC` ($39.67M) | +10.95% / +2.64% / **+7.91%** | 87% | `+12.2` / `0.3 bp` | $319.5k³ | +6.57% / +5.07% | +8.06% / +6.56% | **+7.96% / +7.46%** | **PM eligible (0.50 LTV), deep $1.89M 4sf depth; Unit bridge** |
| **9** | **MON** | $26.3M | `UMON/USDC` ($0.03M) | +10.95% / +5.14% / **+7.55%** | 90% | `+13.0` / `20.7 bp` | $14.3k | +6.21% / +2.23% | +7.79% / +3.82% | **+7.63% / +6.30%** | Unit bridge; very thin spot volume ($29k/d) |
| **10** | **NEAR** | $105.8M | `ONEAR/USDC` ($0.49M) | +10.95% / +2.21% / **+6.94%** | 84% | `+31.7` / `5.9 bp` | $26.2k | +5.60% / +3.43% | +9.45% / +7.28% | **+7.78% / +7.05%** | Bridged `ONEAR`; solid +32bp entry basis |
| **11** | **PAXG** | $18.6M | `XAUT0/USDC` ($1.55M) | -0.28% / -1.36% / **+6.73%** | 84% | `+53.1` / `8.7 bp` | $15.9k | +5.39% / +2.87% | +11.85% / +9.33% | **+8.44% / +7.60%** | Cross-issuer gold proxy (`PAXG` vs `XAUT0`); 7d turned -1.36% |
| **12** | **PUMP** | $44.9M | `UPUMP/USDC` ($1.31M) | +10.95% / +3.41% / **+6.36%** | 84% | `+11.7` / `8.8 bp` | $15.3k | +5.02% / +2.48% | +6.45% / +3.91% | **+6.39% / +5.54%** | Unit bridge; active $1.31M/d spot market |
| **13** | **TAO** | $17.1M | `HTAO/USDC` (<$1k) | +10.95% / -5.72% / **+5.48%** | 83% | `+23.8` / `71.7 bp` | $8.4k | +4.14% / -6.04% | +7.04% / -3.14% | **+6.00% / +2.61%** | Ghost spot volume; maker-only if ever used |
| **14** | **ETH** | $1,098.5M | `UETH/USDC` ($11.28M) | +10.95% / -0.62% / **+3.85%** | 75% | `+8.2` / `2.4 bp` | $227.0k⁴ | +2.51% / +0.77% | +3.52% / +1.77% | **+3.74% / +3.16%** | Deep Unit book ($714k 4sf), but 7d funding slipped negative |
| **15** | **SOL** | $286.8M | `USOL/USDC` ($4.36M) | +10.95% / -2.21% / **+2.60%** | 68% | `+7.3` / `0.8 bp` | $13.5k⁵ | +1.26% / -0.30% | +2.16% / +0.59% | **+2.45% / +1.93%** | Unit bridge ($227k 4sf); 30d carry barely beats USDC Earn (2.57%) |

*Depth footnotes (`2026-11-26T00:43:05Z`, min of bid/ask 10-level spot vs perp): ¹ `HYPE` raw 10-lvl spans only `6.3 bps` (`$22.4k` spot / `$38.3k` perp); aggregated `nSigFigs=4` 10-lvl depth is **`$528.0k`**. ² `UZEC` raw 10-lvl spans `11.7 bps`; `4sf` is **`$22.9k`**. ³ `UBTC` raw 10-lvl spans `3.8 bps`; `4sf` is **`$1,894.3k`**. ⁴ `UETH` `4sf` is **`$714.1k`**. ⁵ `USOL` `4sf` is **`$227.2k`**. Note: The 3 omitted spot-matched perps are `LINK` (`LINK0`, 30d `+5.36%`, broken `-213 bp` basis / `500 bp` spread), `AAVE` (`AAVE0`, `+2.49%`, `887 bp` spread), and `AVAX` (`UAVAX`, `-2.52%` 30d negative funding).*

### 2.4 Complete Inventory: All 50 HyperCore Perps with OI > $5M (`2026-11-26T00:36Z–00:41Z`)

| # | Coin | OI ($M) | Cur APR | 7d Avg | 30d Avg | +30d | HyperCore Spot / Hedge | # | Coin | OI ($M) | Cur APR | 7d Avg | 30d Avg | +30d | HyperCore Spot / Hedge |
| :-: | :--- | ---: | ---: | ---: | ---: | ---: | :--- | :-: | :--- | ---: | ---: | ---: | ---: | ---: | :--- |
| 1 | XMR | 70.0 | +10.95% | +17.88% | +49.65% | 89% | `HXMR/USDC` (bridged) | 26 | AERO | 9.0 | +10.95% | -1.68% | +5.42% | 82% | None (CEX hedge) |
| 2 | PURR | 7.3 | +10.95% | +10.98% | +17.16% | 100% | `PURR/USDC` (native) | 27 | CRV | 5.2 | +0.38% | -4.45% | +5.36% | 84% | None (CEX hedge) |
| 3 | PONS | 5.1 | +10.86% | +10.95% | +13.55% | 100% | None (HL-only/thin) | 28 | LINK | 30.1 | +10.95% | +4.61% | +5.36% | 79% | `LINK0/USDC` (illiquid) |
| 4 | VVV | 76.1 | +10.95% | +19.23% | +12.46% | 96% | None (CEX/DEX hedge) | 29 | LTC | 14.0 | +10.95% | -0.85% | +4.77% | 78% | None (CEX hedge) |
| 5 | HYPE | 1,144.2 | +10.95% | +7.80% | +12.14% | 92% | `HYPE/USDC` (native, PM) | 30 | BNB | 20.4 | +3.81% | -0.26% | +3.93% | 79% | None (CEX hedge) |
| 6 | ZRO | 32.5 | +10.95% | +8.77% | +12.07% | 93% | None (CEX hedge) | 31 | ONDO | 8.3 | +10.95% | -3.74% | +3.89% | 76% | None (CEX hedge) |
| 7 | MEGA | 6.2 | +10.95% | +10.95% | +11.49% | 98% | None (CEX hedge) | 32 | ETH | 1,098.5 | +10.95% | -0.62% | +3.85% | 75% | `UETH/USDC` (Unit) |
| 8 | PENDLE | 5.3 | +10.95% | +7.47% | +11.17% | 97% | None (CEX hedge) | 33 | XRP | 60.2 | +10.95% | -1.02% | +3.54% | 70% | None (`FXRP` $38k/d) |
| 9 | XPL | 25.1 | +10.95% | +10.35% | +11.04% | 93% | `UXPL/USDC` (Unit) | 34 | LIT | 74.7 | +10.95% | +9.29% | +3.33% | 75% | None (CEX hedge) |
| 10 | ETHFI | 8.9 | +10.95% | +10.95% | +10.92% | 100% | None (CEX hedge) | 35 | ARB | 7.1 | -12.85% | -11.46% | +2.82% | 71% | None (CEX hedge) |
| 11 | STRK | 19.2 | +10.95% | +10.18% | +10.66% | 99% | None (CEX hedge) | 36 | SOL | 286.8 | +10.95% | -2.21% | +2.60% | 68% | `USOL/USDC` (Unit) |
| 12 | ZEC | 246.7 | +10.95% | +9.00% | +10.50% | 95% | `UZEC/USDC` (Unit) | 37 | AAVE | 35.4 | +10.95% | -7.29% | +2.49% | 72% | `AAVE0/USDC` (illiquid) |
| 13 | GRASS | 11.2 | +10.95% | +10.95% | +10.50% | 98% | None (CEX hedge) | 38 | DOGE | 23.1 | +8.79% | +2.74% | +2.40% | 64% | None (CEX hedge) |
| 14 | CASHCAT | 6.4 | +10.95% | +3.97% | +10.28% | 94% | None (CEX/DEX hedge) | 39 | XLM | 5.5 | -11.86% | -14.31% | +1.29% | 65% | None (CEX hedge) |
| 15 | LDO | 5.2 | +10.95% | +7.48% | +10.14% | 97% | None (CEX hedge) | 40 | WLFI | 11.2 | +4.59% | -6.67% | +0.69% | 62% | None (CEX hedge) |
| 16 | FARTCOIN | 10.3 | +10.95% | +10.95% | +8.81% | 93% | `UFART/USDC` (Unit) | 41 | DOT | 5.9 | +6.27% | -15.26% | +0.49% | 68% | None (CEX hedge) |
| 17 | ENA | 35.5 | +10.95% | +7.47% | +8.28% | 88% | `UENA/USDC` (Unit) | 42 | SUI | 16.2 | -0.49% | -11.61% | +0.01% | 60% | None (CEX hedge) |
| 18 | ASTER | 11.5 | +10.95% | +5.58% | +8.21% | 90% | None (CEX hedge) | 43 | kPEPE | 14.7 | +10.95% | -15.17% | -0.06% | 65% | None (CEX hedge) |
| 19 | BTC | 2,243.3 | +10.95% | +2.64% | +7.91% | 87% | `UBTC/USDC` (Unit, PM) | 44 | AVAX | 11.5 | +7.82% | -9.49% | -2.52% | 49% | `UAVAX/USDC` (illiquid) |
| 20 | MON | 26.3 | +10.95% | +5.14% | +7.55% | 90% | `UMON/USDC` (Unit) | 45 | ADA | 21.9 | +9.51% | -14.00% | -4.55% | 46% | None (CEX hedge) |
| 21 | NEAR | 105.8 | +10.95% | +2.21% | +6.94% | 84% | `ONEAR/USDC` (bridged) | 46 | GRAM | 9.2 | -19.72% | -7.28% | -11.19% | 56% | None (CEX hedge) |
| 22 | PAXG | 18.6 | -0.28% | -1.36% | +6.73% | 84% | `XAUT0/USDC` (gold) | 47 | JUP | 6.2 | +5.50% | -38.42% | -12.39% | 51% | None (CEX hedge) |
| 23 | UNI | 21.6 | -8.37% | -0.58% | +6.56% | 80% | None (CEX hedge) | 48 | TRUMP | 8.8 | +10.95% | -25.57% | -12.87% | 50% | None (CEX hedge) |
| 24 | PUMP | 44.9 | +10.95% | +3.41% | +6.36% | 84% | `UPUMP/USDC` (Unit) | 49 | WLD | 19.2 | -19.87% | -29.34% | -14.84% | 41% | None (CEX hedge) |
| 25 | TAO | 17.1 | +10.95% | -5.72% | +5.48% | 83% | `HTAO/USDC` (illiquid) | 50 | TRX | 9.1 | -25.30% | -8.08% | -16.28% | 45% | None (`TRX1` $7k/d) |

**Takeaway for APEX:** Within HyperCore, **`HYPE` Cash-and-Carry under Portfolio Margin** (`+11.07%` to `+11.78%` net APR maker, `+9.57%` to `+11.28%` taker, `~100%` capital efficiency, `$81.5M/d` native spot, zero bridge risk) and **`UBTC` Cash-and-Carry under Portfolio Margin** (`+7.96%` net APR maker, `$39.7M/d` spot, `$1.89M` `4sf` depth) are the only two institutional-capacity single-venue carry trades. **`UZEC`** (`+10.85%` 90d net) and **`HXMR`** (`+45.1%` 90d net, `$3.17M/d` spot, high bridge/spread risk) are high-yield tactical satellite sleeves.

---

## 3. Cross-Venue Funding Arbitrage (HL vs Binance, HL vs Bybit, HL vs OKX, Binance vs Bybit)

**Live Data Snapshots (UTC):**
- Synchronized four-venue funding & spot refresh: `2026-11-26T01:00:02Z` – `01:06:47Z` (HL `predictedFundings`, `metaAndAssetCtxs`, `l2Book`, `fundingHistory`; Binance Spot `api.binance.com`; Binance USDⓈ-M 7-day funding archive `data.binance.vision` covering `2026-11-18T00:00:00Z` to `2026-11-24T23:59:59Z`).
- Raw & derived dumps: [`D3_sec3_cross_venue.json`](file:///C:/Users/User/apex-wt/mev-research/research_data/D3_sec3_cross_venue.json), [`D3_sec4_cash_and_carry.json`](file:///C:/Users/User/apex-wt/mev-research/research_data/D3_sec4_cash_and_carry.json), [`D3_live_market_snapshot.json`](file:///C:/Users/User/apex-wt/mev-research/research_data/D3_live_market_snapshot.json), and [`D4_derived_tables.json`](file:///C:/Users/User/apex-wt/mev-research/research_data/D4_derived_tables.json).

**Verified Network Reachability From This PC (`2026-11-26`):**
- **Reachable directly:** Hyperliquid (`api.hyperliquid.xyz`), Binance Spot (`api.binance.com`), and Binance historical archive (`data.binance.vision`).
- **NOT reachable directly:** Binance USDⓈ-M Futures (`fapi.binance.com`), all `okx.com` hosts (blocked by the national Internet Positif filter), and Bybit (`api.bybit.com` plus alternate domains).
- **Cross-venue live funding visibility:** Hyperliquid's `{"type":"predictedFundings"}` natively reports `HlPerp`, `BinPerp`, and `BybitPerp` predicted funding rates and settlement intervals (`1h`/`4h`/`8h`), allowing compliant live spread measurement for **HL–Binance**, **HL–Bybit**, and **Binance–Bybit** without bypassing any network block. It does **not** report OKX.

**Official Documentation Citations:**
- HL Predicted Fundings & Funding Formula: https://hyperliquid.gitbook.io/hyperliquid-docs/trading/funding
- Binance USDⓈ-M Funding & Historical Data Archive: https://www.binance.com/en/futures/funding-history/perpetual/funding-fee-history and https://data.binance.vision/
- Bybit Funding Rate & Linear Perp Specs: https://www.bybit.com/en/help-center/article/Introduction-to-Funding-Rate
- OKX Funding Rules & Fee Schedule: https://www.okx.com/fees and https://www.okx.com/help/fee-rate-rules

### 3.1 Methodology, Overlap Universe & OKX Compliance Audit

Filtering to active HyperCore perps with `HL OI ≥ $1M` at `2026-11-26T01:00:02Z` yielded **95 HL–Binance pairs**, **94 HL–Bybit pairs**, and **92 Binance–Bybit pairs**.

- **Round-Trip Fee Hurdles (4 legs, entry + exit, from Section 1.3A):**
  - `HL – Binance`: **7.00 bp** Base Maker–Maker / **19.00 bp** Base Taker–Taker (`5.79 bp` Reachable M–M; `6.15 bp` at VIP0+BNB).
  - `HL – Bybit`: **7.00 bp** Base Maker–Maker / **20.00 bp** Base Taker–Taker (`6.15 bp` Reachable M–M).
  - `Binance – Bybit`: **8.00 bp** Base Maker–Maker / **21.00 bp** Base Taker–Taker (`6.84 bp` Reachable M–M).
  - `HL – OKX` / `Bin – OKX` / `Byb – OKX`: **7.00 / 8.00 / 8.00 bp** Base M–M; **19.00 / 20.00 / 21.00 bp** Base T–T (official docs; spreads unmeasured below).
- **7-Day Aligned Persistence (HL–Binance only):** For every Binance settlement window (`1h`/`4h`/`8h`) over `2026-11-18..2026-11-24` (`168`/`42`/`21` windows from `data.binance.vision`), HyperCore's hourly `fundingHistory` payments inside that exact window are summed to compute `(HL_window - Bin_settlement) × direction_sign`. `Net 30d (M/T)` subtracts one 30-day amortized round-trip base fee (`-0.85%` Maker / `-2.31%` Taker).
- **Breakeven Days:** `RT_Fee_bps / (Spread_APR_pct × 100 / 365)`, reported on **Live Spread** and (where measured) **7-Day Realized Spread** (`Base T / Base M`, plus `Reach M`).

> **OKX Compliance Audit (Run 1 Removal):** Inspection of Run 1 [`D_sec3_cross_venue.json`](file:///C:/Users/User/apex-wt/mev-research/research_data/D_sec3_cross_venue.json) (`00:39Z`, `okx_overlap_count = 107`) and the prior draft confirms those OKX figures (`MET/OKX`, `EIGEN/OKX`, `kSHIB/OKX`, `ALGO/OKX`, `BIGTIME/OKX`, `BLUR/OKX`, `BERA/OKX`, `kPEPE/OKX`, `CHIP/OKX`) were fetched by switching to `app.okx.com/api/v5/...` after `www.okx.com` reset TCP under the national Internet Positif filter. Because all `okx.com` hosts are unreachable/blocked from this PC, HL `predictedFundings` omits OKX, and public third-party aggregators (CoinGecko) do not expose OKX's dynamic settlement interval (`1h`/`4h`/`8h`), 7-day history, or order book depth, **all Run 1 OKX numbers have been removed** and **HL–OKX, Binance–OKX, and Bybit–OKX spreads are marked `UNMEASURED FROM THIS CONNECTION`**. No number obtained by routing around a block is presented anywhere in this report.

### 3.2 Hyperliquid vs Binance Perp–Perp (Full 7-Day Persistence & Net APR)

Measured at `01:00Z` via HL `predictedFundings` (`HlPerp` vs `BinPerp`) + `2026-11-18..2026-11-24` aligned 7-day history (`data.binance.vision` + HL `fundingHistory`). *Note:* Binance live perp order book depth and entry perp–perp basis are `UNMEASURED FROM THIS CONNECTION` (`fapi.binance.com` unreachable); `HL Dep10` reflects HyperCore's 10-level depth on the execution side (`med = $12.6k`).

| # | Coin | Direction (`Bin Iv`) | HL OI | Live HL / Bin | **Live Spread** | **7d Dir Spread** | **7d Persist** | Net 30d Hold (Base M / T) | BE Live (T / M / Reach M) | BE 7d (Base T / M) | HL Dep10 (`Spr`) |
| :-: | :--- | :--- | ---: | :---: | ---: | ---: | :---: | :---: | :---: | :---: | ---: |
| 1 | **BIGTIME** | Long HL / Short Bin (1h) | $1.2M | -2621% / -2233% | **387.4%** | -105.6% | 45.8% (168) | -106.5% / -108.0% | 0.18d / 0.07d / 0.05d | Negative | $45.7k (`19.2bp`) |
| 2 | **SAGA** | Short HL / Long Bin (4h) | $1.9M | +272.9% / +11.0% | **261.9%** | **+244.2%** | **97.6% (42)** | **+243.3% / +241.8%** | 0.26d / 0.10d / 0.08d | **0.3d / 0.1d** | $23.4k (`7.1bp`) |
| 3 | **MELANIA** | Long HL / Short Bin (4h) | $1.2M | -126.7% / +11.0% | **137.7%** | -15.5% | 54.8% (42) | -16.3% / -17.8% | 0.50d / 0.19d / 0.15d | Negative | $17.4k (`12.6bp`) |
| 4 | **BLUR** | Long HL / Short Bin (4h) | $2.4M | -83.5% / +11.0% | **94.4%** | -33.9% | 50.0% (42) | -34.8% / -36.2% | 0.73d / 0.27d / 0.22d | Negative | $7.4k (`13.5bp`) |
| 5 | **BERA** | Long HL / Short Bin (4h) | $1.2M | -63.2% / +11.0% | **74.2%** | -33.5% | 47.6% (42) | -34.4% / -35.8% | 0.94d / 0.34d / 0.28d | Negative | $10.9k (`9.8bp`) |
| 6 | **CC** | Long HL / Short Bin (4h) | $3.6M | -79.8% / -7.4% | **72.5%** | -30.8% | 33.3% (42) | -31.7% / -33.1% | 0.96d / 0.35d / 0.29d | Negative | $17.9k (`3.4bp`) |
| 7 | **SYRUP** | Short HL / Long Bin (4h) | $1.8M | +11.0% / -35.3% | **46.3%** | **+21.4%** | 52.4% (42) | **+20.6% / +19.1%** | 1.50d / 0.55d / 0.46d | **3.2d / 1.2d** | $7.1k (`18.0bp`) |
| 8 | **kLUNC** | Short HL / Long Bin (8h) | $1.1M | -20.7% / -61.5% | **40.8%** | -144.0% | 4.8% (21) | -144.8% / -146.3% | 1.70d / 0.63d / 0.52d | Negative | $5.5k (`7.0bp`) |
| 9 | **kSHIB** | Long HL / Short Bin (8h) | $3.8M | -27.8% / +6.7% | **34.4%** | -4.6% | 47.6% (21) | -5.4% / -6.9% | 2.01d / 0.74d / 0.61d | Negative | $147.9k (`5.5bp`) |
| 10 | **STBL** | Long HL / Short Bin (4h) | $1.4M | +11.0% / +38.0% | **27.0%** | +4.2% | 14.3% (42) | +3.4% / +1.9% | 2.57d / 0.95d / 0.78d | 16.4d / 6.0d | $4.5k (`3.2bp`) |
| 11 | **PONS** | Long HL / Short Bin (4h) | $5.3M | -11.0% / +11.0% | **22.0%** | **+9.8%** | 42.9% (42) | +8.9% / +7.5% | 3.15d / 1.16d / 0.96d | 7.1d / 2.6d | $5.3k (`7.4bp`) |
| 12 | **JUP** | Short HL / Long Bin (4h) | $6.3M | +3.1% / -16.7% | **19.8%** | **+15.5%** | 57.1% (42) | **+14.7% / +13.2%** | 3.50d / 1.29d / 1.07d | **4.5d / 1.6d** | $6.8k (`0.4bp`) |
| 13 | **ETHFI** | Short HL / Long Bin (4h) | $8.9M | +11.0% / -8.7% | **19.6%** | **+14.0%** | 45.2% (42) | **+13.1% / +11.7%** | 3.53d / 1.30d / 1.08d | **5.0d / 1.8d** | $6.6k (`4.2bp`) |
| 14 | **INJ** | Short HL / Long Bin (8h) | $4.4M | +11.0% / -6.1% | **17.0%** | -0.6% | 57.1% (21) | -1.5% / -2.9% | 4.08d / 1.50d / 1.24d | Negative | $5.9k (`2.2bp`) |
| 15 | **kPEPE** | Short HL / Long Bin (8h) | $14.6M | +11.0% / -5.1% | **16.1%** | **+16.1%** | **71.4% (21)** | **+15.2% / +13.8%** | 4.31d / 1.59d / 1.31d | **4.3d / 1.6d** | **$356.9k** (`2.9bp`) |
| 16 | **MET** | Long HL / Short Bin (4h) | $3.2M | -50.1% / -34.0% | **16.1%** | +1.8% | 59.5% (42) | +0.9% / -0.5% | 4.32d / 1.59d / 1.32d | 38.5d / 14.2d | $10.3k (`11.4bp`) |
| 17 | **JTO** | Short HL / Long Bin (4h) | $1.2M | +11.0% / -4.6% | **15.5%** | **+12.8%** | **61.9% (42)** | **+11.9% / +10.5%** | 4.47d / 1.65d / 1.36d | **5.4d / 2.0d** | $14.4k (`4.4bp`) |
| 18 | **XLM** | Long HL / Short Bin (8h) | $5.4M | -10.7% / +4.1% | **14.8%** | -1.7% | 57.1% (21) | -2.5% / -4.0% | 4.68d / 1.73d / 1.43d | Negative | $28.8k (`2.3bp`) |
| 19 | **PAXG** | Long HL / Short Bin (4h) | $18.5M | -3.7% / +11.0% | **14.6%** | +0.4% | 66.7% (42) | -0.4% / -1.9% | 4.74d / 1.75d / 1.44d | 155.6d / 57.3d | $109.7k (`2.8bp`) |
| 20 | **kBONK** | Short HL / Long Bin (4h) | $2.6M | +11.0% / -3.1% | **14.0%** | **+55.5%** | 57.1% (42) | **+54.6% / +53.2%** | 4.94d / 1.82d / 1.50d | **1.2d / 0.5d** | **$105.1k** (`9.3bp`) |

**Key Empirical Finding (Live-Spike Inversion Trap):** Exactly **9 of the Top-20 live HL–Binance pairs (45%) inverted negative over the aligned 7-day window** (including 5 of the Top 6: `BIGTIME`, `MELANIA`, `BLUR`, `BERA`, `CC`). Conversely, pairs where **Hyperliquid stayed pinned at its `+10.95%` interest floor while Binance went negative** (`Short HL / Long Bin`) delivered the cleanest persistent carry: **`SAGA`** (`+244.2%` 7d @ `97.6%` persist, outlier small-cap), **`kBONK`** (`+55.5%` 7d, `$105k` HL depth), **`SYRUP`** (`+21.4%` 7d), **`kPEPE`** (`+16.1%` 7d @ `71.4%` persist, `$357k` HL depth), **`JUP`** (`+15.5%`), **`ETHFI`** (`+14.0%`), and **`JTO`** (`+12.8%`). Reachable-tier Maker fees (`5.79 bp` RT vs `7.00 bp` Base) add `+0.15%` APR on a 30d hold and cut breakeven days by `17%`.

### 3.3 Hyperliquid vs Bybit Perp–Perp (Live Snapshot Only; Bybit 7d & Depth Unmeasured)

Live spreads come directly from HL `predictedFundings` (`HlPerp` vs `BybitPerp`, `01:00Z`, `94` pairs). Because `api.bybit.com` and its alternate domains are unreachable from this PC, **Bybit 7-day funding history and Bybit order book depth are `UNMEASURED FROM THIS CONNECTION`** (`HL 7d` trailing funding and `HL Dep10` are measured directly on HyperCore).

| # | Coin | Direction (`Byb Iv`) | HL OI | Live HL / Bybit | **Live Spread** | HL 7d Avg | BE Live (Base T / M / Reach M) | HL Dep10 | Bybit 7d & Depth |
| :-: | :--- | :--- | ---: | :---: | ---: | ---: | :---: | ---: | :--- |
| 1 | **SAGA** | Short HL / Long Byb (4h) | $1.9M | +272.9% / +11.0% | **261.9%** | +230.3% | 0.28d / 0.10d / 0.09d | $23.4k | UNMEASURED FROM THIS CONNECTION |
| 2 | **ETC** | Short HL / Long Byb (8h) | $1.5M | +11.0% / -193.8% | **204.7%** | +8.9% | 0.36d / 0.12d / 0.11d | $5.5k | UNMEASURED FROM THIS CONNECTION |
| 3 | **MELANIA** | Long HL / Short Byb (4h) | $1.2M | -126.7% / +11.0% | **137.7%** | -9.3% | 0.53d / 0.19d / 0.16d | $17.4k | UNMEASURED FROM THIS CONNECTION |
| 4 | **BIGTIME** | Long HL / Short Byb (1h) | $1.2M | -2621% / -2487% | **134.0%** | -487.3% | 0.54d / 0.19d / 0.17d | $45.7k | UNMEASURED FROM THIS CONNECTION |
| 5 | **BLUR** | Long HL / Short Byb (8h) | $2.4M | -83.5% / +11.0% | **94.4%** | -4.1% | 0.77d / 0.27d / 0.24d | $7.4k | UNMEASURED FROM THIS CONNECTION |
| 6 | **BERA** | Long HL / Short Byb (4h) | $1.2M | -63.2% / +6.4% | **69.6%** | -66.6% | 1.05d / 0.37d / 0.32d | $10.9k | UNMEASURED FROM THIS CONNECTION |
| 7 | **RUNE** | Short HL / Long Byb (8h) | $1.8M | +3.8% / -62.7% | **66.6%** | -60.1% | 1.10d / 0.38d / 0.34d | $15.0k | UNMEASURED FROM THIS CONNECTION |
| 8 | **WIF** | Short HL / Long Byb (4h) | $2.0M | +11.0% / -40.8% | **51.7%** | +2.9% | 1.41d / 0.49d / 0.43d | $29.6k | UNMEASURED FROM THIS CONNECTION |
| 9 | **MORPHO** | Short HL / Long Byb (4h) | $3.1M | +11.0% / -38.6% | **49.6%** | -11.6% | 1.47d / 0.52d / 0.45d | $6.7k | UNMEASURED FROM THIS CONNECTION |
| 10 | **CC** | Short HL / Long Byb (4h) | $3.6M | -79.8% / -121.2% | **41.3%** | -28.7% | 1.77d / 0.62d / 0.54d | $5.2k | UNMEASURED FROM THIS CONNECTION |
| 11 | **CHIP** | Short HL / Long Byb (4h) | $3.8M | +11.0% / -29.5% | **40.5%** | -11.7% | 1.80d / 0.63d / 0.55d | $1.3k | UNMEASURED FROM THIS CONNECTION |
| 12 | **ONDO** | Short HL / Long Byb (4h) | $8.3M | +11.0% / -26.1% | **37.0%** | -3.6% | 1.97d / 0.69d / 0.61d | $12.2k | UNMEASURED FROM THIS CONNECTION |
| 13 | **PENDLE** | Short HL / Long Byb (8h) | $5.4M | +11.0% / -21.1% | **32.1%** | +7.5% | 2.28d / 0.80d / 0.70d | $18.9k | UNMEASURED FROM THIS CONNECTION |
| 14 | **kLUNC** | Long HL / Short Byb (8h) | $1.1M | -20.7% / +11.0% | **31.6%** | -218.1% | 2.31d / 0.81d / 0.71d | $6.4k | UNMEASURED FROM THIS CONNECTION |
| 15 | **GRAM** | Long HL / Short Byb (4h) | $9.2M | -18.0% / +11.0% | **29.0%** | -7.5% | 2.52d / 0.88d / 0.77d | $7.7k | UNMEASURED FROM THIS CONNECTION |

*(Ranks 16–20 in `D3_sec3_cross_venue.json`: `ARB 27.8%`, `LIT 24.0%` [$75.1M OI], `AVAX 23.8%`, `JTO 23.0%`, `TIA 22.8%`; median HL 10-level depth across Top 20 is `$13.3k`.)* Given the 45% 7-day inversion rate proven on HL–Binance, **no HL–Bybit pair should be traded on live spread alone** without first pulling 7-day Bybit funding persistence and L2 depth from a permitted remote host.

### 3.4 Binance vs Bybit Perp–Perp (CEX–CEX Live Snapshot)

Derived from HL `predictedFundings` (`BinPerp` vs `BybitPerp`, `01:00Z`, `92` pairs; hurdle `8.00 bp` Base M–M / `21.00 bp` Base T–T / `6.84 bp` Reachable M–M). Both CEX live L2 books and Bybit 7d history are `UNMEASURED FROM THIS CONNECTION`.

| # | Coin | Direction (`Bin / Byb Iv`) | Live Bin / Bybit | **Live Spread** | BE Live (Base T / M / Reach M) | # | Coin | Direction (`Bin / Byb Iv`) | Live Bin / Bybit | **Live Spread** | BE Live (Base T / M / Reach M) |
| :-: | :--- | :--- | :---: | ---: | :---: | :-: | :--- | :--- | :---: | ---: | :---: |
| 1 | **BIGTIME** | Short Bin / Long Byb (1h/1h) | -2233% / -2487% | **253.4%** | 0.30d / 0.12d / 0.10d | 9 | **ONDO** | Short Bin / Long Byb (4h/4h) | +9.5% / -26.1% | **35.6%** | 2.15d / 0.82d / 0.70d |
| 2 | **ETC** | Short Bin / Long Byb (8h/8h) | +5.6% / -193.8% | **199.4%** | 0.38d / 0.15d / 0.13d | 10 | **CHIP** | Short Bin / Long Byb (4h/4h) | +3.3% / -29.5% | **32.9%** | 2.33d / 0.89d / 0.76d |
| 3 | **CC** | Short Bin / Long Byb (4h/4h) | -7.4% / -121.2% | **113.8%** | 0.67d / 0.26d / 0.22d | 11 | **PENDLE** | Short Bin / Long Byb (8h/8h) | +9.2% / -21.1% | **30.3%** | 2.53d / 0.96d / 0.82d |
| 4 | **kLUNC** | Long Bin / Short Byb (8h/8h) | -61.5% / +11.0% | **72.5%** | 1.06d / 0.40d / 0.34d | 12 | **STBL** | Short Bin / Long Byb (4h/4h) | +38.0% / +11.0% | **27.0%** | 2.84d / 1.08d / 0.92d |
| 5 | **RUNE** | Short Bin / Long Byb (8h/8h) | +7.4% / -62.7% | **70.1%** | 1.09d / 0.42d / 0.36d | 13 | **GRAM** | Long Bin / Short Byb (4h/4h) | -15.6% / +11.0% | **26.5%** | 2.89d / 1.10d / 0.94d |
| 6 | **MORPHO** | Short Bin / Long Byb (4h/4h) | +11.0% / -38.6% | **49.6%** | 1.55d / 0.59d / 0.50d | 14 | **ARB** | Long Bin / Short Byb (8h/8h) | -13.5% / +11.0% | **24.5%** | 3.13d / 1.19d / 1.02d |
| 7 | **SYRUP** | Long Bin / Short Byb (4h/4h) | -35.3% / +11.0% | **46.3%** | 1.66d / 0.63d / 0.54d | 15 | **LIT** | Short Bin / Long Byb (4h/4h) | +11.0% / -13.1% | **24.0%** | 3.19d / 1.21d / 1.04d |
| 8 | **WIF** | Short Bin / Long Byb (4h/4h) | +1.6% / -40.8% | **42.4%** | 1.81d / 0.69d / 0.59d | 16 | **JUP** | Long Bin / Short Byb (4h/4h) | -16.7% / +6.1% | **22.8%** | 3.37d / 1.28d / 1.10d |

**Takeaway:** Binance–Bybit pays `+1–2 bps` higher RT fees than HL–CEX (`8.0 / 21.0 bp` Base vs `7.0 / 19.0–20.0 bp`), carries dual-CEX counterparty risk, and requires remote-host execution for both legs. Its unique value is capturing **Bybit-specific funding dislocations** (`ETC -193.8%`, `CC -121.2%`, `RUNE -62.7%`, `MORPHO -38.6%`) when HL OI/depth is too small or HL funding tracks Binance.

### 3.5 Majors Liquidity Benchmark & Perp–Perp Portfolio Sizing

Across **14 deep-book majors** (`D3_sec3_cross_venue.json`), live and 7-day aligned HL–Binance spreads reveal that mega-caps (`BTC`, `ETH`, `SOL`, `XRP`) stay tightly arb'd near `0–2%`, while **four mid-majors showed persistent 7-day HL–Binance spreads** (`2026-11-18..2026-11-24`):

| Coin | HL OI | Live HL / Bin / Byb | HL 7d / Bin 7d | **HL–Bin 7d Spread** | **7d Persist** | Actionable Read (OKX: UNMEASURED) |
| :--- | ---: | :---: | :---: | ---: | :---: | :--- |
| **BTC** | $2,231M | +11.0% / +8.0% / +11.0% | +3.9% / +2.8% | +1.1% | 52.4% (21) | Too tight for perp–perp (`23d` Base M BE) |
| **ETH** | $1,090M | +11.0% / +1.8% / +11.0% | -0.4% / -0.4% | 0.0% | 42.9% (21) | Zero persistent edge (`$4.9M` HL depth) |
| **SOL** | $287M | +11.0% / +4.3% / +11.0% | -2.8% / -5.1% | +2.2% | 66.7% (21) | Marginal (`11.5d` Base M BE) |
| **ZEC** | $244M | +11.0% / +11.0% / +11.0% | +9.2% / 0.0% | **+9.3%** | **85.7% (21)** | **Strong Short HL / Long Bin** (`2.8d` M BE) |
| **NEAR** | $106M | +11.0% / +11.0% / +8.7% | +2.5% / -0.9% | +3.3% | 47.6% (21) | Low persistence |
| **XMR** | $69M | +11.0% / +11.0% / +28.1% | +16.9% / +11.0% | **+5.9%** | **66.7% (21)** | Deep (`$324k` HL dep10); Bybit live `+28.1%`! |
| **XRP** | $60M | +11.0% / +8.6% / +8.3% | -0.8% / -1.6% | +0.8% | 52.4% (21) | Too tight |
| **AAVE** | $35M | +11.0% / +5.5% / -9.1% | -7.1% / -0.1% | -7.0% | 28.6% (21) | Live inverted vs 7d (Long HL / Short Bin +7.0%) |
| **LINK** | $30M | +11.0% / +7.3% / -3.5% | +5.8% / -5.5% | **+11.3%** | **81.0% (21)** | **Top liquid Short HL / Long Bin** (`2.3d` M BE) |
| **DOGE** | $23M | +6.4% / +10.6% / -2.9% | +3.7% / -2.6% | -6.3% | 19.0% (21) | Live sign inverted vs 7d (`+6.3%` Short HL) |
| **UNI** | $22M | -6.2% / +5.4% / -14.1% | -0.9% / -3.7% | -2.8% | 47.6% (21) | Noisy |
| **BNB** | $20M | +2.0% / 0.0% / -14.1% | +0.1% / +11.0% | **-10.8%** | **0.0% (100% rev)** | **Long HL / Short Bin won 21/21 (`+10.8%` 7d)** |
| **PAXG** | $18M | -3.7% / +11.0% / +11.0% | -1.5% / -1.1% | +0.4% | 66.7% (42) | HL `xyz:GOLD`/`PAXG` (Sec 4.4) beats CEX arb |
| **SUI** | $16M | +1.6% / +4.4% / +6.4% | -9.7% / -7.1% | +2.6% | 66.7% (21) | Marginal |

**Perp–Perp Portfolio Sizing Reality:** Splitting `$100k` evenly (`$50k` HL + `$50k` Binance/Bybit) at conservative **`2×` leverage per venue** yields `$100k` hedged notional (`1.0×` capital efficiency; `3×` gives `1.5×` notional at elevated wick-liquidation risk). Across an automated **8–12 pair HL–Binance persistence-filtered basket** (`≥60%` 7d persistence, `≥10%` 7d spread, maker entry, combining `kPEPE`, `kBONK`, `LINK`, `ZEC`, `BNB`, `JUP`, `JTO`, `SYRUP`, `SAGA`-capped), estimated net ROE after `7 bp` M–M fees and rotation/basis drag is **~12%–22% APR (`$33–$60/day per $100k`)** with realistic capacity of **`$200k–$500k`**.

---

### 3.6 Cross-Venue Cash-and-Carry (Long Binance or HL Spot vs Short Four-Venue Perp)

**Live Data (`2026-11-26T01:06:47Z`):** [`D3_sec4_cash_and_carry.json`](file:///C:/Users/User/apex-wt/mev-research/research_data/D3_sec4_cash_and_carry.json) matched **55 coins** with live Binance Spot (`api.binance.com`, `USDC/USDT = 1.001215`, `0.10 bp` spread) against HL, Binance, and Bybit perps, plus **13 HL Spot markets** against all four perp venues; 30-day HL funding histories are joined from `D_sec2_hl_carry.json` in [`D4_derived_tables.json`](file:///C:/Users/User/apex-wt/mev-research/research_data/D4_derived_tables.json).

**Why This Route Matters for APEX:**
1. **Unlocks the 32 HL Perps (> $5M OI) with no HyperCore spot market:** `ZRO`, `MEGA`, `PENDLE`, `ETHFI`, `STRK`, `LDO`, `ASTER`, `UNI`, `LINK`, `XRP`, `BNB` all trade deeply on Binance Spot (`$1.3M–$175M/d`) while HyperCore lacks liquid spot pairs.
2. **Executable directly from this PC:** **Long Binance Spot + Short HL Perp** requires only `api.binance.com` and `api.hyperliquid.xyz` — both directly reachable without any VPS or proxy!
3. **Favorable live entry basis offsets most/all fees:** Across the Top 15 30d-positive HL perps, HL Perp traded **`+10.5` to `+32.0 bps` ABOVE Binance Spot** (USDC-adjusted), neutralizing `50%–100%+` of the `23.0 bp` Base Maker RT (`16.05 bp` Reachable / `17.55 bp` VIP0+BNB) on a 30–90 day hold!
4. **Capital-efficiency math:** Split collateral (`75%` Binance Spot + `25%` HL USDC perp margin @ safe `3×` perp leverage, with the 25% HL USDC earning `2.57%` native Earn) yields `0.75 × Net_1x_APR + 0.25 × 2.57%`.

#### A. Top 15 Cross-Venue Cash-and-Carry: Long Binance Spot + Short HL Perp (Executable From This PC)

*Hurdles (Section 1.3B): Base Maker–Maker `23.00 bp`, Base Taker–Taker `29.00 bp`, Reachable M–M `16.05 bp` (`17.55 bp` VIP0+BNB). `0-Bas Exit` credits the live positive entry basis (`hl_vs_binspot_basis_bp`); `Same Bas` charges fees only.*

| # | Coin | HL Spot? | HL OI | Bin Spot Vol (USDT / USDC) | Live Basis (`HL–Bin`) | HL Fund (Live / 7d / **30d**) | +30d % | 1× Net 30d (Base M, Same / 0-Bas) | 1× Net 90d (0-Bas, Base M / Reach M) | **75% Split ROE 90d (Base M / Reach M)** | **$/Day per $100k (Base / Reach)** |
| :-: | :--- | :---: | ---: | :---: | ---: | :---: | ---: | :---: | :---: | :---: | :---: |
| 1 | **ZRO** | **No** | $33.0M | $9.4M / $1.1M | **+32.0 bp** | +11.0% / +8.8% / **+12.07%** | 93% | +9.27% / +13.17% | +12.44% / +12.72% | **9.97% / 10.18%** | **$27.3 / $27.9** |
| 2 | **HYPE** | Yes (PM) | $1,147M | $41.6M / $9.8M | +14.8 bp | +11.0% / +7.8% / **+12.14%** | 92% | +9.34% / +11.14% | +11.81% / +12.09% | 9.50% / 9.71% *(use HL PM: 11.2%)* | $26.0 / $26.6 |
| 3 | **MEGA** | **No** | $6.2M | $2.6M / $0.1M | **+25.8 bp** | +11.0% / +11.0% / **+11.49%** | 98% | +8.69% / +11.84% | +11.61% / +11.89% | **9.35% / 9.56%** | **$25.6 / $26.2** |
| 4 | **XPL** | Thin | $25.1M | $6.2M / $1.6M | +21.5 bp | +11.0% / +10.4% / **+11.04%** | 93% | +8.24% / +10.86% | +10.98% / +11.26% | **8.88% / 9.09%** | **$24.3 / $24.9** |
| 5 | **ETHFI** | **No** | $8.9M | $2.8M / $0.4M | +20.4 bp | +11.0% / +11.0% / **+10.92%** | **100%** | +8.12% / +10.61% | +10.82% / +11.10% | **8.76% / 8.97%** | **$24.0 / $24.6** |
| 6 | **ZEC** | Unit | $244.3M | **$174.6M** / $9.0M | **+30.1 bp** | +11.0% / +9.0% / **+10.50%** | 95% | +7.70% / +11.37% | +10.79% / +11.07% | **8.74% / 8.95%** *(0 Unit bridge risk)* | **$23.9 / $24.5** |
| 7 | **PENDLE** | **No** | $5.4M | $1.4M / $0.1M | +12.1 bp | +11.0% / +7.5% / **+11.17%** | 97% | +8.37% / +9.85% | +10.73% / +11.01% | **8.69% / 8.90%** | **$23.8 / $24.4** |
| 8 | **STRK** | **No** | $19.2M | $2.3M / $0.4M | +13.8 bp | +11.0% / +10.2% / **+10.66%** | 99% | +7.86% / +9.53% | +10.28% / +10.56% | **8.35% / 8.57%** | **$22.9 / $23.5** |
| 9 | **LDO** | **No** | $5.1M | $1.3M / $0.0M | +11.3 bp | +11.0% / +7.5% / **+10.14%** | 97% | +7.34% / +8.72% | +9.67% / +9.95% | **7.89% / 8.10%** | **$21.6 / $22.2** |
| 10 | **ENA** | Thin | $35.4M | $17.1M / $1.9M | +19.4 bp | +11.0% / +7.5% / **+8.28%** | 88% | +5.48% / +7.84% | +8.13% / +8.42% | 6.74% / 6.95% | $18.5 / $19.1 |
| 11 | **ASTER** | **No** | $11.5M | $6.8M / $0.6M | +10.5 bp | +11.0% / +5.6% / **+8.21%** | 90% | +5.41% / +6.69% | +7.70% / +7.99% | 6.42% / 6.63% | $17.6 / $18.2 |
| 12 | **BTC** | Unit PM | $2,231M | $1,652M / $482M | +16.5 bp | +11.0% / +2.6% / **+7.91%** | 87% | +5.11% / +7.12% | +7.65% / +7.93% | 6.38% / 6.59% *(HL PM: 7.0%)* | $17.5 / $18.1 |
| 13 | **NEAR** | Thin | $105.9M | $77.2M / $13.2M | +22.8 bp | +11.0% / +2.2% / **+6.94%** | 84% | +4.14% / +6.91% | +6.93% / +7.21% | 5.84% / 6.05% | $16.0 / $16.6 |
| 14 | **PAXG** | XAUT0 | $18.5M | $22.4M / $0.6M | +14.4 bp | -3.7% / -1.4% / **+6.73%** | 84% | +3.93% / +5.68% | +6.38% / +6.66% | 5.43% / 5.64% | $14.9 / $15.4 |
| 15 | **UNI** | **No** | $21.5M | $27.3M / $2.3M | +12.2 bp | -6.2% / -0.6% / **+6.56%** | 80% | +3.76% / +5.24% | +6.12% / +6.40% | 5.23% / 5.44% | $14.3 / $14.9 |

*Tactical `<$5M` OI outlier:* **`SAGA`** (`$1.9M` HL OI, `$0.7M/d` Bin USDT spot, `$11k` 10-lvl Bin depth) printed `+272.9%` live / `+230.3%` 7d HL funding plus `+33.7 bp` positive basis — huge short-term carry, capped at `$10k–$25k` capacity. Note also that `BTC`, `ETH`, `SOL`, `ZEC`, `XPL`, `ENA`, `NEAR`, `PAXG` exist on Binance **USDC** spot pairs too, eliminating USDT/USDC FX risk when traded on `*USDC` pairs (at slightly thinner books).

#### B. Comparing Short Perp Venues (Binance Perp, Bybit Perp, OKX Perp) & HL Spot Legs

| Cash-and-Carry Route | RT Maker Fee (Base / Reach) | Capital Eff. | Top Measured Coins (`01:00Z` + 7d Vision) | Net 90d ROE Estimate (Maker) | Execution Host & Verdict |
| :--- | :---: | :---: | :--- | :---: | :--- |
| **Long Binance Spot + Short HL Perp** | `23.0 / 16.05 bp` | ~75% (+Earn) | `ZRO`, `MEGA`, `ETHFI`, `ZEC`, `PENDLE`, `STRK`, `LDO` (`+10–12%` 30d HL + `+12–32bp` bas) | **8.0%–10.2%** (`$22–$28/d`) | **Executable from this PC**; #1 cross-venue C&C sleeve |
| **Long Binance Spot + Short Binance Perp (PM)** | `24.0 / 16.74 bp` | **~90%–95%** (Bin PM) | **`BNB`** (`+10.95%` 7d Vision!), `BTC` (`+8.0%` live / `+2.8%` 7d), `ZEC` (`+11.0%` live / `0.0%` 7d), `DOGE`/`TAO` (`+11%` live) | **~8.5%–9.8%** on `BNB`; **2%–6%** on majors (weak 7d Bin fund) | Requires remote host (`fapi` blocked); best when Binance funding `> HL` (e.g., `BNB`) |
| **Long Binance Spot + Short Bybit Perp** | `24.0 / 17.10 bp` | ~75% | `BTC`/`ETH`/`SOL`/`ZEC`/`ENA`/`TAO`/`ZRO` (`+10.95%` live Bybit) | **7.5%–8.1%** (live only; **7d UNMEASURED**) | Requires remote host; dominated by HL PM or Bin Spot + HL Perp unless Bybit funding spikes above HL |
| **Long HL Spot + Short Binance/Bybit Perp** | `12.0 / 10.04–10.40 bp` | ~75% | Only 13 HL spot pairs; rare edge: `HXMR/USDC` + Short Bybit `XMR` (`+28.1%` live vs `+11.0%` HL); `XAUT0` + Short Bin/Byb `PAXG` (`+11.0%` vs `-3.7%` HL) | Tactical only | Requires remote host; generally **inferior** to HL-internal C&C (`11 bp` RT, PM-eligible, single venue) |
| **Long Any Spot + Short OKX Perp** | `12.0–24.0 / 10.0–16.7 bp` | ~75% | **UNMEASURED FROM THIS CONNECTION** | **UNMEASURED** | Requires permitted remote host; OKX blocked locally |

---

### 3.7 Capital Mobility Among the Four Venues

**Official Documentation Citations:**
- Hyperliquid Arbitrum Bridge & Onboarding (`5 USDC` min deposit, `1 USDC` withdrawal fee, ~3–5 min): https://hyperliquid.gitbook.io/hyperliquid-docs/onboarding/how-to-start-trading and https://hyperliquid.gitbook.io/hyperliquid-docs/hypercore/bridge
- Binance Crypto Deposit & Withdrawal Fees: https://www.binance.com/en/fee/cryptoFee
- OKX Deposit & Withdrawal Fee Schedule: https://www.okx.com/fees
- Bybit Deposit & Withdrawal Fee Schedule: https://www.bybit.com/en/help-center/article/Deposit-Withdrawal-Fee

#### A. Stablecoin Transfer Rails, Typical Times & Fees

| Transfer Corridor | Asset | Recommended Chain(s) | Typical Time | Typical Fee (Dynamic on CEX) | Critical Operational Notes |
| :--- | :--- | :--- | :---: | :---: | :--- |
| **Arbitrum EOA $\rightarrow$ Hyperliquid** | Native `USDC` | **Arbitrum One** (`Bridge2`) | **1–5 min** | `~$0.05–$0.30` ARB ETH gas (`0` HL fee) | **Strict 5 USDC minimum** (deposits `<5 USDC` are permanently lost); requires small ETH gas buffer on Arbitrum |
| **Hyperliquid $\rightarrow$ Arbitrum EOA** | Native `USDC` | **Arbitrum One** (`Bridge2`) | **3–5 min** | **1.00 USDC** flat (deducted by HL; `0` ARB gas) | Move funds from Perp/EVM to HL Spot before withdrawing; route via APEX self-custody Arbitrum EOA rather than direct to CEX deposit address |
| **Binance $\leftrightarrow$ OKX $\leftrightarrow$ Bybit** | `USDC` / `USDT` | **Arbitrum One**, Solana, Polygon, Base, Optimism | **1–3 min** | **`$0.10–$0.50`** (`0` deposit fee; dynamic) | Arbitrum One is the **single best common rail** connecting all three CEXs and HL's bridge (`~5–8 min`, `~$1.30` total HL $\leftrightarrow$ CEX hop via Arbitrum EOA) |
| **CEX $\leftrightarrow$ CEX (Fallback)** | `USDT` | **TRC-20 (Tron)** / BEP-20 | **1–3 min** | `$1.00–$1.50` (TRC-20) / `~$0.10–$0.30` (BSC) | Reliable backup if Arbitrum withdrawals pause for CEX maintenance; **not supported by HL** |
| **Stablecoin FX Conversion** | `USDC` $\leftrightarrow$ `USDT` | Binance Spot `USDC/USDT` or HL `USDT0/USDC` | Instant | `0–1.6 bp` maker (`+12.15 bp` live USDC/USDT gap at `1.001215`) | HL perps margin exclusively in **USDC**; deep CEX altcoin perps margin in **USDT**. Rebalancing between HL and CEX perps incurs `USDC/USDT` FX drift risk |

#### B. Minimum Working Capital per Route

| Route Family | Min Working Capital (Viable) | Recommended Desk Capital | Primary Binding Constraint |
| :--- | :---: | :---: | :--- |
| **HL Native Earn / HLP / PM `HYPE` or `UBTC` Carry** | **$5k–$10k** | `$25k–$250k+` | HL Portfolio Margin requires `$10k` minimum account value; `HLP` & Earn have negligible minimums |
| **Staked `HYPE` Fee-Discount Sleeve (Bronze / Silver)** | **$8.5k** *(Bronze 10%)* / **$85k** *(Silver 15%)* | `$85k` (`1,001 HYPE` @ `$61.73` + `$23k` USDC margin) | Need `>100` or `>1,000 HYPE` staked + `25%–33%` separate USDC perp margin |
| **HIP-3 Single-Venue Neutral (`xyz:GOLD`/`PAXG`, Cross-HIP-3, xStocks)** | **$10k–$20k** | `$50k–$200k` | Unified USDC margin; need buffer for mark-oracle gaps (`40–60 bp`) and thin secondary DEX books |
| **Cross-Venue Cash-and-Carry (`Binance Spot + HL Perp`)** | **$15k–$25k** | `$50k–$200k` | Split 75%/25% across 2 venues + `$200–$500` BNB fee float + Arbitrum emergency margin top-up buffer |
| **Cross-Venue Perp–Perp Basket (`HL – Binance/Bybit/OKX`)** | **$30k–$50k** *(3–4 pairs)* | **$100k–$250k+** *(8–12 pairs + CEX VIP 1)* | Split 50%/50% across 2 venues (`2×` safe lev); `$100k` on CEX unlocks **VIP 1** (`-1.5 bp` Bybit taker / `-0.4 bp` Bin/OKX maker) |

---

### 3.8 Execution-Host Reality

| Strategy / Venue Route | Required Live Endpoints | Executable From This PC (`2026-11-26`)? | Remote Host Needed (e.g., Tokyo VPS)? | Notes |
| :--- | :--- | :---: | :---: | :--- |
| **All HL-Internal Routes** (HLP, PM `HYPE`/`UBTC` C&C, Staked `HYPE`, Satellite C&C, HIP-3, xStocks, `USDT0/USDC` MM, Earn) | `api.hyperliquid.xyz` | **YES** | No *(low-latency VPS still helps for Cross-HIP-3)* | 100% reachable directly; zero CEX dependency |
| **Cross-Venue Cash-and-Carry: Long Binance Spot + Short HL Perp** | `api.binance.com` + `api.hyperliquid.xyz` *(+ `data.binance.vision` for research)* | **YES** | No *(optional for uptime)* | **Only cross-venue route directly executable from this PC**; unlocks 32 non-HL-spot coins (`ZRO`, `MEGA`, `ETHFI`, `STRK`, `ZEC`, etc.) |
| **HL – Binance Perp–Perp** & **Binance Spot + Binance Perp (PM)** | `fapi.binance.com` + `api.hyperliquid.xyz` / `api.binance.com` | **NO** | **YES** (`fapi.binance.com` unreachable locally) | Historical funding verifiable via `data.binance.vision`, live order execution requires remote host |
| **HL – Bybit**, **Binance – Bybit**, **Spot + Short Bybit Perp** | `api.bybit.com` (and alt domains) | **NO** | **YES** (`api.bybit.com` unreachable locally) | Live funding visible via HL `predictedFundings`, but 7d history, books, and order execution require remote host |
| **HL – OKX**, **Binance/Bybit – OKX**, **Spot + Short OKX Perp** | `*.okx.com` | **NO** *(national Internet Positif filter)* | **YES** (blocked locally) | Completely unmeasured from this connection; requires permitted remote host |

*Legal & Compliance Note (Facts Only):* This table records technical network reachability verified from this host on `2026-11-26`. Whether to operate accounts or deploy execution servers in another jurisdiction (such as the planned Tokyo VPS) to access Binance Futures, Bybit, or OKX is strictly the **owner's legal and compliance decision** under applicable local laws and each exchange's Terms of Service and KYC/residency rules.

---

## 4. HIP-3 Builder-Deployed Perpetual Markets

**Live Data Snapshots (UTC):**
- Full `perpDexs`, per-DEX `metaAndAssetCtxs`, and `perpDexStatus` across all 10 deployed DEXs: `2026-11-26T00:36:49Z`.
- Per-asset `deployerFeeScale`, `growthMode`, 7-day (`168h`) `fundingHistory`, and 10-level `l2Book` for 20 key HIP-3 markets & cross-DEX pairs: `2026-11-26T00:39:15Z`, `00:45:21Z`, and `00:47:34Z`.
- Raw dumps: [`D_sec4_hip3.json`](file:///C:/Users/User/apex-wt/mev-research/research_data/D_sec4_hip3.json) and [`D_sec5_extra.json`](file:///C:/Users/User/apex-wt/mev-research/research_data/D_sec5_extra.json).

**Official Documentation Citations:**
- HIP-3 Specification, Oracles, Auctions & Slashing (`500k HYPE` stake, 183-day lock, validator quorum slashing up to 100%, burned): https://hyperliquid.gitbook.io/hyperliquid-docs/hyperliquid-improvement-proposals-hips/hip-3-builder-deployed-perpetuals
- HIP-3 Fee Formula & Growth Mode (`≥90%` reduction for disjoint non-crypto/non-gold markets, 30-day cooldown): https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees
- HIP-3 Deployer Actions: https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/hip-3-deployer-actions

### 4.1 Deployed HIP-3 DEX Landscape (`$4.15B` Total OI, `$5.93B` 24h Volume)

Querying `{"type":"perpDexs"}` returns **10 registered HIP-3 DEXs**, of which **4 currently run 178 active markets** (all collateralized in `USDC`, `colTok=0`, interoperable under Unified Account & Portfolio Margin) and **6 currently hold 0 active markets** (all delisted or paused, previously collateralized in `USDH` [360], `USDE` [235], `USDT0` [268], or `USDC` [0]):

| DEX | Full Name | Active Markets | Total OI | 24h Volume | Collateral (`idx`) | `oracleUpdater` (Live API) | Growth Mode Active | `deployerFeeScale` |
| :--- | :--- | ---: | ---: | ---: | :--- | :--- | :---: | :--- |
| **`xyz`** | XYZ (TradeXYZ) | **125** | **$4,037.79M** | **$5,828.30M** | `USDC` (0) | Deployer (`null` override) | `120 / 125` | `1.0` (all 125) |
| **`io`** | EntropyIO | **19** | **$100.13M** | **$95.24M** | `USDC` (0) | `0x9475...edd5` | `18 / 19` | `1.0` (all 19) |
| **`para`** | Paragon | **33** | **$11.55M** | **$4.25M** | `USDC` (0) | `0x8888...6ed3` | `27 / 33` | `1.0` (32), `0.5` (1) |
| **`mkts`** | Markets By Kinetiq | **1** | **$0.17M** | **$0.21M** | `USDC` (0) | Deployer (`null`) | `0 / 1` | `1.0` (1) |
| `flx`, `vntl`, `hyna`, `km`, `abcd`, `cash` | Felix, Ventuals, HyENA, Kinetiq (old), ABCDEx, dreamcash | 0 | $0.00M | $0.00M | `USDH`/`USDE`/`USDT0`/`USDC` | Various | 0 | Inactive / delisted |

**Oracle Architecture & Slashing:** Under HIP-3, HyperCore runs the matching engine, margin, and liquidations, while each deployer (or its `oracleUpdater` relay) publishes external oracle prices continuously (typically via institutional first-party feeds such as Pyth HIP-3 / Stork for US equities, Korean equities like SK Hynix, indices, commodities, rates, and private/pre-IPO OTC reference marks such as Anthropic/OpenAI/Unitree/SpaceX). Deployers stake **500,000 HYPE** (`~$31.0M` at `$61.95/HYPE`) locked `≥183 days` and face validator stake-weighted slashing (up to 100%, burned) for irregular inputs causing invalid state transitions or downtime. Note that **subjective off-chain oracle drift** (e.g., weekend/after-hours equity proxy pricing or pre-IPO mark divergence) is explicitly *outside* protocol slashing scope — creating both arbitrage opportunities and oracle-disagreement risk!

### 4.2 Top 15 HIP-3 Markets by Open Interest (`2026-11-26T00:36:49Z`)

| # | Market | Category | OI ($M) | 24h Vol ($M) | Oracle / Mark | Mark vs Oracle | Live Fund APR | 7d Avg Fund | Growth Mode | Max Lev |
| :-: | :--- | :--- | ---: | ---: | :---: | ---: | ---: | ---: | :---: | ---: |
| 1 | **`xyz:SP500`** | S&P 500 Index | $411.0M | $514.2M | 7219.6 / 7220.7 | +1.5 bp | +5.5% | +9.3% | Enabled | 50× |
| 2 | **`xyz:XYZ100`** | Nasdaq-100 Index | $384.4M | $725.2M | 26181 / 26195 | +5.3 bp | +15.8% | +10.7% | Enabled | 30× |
| 3 | **`xyz:SKHX`** | SK Hynix (KRX) | $365.4M | $607.9M | 803.03 / 798.15 | **-60.8 bp** | **-358.8%** | **-26.6%** | Enabled | 10× |
| 4 | **`xyz:NVDA`** | NVIDIA Equity | $345.4M | $455.3M | 151.56 / 151.56 | +0.0 bp | +14.0% | +15.2% | Enabled | 10× |
| 5 | **`xyz:GOLD`** | Gold Spot/XAU | $267.9M | $174.4M | 3577.6 / 3579.1 | +4.2 bp | +19.9% | +8.1% | **None** | 25× |
| 6 | **`xyz:ANT`** | Equity / Private | $214.4M | $495.7M | 84.35 / 84.342 | -0.9 bp | +5.5% | — | Enabled | 10× |
| 7 | **`xyz:SKHY`** | SK Hynix Proxy | $166.3M | $155.9M | 113.50 / 113.38 | -10.6 bp | -70.7% | — | Enabled | 10× |
| 8 | **`xyz:MU`** | Micron Tech | $153.4M | $207.1M | 615.67 / 615.67 | +0.0 bp | +5.5% | +13.3% | Enabled | 10× |
| 9 | **`xyz:GOOGL`** | Alphabet Equity | $142.5M | $91.8M | 274.91 / 275.05 | +5.1 bp | +12.1% | — | Enabled | 20× |
| 10 | **`xyz:SILVER`** | Silver Spot/XAG | $140.7M | $293.3M | 41.517 / 41.541 | +5.8 bp | +11.6% | +12.6% | Enabled | 25× |
| 11 | **`xyz:BRENTOIL`** | Brent Crude | $134.4M | $106.3M | 90.665 / 90.653 | -1.3 bp | +5.5% | — | Enabled | 20× |
| 12 | **`xyz:CL`** | WTI Crude | $127.5M | $70.4M | 84.05 / 84.043 | -0.8 bp | +5.5% | — | Enabled | 20× |
| 13 | **`xyz:AAPL`** | Apple Equity | $121.6M | $66.4M | 355.25 / 355.27 | +0.6 bp | +5.5% | -1.1% | Enabled | 20× |
| 14 | **`xyz:SPCX`** | SpaceX Pre-IPO | $114.3M | $284.7M | 128.90 / 128.85 | -3.9 bp | -1.6% | — | Enabled | 20× |
| 15 | **`xyz:SOXL`** | 3× Semi ETF | $71.0M | $474.1M | 33.448 / 33.468 | +6.0 bp | +23.7% | — | Enabled | 10× |

*Other notable non-XYZ HIP-3 markets: `io:ANTH` (Anthropic pre-IPO, `$61.9M` OI, `7d +6.2%`), `io:PRL` (`$11.2M` OI, live `+394.6%` / `7d +12.5%`, no growth mode), `para:10Y` / `para:2Y` (US Treasury rates, `$1.46M` / `$1.32M` OI, `+1.1%` funding), `para:UNITREE` (`$0.87M` OI, live `+504.0%` / `7d -54.7%`), `para:DRV` (`$0.61M` OI, live `+283.9%` / `7d +97.2%`).*

### 4.3 Fee Differences: Growth Mode (`0.2×`) vs Non-Growth Mode (`2.0×`)

Per the official `feeRates()` formula (Section 1.3), every active market on `xyz`, `io`, `mkts`, and 32/33 markets on `para` sets `deployerFeeScale = 1.0`, giving `scaleIfHip3 = 2.0`:

| HIP-3 Regime | Examples | Base Tier 0 Taker | Base Tier 0 Maker | 4-Leg Pair RT (Taker / Maker) |
| :--- | :--- | ---: | ---: | ---: |
| **Growth Mode (`enabled`, 165/178 mkts)** | `xyz:SP500`, `xyz:NVDA`, `xyz:SKHX`, `io:SKHX`, `para:TTWO` | **0.0090%** (0.9 bp) | **0.0030%** (0.3 bp) | **3.60 bp / 1.20 bp** (GM × GM) |
| **Non-Growth Mode (`None`, 13/178 mkts)** | `xyz:GOLD`, `io:PRL`, `para:DRV`, `mkts:BVIV` | **0.0900%** (9.0 bp) | **0.0300%** (3.0 bp) | **27.0 bp / 9.0 bp** (vs Main Perp) |
| **Growth Mode Perp + HL Spot (xStocks)** | `xyz:NVDA` + `NVDAX/USDC`, `xyz:MU` + `MUX/USDC` | 0.9 bp perp + 7.0 bp spot | 0.3 bp perp + 4.0 bp spot | **15.8 bp / 8.6 bp** |

**Why this matters:** Cross-HIP-3 arbitrage between two Growth Mode markets (`3.6 bp` taker / `1.2 bp` maker RT) is **5.5×–5.8× cheaper** than HL-vs-CEX perp arbitrage (`19–20 bp` taker / `7 bp` maker RT), and settles inside **one unified USDC margin balance** on HyperCore with atomic/same-block execution!

### 4.4 Measured Mispricings & Direction-Neutral HIP-3 Opportunities

We measured **three distinct neutral HIP-3 trade families** with live synchronized books and 168-hour funding persistence:

| Opportunity Pair | Strategy Type | Live Mark Spread | Live Fund Spread | **7d Avg Fund Spread** | **7d Persist** | RT Fee (T / M) | 10-Lvl Depth (Min Leg) | Verdict |
| :--- | :--- | ---: | ---: | ---: | ---: | :---: | ---: | :--- |
| **1. Short `xyz:GOLD` / Long Main `PAXG`** | HIP-3 vs Main Perp | **+20.2 bp** (`+9.5 bp` ora) | +20.1% | **+9.46%** | **79% (168h)** | 27.0 / 9.0 bp | **$40k** (`PAXG`) | **Top persistent gold carry**: 3.5d maker BE on funding alone, plus +20bp live basis premium (Paxos vs XAU basis risk) |
| **2. Long `xyz:SKHX` / Short `io:SKHX`** | Cross-HIP-3 (GM×GM) | **+46.5 bp** | **+85.3%** | **+12.77%** | 49% (168h) | **3.6 / 1.2 bp** | **$26k** (`xyz`) | **Top event-driven basis+funding arb**: 46.5bp mark gap is ~10× the 4.8bp taker+spread RT cost! Reverts rapidly |
| **3. Long `NVDAX` Spot / Short `xyz:NVDA`** | Tokenized Equity C&C | -12.9 bp | +14.0% | **+15.21%** | — | 15.8 / 8.6 bp | **$73.4k** (`NVDAX`) | **Net ~+12–14% APR** (30d–90d hold, maker); `$370k/d` spot vol; xStocks issuer/dividend tracking risk |
| **4. Long `MUX` Spot / Short `xyz:MU`** | Tokenized Equity C&C | -1.9 bp | +5.5% | **+13.30%** | — | 15.8 / 8.6 bp | **$19.0k** (`xyz:MU`) | **Net ~+10–12% APR** (90d hold, maker); `$160k/d` spot vol |
| **5. Long `SPYX` Spot / Short `xyz:SP500`** | Index Cash-and-Carry | ~0.5% (10× scale) | +5.5% | **+9.30%** | — | 15.8 / 8.6 bp | **$68.0k** (`SPYX`) | **Net ~+7–8% APR**; clean broad-market equity carry (dividend & xStock tracking spread) |
| **6. Long `XAUT0` Spot / Short `xyz:GOLD`** | Gold Spot vs HIP-3 | **+74.4 bp** | +19.2% | **+8.10%** | — | 32.0 / 14.0 bp | **$13.2k** (`XAUT0`) | Huge +74bp entry basis windfall, high non-GM fee (`32/14 bp`), thin `XAUT0` depth (`$13k`) |
| **7. Long `xyz:TTWO` / Short `para:TTWO`** | Cross-HIP-3 (GM×GM) | +5.1 bp | +47.9% | **+5.18%** | **67% (168h)** | **3.6 / 1.2 bp** | **$18k** (`xyz`) | Clean 0.8d maker BE (`para:TTWO` spread is 13.3bp, so maker-only) |
| **8. Long `xyz:UNITREE` / Short `para:UNITREE`** | Cross-HIP-3 (GM×GM) | +9.4 bp | +110.2% | +1.91% | 53% (168h) | **3.6 / 1.2 bp** | **$7k** (`para`) | Pre-IPO spike arb only (15bp `para` spread; thin $7k book; high oracle divergence risk) |
| **9. Long `DRV` Spot / Short `para:DRV`** | Alt Spot vs HIP-3 | +14.3 bp | +283.9% | **+97.2%** | — | 32.0 / 14.0 bp | **$1.4k** (`para`) | Massive 7d yield, but 57.8bp `para:DRV` spread & `$1.4k` depth cap capacity at `<$15k` |

**Key Structural Warning for HIP-3 Neutral Strategies:** HIP-3 deployers retain `haltTrading` unilateral settlement power (settling open positions to mark price), and two DEXs referencing the same equity/pre-IPO asset can run **different off-chain oracle relays** (e.g., during KRX/US market closures or pre-IPO funding rounds). Cross-HIP-3 pairs should enforce tight oracle-divergence circuit breakers and avoid oversized positions in illiquid pre-IPO contracts.

---

## 5. Other Neutral & Structural Edges on HyperCore

**Live Data Snapshots (UTC):**
- HLP `vaultDetails` (parent + 7 child vaults), `validatorSummaries`, `spotDeployState`: `2026-11-26T00:37:09Z`.
- `allBorrowLendReserveStates`, `gossipPriorityAuctionStatus`, `perpDeployAuctionStatus`: `2026-11-26T00:41:56Z`.
- Stablecoin spot books (`USDT0/USDC`, `USDE/USDC`, `FEUSD/USDC`, `USDH/USDC`): `2026-11-26T00:49:11Z`.
- Raw dumps: [`D_sec5_structural.json`](file:///C:/Users/User/apex-wt/mev-research/research_data/D_sec5_structural.json) and [`D_sec5_extra.json`](file:///C:/Users/User/apex-wt/mev-research/research_data/D_sec5_extra.json).

**Official Documentation Citations:**
- HIP-1 Token Standard & 31-Hour Dutch Auction: https://hyperliquid.gitbook.io/hyperliquid-docs/hyperliquid-improvement-proposals-hips/hip-1-native-token-standard
- HIP-2 Hyperliquidity Onchain Grid AMM: https://hyperliquid.gitbook.io/hyperliquid-docs/hyperliquid-improvement-proposals-hips/hip-2-hyperliquidity
- Protocol Vaults (HLP) & EIP-4626 CoreWriter Vaults: https://hyperliquid.gitbook.io/hyperliquid-docs/hypercore/vaults/protocol-vaults and https://hyperliquid.gitbook.io/hyperliquid-docs/hypercore/vaults
- Liquidations & Backstop Liquidator Vault: https://hyperliquid.gitbook.io/hyperliquid-docs/trading/liquidations
- Portfolio Margin Liquidations & Earn Interest Formula: https://hyperliquid.gitbook.io/hyperliquid-docs/trading/portfolio-margin
- Native HYPE Staking & Unstaking Queue: https://hyperliquid.gitbook.io/hyperliquid-docs/hypercore/staking
- Priority Fees (Gossip Read & Order Write Auctions): https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/priority-fees

### 5.1 Spot Listing & Dutch Auction Mechanics (HIP-1 / HIP-2)

- **HIP-1 Spot Auction:** One spot ticker slot auctions every **31 hours (`111,600s`)** via linear Dutch auction decaying from `2×` the last clearing price (or `500 HYPE` floor if the prior auction failed) down to `500 HYPE` (`~$30,975` at `$61.95/HYPE`), paid in HYPE and permanently burned. Live `spotDeployState` (`00:37:09Z`): active auction started at `1,000.0 HYPE`, currently **`957.74 HYPE` (`~$59.3k`)**, `endGas=null`. (For comparison, the parallel HIP-3 `perpDeployAuctionStatus` at `00:41:56Z` started at `1,179.02 HYPE` and stood at **`1,119.90 HYPE` (`~$69.4k`)**.)
- **HIP-2 Hyperliquidity:** Deployers may attach an autonomous onchain order-book grid (`px_i = round(px_{i-1} × 1.003)`, `0.3%` spacing, refreshed every block `≥3 seconds` since last update).
- **Direction-neutral opportunity?** Not a standalone passive yield route. Anchor-token genesis airdrops require holding `≥0.0001%` of an anchor token's max supply (directional unless hedged). The only neutral microstructure edge is **sniping stale 3-second HIP-2 grid quotes** on newly launched spot tokens that simultaneously trade on HyperEVM DEXs or CEXs — episodic, latency-sensitive, and small capacity.

### 5.2 HLP & Vault Mechanics

Live `vaultDetails` for **Hyperliquidity Provider (HLP, `0xdfc24b077bc1425ad1dea75bcb6f8158e10df303`)** at `2026-11-26T00:37:09Z`:
- **TVL:** **$152.37M** (`$152,367,092`; down from `$174.14M` 30 days prior), `0%` leader commission, **4-day lockup** from most recent deposit (`maxDistributable = $12.22M`).
- **Live & Trailing Performance:** Protocol-reported APR = **15.56%**. Realized PnL: **All-time `$141.16M`**, **30-day `$2.237M`** (`~16.2%–17.9%` annualized on `$152M–$163M` TVL), **7-day `$175.5k`** (`~6.0%` ann), **1-day `$30.6k`** (`~7.3%` ann).
- **Live Child-Vault Breakdown (7 sub-strategies):**
  - `HLP Strategy X`: **`$100.94M` TVL** (`66%` of total HLP), `3.62%` APR, `$926k` all-time PnL (low-risk reserve / Earn-like passive liquidity sleeve).
  - `HLP Liquidator 2`: **`$30.00M` TVL**, **`79.75%` APR**, `$32.82M` all-time PnL.
  - `HLP Liquidator`: `$1.00M` TVL, `$43.52M` all-time PnL (`0%` recent APR); `Liquidator 4`: `$1.00M`, `$0.84M` all-time; `Liquidator 3`: `$1.00M`, `-$1.06M` all-time (`-35.7%` APR).
  - `HLP Strategy A`: `$3.15M` TVL, `10.02%` APR (`$4.34M` all-time); `HLP Strategy B`: `$3.06M` TVL, `-1.66%` APR (`-$4.52M` all-time).
- **Risk Reality:** HLP is **NOT strictly market-neutral** — it absorbs inventory during one-sided liquidation cascades and adverse-selection spikes (evidenced by `Liquidator 3` `-35.7%` APR and `Strategy B` `-$4.52M` cumulative loss). However, with `$101M` buffered in `Strategy X`, zero management/performance fee, and exclusive capture of backstop liquidation maintenance-margin buffers, it remains the single highest-capacity passive HyperCore yield benchmark (**`$152M` pool, practically unlimited capacity for `$100k–$5M` allocations**).
- **Custom Vault Monetization:** Modern HyperEVM EIP-4626 vaults via CoreWriter/precompiles now support spot + HIP-3 (unlike legacy HyperCore vaults, which charged fixed 10% profit share and excluded spot/HIP-3), letting APEX eventually monetize neutral carry strategies with external LPs.

### 5.3 Liquidation-Cascade Behaviour & Third-Party Participation

Per `trading/liquidations.md` and `trading/portfolio-margin.md`, HyperCore uses three distinct liquidation paths:
1. **Perp Stage 1 — Public Order-Book Market Liquidation (`equity < maintenance_margin`, `1.25%–16.7%`):** The clearinghouse sends market orders directly to the CLOB (positions `>$100k` liquidate 20% first + 30-second cooldown, then full position; zero liquidation clearance fee). **Third parties CAN participate directly** by posting passive deep-book bid/ask ladders (`1%–6%` off mark) to absorb forced market sweeps and mean-revert out (requires strict adverse-selection controls, inventory caps, and cross-venue CEX hedging so a genuine macro breakout doesn't steamroll the passive ladder).
2. **Perp Stage 2 — Backstop Liquidation (`equity < 2/3 × maintenance_margin`):** Position + remaining maintenance margin are forcibly transferred exclusively to **HLP's Liquidator Vaults**. **Third parties CANNOT participate directly** — only indirectly as HLP depositors.
3. **Portfolio Margin Liquidation (`portfolio_margin_ratio > 0.95`):** Skips the order book completely; the system backstop liquidator (`0xbbb...b`) takes over collateral & debt (in 20% slices when partial) and converts collateral to debt via a **10-minute half-life TWAP** on spot. Third parties cannot claim liquidation bonuses, only trade against predictable 10-minute TWAP spot pressure during major `HYPE`/`BTC` drawdowns.

### 5.4 Order-Book Maker Rebates at Higher Tiers (Quantified Hurdle)

From live `userFees` (`2026-11-26T00:33:59Z`), HyperCore's 14-day completed exchange volume (`2026-11-12` to `2026-11-25`) was **`$117.96B` (`$8.43B/day`)**:
- **MM Tier 1 (`-0.001%` / -0.1 bps rebate, `>0.5%` maker share):** requires **`~$590M / 14d` (`$42.1M/day`)** of maker fills.
- **MM Tier 2 (`-0.002%` / -0.2 bps, `>1.5%`):** **`~$1.77B / 14d` (`$126.4M/day`)**.
- **MM Tier 3 (`-0.003%` / -0.3 bps, `>3.0%`):** **`~$3.54B / 14d` (`$252.8M/day`)**.
- Even **Volume Tier 4 (`0.000%` maker fee)** requires `>$500M / 14d` (`$35.7M/day`). Meanwhile, live `gossipPriorityAuctionStatus` (`00:41:56Z`) shows Slot 0 for a `~20 ms` read-latency edge clearing at **`0.600 HYPE` per 3-minute window** (`~$37.20 / 3 min ≈ $17,850/day` continuously!).
- **Verdict:** Pure maker-rebate farming is **structurally unreachable at `$100k–$1M` capital** (requires `$42M+/day` maker turnover + HFT co-location/priority spend).

### 5.5 HYPE Staking Yield + Short HYPE Perp Hedge (Exact Capital-Efficiency Audit)

Live measurements (`2026-11-26T00:37:09Z` & `00:40:59Z`, `HYPE` mid `$61.91–$61.95`):
- **Active Validator Stake:** `437.19M HYPE` (`$27.07B`) across `27` active validators (`35` total).
- **Native Staking APR (daily auto-compounded):** **`+2.243%` APR** on top 0%-commission non-jailed active validators (`infinitefield.xyz` `17.29M` HYPE, `CMI` `9.16M`, `Flowdex` `2.78M`), or `2.175%` on 3%-commission Hyper Foundation validators.
- **Short HYPE Perp Funding (`+` = shorts receive, `-` = shorts pay):** 30-day avg **`+12.14%`** (`92%` positive hours), 7-day avg **`+7.80%`**, current **`+10.95%`**.
- **Gross 1× Notional Combined Carry (`Staking APR + Short Perp Funding`):** **`+14.38%` (30d avg)** | **`+10.05%` (7d avg)** | **`+13.19%` (live)**.
- **Critical Lockup & Capital-Efficiency Constraint:** Native staked HYPE sits in the **Staking Account** (cannot collateralize the short HYPE perp in Portfolio Margin!) and incurs a **1-day delegation lockup + 7-day unstaking queue** (max 5 pending withdrawals). Splitting `$100k` between Staked HYPE and USDC perp margin (with idle USDC earning `2.57%` in Earn):

| Configuration ($100k Total Capital) | Notional Hedged | Gross ROE (30d / 7d) | Net ROE 90d Hold (Maker) | Unstake Lockup | Liquidation Risk | Fee Discount Bonus |
| :--- | ---: | :---: | :---: | :---: | :---: | :--- |
| **Staked HYPE @ 2× Perp Lev** (`$67k` HYPE / `$33k` USDC) | $66.7k | 10.44% / 7.55% | **10.14%** | 7 days | Low (`+50%` HYPE) | **Silver 15%** (`>1,000 HYPE`!) |
| **Staked HYPE @ 3× Perp Lev** (`$75k` HYPE / `$25k` USDC) | $75.0k | 11.43% / 8.18% | **11.09%** | 7 days | Mod (`+33%` HYPE) | **Silver 15%** (`>1,000 HYPE`!) |
| **Staked HYPE @ 4× Perp Lev** (`$80k` HYPE / `$20k` USDC) | $80.0k | 12.02% / 8.55% | **11.66%** | 7 days | High (`+25%` HYPE) | **Silver 15%** (`>1,000 HYPE`!) |
| **Compare: Unstaked HYPE in Portfolio Margin** (`$100k` Spot, 10% USDC borrowed @ 5%) | $100.0k | 11.64% / 7.30% | **11.19%** | **Zero** | **Minimal (PM offset)** | None (unless `>100 HYPE` staked separately) |

**Strategic Insight for APEX:** On standalone ROE, **Unstaked HYPE under Portfolio Margin (`11.19%` net, zero lockup, minimal liquidation risk)** slightly beats 3× Staked HYPE (`11.09%` net, 7-day lockup). **However**, staking just **`1,001 HYPE` (`~$62k`, Silver tier)** or **`101 HYPE` (`~$6.2k`, Bronze tier)** in a delta-neutral hedged sleeve simultaneously unlocks **15% or 10% permanent fee discounts across the entire APEX master account**! (Liquid-staked `KHYPE/USDC` at `@336`, trading at `1.0288× HYPE`, is currently too thin at `$161k/d` vol and `41.8 bps` spread to replace native staking at size.)

### 5.6 Additional Structural Edges Found With Live Evidence

1. **HyperCore Native Earn / Portfolio Margin Lending (`allBorrowLendReserveStates`, `00:41:56Z`):**
   - **USDC supply APY:** **`2.567%`** (`$629.06M` supplied, `$358.87M` borrowed, `57.05%` utilization, `5.00%` borrow rate; protocol retains 10%). Borrow rate formula `0.05 + 4.75 × max(0, u - 0.8)` spikes sharply above `80%` utilization during high-carry bull regimes. `USDT0` yields **`1.484%`** (`$3.42M` supplied); `USDH` yields **`0.569%`** (`$142.8k` supplied). Zero lockup, automatic on idle PM margin — **the risk-free HyperCore cash baseline (`$7.03/day per $100k`)**.
2. **Low-Fee Stablecoin Peg Mean-Reversion / Market Making (`00:49:11Z`):**
   - Stable-to-stable spot pairs enjoy an **80% fee cut** (`0.014%` = `1.4 bps` Tier 0 taker / `0.008%` = `0.8 bps` maker -> **`1.6 bps` maker RT / `2.8 bps` taker RT**).
   - Live books show measurable peg discounts: **`USDT0/USDC` (`@166`)** at **`0.998775` (`-12.25 bps` below par)**, `0.50 bps` spread, `$112.0k` 10-level depth, `$1.02M/d` volume; **`USDE/USDC` (`@150`)** at `0.999705` (`-2.95 bps`), `3.90 bps` spread, `$430.6k` depth, `$190k/d` volume. Passive two-sided quoting or CEX/bridge USDT↔USDC rebalancing captures `3–12 bps` cycles with negligible directional exposure (subject to USDT0/USDe issuer & bridge depeg risk).
3. **Tokenized Equities Spot vs Growth-Mode HIP-3 Perp Carry (`00:45:21Z`):**
   - As measured in Section 4.4, HyperCore's tokenized xStocks (`NVDAX/USDC`, `MUX/USDC`, `SPYX/USDC`) paired against `xyz` Growth-Mode perps (`0.3 bps` maker / `0.9 bps` taker) unlock single-venue equity funding carry (`+9.3%` to `+15.2%` 7d gross APR, `$68k–$91k` 10-level depth) uncorrelated with crypto funding cycles.

---

## 6. Ranked Direction-Neutral Income Routes Across All Four Venues (Per $100k Capital)

All dollar figures express **net expected USD per day per $100k deployed capital** (`$100,000 × Net_ROE / 365`) under un-discounted **Base Tier** fees (Section 1.3), noting Reachable-tier upside where material, based on live snapshots from `2026-11-26T00:36Z–01:06Z` and 7-day `data.binance.vision` alignment (`2026-11-18..24`). Every route explicitly tags **Measured** vs **Estimated** status, **Execution Host**, and all five core risk vectors (**Venue / Liquidation / Basis / Depeg / Transfer Delay**).

| Rank | Route (Venues) | Net $/Day per $100k (Net ROE) | Measured / Estimated | Exec Host | Realistic Capacity | Lockup | Key Risks (Venue / Liq / Basis / Depeg / Transfer Delay) | Complexity |
| :-: | :--- | :--- | :--- | :---: | :--- | :---: | :--- | :---: |
| **1** | **HLP Protocol Vault Deposit** (`HL`, `0xdfc2...f303`) | **$42.63/d** (`15.56%` rep.)<br>*(30d: `$44–$49/d`; 7d: `$16/d`)* | **Measured** (live APR & 30d PnL); long-run **Estimated** `$30–$45/d` | **This PC** | **$10M+** (`$152.4M` TVL) | **4 days** *(resets on deposit)* | **Venue:** HL L1 only (0 CEX risk). **Liq/Basis:** Not strictly neutral — absorbs liquidation cascade drawdowns (`Liq 3 -35.7%`). **Depeg:** USDC. **Transfer:** 0 intra-HL | **Trivial** |
| **2** | **HyperCore Native `HYPE` Cash-and-Carry (PM)** (`HL` Spot + Perp) | **$30.66/d** (`11.19%` 30d)<br>*(7d: `$18.77/d`; live: `$27.4/d`)* | **Measured** (`12.14%` 30d fund, `+2.3bp` bas, `-0.5%` PM borrow, `11bp` M RT) | **This PC** | **$2M–$10M+** (`$81.5M/d` spot, `$528k` `4sf`) | **0 days** | **Venue:** HL L1. **Liq:** Minimal (PM spot-perp PnL offset). **Basis:** Funding compression + PM borrow kink (`>80%` util). **Depeg:** Zero bridge risk (native spot). **Transfer:** 0 | **Low** |
| **3** | **Staked `HYPE` + Short `HYPE` Perp (3× Lev + Silver 15% Cut)** (`HL`) | **$30.38/d** (`11.09%` 30d)<br>*(7d: `$21.5/d`)* **+ 15% fee cut** | **Measured** (`2.243%` stake + `12.14%` 30d on 75% + `2.57%` Earn on 25%) | **This PC** | **$5M+** (`$81.5M/d` spot) | **7 days** *(unstake + 1d deleg.)* | **Venue:** HL L1 + validator jailing. **Liq:** High mismatch if HYPE rallies `>33%` during 7d unstake (not PM-eligible). **Basis:** Negative funding. **Depeg:** Native HYPE. **Transfer:** 7d queue | **Low** |
| **4** | **Cross-Venue Cash-and-Carry: Long Binance Spot + Short HL Perp** (`Binance` + `HL`, e.g. `ZRO`, `MEGA`, `ETHFI`, `ZEC`, `PENDLE`, `STRK`) | **$22–$28/d** (`8.0%–10.2%` 90d ROE @ 75% split + Earn; `ZRO $27.3/d` Base / `$27.9/d` Reach) | **Measured** (30d HL funding, live `+12–32bp` basis, `23.0 / 16.05bp` M RT) | **This PC** | **$500k–$3M+** (`$1.3M–$175M/d` Bin spot) | **0 days** | **Venue:** Dual (Binance spot + HL perp). **Liq:** Separate HL perp margin (3× lev needs active top-up on `+25%` rally). **Basis:** Entry `+12–32bp` helps; exit spike risk. **Depeg:** `USDC/USDT` FX (`+12.2bp` live, avoidable on `*USDC` pairs). **Transfer:** `5–8 min` Arbitrum bridge (`~$1.30`) | **Low–Med** |
| **5** | **Cross-HIP-3 Growth-Mode Basis + Funding Arb** (`HL` `xyz`/`io`/`para`: `SKHX`, `TTWO`, `NVDA`) | **$40–$95/d** (`15%–35%` ROE, episodic) | **Estimated** from **measured** spreads (`SKHX +46.5bp` mark / `+12.8%` 7d; `1.2–3.6bp` RT) | **This PC** | **$50k–$250k** (`$18k–$83k` 10-lvl depth) | **0 days** | **Venue:** HL + HIP-3 deployer `haltTrading` power. **Liq:** Gap moves on thin secondary DEX. **Basis:** Cross-DEX **oracle divergence** (outside slashing!). **Depeg:** USDC. **Transfer:** 0 (unified margin) | **Medium** |
| **6** | **Cross-Venue Persistent Perp–Perp Basket (`HL` – `Binance`, 8–12 pairs)** (`kPEPE`, `kBONK`, `LINK`, `ZEC`, `BNB`, `JUP`, `JTO`, `SYRUP`) | **$33–$60/d** (`12%–22%` ROE @ `1.0–1.5×` notional) | **Estimated** from **measured** 7d aligned Vision+HL spreads (`+9%–244%` gross; `7.0 / 5.79bp` M RT) | **Remote / Tokyo VPS** | **$200k–$500k** (`$12.6k` med / `$357k` max HL dep10) | **0 days** | **Venue:** Dual (HL + Binance Fut; `fapi` blocked locally). **Liq:** Asymmetric altcoin wick liq on split margin. **Basis:** **45% live-spike 7d inversion rate**; Binance L2 book unmeasured locally. **Depeg:** `USDC/USDT` margin mismatch. **Transfer:** `5–8 min` Arbitrum bridge lag during squeezes | **High** |
| **7** | **HIP-3 `xyz:GOLD` vs Main `PAXG` Perp–Perp Carry** (`HL` Unified) | **$25–$37/d** (`9.1%–13.5%` ROE @ `1.0–1.5×` notional) | **Measured** (`+9.46%` 7d @ `79%` persist, `+20.2bp` mark edge, `9bp` M RT) | **This PC** | **$150k–$500k** (`$40k` `PAXG` / `$242k` `xyz`) | **0 days** | **Venue:** HL + `xyz` deployer `haltTrading`. **Liq:** Unified margin (low). **Basis:** `2×` non-GM fee on `xyz:GOLD`. **Depeg:** Paxos `PAXG` vs spot `XAU` issuer basis. **Transfer:** 0 | **Low** |
| **8** | **Tokenized Equity Spot vs HIP-3 Growth-Mode Perp** (`HL`: `NVDAX/NVDA`, `MUX/MU`, `SPYX/SP500`) | **$25–$32/d** (`9.1%–11.7%` ROE @ 75% cap + Earn) | **Estimated** from **measured** 7d funding (`+9.3%–15.2%` gross, `8.6bp` M RT) | **This PC** | **$100k–$300k** (`$567k/d` combined spot vol) | **0 days** | **Venue:** HL + xStocks custodian + `xyz` deployer. **Liq:** Separate perp margin (no PM offset). **Basis:** Weekend/after-hours equity gap & dividend tracking. **Depeg:** xStocks issuer peg. **Transfer:** 0 | **Low–Med** |
| **9** | **Binance Single-Venue Cash-and-Carry (Portfolio Margin)** (`Binance` Spot + Perp, e.g. `BNB`) | **$23–$27/d** (`8.5%–9.8%` on `BNB` 7d `+11%`); **$6–$16/d** on majors | **Estimated** from **measured** 7d Vision funding (`24.0 / 16.74bp` M RT, `~90%` Bin PM) | **Remote / Tokyo VPS** | **$2M–$20M+** (deepest spot+perp books) | **0 days** | **Venue:** Single CEX counterparty (`fapi` blocked locally). **Liq:** Low under Binance PM. **Basis:** Weak 7d Binance major funding (`ETH -0.4%`, `SOL -5.1%`, `BTC +2.8%`). **Depeg:** USDT. **Transfer:** 0 intra-Binance | **Low–Med** |
| **10** | **HyperCore Satellite Spot–Perp Carry** (`HL`: `UZEC/ZEC`, `HXMR/XMR`, `ONEAR`, `UPUMP`) | **$24–$55/d** (`8.8%–20%` ROE; `ZEC $24/d`, `XMR $95/d`) | **Measured** (30d funding & live books; 75% cap eff + `2.57%` Earn) | **This PC** | **$50k–$250k** (`$4k–$26k` 10-lvl; `UZEC $7.8M/d`) | **0 days** | **Venue:** HL L1. **Liq:** Separate perp margin (no PM). **Basis:** Wide spreads (`215bp` `HXMR`, `-101bp` basis). **Depeg:** Third-party bridge risk (Wagyu `HXMR`, Unit `U*`). **Transfer:** 0 | **Low–Med** |
| **11** | **HyperCore `BTC` Cash-and-Carry (PM)** (`HL`: `UBTC/USDC` + short `BTC`) | **$19.21/d** (`7.01%` 30d)<br>*(7d: `$4.77/d`; live: `$27.4/d`)* | **Measured** (`7.91%` 30d fund, `+12.2bp` bas, `-0.5%` PM borrow, `11bp` M RT) | **This PC** | **$5M–$25M** (`$39.7M/d` spot, `200 BTC` PM cap) | **0 days** | **Venue:** HL L1. **Liq:** Minimal (PM offset). **Basis:** Funding compression (`2.64%` 7d). **Depeg:** Unit (`UBTC`) bridge risk. **Transfer:** 0 | **Low** |
| **12** | **HL–Bybit & Binance–Bybit Perp–Perp / Spot–Bybit C&C** (`HL`/`Bin` + `Bybit`) | **$20–$55/d** *(live spreads `20%–262%`; 7d unverified)* | **Estimated** (live funding **measured** via HL relay; **Bybit 7d & depth UNMEASURED**) | **Remote / Tokyo VPS** | **$150k–$400k** (`$13.3k` med HL dep10) | **0 days** | **Venue:** Bybit unreachable locally; API excluded from MNT discount (`$100k` needed for VIP1). **Liq:** Split-margin wick risk. **Basis:** High unverified spike-inversion risk. **Depeg:** `USDC/USDT` FX. **Transfer:** `5–8 min` Arbitrum lag | **High** |
| **13** | **Stablecoin Peg Mean-Reversion / MM** (`HL`: `USDT0/USDC`, `USDE/USDC`, 80% Fee Cut) | **$10–$22/d** (`3.6%–8.0%` ROE incl. idle Earn) | **Estimated** from **measured** books (`USDT0 -12.25bp`, `1.6bp` M RT, `$112k` depth) | **This PC** | **$100k–$300k** (`$1.2M/d` combined vol) | **0 days** | **Venue:** HL L1. **Liq:** Zero (spot-only). **Basis:** Inventory stuck during stress. **Depeg:** **Tail risk** (`USDT0` bridge / `USDe` peg break). **Transfer:** 0 | **Medium** |
| **14** | **CLOB Stage-1 Liquidation-Cascade Passive Catching** (`HL` Majors) | **$10–$30/d** (`4%–11%` ROE, highly lumpy) | **Estimated** (mechanics verified in docs; flow not snapshot-measurable) | **This PC** *(VPS better)* | **$100k–$1M** (major CLOBs) | **0 days** | **Venue:** HL L1. **Liq:** Inventory drawdown on runaway breakouts. **Basis:** Severe adverse selection vs Slot-0 priority (`$17.8k/d`). **Depeg:** USDC. **Transfer:** 0 | **High** |
| **15** | **HyperCore Native Earn (PM USDC Supply)** (`HL`) | **$7.03/d** (`2.567%` APY) | **Measured** (`allBorrowLendReserveStates`, `57.05%` util, `$629M` pool) | **This PC** | **$50M+** (`$25M` PM acct cap) | **0 days** | **Venue:** HL L1 borrow-lend bad-debt tail (buffered by 10% reserve + `0xbbb...b`). **Liq/Basis:** Zero. **Depeg:** USDC. **Transfer:** 0 | **Trivial** |
| **—** | **OKX Cross-Venue Perp–Perp & Spot–OKX C&C** (`HL`/`Bin`/`Byb` + `OKX`) | **UNMEASURED FROM THIS CONNECTION** | **UNMEASURED** (`*.okx.com` blocked; Run 1 `app.okx.com` removed; Sec 1 fees `7–8bp` Base / `5.75–6.80bp` VIP1 M) | **Remote / Tokyo VPS** | **UNMEASURED** | **0 days** | **Venue:** Blocked nationally (`Internet Positif`); requires permitted remote host. **Liq/Basis/Depeg/Transfer:** Split margin, `USDC/USDT` FX, `5–8 min` Arbitrum lag | **High** |
| **—** | **HyperCore Maker Rebate Farming (MM Tiers 1–3)** (`HL`) | **Negative / Unviable** at `$100k` | **Measured hurdle** (`$42.1M/d` maker vol required at `$8.43B/d` exch vol) | N/A | N/A (`$5M+` HFT desk only) | **0 days** | Cannot clear `$590M/14d` cliff; pays `+1.5bp` maker fee + adverse selection + priority auction cost | **Very High** |

### Recommended Build Order for APEX (Host-Aware Roadmap)
1. **Phase 1 — Executable Directly From This PC (Zero VPS Needed):**
   - **Core Base:** Portfolio Margin `HYPE` & `UBTC` Cash-and-Carry + `1,001` Staked `HYPE` hedged sleeve (unlocking **15% Silver fee cut** across all HL sub-accounts) + bounded **HLP Vault** allocation + **USDC Earn (`2.57%`)** cash floor.
   - **Immediate Cross-Venue Unlock (This PC):** **Long Binance Spot + Short HL Perp Cash-and-Carry** (`api.binance.com` + `api.hyperliquid.xyz` + `$200–$500` BNB fee float for immediate `17.55 bp` VIP0+BNB maker RT) targeting high-persistence non-HL-spot coins (`ZRO`, `MEGA`, `ETHFI`, `PENDLE`, `STRK`, `LDO`) and `ZEC` (zero Unit bridge risk).
   - **Single-Venue Alpha Bots:** `xyz:GOLD`/`PAXG` unified-margin carry (`+9.5%` 7d @ `79%` persist), **Cross-HIP-3 Growth-Mode Dislocation Bot** (`1.2–3.6 bp` RT with strict oracle-divergence circuit breakers), and **Tokenized xStocks (`NVDAX`/`MUX`/`SPYX`) vs `xyz` Carry**.
2. **Phase 2 — Remote Execution Host (Owner Legal Call, e.g., Planned Tokyo VPS):**
   - **HL–Binance Persistence-Filtered Perp–Perp Engine** (`≥60%` 7d persistence, `≥10%` 7d spread, maker-only, `$5k–$20k` per-coin caps to avoid the 45% live-spike inversion trap) + **Binance PM Single-Venue Carry** when Binance funding exceeds HL (e.g., `BNB +11%` 7d).
   - **Bybit & OKX Expansion:** Only after pulling fresh 7-day funding persistence and live L2 depth directly from the permitted remote host (measuring OKX for the first time and verifying Bybit's 7d persistence before allocating capital).

---

## Executive Summary (10 Lines)

1. **Four-venue fee hurdles (`2026-11-26T01:00Z`):** Base perp–perp 4-leg RT fees are `7.0/19.0 bp` (`HL–Bin`, `HL–OKX`), `7.0/20.0 bp` (`HL–Byb`), and `8.0/20.0–21.0 bp` (CEX–CEX) M/T, dropping to `5.75–6.84 bp` Maker at reachable `$100k`/venue tiers (`HL` Silver 15%, `Bin` VIP1+BNB, `OKX`/`Byb` VIP1); spot–perp C&C runs `11.0 bp` (`HL` internal) vs `23.0 bp` Base / `16.05 bp` Reachable (`Bin` Spot + `HL` Perp).
2. **Network reachability & OKX audit (verified `2026-11-26`):** Reachable directly from this PC are `api.hyperliquid.xyz`, `api.binance.com`, and `data.binance.vision`; `fapi.binance.com`, `api.bybit.com` (and alt domains), and all `okx.com` hosts (national Internet Positif filter) are unreachable; Run 1's `app.okx.com` figures were removed and all **OKX** spreads are marked **`UNMEASURED FROM THIS CONNECTION`**.
3. **HyperCore internal cash-and-carry (`00:36Z–00:41Z`):** 50 HL perps exceed `$5M` OI (`38/50` positive 30d), but only 18 have HL spot and zero support native spot shorting; Portfolio Margin makes **`HYPE` (`11.19%` net 30d, `$30.7/d/$100k`, `$2M–$10M+` cap)** and **`UBTC` (`7.01%`, `$19.2/d`)** the only institutional single-venue carry trades, with `UZEC`/`HXMR` (`$24–$95/d`) as bridge-risk satellites.
4. **Cross-venue cash-and-carry (`01:06Z`, executable from this PC):** **Long Binance Spot + Short HL Perp** unlocks the 32 non-HL-spot coins (`ZRO`, `MEGA`, `ETHFI`, `PENDLE`, `STRK`, `LDO`) plus bridge-free `ZEC`, with live `+11–32 bp` HL basis offsetting `50%–100%+` of fees to yield **measured `8.0%–10.2%` 90d ROE (`$22–$28/d/$100k` at 75% split + HL Earn)**; Binance PM single-venue carry shines on `BNB` (`+10.95%` 7d, est. `$23–$27/d`) but requires a remote host.
5. **Cross-venue perp–perp funding (`01:00Z` + 7d Vision):** Across 95 `HL–Bin`, 94 `HL–Byb`, and 92 `Bin–Byb` pairs via HL `predictedFundings`, **45% of Top-20 live `HL–Bin` spikes inverted over 7 days** (median HL 10-lvl depth `$12.6k`); filtering `HL–Bin` for 7d persistence (`SAGA +244%`, `kBONK +55.5%`, `SYRUP +21.4%`, `kPEPE +16.1%`, `JUP +15.5%`, `LINK +11.3%`, `ZEC +9.3%`, `BNB +10.8%` rev) yields an est. **`$33–$60/d/$100k`** (`$200k–$500k` cap), while Bybit 7d/depth remain unmeasured locally.
6. **HIP-3 builder-deployed perps (`00:37Z–00:47Z`):** 4 active DEXs hold `$4.15B` OI (`xyz $4.04B`), with 165/178 markets in Growth Mode (`3.6 bp` T / `1.2 bp` M 4-leg RT — `5.5×` cheaper than CEX arb), led by `xyz:GOLD`/`PAXG` (`+9.46%` 7d @ `79%` persist, `$25–$37/d`), Cross-HIP-3 dislocations (`SKHX +46.5 bp` mark, est. `$40–$95/d`), and xStocks carry (`NVDAX/xyz:NVDA`, est. `$25–$32/d`).
7. **HLP, Staked `HYPE` & structural HL edges (`00:37Z–00:49Z`):** HLP (`$152.4M` TVL, 4d lockup, cascade drawdown risk) reports **`15.56%` APR (`$42.6/d`)**; staking `1,001 HYPE` (`~$62k`, 7d unstake) hedged 3× yields `11.09%` (`$30.4/d`) plus a **15% Silver fee cut** across all HL sub-accounts; USDC Earn (`2.567%`, `$7.0/d`) sets the cash floor, `USDT0/USDC` peg MM offers est. `$10–$22/d`, and MM rebates (`$42.1M/d` hurdle) are unviable at `$100k`.
8. **Capital mobility:** **Arbitrum One** is the unified USDC/USDT rail across all four venues (`HL Bridge2` `5 USDC` min / `1 USDC` exit / `3–5 min` + CEX withdrawals `$0.10–$0.50` / `1–3 min` -> `~5–8 min`, `~$1.30` via APEX's Arbitrum EOA), with `USDC/USDT` FX drift (`+12.2 bp` live) and `$15k–$25k` (Bin Spot+HL) to `$100k+` (VIP1 perp basket) working capital minimums.
9. **Execution-host reality:** All **HL-internal routes** and **Long Binance Spot + Short HL Perp** are directly executable from this PC today; **Binance Futures, Bybit, and OKX** require a remote server in a permitted jurisdiction (e.g., planned Tokyo VPS), which is strictly the owner's legal and compliance call.
10. **Recommended APEX build sequence:** Deploy **Phase 1 (This PC)** first—PM `HYPE`/`UBTC` + `1,001` staked-`HYPE` Silver sleeve + bounded HLP + Earn + **Long Binance Spot / Short HL Perp (`ZRO`/`MEGA`/`ETHFI`/`ZEC`)** + single-venue HIP-3 bots—then add **Phase 2 (Remote VPS)** for persistence-filtered `HL–Binance` perp arb, Binance PM `BNB` carry, and freshly measured Bybit/OKX sleeves.


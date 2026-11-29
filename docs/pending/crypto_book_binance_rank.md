# Pre-Registration & Math Spec: `crypto_book` Binance-Funding Re-Rank (Section 14C §B)

**Status:** DRAFT pre-registration specification (Wave 24-B, Section 14C §B — Re-Rank `crypto_book` on Binance Funding). **NOT** merged into `docs/HL_EDGE.md`; authoritative firm trial count (`apex/trials.py:REGISTRY_TRIALS = 320`) is unchanged until the code owner merges this registration and increments the registry. Zero live order paths (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).

- **Source strategy:** `docs/APEX_MASTER_STRATEGY.md` Section 14C §B (`crypto_book`, push-further lever 6: **Re-route** funding rank signal to Binance where the carry signal lives) & `docs/GROUND_TRUTH.md` §0, §1.1–§1.2, §2, §5, §6.
- **Implementation target:** [`apex/crypto_book_binance_rerank.py`](../../apex/crypto_book_binance_rerank.py) (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `SCHEMA = "apex.crypto_book_binance_rerank.v1"`).
- **Verification suite:** [`tests/test_existing_books_stance_upgrades.py`](../../tests/test_existing_books_stance_upgrades.py).
- **DSR discipline (`GROUND_TRUTH.md` §5):** Imports `REGISTRY_TRIALS` directly from `apex.trials` (never hardcoded) with cross-trial Sharpe SD `FIRM_SR_SD = 0.91`.

> Written prior to computing any A/B return on `data/funding`. Every rule constant below is fixed here and mirrored in `apex/crypto_book_binance_rerank.py`.

---

## 1. Mechanism & Prior Evidence

- **Prior knowledge (`docs/HL_EDGE.md` Clusters 42–45):**
  - `apex/live/crypto_book.py` currently runs `xs_carry` on Hyperliquid's 30-coin universe ranked on **Hyperliquid native funding**, where `native_carry` (Cluster 42) scored only **Sharpe 0.07**.
  - On Binance funding, `binance_carry` (Clusters 42–45) scored **Sharpe 1.34** over 2024–2026 (`0.69` one-day-late live form, `2.62` untouched Apr–Sep 2026), because crowded retail/institutional perp leverage concentrates on Binance USD-M, making Binance funding the cleaner cross-sectional crowding signal even when trades execute on Hyperliquid.
- **What this study tests:** An exact, apples-to-apples A/B comparison on the **identical overlapping 30-coin Hyperliquid/Binance universe** (`data/funding/hyperliquid_<COIN>.parquet` vs `data/funding/binance_<COIN>USDT*.parquet`) with **both portfolios executed on Hyperliquid prices, Hyperliquid hourly funding, and Hyperliquid taker + slippage costs**, differing **only** in whether the causal 7-day cross-sectional carry rank uses:
  - **Book A (`hl_funding_rank`):** Hyperliquid trailing 7-day funding sum.
  - **Book B (`binance_funding_rank_sameday`):** Binance trailing 7-day funding sum (same-day close availability).
  - **Book B-Late (`binance_funding_rank_1d_late`):** Binance trailing 7-day funding sum delayed by 1 UTC day (reflecting `GROUND_TRUTH.md` §6.1 / Cluster 45 home-PC archive arrival latency).

---

## 2. Exact Mathematical Specification (Fixed Before Run)

### 2.1 Timestamps & Funding Alignment (`GROUND_TRUTH.md` §2)
- Daily UTC bar index $d$ labelled by `00:00 UTC` open, closing at `d + 1 day 00:00 UTC`.
- Execution prices: Hyperliquid daily closes $C_{i,d}$ (`data/hl/d1/<COIN>.parquet`, fallback `data/archive/perp_<COIN>_1h.parquet` 23:00 UTC close). A bar with non-positive, missing, or non-finite close is dropped (fail-closed; never forward-filled across delistings such as `TON` on `2026-06-15`).
- **Hyperliquid hourly funding:** Each settlement timestamp $T$ is rounded to the nearest UTC hour $T_h$ and assigned to the UTC day ending at $T_h$: $d(T) = \lfloor T_h - 1\text{h} \rfloor_{\text{day}}$. The daily HL funding sum $F^{\text{HL}}_{i,d}$ sums all hourly settlements attributed to day $d$ (known at day $d$'s close `d + 1 day 00:00 UTC`).
- **Binance funding:** Each settlement timestamp $T$ (8h `00/08/16 UTC`, 4h, or 1h when shortened) is rounded to the nearest UTC hour $T_h$ and assigned to $d(T) = \lfloor T_h \rfloor_{\text{day}}$. Because all settlements on day $d$ occur at or before `23:00 UTC` of day $d$, the daily sum $F^{\text{BN}}_{i,d}$ is strictly known before day $d$'s close `d + 1 day 00:00 UTC`.
- **Funding sign convention (`GROUND_TRUTH.md` §1.1):** Long pays $w_{i,d} \cdot F^{\text{HL}}_{i,d+1}$ when $F^{\text{HL}}_{i,d+1} > 0$; short receives. A position decided at day $d$'s close earns day $d+1$'s price return and pays/receives day $d+1$'s HL funding settlements strictly over $(d + 1\text{d}, d + 2\text{d}]$.

### 2.2 Exact Causal Signal (Decided at Close of Day $d$)
For each coin $i$ and ranking source $S \in \{\text{HL}, \text{BN}\}$:
- **Trailing 7-day funding signal:**
  $$s^{(S)}_{i,d} = \sum_{k=d-6}^{d} F^{(S)}_{i,k}, \qquad \text{requiring } \ge 5 \text{ finite daily funding observations in } [d-6, d].$$
- **Delayed signal (1-day-late stress / live PC latency):** uses $s^{(S)}_{i,d-1}$ at decision close $d$.
- **Causal trailing daily volatility:** sample standard deviation $\sigma_{i,d}$ (`ddof=1`) of simple daily close-to-close returns $r_{i,k} = C_{i,k}/C_{i,k-1} - 1$ over $[d-29, d]$, requiring $\ge 15$ finite returns and $\sigma_{i,d} > 0$.
- **Fair A/B eligibility filter (`require_both_sources = True`):** On rebalance day $d$, a coin is eligible ONLY if it has valid finite $C_{i,d}$, valid $\sigma_{i,d} > 0$, AND valid $s^{(\text{HL})}_{i,d}$ AND valid $s^{(\text{BN})}_{i,d}$ (when comparing A vs B). Minimum eligible cross-section `MIN_ELIGIBLE_COINS = 6`; otherwise target weights are all zero (fail-closed).

### 2.3 Cross-Sectional Ranker & Constrained Carry Portfolio Constructor (`Decimal`)
- **Rebalance schedule:** Weekly on Mondays (`dayofweek == 0`, matching `apex/edges.py:xs_carry`). Weights decided at Monday close $d$ hold through the next Monday close; if a held coin disappears/delists on day $t$, its position exits at the last valid close paying exit cost.
- **Cross-sectional selection:** Sort eligible coins deterministically by `(-signal, coin)` (descending funding, ties broken alphabetically). Select `k = max(1, n // 3)`:
  - **Short leg (crowded high funding):** top `k` coins (highest $s^{(S)}_{i,d}$), raw weight $u_i = -1 / \sigma_{i,d}$.
  - **Long leg (low/negative funding):** bottom `k` coins (lowest $s^{(S)}_{i,d}$), raw weight $u_i = +1 / \sigma_{i,d}$.
  - Normalize long leg to sum to $+0.5 \cdot G_{\text{target}}$ and short leg to sum to $-0.5 \cdot G_{\text{target}}$ with `TARGET_GROSS = 1.0` (exact initial dollar-neutral book).
- **Strict Portfolio & Carry Risk Caps (Exact `decimal.Decimal`, enforced iteratively until convergence):**
  1. **Per-coin absolute cap:** $|w_i| \le w_{\max}$ (`MAX_COIN_WEIGHT = 0.20`).
  2. **Strict dollar-net cap:** $\left|\sum_i w_i\right| \le \text{MAX\_DOLLAR\_NET} = 0.05$ (excess side scaled proportionally toward neutrality).
  3. **Strict alt-net cap:** Excluding majors $\mathcal{M} = \{\text{BTC}, \text{ETH}\}$, $\left|\sum_{i \notin \mathcal{M}} w_i\right| \le \text{MAX\_ALT\_NET} = 0.05$ (excess alt leg scaled down so alt-beta cannot leak into a dollar-neutral carry book).
  4. **Gross cap:** $\sum_i |w_i| \le \text{MAX\_GROSS} = 2.00$.

### 2.4 Realistic Hyperliquid Cost, Funding & Equity Accounting (`Decimal`)
For each day $t = d + 1$ with held weights $w_{i,d}$ (from prior decision close $d$):
- **Turnover:** $\tau_{i,t} = |w_{i,d} - w_{i,d-1}|$, book one-way turnover $\tau_t = \sum_i \tau_{i,t}$.
- **Per-coin HL execution cost (`GROUND_TRUTH.md` §1.1):**
  - Taker fee: `4.5 bp` per side.
  - Slippage: `2.0 bp` for top-10 liquid majors (`BTC, ETH, SOL, XRP, DOGE, BNB, AVAX, LINK, ADA, SUI`), `6.0 bp` for all other coins (`6.5 bp` / `10.5 bp` per unit of one-way turnover).
  - Double-cost stress multiplies total execution cost by `2.0`.
- **Daily net return:**
  $$R_t = \sum_i w_{i,d} \cdot r_{i,t} - \sum_i w_{i,d} \cdot F^{\text{HL}}_{i,t} - \sum_i \tau_{i,t} \cdot \frac{\text{cost\_bp}_i}{10{,}000}.$$
- **Metrics reported:** Honest annualized Sharpe (`sqrt(365)`), CAGR, MaxDD, Annualized Turnover ($\bar{\tau} \times 365$), Average Gross / Max $|$Dollar-Net$|$ / Max $|$Alt-Net$|$, Student $t$-statistic, PSR, and DSR (`REGISTRY_TRIALS = 320`, `FIRM_SR_SD = 0.91`), plus `1-day-late` and `2x-cost` stresses and paired `Binance - HL` spread statistics.

---

## 3. Causality Proof & Pass Bar

- **Causality (`prefix_sha256`):** Mutating/shuffling all prices, HL funding, and Binance funding strictly after a cutoff date `cut_date` MUST produce an identical SHA-256 digest of all weights and decisions for $d \le \text{cut\_date}$ (`hmac.compare_digest`), while changing the full-sample digest.
- **Pass bar for recommending `crypto_book` re-rank switch (forward paper phase, owner approval required before any live/Lane B edit):**
  1. `Binance-ranked` net Sharpe > `HL-ranked` net Sharpe on the overlapping universe.
  2. `Binance-ranked` net Sharpe $\ge 0.75$, positive at `1-day-late` and `2x-cost`, and MaxDD $< 25\%$.
  3. Causality `prefix_sha256` proof passes with zero discrepancies.
- **Proposed trials upon owner merge:** `1` trial (authoritative `REGISTRY_TRIALS = 320` remains unchanged in this Lane A draft).

---

## 4. Results

### Real Local Data A/B Benchmark (`2026-11-29`, `python apex/crypto_book_binance_rerank.py --run-local-data`)

- **Universe:** All **30** overlapping Hyperliquid / Binance coins in `data/funding/` (`AAVE, ADA, APT, ARB, ATOM, AVAX, BCH, BNB, BTC, DOGE, DOT, ENA, ETH, FIL, HYPE, INJ, LINK, LTC, NEAR, ONDO, OP, SEI, SOL, SUI, TIA, TON, TRX, UNI, WIF, XRP`), executed on Hyperliquid daily closes (`data/hl/d1/`) with actual Hyperliquid hourly-summed funding (`100.0%` funding coverage) and Hyperliquid taker (`4.5 bp`) + tiered slippage (`2.0 bp` top-10 / `6.0 bp` others).
- **Panel span:** `2023-12-31 .. 2026-09-30` (`1,005` panel days; `984` scored active days).
- **Causality (`prefix_sha256`, cut `2025-05-16`):** `binance=True`, `hl=True` (bit-for-bit prefix invariance under future perturbation).
- **Deterministic digest:** `snapshot_sha256 = e90b10786ef4604589891972cbc2d020901dfb8c296dba1d9c2fe8fe3d052ac2`.

| Book | Sharpe | CAGR | MaxDD | Turnover/yr | t-stat | PSR | DSR (`N=320`) | FundCov |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `hl_funding_rank` *(current `crypto_book`)* | `-0.505` | `-8.31%` | `26.71%` | `40.37` | `-0.83` | `0.206` | `0.000` | `100.0%` |
| **`binance_funding_rank_sameday`** | **`+1.085`** | **`+14.66%`** | **`11.31%`** | `41.39` | **`+1.79`** | **`0.964`** | `0.005` | `100.0%` |
| `binance_funding_rank_1d_late` *(PC latency)* | `+0.486` | `+5.85%` | `20.86%` | `40.01` | `+0.80` | `0.789` | `0.000` | `100.0%` |
| `hl_funding_rank_1d_late` | `-0.295` | `-5.43%` | `30.02%` | `39.50` | `-0.48` | `0.316` | `0.000` | `100.0%` |
| `binance_funding_rank_2x_cost` *(double cost)* | `+0.805` | `+10.44%` | `11.59%` | `41.39` | `+1.33` | `0.909` | `0.001` | `100.0%` |
| `hl_funding_rank_2x_cost` | `-0.748` | `-11.56%` | `30.64%` | `40.37` | `-1.23` | `0.115` | `0.000` | `100.0%` |

- **Paired A/B Delta (`Binance Same-Day minus HL`):**
  - Sharpe delta: **`+1.590`** (`-0.505` → `+1.085`)
  - CAGR delta: **`+22.97%`** (`-8.31%` → `+14.66%`)
  - MaxDD delta: **`-15.40%`** (`26.71%` → `11.31%`)
  - Paired spread: **`+2,214.1 bp/yr`** (**Sharpe `+1.653`**, **`t = +2.72`**)
- **Honest DSR & Verdict:**
  - Firm-wide `DSR(REGISTRY_TRIALS = 320, FIRM_SR_SD = 0.91) = 0.005` (because `E[max SR_ann] = 2.65` at 320 trials — reported candidly alongside `PSR = 0.964`).
  - **Verdict:** `PASS_RECOMMEND_FORWARD_SWITCH` — Binance funding decisively outperforms HL funding on the identical 30-coin Hyperliquid execution panel, survives both `1-day-late` (`+0.486`) and `2x-cost` (`+0.805`) stresses, and halves MaxDD. Switching `apex/live/crypto_book.py` remains a separate Lane B PR requiring explicit owner approval.

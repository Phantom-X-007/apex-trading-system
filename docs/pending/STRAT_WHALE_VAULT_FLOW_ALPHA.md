# DRAFT Pre-Registration: `whale_vault_flow_alpha` — Strictly Causal On-Chain Whale / Smart-Money Hyperliquid Vault Flow Alpha & Leveraged Liquidation-Cluster Magnet Engine

**Status:** DRAFT pre-registration ONLY (Frontier Edge #7). Written in `docs/pending/` per `docs/GROUND_TRUTH.md` §5 BEFORE any execution on real Hyperliquid wallet/vault tape. **NOT merged into `docs/HL_EDGE.md`; `apex/trials.py` (`REGISTRY_TRIALS = 320`) unchanged; ZERO live file reads of `data/hl/`; ZERO network/signing/live capital authorized.**

---

## 1. Pre-Registration Hypothesis & Economic Mechanism

### 1.1 Core Hypothesis
Public on-chain Hyperliquid wallet and vault fill histories (`data/hl/wallet_fills`, `data/hl/vaults.jsonl`) contain persistent, orthogonal directional information **only after stripping survivorship bias, future top-wallet selection bias, and high-frequency market-maker / HLP wash-churn wallets**. Specifically, we test the joint hypothesis that a strictly causal flow-intelligence engine combining:

1. **Survivor-Bias-Free Causal Wallet Skill Scoring (`score_wallets_causal`):** Ranks wallets strictly on *closed past trades* with `exit_ts <= t` (and `avail_ts <= t`), combining expanding trade-level EWMA Sharpe, capped profit factor, and empirical-Bayes trade-count shrinkage while rejecting high-frequency market-maker / HLP wash-churn wallets via holding-period and churn-rate filters;
2. **Smart-Money Conviction vs. Retail Funding Divergence (`generate_whale_flow_weights_causal`):** Aggregates exponentially time-decayed, skill-weighted, wallet-scale-normalized directional flow across Top-Decile Smart-Money wallets (respecting ingestion latency `avail_ts <= t`), and **amplifies conviction** when Smart-Money accumulates **against** crowded retail funding (buying into deeply negative funding or selling into euphorically positive funding) while **dampening** late-cycle chasing into already-crowded funding; and
3. **Leveraged Liquidation-Cluster Magnet Map (`compute_liquidation_clusters`):** Estimates long and short leveraged liquidation USD clusters across `(5x, 10x, 20x, 50x)` cross/isolated approximations strictly below and above current mark price, producing gravity-weighted `net_magnet_pull`, nearest cluster distances, long/short liquidation imbalance ratios, and stop-hunt exhaustion bands (usable both as a bounded strategy overlay and directly inside APEX Terminal charts);

delivers positive risk-adjusted, dollar-neutral net returns orthogonal to existing carry, trend, and liquidation-cascade sleeves after realistic Hyperliquid perp taker fees (`4.5 bp`), spread/slippage, and hourly funding settlement, while passing 1-bar/1-day delay stress, 2x cost stress, bit-for-bit lookahead invariance, and shuffled-label null controls.

### 1.2 Why Naive Wallet Copy-Trading Fails (and How This Design Fixes It)
Prior APEX research (`apex/hl_wallets.py`, cluster 39; `apex/hl_data.py`; `docs/GROUND_TRUTH.md` §6.1) highlights three fatal flaws in naive on-chain copy-trading:
- **Leaderboard Survivorship & Future-Selection Bias:** Sampling addresses from *today's* leaderboard (`hl_data.wallet_sample`) leaks future survival into historical backtests. Here, wallet eligibility and Top-Decile membership at bar `t` depend **exclusively** on closed trades with `exit_ts <= t` and `avail_ts <= t`. Wallets with only future trades are completely invisible.
- **Market-Maker / HLP Wash-Churn Contamination:** High-frequency market makers, arbitrage bots, and the HLP vault generate high trade-level Sharpes by capturing bid-ask spread across hundreds of tiny sub-minute round-trips per day. Copying their inventory 1 hour late incurs catastrophic adverse selection (they earn spread while absorbing toxic flow). Enforcing `median_hold_h >= 2.0h` and `trades_per_day <= 40.0` (plus explicit HLP/MM tag rejection) cleanly removes non-directional churn wallets.
- **Crowded Consensus Exit-Liquidity Traps:** When Smart-Money buys into *already euphoric* retail funding (`f >> 0`), upside is compressed and the risk of becoming exit liquidity is elevated. Conversely, when Smart-Money accumulates quietly while retail shorts pay deeply negative funding (`f << 0`), the strategy earns **both** informed directional drift **and** positive hourly carry.

### 1.3 Counterparty & Capacity
- **Counterparty:** Crowded retail perp speculators paying extreme directional funding and clustered leveraged traders whose liquidation bands sit near current mark price.
- **Capacity & Orthogonality:** Cross-sectional dollar-neutral allocation across liquid Hyperliquid perps, strictly bounded to mainnet pilot risk limits (`max_coin = 0.05`, `max_gross = 2.0` per `docs/GROUND_TRUTH.md` §4). Because the primary alpha driver is causal wallet/vault fill attribution rather than price momentum or funding alone, it targets low correlation to APEX's core carry and technical trend sleeves.

---

## 2. Mathematical Specification

### 2.1 Clock Domains, Ingestion Latency, Units & Sign Conventions (`docs/GROUND_TRUTH.md` §1.1, §2, §6.1)
- **Clock:** Naive UTC timestamps throughout. Market panels are indexed by bar open `t` (default hourly bars `1h`; bar `t` closes at `t + 1h`).
- **Two Separate Event Clocks (never mixed):**
  - `ts` (exchange fill timestamp, UTC) / `exit_ts` (trade close timestamp, UTC).
  - `avail_ts` (local ingestion / availability timestamp, UTC). At bar `t`, a fill or closed trade is visible **if and only if** both `ts <= t` and `effective_avail_ts <= t`, where:
    $$\text{effective\_avail\_ts} = \begin{cases}
      \max(\text{ts},\; \text{avail\_ts}) & \text{if } \text{avail\_ts} \text{ is supplied} \\
      \text{ts} + \Delta_{\text{lag}} & \text{otherwise (default } \Delta_{\text{lag}} = 1.0\text{ hour)}.
    \end{cases}$$
- **Replay Hygiene:** Duplicate fill IDs (`tid` / `fill_id`) from reconnect replays (`~3.7%` on Hyperliquid tape per `docs/GROUND_TRUTH.md` §3) are dropped strictly causally in arrival order.
- **Funding Sign Convention (`docs/GROUND_TRUTH.md` §1.1):** Hourly Hyperliquid funding rate $f_{c,t}$ (dimensionless decimal per hour; resting floor `1.25e-5 / h` = `10.95 %/yr`, venue cap `±4 %/h`). **Positive $f_{c,t}$ means longs pay $f_{c,t} \times \text{notional}$ and shorts receive.**
- **Input Schemas (aligned with `data/hl/wallet_fills` and `vaults.jsonl`):**
  - `wallet_fills_df`: `wallet` (or `address`), `coin`, `ts` (or `time` in epoch ms), `side` (`"B"`/`"buy"`/`+1` vs `"A"`/`"sell"`/`-1`), `sz` (base units), `px` (execution price `> 0`), plus optional `avail_ts`, `closed_pnl`, `fee_usd`, `tid`, `is_mm_or_hlp`.
  - `wallet_trades_df` (closed-trade view, direct or causally reconstructed via FIFO / average-cost position tracking): `wallet`, `coin`, `entry_ts`, `exit_ts`, `pnl_usd`, `notional_usd`, optional `return_pct`, `hold_h`, `avail_ts`, `is_mm_or_hlp`.

### 2.2 Pillar 1 — Survivor-Bias-Free Causal Wallet Skill Scoring (`score_wallets_causal`)
Given closed-trade history $\mathcal{T}$ and evaluation timestamp $t_{\text{as\_of}}$:

1. **Strict Causal Filtration:** Retain exclusively closed trades satisfying:
   $$\text{exit\_ts}_k \le t_{\text{as\_of}}, \qquad \text{effective\_avail\_ts}_k \le t_{\text{as\_of}}, \qquad \text{entry\_ts}_k \le \text{exit\_ts}_k.$$
   Any trade closing after $t_{\text{as\_of}}$ (or arriving after $t_{\text{as\_of}}$) is discarded before grouping.

2. **Causal Holding-Period & Churn-Rate Rejection (HFT / MM / HLP Filter):**
   For each wallet $w$ with $n_w$ chronologically ordered closed trades $k = 1, \dots, n_w$ and trade returns $r_k = \text{pnl}_k / \text{notional}_k$ (or explicit `return_pct`):
   - Median holding time in hours: $h^{\text{med}}_w = \operatorname{median}_k(\text{hold\_h}_k)$.
   - Active trading span in days:
     $$D_w = \max\!\left(\frac{\max_k \text{exit\_ts}_k - \min_k \text{entry\_ts}_k}{86400\text{ s}},\; \frac{\max_k \text{exit\_ts}_k - \min_k \text{exit\_ts}_k}{86400\text{ s}},\; \frac{1}{24}\right).$$
   - Churn rate: $\text{tpd}_w = n_w / D_w$ trades/day.
   - **HFT/MM/HLP Flag (`is_hft_or_mm`):** True if $h^{\text{med}}_w < h_{\min}$ (default `2.0 h`), OR $\text{tpd}_w > \text{tpd}_{\max}$ (default `40.0` trades/day), OR wallet is explicitly tagged HLP/MM (including known HLP vault address `0xdfc24b077bc1425ad1dea75bcb6f8158e10df303`).
   - **Eligibility Hurdle (`eligible`):** True iff $n_w \ge n_{\min}$ (default `10`) AND `not is_hft_or_mm`.

3. **Expanding Trade-Level EWMA Sharpe & Profit Factor:**
   With decay halflife $H_{\text{tr}} = 15$ trades ($\lambda = 2^{-1 / H_{\text{tr}}}$), assign normalized recency weights $\tilde{\omega}_k = \lambda^{n_w - k} / \sum_{j=1}^{n_w} \lambda^{n_w - j}$:
   $$\hat{\mu}_w = \sum_{k=1}^{n_w} \tilde{\omega}_k r_k, \qquad \hat{\sigma}^2_w = \frac{\sum_{k=1}^{n_w} \tilde{\omega}_k (r_k - \hat{\mu}_w)^2}{\max\!\left(1 - \sum_{k=1}^{n_w} \tilde{\omega}_k^2,\; 10^{-6}\right)}, \qquad \text{SR}^{\text{ewma}}_w = \frac{\hat{\mu}_w}{\sqrt{\hat{\sigma}^2_w} + 10^{-4}}.$$
   Per-trade Sharpe is invariant to trading frequency, preventing high-turnover accounts from inflating $\sqrt{N}$ annualized metrics.
   $$\text{PF}_w = \operatorname{clip}\!\left(\frac{\sum_{k: r_k > 0} r_k}{\sum_{k: r_k < 0} (-r_k)},\; 0.0,\; 10.0\right)$$
   (set to `10.0` if gross wins $> 0$ and gross losses $= 0$, `0.0` if gross wins $= 0$; strictly finite and JSON-safe).

4. **Empirical-Bayes Shrinkage Skill Score & Causal Top-Decile Mask:**
   $$\rho_w = \frac{n_w}{n_w + k_{\text{shrink}}} \quad (k_{\text{shrink}} = 10),$$
   $$S_w = \begin{cases}
     \rho_w \cdot \left(0.65 \cdot \operatorname{clip}(\text{SR}^{\text{ewma}}_w, -5.0, 5.0) + 0.35 \cdot \ln\max(\text{PF}_w, 10^{-3})\right) & \text{if } \text{eligible}_w \\
     0.0 & \text{otherwise.}
   \end{cases}$$
   Among eligible wallets sorted descending by $(S_w, \text{wallet\_id})$, the top $K = \max(1, \lceil 0.10 \cdot N_{\text{eligible}} \rceil)$ wallets that also satisfy $S_w > S_{\min}$ (default `0.0`) receive `top_decile = True`.

### 2.3 Pillar 2 — Smart-Money Conviction vs. Retail Crowded Funding Divergence
At each bar `t`:

1. **Causal Smart-Money Directional Flow (`F_smart`):**
   Let $\mathcal{W}^*_t$ be the causal Top-Decile Smart-Money cohort scored strictly on closed trades `<= t`. Over the rolling flow window $(t - W_{\text{flow}}, t]$ (default $W_{\text{flow}} = 24\text{ h}$, exponential halflife $H_{\text{flow}} = 12\text{ h}$), normalize each wallet's signed USD flow by its strictly causal median closed-trade notional $\text{scale}_{w,t} = \max(\operatorname{median}(\text{notional}_{w, \le t}), \$1{,}000)$ and clip to $[-c_{\text{flow}}, +c_{\text{flow}}]$ (`c_flow = 3.0`):
   $$u^{\text{flow}}_{w,c,t} = \operatorname{clip}\!\left(\frac{\sum_{e \in \mathcal{E}_{w,c,t}} 2^{-(t - t_e)/H_{\text{flow}}} \cdot \text{signed\_usd}_e}{\text{scale}_{w,t}},\; -3.0,\; +3.0\right).$$
   Blend with normalized open-inventory tilt $u^{\text{inv}}_{w,c,t} = \operatorname{clip}(\text{pos\_usd}_{w,c,t} / \text{scale}_{w,t}, -3.0, 3.0)$ via $\alpha_{\text{inv}} = 0.20$:
   $$F^{\text{smart}}_{c,t} = \frac{\sum_{w \in \mathcal{W}^*_t} S_{w,t} \cdot \left((1 - \alpha_{\text{inv}}) u^{\text{flow}}_{w,c,t} + \alpha_{\text{inv}} u^{\text{inv}}_{w,c,t}\right)}{\sum_{w \in \mathcal{W}^*_t} S_{w,t} + 10^{-12}}.$$

2. **Causal Retail Funding Crowding & Divergence Amplifier:**
   Using strictly lagged trailing funding moments $[t - W_f, \dots, t - 1]$ ($W_f = 168\text{ h}$, $\epsilon_f = 2.5 \times 10^{-5} = 2 \times \text{HL\_FUNDING\_FLOOR\_1H}$):
   $$z^{\text{fund}}_{c,t} = \frac{f_{c,t} - \mu(f_{c, t-W_f..t-1})}{\sigma(f_{c, t-W_f..t-1}) + \epsilon_f}, \qquad C^{\text{fund}}_{c,t} = \operatorname{clip}\!\left(0.5 \tanh\!\left(\frac{z^{\text{fund}}_{c,t}}{2.0}\right) + 0.5 \tanh\!\left(\frac{f_{c,t}}{f_{\text{scale}}}\right),\; -1,\; +1\right)$$
   with $f_{\text{scale}} = 5.0 \times 10^{-5}/\text{h}$.
   Define signed divergence alignment $D_{c,t} = -\operatorname{sign}(F^{\text{smart}}_{c,t}) \cdot C^{\text{fund}}_{c,t} \in [-1, +1]$:
   - **Smart-Money vs. Retail Divergence ($D_{c,t} > 0$):** Smart-Money buys into deeply negative retail funding ($F > 0, C < 0$) or sells into euphorically positive retail funding ($F < 0, C > 0$) $\implies$ conviction is **amplified**:
     $$M^{\text{div}}_{c,t} = 1.0 + \beta_{\text{div}} \cdot D_{c,t} \qquad (\beta_{\text{div}} = 0.75,\; \text{up to } 1.75\times).$$
   - **Crowded Consensus Agreement ($D_{c,t} < 0$):** Smart-Money chases already-euphoric retail funding $\implies$ conviction is **dampened**:
     $$M^{\text{div}}_{c,t} = \max\!\left(m_{\text{floor}},\; 1.0 + \gamma_{\text{crowd}} \cdot D_{c,t}\right) \qquad (\gamma_{\text{crowd}} = 0.40,\; m_{\text{floor}} = 0.50).$$

3. **Liquidation-Cluster Magnet Overlay:**
   When `magnet_overlay_weight` $w_{\text{mag}} > 0$ (default `0.15`) and coin $c$ has active Smart-Money flow ($|F^{\text{smart}}_{c,t}| > 0$), apply the causal gravity-weighted magnet pull $\text{pull}_{c,t} \in [-1, +1]$:
   $$\text{conviction}_{c,t} = F^{\text{smart}}_{c,t} \cdot M^{\text{div}}_{c,t} + w_{\text{mag}} \cdot \text{pull}_{c,t}.$$

### 2.4 Pillar 3 — Leveraged Liquidation-Cluster Magnet Map (`compute_liquidation_clusters`)
Given causal open whale positions (entry price $P_0 > 0$, signed size/notional, optional explicit leverage) and current mark price $P_{\text{mark}} > 0$, across leverage tiers $L \in (5\times, 10\times, 20\times, 50\times)$:

1. **Hyperliquid Isolated & Cross-Margin Tier Approximation:**
   Maintenance margin rate $\text{mmr}(L) = \min(0.5 / L,\; 0.025)$, isolated offset $\delta(L) = 1/L - \text{mmr}(L)$:
   - $50\times \to \delta = 1.0\%$, $20\times \to 2.5\%$, $10\times \to 7.5\%$, $5\times \to 17.5\%$.
   - Cross-margin buffer mode (`margin_mode="cross"`): $\delta_{\text{eff}}(L) = \min(0.95,\; \delta(L)(1 + \kappa_{\text{cross}}))$ (default $\kappa_{\text{cross}} = 0.25$).
   - Estimated tier liquidation price:
     $$P^{\text{long}}_{\text{liq}}(P_0, L) = P_0 \left(1 - \delta_{\text{eff}}(L)\right), \qquad P^{\text{short}}_{\text{liq}}(P_0, L) = P_0 \left(1 + \delta_{\text{eff}}(L)\right).$$

2. **Strict Mark-Side Survival Invariant:**
   An open long position still alive at $P_{\text{mark}}$ cannot occupy an already-breached isolated tier $P^{\text{long}}_{\text{liq}} \ge P_{\text{mark}}$; only strictly surviving tiers ($0 < P^{\text{long}}_{\text{liq}} < P_{\text{mark}}$ for longs; $P^{\text{short}}_{\text{liq}} > P_{\text{mark}}$ for shorts) receive renormalized position USD weight. Therefore **all long liquidation clusters lie strictly below $P_{\text{mark}}$ and all short liquidation clusters lie strictly above $P_{\text{mark}}$**.

3. **Mark-Relative Percentage Binning & Terminal Chart Metrics (`bin_pct = 0.01`):**
   - Long bin $k \ge 0$: $[P_{\text{mark}}(1 - (k+1)\Delta),\; P_{\text{mark}}(1 - k\Delta))$, midpoint $P_{\text{mid}} < P_{\text{mark}}$, distance $(k + 0.5)\Delta \cdot 10^4\text{ bp}$ below mark.
   - Short bin $k \ge 0$: $(P_{\text{mark}}(1 + k\Delta),\; P_{\text{mark}}(1 + (k+1)\Delta)]$, midpoint $P_{\text{mid}} > P_{\text{mark}}$, distance $(k + 0.5)\Delta \cdot 10^4\text{ bp}$ above mark.
   - Gravity score per bin (scale $d_0 = 5\%$): $g_b = \text{USD}_b / \left(1 + (d_b / d_0)^2\right)$.
   - **Outputs (100% JSON-safe for APEX Terminal widgets):**
     - `long_clusters`, `short_clusters`, `top_magnets`, `top_long_magnet`, `top_short_magnet`
     - `nearest_long_cluster_bp`, `nearest_short_cluster_bp`, `nearest_cluster_distance_bp`
     - `liq_imbalance_ratio` $= (\text{USD}_{\text{short}} - \text{USD}_{\text{long}}) / (\text{USD}_{\text{short}} + \text{USD}_{\text{long}}) \in [-1, +1]$
     - `net_magnet_pull` $= (G_{\text{short}} - G_{\text{long}}) / (G_{\text{short}} + G_{\text{long}}) \in [-1, +1]$
     - `stop_hunt_exhaustion_bands`: outer edges (`price_low` of top long magnet, `price_high` of top short magnet) marking exhaustion zones immediately beyond dense forced-stop pools.

### 2.5 Dollar-Neutral Bounded Portfolio Construction (`docs/GROUND_TRUTH.md` §4)
At each bar `t` across alive coins ($P_{c,t} > 0$):
1. Causal inverse-volatility budget: $b_{c,t} = \min\!\left(\text{max\_coin},\; \dfrac{\sigma_{\text{coin\_target}}}{\max(\sigma^{\text{1h}}_{c,t}, 10^{-4})\sqrt{8760}}\right)$ with $\sigma_{\text{coin\_target}} = 0.025$.
2. Smooth bounded conviction mapping: $r_{c,t} = \tanh(0.5 \cdot \text{conviction}_{c,t} \cdot g) \cdot b_{c,t}$.
3. Exact Dollar-Neutral Box Projection (when `dollar_neutral=True` and $\ge 2$ alive coins):
   - Cross-sectionally demean across alive coins: $u_{c,t} = r_{c,t} - \bar{r}_t$.
   - Split and cap per coin: $w^+_c = \min(\max(u_c, 0), \text{max\_coin})$, $w^-_c = \min(\max(-u_c, 0), \text{max\_coin})$.
   - Balance sides under gross limit: $L = \sum_c w^+_c$, $S = \sum_c w^-_c$, $B = \min(L, S, \text{max\_gross}/2)$.
   - Rescale $w^+ \leftarrow w^+ (B/L)$ and $w^- \leftarrow w^- (B/S)$ (both scale factors $\le 1.0$), final $w = w^+ - w^-$.
   - **Guaranteed simultaneous invariants:** $\sum_c w_{c,t} = 0$, $\max_c |w_{c,t}| \le 0.05$, and $\sum_c |w_{c,t}| \le 2.0$.

---

## 3. Realistic Hyperliquid Execution & Friction Model (`simulate_whale_flow_portfolio`)

Adhering strictly to `docs/GROUND_TRUTH.md` §1.1 & §6.2 (zero mid-price fills):
- **Lagged Execution:** Target weights $w(t)$ decided at bar $t$ close (optionally delayed by `delay_bars`) establish held positions $h(t+1) = w^{\text{exec}}(t)$ earning bar $t+1$'s price return $P_{c,t+1}/P_{c,t} - 1$ and bar $t+1$'s hourly funding settlement.
- **Hyperliquid Perp Fees:** Base tier **`4.5 bp` taker** (`PERP_TAKER_BP = 4.5`) charged by default on every unit of turnover $|w^{\text{exec}}_t - w^{\text{exec}}_{t-1}|$. **`1.5 bp` maker** (`PERP_MAKER_BP = 1.5`) is exported for passive-execution reference studies only and is NOT assumed for directional flow-following entries.
- **Slippage & Spread:** `2.0 bp` slippage per side for top-10 liquid perps (`SLIP_LARGE_BP = 2.0`; `6.0 bp` for smaller perps `SLIP_SMALL_BP = 6.0`) plus one-way half-spread `0.5 * spread_bp` (default `1.0 bp` per side on `2.0 bp` full spread), all multiplied by `cost_mult` (`2.0` for 2x-cost stress).
- **Hourly Funding Settlement:** $\text{funding\_pnl}_t = -\sum_c h_{c,t} f_{c,t}$. Entry-bar funding is excluded; longs pay positive rates, shorts receive.
- **Causal Delisting Exit Penalty:** `100 bp * cost_mult` charged if a coin held into bar $t$ becomes missing or $\le 0$.

---

## 4. Honest Failure Modes & Structural Risks

1. **Wallet Sybil Splitting & Stealth Sub-Accounts:** Skilled traders can split execution across fresh ephemeral wallets or sub-accounts to mask their footprint, resetting per-address closed-trade counts below `min_closed_trades` and diluting observable flow concentration.
2. **Delayed Fill Ingestion Latency & API Pagination Caps:** Polling `userFillsByTime` introduces non-zero `avail_ts - ts` latency, and Hyperliquid's 10,000-fill rolling history cap (`apex/hl_data.py:217`) can truncate active wallets during volatile weeks. If smart-money alpha decays faster than ingestion lag, net returns after `4.5 bp` taker fees turn negative.
3. **Crowding, Copycat Decay & Adversarial "Whale Honeypot" Baiting:** Publicly visible top-ranked Hyperliquid addresses attract automated copy-trading bots. A sophisticated actor can visibly accumulate on a tracked wallet while holding a larger offsetting hedge on Binance or an untagged private address, intentionally using copy-traders as exit liquidity. (The funding-divergence filter dampens late chasing, but cannot completely eliminate deliberate cross-venue spoofing.)
4. **Liquidation-Cluster Estimation Error (Hidden Cross-Margin Collateral):** On-chain perp fills do not expose spot USDC reserves in unified accounts (`docs/GROUND_TRUTH.md` §1.1), external collateral top-ups, or multi-coin cross-margin offsets. Leveraged tier bands `(5x, 10x, 20x, 50x)` are probabilistic approximations, not exact exchange liquidation prices.
5. **Upstream Wallet-Discovery Survivorship Bias:** Even with a 100% causal `score_wallets_causal` scorer, feeding it a list of addresses scraped from *today's* leaderboard introduces survivorship bias (`docs/GROUND_TRUTH.md` §6.1). Valid empirical studies MUST source candidate addresses point-in-time from historical tape fills or snapshots recorded at `<= t`.

---

## 5. Validation Protocol, Controls, `PORTFOLIO_GATES` & Pre-Registration Kill Criteria

### 5.1 Data Split & Single-Use Holdout Discipline (`docs/GROUND_TRUTH.md` §5)
- **Development Split:** First 65% of point-in-time Hyperliquid hourly prices + funding + `wallet_fills` / `vaults.jsonl` history (evaluated with purged K-fold CV with 24h embargo + CSCV `PBO < 0.30`).
- **Sealed Holdout:** Final 35% of available history — opened **at most once** via `HoldoutGuard` (`reports/whale_vault_flow_alpha_holdout_opened.txt`) strictly after all development gates pass and this draft is merged into `docs/HL_EDGE.md`.

### 5.2 Mandatory Statistical & Causality Controls
1. **Bit-for-Bit Lookahead Shuffling Test (`GROUND_TRUTH.md §0.6 / §6.5`):** Scrambling/mutating all future price bars `> t0`, all future funding bars `> t0`, AND all future wallet fills (`ts > t0` or `avail_ts > t0`) must leave `score_wallets_causal(..., t0)`, `generate_whale_flow_weights_causal` at `<= t0`, and `simulate_whale_flow_portfolio` ledger/held at `<= t0` **bit-for-bit identical** (`check_exact=True`).
2. **Shuffled-Label Null Control:** Randomly permuting forward return and funding labels must yield mean net Sharpe `<= 0.0` with costs (and near zero without costs); real development Sharpe must exceed the control by `>= +2.0` control SDs.
3. **Random-Wallet Cohort Control:** Replacing Top-Decile wallets with randomly sampled eligible non-HFT wallets of matched count must underperform Top-Decile Smart-Money on net Sharpe.
4. **HFT/MM-Inclusion Ablation:** Including rejected HFT/MM churn wallets must degrade post-latency net Sharpe relative to the filtered Smart-Money cohort.

### 5.3 Promotion Bar (`PORTFOLIO_GATES`, `apex/portfolio.py:26`)
All gates required before single-use holdout, and again on holdout to earn a **forward paper shadow run ONLY** (`OFF` on mainnet):
- `profit_factor > 1.2`, `PSR > 0.95`, `DSR > 0.90` (deflated against firm-wide `REGISTRY_TRIALS` and `FIRM_SR_SD = 0.91`), `mc_mdd_p95 < 0.25`, `trades >= 100`.
- Development net Sharpe `>= 0.75` (daily-resampled, annualized $\sqrt{365}$); positive net Sharpe at `cost_mult = 2.0` AND under `delay_bars = 1` (and 1-day late check); CSCV `PBO < 0.30`.
- Single-use holdout survival: net Sharpe `>= 0.50`, `profit_factor > 1.2`, max drawdown `< 15%`, positive net return at `cost_mult = 2.0`.

### 5.4 Explicit Pre-Registration Kill Criteria
- **Research Kill (retire immediately; do NOT re-tune on holdout):**
  1. Fails any `PORTFOLIO_GATES` criterion, or negative net Sharpe under `cost_mult = 2.0` or `delay_bars = 1` (or 1-day ingestion delay).
  2. Fails to beat the Random-Wallet Cohort Control on development net Sharpe (disproving causal wallet skill persistence).
  3. Fails single-use holdout (`holdout_sharpe < 0.50` or negative net return after `4.5 bp` taker + slippage/spread).
  4. Correlation with existing core carry/trend book exceeds `0.60` with zero incremental portfolio Sharpe contribution.
- **Forward Paper / Shadow Kill (halt sleeve immediately):**
  1. Drawdown hits `>= 10%` from peak or single-day loss hits `>= 3%` (mainnet pilot stops per `docs/GROUND_TRUTH.md` §4).
  2. Realized fill ingestion latency exceeds `2x` the modelled `ingestion_lag_h` over 7 consecutive days or `wallet_fills` coverage drops below `50%` of Top-Decile cohort.
  3. Any breach of `max_coin = 0.05`, `max_gross = 2.0`, or causal `avail_ts <= t` / `exit_ts <= t` invariant.
  4. Shadow paper Sharpe `< 0.0` after 90 calendar days and `>= 100` scored trades.

---

*One cluster, one trial upon main-agent registration in `docs/HL_EDGE.md`.*

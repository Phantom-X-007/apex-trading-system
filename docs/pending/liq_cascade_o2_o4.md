# Pre-Registration: Hyperliquid Liquidation-Cascade Trading (O2) & Manipulation Radar / Self-Defence (O4)

- **Status:** Pre-registered before any real-data run (`docs/pending/liq_cascade_o2_o4.md`; awaits code-owner merge into `docs/HL_EDGE.md` and `apex/trials.py`).
- **Current firm trial count:** `REGISTRY_TRIALS = 320` (`apex/trials.py`). Proposed increment upon merge: **+3 trials** (`O2a` front-run-the-magnet, `O2b` ride-the-chain, `O4` post-visibility counter-trades). The `APEX_SELF_DEFENCE_NO_HOLD` veto is an operational risk rule, not a return-seeking trial.
- **Module:** `apex/liq_desk/cascade_and_radar.py` (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).
- **Source specification:** `docs/APEX_MASTER_STRATEGY.md` Section 11 (O2, O4), Section 14 (Coupling #11), and Section 14C (#6).
- **Hard Line 1 Compliance:** APEX **never** pushes prices, manipulates spot oracles, or self-matches positions across accounts. O4 strictly detects third-party Mango/JELLY manipulation patterns to **immediately protect APEX** (`APEX_SELF_DEFENCE_NO_HOLD`, zero position size in attacked HL markets) and to generate clean counter-trade signals after attacker positions are publicly visible or bad debt prints.

---

## 1. Prior Repo Evidence (Why O2 Is Strictly Directional)

- **Cluster C244 (`cascade_fade`, `apex/cascade_fade.py`):** Tested fading sharp hourly liquidation moves and **failed** because liquidation cascades exhibit short-horizon continuation rather than immediate mean reversion ("cascades continue").
- **Operating Stance (§14C #6):** Rather than discarding liquidation structure after C244 failed, we invert the sign using Hyperliquid's public leveraged position map (`wallet_book` / clearinghouse positions) and test strictly directional continuation into and between dense liquidation clusters.

---

## 2. Math Specification — O2 Hyperliquid Public Liquidation Map

### 2.1 Clock Domain & Freshness
- Every public position snapshot `pos.ts_ms`, market snapshot `market.ts_ms`, and recently fired cluster timestamp `recently_fired_ts_ms` is UTC epoch milliseconds.
- **Causal availability rule:** `ts_ms <= now_ms` and `now_ms - ts_ms <= max_age_ms` (`30_000` ms default, matching `MAX_BBO_AGE_MS` in `docs/GROUND_TRUTH.md` §6.1). Future or stale inputs fail closed.
- All arithmetic uses exact `decimal.Decimal` (50-digit context); floats, booleans, `NaN`, and `Inf` fail closed.

### 2.2 Price-Bucket Density Map
Given current `mark_px > 0` and bucket width `bucket_width_bps` (default `50` bp = `0.50%`), define bucket step:
$$\Delta p = \text{mark\_px} \cdot \frac{\text{bucket\_width\_bps}}{10000}$$

For each public leveraged position on `coin`:
- Resting **LONG** liquidation levels (`liq_px < mark_px`) lie below mark; bucket index $k = \lfloor (\text{liq\_px} - \text{mark\_px}) / \Delta p \rfloor \le -1$.
- Resting **SHORT** liquidation levels (`liq_px > mark_px`) lie above mark; bucket index $k = \lfloor (\text{liq\_px} - \text{mark\_px}) / \Delta p \rfloor \ge 0$.
- Already-breached positions (`LONG` with `liq_px >= mark_px`, or `SHORT` with `liq_px <= mark_px`) are tracked separately in `already_breached_notional_usd` and never misallocated into resting buckets.

For each resting bucket $b$ within `max_distance_pct` (default `8%` of `mark_px`):
- Notional sum: $N_b = \sum_{i \in b} \text{notional\_usd}_i$
- Notional-weighted cluster center: $P_b = \frac{\sum_{i \in b} \text{notional\_usd}_i \cdot \text{liq\_px}_i}{N_b}$
- Distance fraction: $d_b = \frac{|P_b - \text{mark\_px}|}{\text{mark\_px}}$
- Open-interest share: $s_b = \frac{N_b}{\text{oi\_usd}}$
- Book-depth ratio: $r_b = \frac{N_b}{\text{depth\_1pct\_usd}}$ (`bid_depth_1pct_usd` for LONG clusters, `ask_depth_1pct_usd` for SHORT clusters)
- Gravitational density score: $\rho_b = \frac{N_b}{d_b + 0.0025}$
- A cluster is classified **dense** iff:
  $$N_b \ge N_{\min} \;(\$250\text{k}) \;\land\; s_b \ge s_{\min} \;(1.5\%) \;\land\; r_b \ge r_{\min} \;(1.5\times)$$

### 2.3 Cost Model (Hyperliquid Perps)
Per `docs/GROUND_TRUTH.md` §1.1:
- Base taker fee: `4.5 bp` per side (`hl_taker_fee_bps = 4.5`).
- Conservative execution slippage: `4.0 bp` per side (`hl_slippage_bps = 4.0`).
- Round-trip friction: $c_{\text{rt}} = \frac{2 \cdot (4.5 + 4.0)}{10000} = 17.0\text{ bp} = 0.0017$.
- Stress test: **2x cost** (`34.0 bp` round-trip) and **one-bar delay** must remain positive in development.

### 2.4 Strategy O2a — `front_run_magnet` (Trial +1)
- Momentum over trailing lookback: $m = \frac{\text{mark\_px} - \text{prev\_mark\_px}}{\text{prev\_mark\_px}}$.
- **Downward magnet (`SHORT_INTO_LONG_CLUSTER`):** requires $m \le -m_{\min}$ (`-0.30%`), nearest dense `LONG` cluster with $d_b \in [0.20\%, 3.00\%]$, and net edge $d_b - c_{\text{rt}} > 0$. Entry = `mark_px`, cover target = **at the cluster** ($P_b$), stop = $\text{mark\_px} \cdot (1 + 1.5 \cdot d_b)$.
- **Upward magnet (`LONG_INTO_SHORT_CLUSTER`):** symmetric for $m \ge +m_{\min}$ and nearest dense `SHORT` cluster. Entry = `mark_px`, cover target = $P_b$, stop = $\text{mark\_px} \cdot (1 - 1.5 \cdot d_b)$.
- **Anti-fade invariant:** `front_run_magnet` NEVER trades opposite to `sign(m)`.

### 2.5 Strategy O2b — `ride_chain` (Trial +1)
- Fires when Cluster 1 has just liquidated (`recently_fired_notional_usd >= $250k`, `0 <= now_ms - recently_fired_ts_ms <= 300_000` ms).
- If Cluster 1 was `LONG` (forced selling) and $m \le 0$: scan for the nearest dense `LONG` cluster strictly below $\min(\text{mark\_px}, P_1)$ within `5%`. If $d_{b2} - c_{\text{rt}} > 0$, emit `RIDE_CHAIN_SHORT_TO_CLUSTER_2` targeting $P_2$.
- If Cluster 1 was `SHORT` (forced buying) and $m \ge 0$: symmetric `RIDE_CHAIN_LONG_TO_CLUSTER_2` strictly above $\max(\text{mark\_px}, P_1)$.

### 2.6 Coupling #11 — `weekend_fade_cascade_veto`
- Before the weekend-fade sleeve enters `LONG` (fading a drop) or `SHORT` (fading a rally), query `weekend_fade_cascade_veto`:
  - Veto `LONG` fade if price has downward momentum (or a recent LONG cluster fire) AND a dense `LONG` cluster sits within `3.5%` below mark (`notional >= $200k`).
  - Veto `SHORT` fade if price has upward momentum (or a recent SHORT cluster fire) AND a dense `SHORT` cluster sits within `3.5%` above mark (`notional >= $200k`).
  - Unconditionally veto if O4 `APEX_SELF_DEFENCE_NO_HOLD` is active.

### 2.7 Control & Pass Bar (O2a & O2b)
- **Control:** Matched-distance random price levels drawn deterministically on the same symbols and timestamps (`evaluate_o2_random_level_control`), evaluated with identical entry timing, target distance, stop multiple, and HL taker + slippage costs.
- **Development pass bar:** Net Sharpe > `0.75`, excess return over random-level control > `0` ($t \ge 2.0$), hit rate strictly above matched random-level hit rate, positive at 2x cost and 1-bar lag, max drawdown < `25%`, $\ge 100$ trades, DSR > `0.90` at firm `REGISTRY_TRIALS`.
- **Holdout (opened once):** Net Sharpe > `0.50`, positive at 2x cost and 1-bar lag.

---

## 3. Math Specification — O4 Mango / JELLY Manipulation Radar & Self-Defence

### 3.1 Three Orthogonal Attack Detectors
1. **Thin-token spot oracle pump:**
   $$\text{oracle\_leverage\_ratio} = \frac{\text{spot\_pump\_pct} \cdot \max(\text{perp\_oi\_usd}, \text{borrowed\_against\_collateral\_usd})}{\text{spot\_depth\_2pct\_usd}}$$
   Triggers when `spot_pump_pct >= 50%` AND (`spot_depth_2pct_usd <= $250k` OR `oracle_leverage_ratio >= 2.0`).
2. **Single-account OI concentration in a low-cap perp (JELLY signature):**
   Triggers when `perp_market_cap_usd <= $150M` AND `top_account_oi_usd / perp_oi_usd >= 30%` AND `top_account_oi_usd >= $500k` (or `hlp_or_vault_exposure_usd > 0` with single-account share $\ge 30\%$).
3. **Lending collateral concentration (Mango signature):**
   Triggers when `lending_pool_tvl_usd > 0` AND `collateral_concentration_pct >= 25%` AND (`borrowed_against_collateral_usd > 0` OR `spot_pump_pct >= 50%`).

### 3.2 Mandatory Outputs
- **`APEX_SELF_DEFENCE_NO_HOLD`:** Immediately `True` whenever ANY detector triggers on an active market. Forces `max_allowed_position_usd = 0`, `force_flatten_existing = True`, `block_new_entries = True`, and overrides any O2 signal on that coin to zero size. Protects APEX against JELLY-style venue force-settlements and ADL contagion.
- **`fade_after_attacker_visible` (Trial +1 component):** Emits a directional fade signal ONLY after `attacker_position_visible == True` AND `spot_pump_pct >= 50%`, restricted explicitly to `NON_ATTACKED_CLEAN_VENUE_ONLY` (never holding size inside an attacked HL market).
- **`bad_debt_governance_short` (Trial +1 component):** Emits `SHORT` on `victim_governance_token` when `bad_debt_usd >= $100k` and `bad_debt_usd / lending_pool_tvl_usd >= 1%`.

---

## 4. Data Contract

| Stream | Required Fields | Clock & Freshness | Source |
|---|---|---|---|
| Public HL Positions (`hl_public_positions`) | `position_id, wallet, coin, side, notional_usd, entry_px, liq_px, leverage, ts_ms` | UTC epoch ms, `<= now_ms`, age `<= 30s` | Public HL `clearinghouseState` via `wallet_book` cohort |
| Market Momentum & Depth (`hl_market_ctx`) | `coin, mark_px, prev_mark_px, oi_usd, volume_1h_usd, bid_depth_1pct_usd, ask_depth_1pct_usd, ts_ms` | UTC epoch ms, `<= now_ms`, age `<= 30s` | Public HL `l2Book` + `metaAndAssetCtxs` |
| Manipulation Radar State (`oracle_radar_ctx`) | `token, spot_venue, spot_pump_pct, pump_window_minutes, spot_depth_2pct_usd, perp_oi_usd, perp_market_cap_usd, top_account_oi_usd, top_account_id, top_account_side, perp_venue, collateral_concentration_pct, borrowed_against_collateral_usd, bad_debt_usd, attacker_position_visible, ts_ms` | UTC epoch ms, `<= now_ms`, age `<= 30s` | Public CEX/DEX orderbook + HL OI + DeFi lending subgraph |

- **Known weaknesses:** HL clearinghouse snapshots cover tracked public cohorts (`wallet_book`), not necessarily 100% of cross-margin accounts; cross-margin liquidation prices shift with other positions in the same account. O4 historical sample of Mango/JELLY-scale events is sparse, so O4 self-defence runs unconditionally as a deterministic risk rule while O4 counter-trades undergo shadow logging before any live authorization.

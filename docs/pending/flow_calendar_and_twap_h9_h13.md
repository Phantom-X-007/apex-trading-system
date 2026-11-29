# Pre-Registration & Math Spec: Predictable Flow Calendar (H9–H13) + Track A #3 (`TWAP-Follow` & `Depeg-With-Redemption`)

**Status:** DRAFT pre-registration specification (Wave 22-A, Track E #3 + Track A #3). **NOT** merged into `docs/HL_EDGE.md`; authoritative firm trial count (`apex/trials.py:REGISTRY_TRIALS = 320`) is unchanged until the code owner merges this registration and increments the registry. Zero live order paths (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).

- **Source strategy:** `docs/APEX_MASTER_STRATEGY.md` Section 7 (I2 Dark Pools `TWAP-Follow` & Distressed Debt `Depeg-With-Redemption`), Section 8 (Couplings #4 `TWAP x Fade` and #6 `Distress x Carry`), and Section 14B (Detective File: H9 Airdrop/TGE Dump, H10 CEX Spot Delisting vs HL Perp, H11 Index/ETF Rebalance Flow, H12 Deribit Friday 08:00 UTC Options-Expiry Pin, H13 Korea/Upbit Premium & Listing Pop feeding Meme Desk M8).
- **Implementation target:** [`apex/flow_calendar_desk.py`](../../apex/flow_calendar_desk.py) (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `SCHEMA = "apex.flow_calendar_desk.v1"`).
- **Verification suite:** [`tests/test_detective_funding_and_flow.py`](../../tests/test_detective_funding_and_flow.py).

---

## 0. Shared Causality, Precision & Cost Invariants

1. **Point-in-time visibility (`GROUND_TRUTH.md` §6.1):**
   - Every calendar event (TGE, delisting, rebalance, Upbit listing, TWAP declaration) carries an explicit `announced_at_ms` / `recv_ms` timestamp plus an optional visibility delay (`5,000 ms` for on-chain HL TWAP declarations per `docs/pending/strat_twap_metaorder.md`).
   - Events with `visible_at_ms > now_ms` are **strictly invisible** to every scoring, filtering, and veto function — mutating or adding future announcements strictly after `cutoff_ms` MUST leave `prefix_sha256` bit-for-bit identical (`hmac.compare_digest`).
2. **Exact `decimal.Decimal` arithmetic & fail-closed telemetry:**
   - All prices, notionals, ADV ratios, weights, strikes, OI, funding rates, FX rates, fees, and redemption values use exact `decimal.Decimal` (`prec=50`).
   - Raw `float`, `bool`, `None`, `NaN`, `Inf`, negative notionals/prices, non-monotonic history, future timestamps (`timestamp_ms > now_ms`), and stale snapshots (`now_ms - timestamp_ms > max_age_ms`) fail closed (`ValueError`).
3. **Venue fee schedules (`GROUND_TRUTH.md` §1.1):**
   - Hyperliquid native perps: maker `1.5 bp`/side (`3.0 bp` RT), taker `4.5 bp`/side (`9.0 bp` RT).
   - Hyperliquid `xyz:` builder perps (H11 equity index rebalances): growth mode `0.3 bp` maker / `0.9 bp` taker; standard mode `3.0 bp` maker / `9.0 bp` taker.
4. **Deterministic `snapshot_sha256`:** Every decision, calendar batch, and coupling veto returns a canonical SHA-256 digest over exact sorted fields.

---

## 1. H9 — Airdrop / TGE / Points-End Dump Short

- **Mechanism:** Claimants receiving free tokens at TGE, airdrop unlock, or points-program end monetize immediately into thin order books. Short HL pre-market/perp into the unlock event.
- **Point-in-time rule:** Visible only when `announced_at_ms <= now_ms`. Entry active only inside `0 < hours_to_tge <= entry_lead_hours` (default `48 h`).
- **Hard gates:**
  1. Liquidity: `adv_24h_usd >= $2,000,000`, `orderbook_depth_usd >= $50,000`, position size capped at `min(target_notional_usd, 0.10 * orderbook_depth_usd)`.
  2. Overhang materiality: `unlock_notional_usd / adv_24h_usd >= 0.15` (15% of 24h ADV) OR `unlock_supply_pct_float >= 0.05` (5% of float).
  3. Mandatory hard stop: `hard_stop_pct` strictly within `(0, 0.25]` (default `0.08` = `8%`), yielding explicit `hard_stop_price = entry_price * (1 + hard_stop_pct)`.
  4. Short-funding squeeze budget: if negative HL funding causes shorts to pay more than `max_funding_drag_bp` (default `150 bp`) over the remaining hours to TGE, reject fail-closed.
- **Control & pass bar:** Matched random non-event dates on the same pre-market/alt perp universe; mean net short return $> 0$ at `2x` costs and 1-bar late, beats control $+2\sigma$, max DD $< 15\%$.

---

## 2. H10 — CEX Spot Delisting vs HL Perp

- **Mechanism:** Distinct from the failed futures-delist study (`HL_EDGE 140`, `t = -1.09`, where forced CEX futures liquidation caused short squeezes). Here, a major CEX announces a **SPOT** delisting (`delisting_kind == "CEX_SPOT"`) forcing retail/custodial spot holders to sell before withdrawals/trading close, while the **Hyperliquid perp remains open** (`hl_perp_open == True` and `hl_delist_announced == False`).
- **Hard gates (fail-closed):**
  1. Reject any non-spot delisting (`delisting_kind != "CEX_SPOT"`) with code `NOT_CEX_SPOT_DELISTING_REF_HL_EDGE_140`.
  2. Reject if `hl_perp_open is False` or `hl_delist_announced is True` (`HL_PERP_NOT_OPEN`).
  3. Require `announced_at_ms <= now_ms < spot_delist_effective_ms`.
  4. Require `affected_cex_spot_vol_usd / total_global_spot_vol_usd >= 0.15` (at least 15% of global spot volume affected), `hl_depth_usd >= $50,000`, `hl_oi_usd >= $500,000`, hard stop `<= 25%`, and bounded negative-funding squeeze drag.
- **Pass bar:** Registered separately from #140; positive net return after taker costs (`9.0 bp` RT + slippage + funding) on $\ge 30$ distinct CEX spot delisting events, beating matched non-delisted alt controls.

---

## 3. H11 — Index / ETF Rebalance Flow

- **Mechanism:** Announced S&P 500 / Nasdaq-100 equity index changes (traded on HL `xyz:` stock perps) and crypto ETF/index rebalances (traded on HL native perps) create mechanical passive demand/supply at the effective rebalance close.
- **Flow sizing:**
  $$\text{PassiveFlow}_{\text{USD}} = \text{AUM}_{\text{tracking}} \cdot |w_{\text{target}} - w_{\text{current}}|, \quad \text{FlowToADV} = \frac{\text{PassiveFlow}_{\text{USD}}}{\text{ADV}_{24\text{h}}}$$
  Direction $d = +1$ for inclusion / up-weight ($\Delta w > 0$), $d = -1$ for exclusion / down-weight ($\Delta w < 0$).
- **Run-up discount:** Subtract price movement already realized in direction $d$ since announcement (`already_priced_in_bp`) from modeled passive impact (`gross_impact_bp = impact_coeff_bp * FlowToADV`, capped at `max_modeled_impact_bp`).
- **Venue cost fidelity:** Uses HL `xyz:` growth mode (`0.3/0.9 bp`) or standard mode (`3.0/9.0 bp`) for equity index names, and HL native (`1.5/4.5 bp`) for crypto index/ETF names, plus hold-period funding.

---

## 4. H12 — Deribit Friday 08:00 UTC Options-Expiry Pin

- **Mechanism:** Into Deribit's Friday `08:00:00 UTC` options expiry, strikes carrying concentrated open interest where dealers are net long gamma pin spot/perp price via mechanical delta-hedging (sell strength above strike, buy weakness below strike).
- **Exact calendar & surface rules:**
  1. Expiry timestamp MUST be Friday (`weekday == 4`) at `08:00:00.000 UTC`.
  2. Active window: `0 < hours_to_expiry <= 36` (default).
  3. **Dealer gamma-pin magnet strike:** Among strikes within `max_distance_pct` (`8%` default) of current spot, select strike $K^*$ maximizing positive dealer gamma exposure (or proximity-weighted OI gamma proxy when dealer gamma sign is confirmed long-gamma). Also compute exact **Max-Pain strike** minimizing aggregate option buyer intrinsic payout at expiry.
  4. **Gamma-regime guard:** If `dealer_net_gamma_positive is False` (dealers net short gamma), **reject pin trade** (`SHORT_GAMMA_REPULSION_REGIME` — short-gamma dealers amplify moves away from the strike rather than pinning).
  5. **Actionable band:** `pin_concentration_ratio >= 0.15` AND `min_distance_bp (20 bp) <= |K^* - S|/S * 10000 <= max_distance_bp (800 bp)`. Direction $d = \operatorname{sign}(K^* - S)$ toward magnet $K^*$.

---

## 5. H13 — Korea / Upbit Premium & Listing Pop (Feeds Meme Desk M8)

- **Kimchi Premium Regime:**
  $$P_{\text{KRW}\to\text{USD}} = \frac{P_{\text{Upbit, KRW}}}{\text{FX}_{\text{KRW/USD}}}, \quad \text{Prem} = \frac{P_{\text{KRW}\to\text{USD}} - P_{\text{Global, USD}}}{P_{\text{Global, USD}}}$$
  Regimes: `MANIA_OVERHEATED` ($\ge +5\%$), `ELEVATED_RETAIL_BID` ($[+2\%, +5\%)$), `NEUTRAL` ($[-1\%, +2\%)$), `DISCOUNT_CAPITULATION` ($< -1\%$).
- **Upbit Listing Pop Signal (feeds Meme Desk M8):**
  - Strictly causal (`announced_at_ms <= now_ms`).
  - Differentiates `KRW` pairs (strongest retail flow) vs `BTC`/`USDT` pairs.
  - Enforces chase-latency ceiling (`elapsed_seconds <= 300 s`), anti-top-chase ceiling (`already_pumped_bp <= 1500 bp`), and HL perp liquidity gate (`hl_depth_usd >= $50,000`).
  - Exports structured `m8_cex_sniper_signal` payload targeting Meme Desk M8 with `exit_before_trading_open_ms`.

---

## 6. Track A #3a — `TWAP-Follow` & Coupling #4 (`TWAP x Fade` Veto)

- **Mechanism (Section 7 I2 Dark Pools + `strat_twap_metaorder.md`):** Hyperliquid broadcasts on-chain TWAP declarations (`twap_lifecycle`). While a verified active TWAP with meaningful remaining size is working, mechanical 30 s slicing creates persistent directional pressure.
- **Causality:** A TWAP declaration is visible ONLY when `now_ms >= recv_ms + visibility_delay_ms` (default `5,000 ms`).
- **Entry rules (`evaluate_twap_follow`):**
  1. `verified_onchain == True` and `status == "ACTIVE"` and `now_ms < end_ms`.
  2. `remaining_minutes >= 15` and `remaining_notional_usd / adv_24h_usd >= 0.005` (`0.5%` of 24h ADV).
  3. Direction matches TWAP side (`+1` BUY, `-1` SELL); exit strictly at `end_ms` (remaining duration only).
  4. Expected drift net of HL maker (`3.0 bp` RT) and taker (`9.0 bp` RT) + slippage + funding.
- **Coupling #4 Veto (`evaluate_coupling4_weekend_fade_twap_veto`):**
  - **Rule (Section 8 #4):** Never fade a weekend move into a working TWAP on the same market.
  - If ANY causally visible, verified active TWAP on the same coin has `twap_direction == -fade_direction`, `remaining_minutes > 0`, and `remaining_notional_usd >= veto_min_notional_usd` (default `$50,000`), emit `veto = True` (`COUPLING_4_VETO_WORKING_TWAP_OPPOSES_FADE`).

---

## 7. Track A #3b — `Depeg-With-Redemption` & Coupling #6 (`Distress x Carry`)

- **Mechanism (Section 7 I2 Distressed Debt + Section 8 #6):** Buy depegged stablecoins or LSTs trading strictly below `0.97` (or `<= 0.97 * fair_redemption_value`) **ONLY** when a verifiable on-chain `1.00` (or exact contract-defined) redemption rail exists within `max_redemption_days` (default `14 days`).
- **Non-negotiable solvency & redemption rail fail-closed checks:**
  - `redemption_rail_verified` MUST be `True`.
  - `redemption_contract_address` MUST be a valid non-zero EVM (`0x` + 40 hex chars) or Solana base58 address.
  - `redemption_paused` MUST be `False`.
  - `backing_ratio` MUST be $\ge 1.00$ (strictly rejects undercollateralized / algorithmic / insolvent depegs!).
  - `redemption_days <= max_redemption_days` and `redemption_capacity_usd >= position_notional_usd`.
  - `market_price < max_entry_price` (default `0.97` of redemption value).
- **Coupling #6 (`Distress x Carry`):**
  - When a verified solvent depeg passes ALL hard redemption checks AND a perp market exists with extreme negative funding (`perp_funding_rate_hourly <= -0.0002`, i.e., panic shorts paying longs), pair the depeg buy with a long perp carry leg (capped at `coupling6_max_pair_ratio`, default `0.50` of spot leg) to harvest panic funding alongside redemption convergence.
  - **Invariant:** Coupling #6 can NEVER override a failed solvency or missing redemption rail check.

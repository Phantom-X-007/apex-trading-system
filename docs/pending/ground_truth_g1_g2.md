# Pre-Registration: Ground-Truth Desk — AI Data-Center Thermal & Grid Tracker (G1/G3) + On-Chain Thermal Camera (G2)

- **Status:** Pre-registered before any real-data run (`docs/pending/ground_truth_g1_g2.md`; awaits code-owner merge into `docs/HL_EDGE.md` and `apex/trials.py`).
- **Current firm trial count:** `REGISTRY_TRIALS = 320` (`apex/trials.py`). Proposed increment upon merge: **+6 trials** (1 for G1/G3 thermal-vs-guidance event study; 5 for the 5 independent G2 on-chain streams).
- **Module:** `apex/ground_truth/thermal_and_onchain.py` (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).
- **Source specification:** `docs/APEX_MASTER_STRATEGY.md` Section 12 (G1–G3) and Section 14 (Couplings #12 and #15).

---

## 1. Core Mechanism ("Physics & On-Chain Reality Before Headlines")

Companies announce AI compute capacity and crypto protocols announce TVL/narratives, but physical heat dissipation and public blockchain flows reveal operational reality weeks or hours before earnings calls and token repricings. Every signal in this desk enforces strict **point-in-time causality** so no post-earnings imagery or post-decision chain event can ever enter a historical score.

---

## 2. Math Specification — G1/G3 AI Data-Center Thermal & Grid Tracker

### 2.1 Point-in-Time Clock Contract (Fail-Closed)
Every G1/G3 record carries explicit UTC epoch-millisecond timestamps:
- Site claim registry: `registry_ts_ms <= decision_ts_ms < earnings_ts_ms`
- Satellite thermal / visual observation:
  $$\text{observation\_ts\_ms} \le \text{publication\_ts\_ms} \le \text{decision\_ts\_ms} < \text{earnings\_ts\_ms}$$
- G3 grid/permit filing:
  $$\text{filing\_ts\_ms} \le \text{decision\_ts\_ms} < \text{earnings\_ts\_ms}$$
- **Strict rejection:** Any observation with `observation_ts_ms >= earnings_ts_ms`, `publication_ts_ms >= earnings_ts_ms`, or `publication_ts_ms > decision_ts_ms` fails closed with `GroundTruthValidationError`. Imagery older than `max_imagery_age_ms` (default 45 days) fails closed. Observations with `cloud_cover_pct > max_cloud_cover_pct` (`25%`) are excluded; a site with zero clear-sky observations emits `CLOUD_OBSCURED_NO_SIGNAL` rather than fabricating a cold-roof reading.

### 2.2 Claimed-vs-Observed Capacity Gap
1. **Expected operational utilization** from company's claimed status:
   - `LIVE`: `1.00`
   - `RAMPING`: `0.60`
   - `UNDER_CONSTRUCTION`: `0.25`
   - `ANNOUNCED`: `0.05`
2. **Observed thermal score** from clear-sky Landsat 8/9 TIRS / ECOSTRESS passes (full-load rooftop thermal delta reference $\Delta T_{\text{full}} = 8.0^\circ\text{C}$):
   $$u_{\text{thermal}} = \operatorname{clip}\!\left(\frac{\max(0, \Delta T_{\text{roof}})}{8.0},\; 0,\; 1\right), \quad s_{\text{thermal}} = 0.65 \cdot u_{\text{thermal}} + 0.35 \cdot \text{heat\_footprint\_pct}$$
3. **G3 Grid interconnection score:** `ENERGIZED = 1.00`, `IA_EXECUTED = 0.65`, `FACILITIES_STUDY = 0.35`, `QUEUED = 0.15`, `DELAYED = 0.10`, `WITHDRAWN = 0.00`.
4. **Site observed utilization:**
   - **Cold-roof override:** If `claimed_status == "LIVE"` and `roof_delta_t_c <= 0`, `observed_utilization = 0` (exact Cluster-04 / Vineland NJ stone-cold signature: an idle shell produces zero heat).
   - Otherwise, with G3 record: $u_{\text{obs}} = 0.60 \cdot s_{\text{thermal}} + 0.20 \cdot s_{\text{sentinel2}} + 0.20 \cdot s_{\text{grid}}$; without G3 record: $u_{\text{obs}} = 0.75 \cdot s_{\text{thermal}} + 0.25 \cdot s_{\text{sentinel2}}$.
5. **Issuer MW-weighted gap:**
   $$\text{claimed\_vs\_observed\_gap} = \frac{\sum_{j} \text{MW}_j \cdot (u_{\text{obs}, j} - u_{\text{expected}, j})}{\sum_{j} \text{MW}_j}$$
6. **Signal classification:**
   - `COLD_ROOF_SHORT`: any claimed-`LIVE` site has `roof_delta_t_c <= 0`, OR `claimed_vs_observed_gap <= -0.35`.
   - `AHEAD_OF_GUIDANCE_LONG`: `claimed_vs_observed_gap >= +0.25`, zero stone-cold claimed-`LIVE` sites, and no `WITHDRAWN`/`DELAYED` grid override.
   - Coupling #15 (`G1 x S1`): pre-earnings entries are tagged `overnight_entry_recommended = True` for Hyperliquid `xyz:` stock perps or MT5 demo CFDs.

---

## 3. Math Specification — G2 On-Chain Thermal Camera (5 Streams)

All 5 streams use exact `decimal.Decimal` arithmetic and enforce `event_ts_ms <= decision_ts_ms` and `decision_ts_ms - event_ts_ms <= max_age_ms`.

1. **(a) Team / VC Unlock Wallet Inflows to CEXs (feeds M10):**
   - `inflow_to_vol_ratio = inflow_usd / daily_volume_usd`.
   - Triggers `UNLOCK_CEX_INFLOW_SHORT` (`direction = "SHORT"`, `feeds_module = "M10_UNLOCK_SHORTS"`) when `inflow_usd >= $500k` and (`inflow_to_vol_ratio >= 0.05` or (`upcoming_unlock_pct_supply >= 0.02` and `hours_to_unlock <= 168`)).
2. **(b) Miner Exchange Outflows + Hashrate Stress:**
   - `outflow_ratio = miner_outflow_to_cex_usd / baseline_daily_outflow_usd`, `hashrate_drawdown_pct = (hashrate_30d - hashrate_7d) / hashrate_30d`, `hashprice_margin_pct = (hashprice - breakeven) / breakeven`.
   - Triggers `MINER_CAPITULATION_PRESSURE_SHORT` when `outflow_ratio >= 1.75` and (`hashrate_drawdown_pct >= 0.05` or `hashprice_margin_pct < 0`).
3. **(c) Tether / Circle Treasury Mints with Exponential Decay:**
   - For each mint event $i$ within `decay_cutoff_hours` (`120h`):
     $$w_i = \exp\!\left(-\ln(2) \cdot \frac{\text{age\_hours}_i}{H_{1/2}}\right), \quad H_{1/2} = 24\text{ h}$$
   - Effective risk-on impulse: $M_{\text{eff}} = \sum_i \text{mint\_usd}_i \cdot \text{cex\_inflow\_share}_i \cdot w_i$.
   - Triggers `STABLECOIN_MINT_RISK_ON_LONG` when $M_{\text{eff}} \ge \$250\text{M}$.
4. **(d) DeFi Protocol Real Fee/Revenue Collapse vs Pumping Price ("Cold Roof of DeFi", feeds M5):**
   - `fee_change_pct = (fees_7d - fees_30d_avg) / fees_30d_avg`, `rev_change_pct = (rev_7d - rev_30d_avg) / rev_30d_avg`.
   - Triggers `DEFI_COLD_ROOF_SHORT` (`feeds_module = "M5_SHORT_THE_ROT"`) when `price_7d_return_pct >= +15%` and `min(fee_change_pct, rev_change_pct) <= -25%`.
   - **Coupling #12 (`G2 x M5`):** When the same token simultaneously triggers Stream (a) team/VC unlock CEX inflows AND Stream (d) DeFi cold roof, mark `high_conviction_g2_x_m5 = True`.
5. **(e) Large CEX Reserve Withdrawals:**
   - `reserve_drain_pct = withdrawal_usd / exchange_reserve_before_usd`.
   - If `withdrawal_usd >= $50M` and `reserve_drain_pct >= 10%`: `CEX_RESERVE_BANK_RUN_RISK` (`counterparty_alert = True`, reduce exchange exposure).
   - Else if `withdrawal_usd >= $50M` and `reserve_drain_pct >= 2%`: `CEX_SUPPLY_DRAIN_BULLISH` (`direction = "LONG"`).

---

## 4. Point-in-Time Data Contract

| Dataset | Schema | Latency / Stamp Rule | Free / Public Source |
|---|---|---|---|
| `g1_site_registry` | `site_id, issuer, trade_symbol, venue, claimed_mw, claimed_status, lat, lon, earnings_ts_ms, registry_ts_ms` | `registry_ts_ms <= decision_ts_ms < earnings_ts_ms` | Public filings, investor decks, press releases |
| `g1_thermal_imagery` | `site_id, sensor, observation_ts_ms, publication_ts_ms, roof_delta_t_c, baseline_delta_t_c, heat_footprint_pct, sentinel2_construction_score, cloud_cover_pct` | `observation_ts_ms <= publication_ts_ms <= decision_ts_ms < earnings_ts_ms`; `cloud_cover_pct <= 0.25` | USGS Landsat 8/9 TIRS (~100m, 8d revisit), NASA ECOSTRESS (~70m), ESA Sentinel-2 (10m) via GEE |
| `g3_grid_permits` | `site_id, iso_region, queue_status, interconnection_mw, permit_verified, filing_ts_ms` | `filing_ts_ms <= decision_ts_ms < earnings_ts_ms` | PJM / ERCOT interconnection queues, county permits |
| `g2_onchain_streams` | Typed events for unlocks, miners, mints, DeFi fees/rev, CEX reserves | `event_ts_ms <= decision_ts_ms`, bounded staleness | Public chain RPC / Dune / DefiLlama / TokenUnlocks / mempool |

---

## 5. Controls, Pass Bars & Honest Limits

- **G1/G3 control:** Random pre-earnings direction on the same issuers and earnings dates (paired event study). Pass bar: positive net event return after HL `xyz:` standard taker `9 bp` (or MT5 demo spread + commission), beats control at $p < 0.05$, and strict zero post-earnings leakage (`prefix_sha256` invariant).
- **G2 controls:** Each of the 5 streams is tested independently against random-date controls on the same coins with HL `4.5 bp` taker + slippage + hourly funding; dev Sharpe > `0.75`, 2x cost and 1-bar lag positive, holdout Sharpe > `0.50`, DSR > `0.90` at firm `REGISTRY_TRIALS`.
- **Honest limits:** G1 has few earnings events per year per issuer, 100 m Landsat pixels require large hyperscale/AI-cloud campuses, and winter/coastal cloud cover creates observation gaps. Broadening the registry across hyperscalers, neo-clouds, and BTC-miner-to-AI pivots expands sample size without relaxing the point-in-time rule.

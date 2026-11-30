# Wave 40-H: Pillar P12 Full Depth — Meme Desk M7–M10 Expansion + Live H1/H2 Shield Proposal

**Status:** DRAFT pre-registration proposal, Pure Lane A, shadow-only (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `MEME_DESK_LIVE_ARMED = False`). This is **NOT a live registration**: `docs/HL_EDGE.md` and `apex/trials.py` (`REGISTRY_TRIALS = 320`) remain untouched until owner review and registration. Zero live order paths exist in this PR (`0` `apex.live` imports).

- **Engine:** [`apex/meme_desk/m7_m10_expansion_engine.py`](../../apex/meme_desk/m7_m10_expansion_engine.py) (`SCHEMA = "apex.meme_m7_m10_expansion.v1"`, `build_meme_m7_m10_snapshot(...)`, `verify_meme_m7_m10_snapshot(doc)`).
- **Tests:** [`tests/test_wave40h_meme_m7_m10_expansion.py`](../../tests/test_wave40h_meme_m7_m10_expansion.py).
- **Composed upstream modules (Pure Lane A):**
  - `apex.detective_file_h1_h16_engine` (`H1` wash-volume radar, `H2` bundler-exit tracker, `H13` Upbit KRW kimchi premium)
  - `apex.ground_truth.thermal_and_onchain` (`G2` team/VC -> CEX deposit thermal inflows)
  - `apex.meme_desk.sniper_engine` (`w33_is_drift_reference` Drift hard-block) and `apex.meme_desk` disarmed flags
- **Reference deterministic snapshot (`now_ms = 1796046000000`):**
  - `snapshot_sha256 = fee7985ea70416899015914bad46cf483069943862cae84744a88b511f736ce7`
  - `verify_meme_m7_m10_snapshot = True`, zero floats on wire, viewer-safe (`0` external URLs, `0` unmasked `0x` addresses, `0` host paths).

---

## 1. Operating Stance & Hard Lines 1–5 Audit

Built under `docs/APEX_MASTER_STRATEGY.md` §2B, §14, and §14B: push aggressive, legal/grey structural edges (`M7–M10` + live `H1/H2` shield) without watering down signal logic, while keeping Hard Lines 1–5 absolute:

| Hard Line | Status | Enforcement in `m7_m10_expansion_engine.py` |
| --- | --- | --- |
| 1. No creator deception, wash volume, bundled launches by us, or price pushing | **CLEAN** | Trade *against* wash traders (`H1`) and bundlers (`H2`); require official public announcements (`M8`) and public/on-chain telemetry (`M7`, `M9`, `M10`). Zero token-launch, bundling, or wash-volume tooling. |
| 2. Keys, funding, mainnet arming are owner acts alone | **CLEAN** | Zero key/wallet/signing imports (`eth_account`, `solana`, `solders`, `web3`, `ccxt`, `hyperliquid` absent, verified by AST + `security_audit`). |
| 3. Owner approval per live module | **CLEAN** | `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `MEME_DESK_LIVE_ARMED = False` asserted on every risk-increasing path; risk reductions (`reduce_only`, `HALT`, `FLATTEN`, `COVER_SHORT_INTO_DUMP`, `FRONT_EXIT_COPIED_WALLET_OFFLOAD`) are never blocked. |
| 4. Register before real-data runs; never fabricate numbers | **CLEAN** | `real_data_backtested_count = 0`; synthetic verification fixtures are explicitly labeled `SYNTHETIC_VERIFICATION_FIXTURE_NOT_LIVE_PNL`; sealed `2025-01-01+` holdout rows in `data/unlocks` and `data/notices` are never read. |
| 5. Do not degrade running stack | **CLEAN** | Isolated Pure Lane A worktree with 3 strictly new files and zero overlap with any other track (`check_lane_guard.py -> PASS_LANE_A`). |

---

## 2. Math Specs & Fixed Decision Rules

All arithmetic executes in exact `decimal.Decimal` inside an isolated `localcontext(prec=50, ROUND_HALF_EVEN)`. Inputs that are `float`, `bool`, `None`, `NaN`, `Inf`, future-dated, stale, out of range, or Drift-referencing fail closed (`MemeExpansionError`).

### 2.1 Live `H1` / `H2` Shield Wiring (`evaluate_h1_h2_shield`)
Directly invokes `apex.detective_file_h1_h16_engine.evaluate_signal("H1", ...)` and `evaluate_signal("H2", ...)`:
- **`H1` Wash-Volume Veto:** vetoes longs whenever `H1.meme_shield_veto` is `True` (`wash_score_0_100 >= 60` or published busted-MM enforcement). For `M9`, also vetoes whenever `wash_components_0_1["shared_funding"] >= 0.50` (`>= 30%` buyers sharing a funder).
- **`H2` Bundler-Overhang Strict `> 25%` Boundary:** vetoes longs whenever `bundler_overhang_pct > 25` (exact `25%` is **not** vetoed; `25.01%` **is** vetoed), or when `H2` flags active unloading (`SHORT_AHEAD_OF_UNLOAD`).
- **Perp-Listed Fake Short Flip:** when `perp_listed = True` and long entry is vetoed by `H1` and/or `H2`, refuses the long snipe and emits `action = "FLIP_TO_SHORT_CANDIDATE"` (`direction = -1`) routed to `M5` + `H1` and/or `H2` with bounded `target_short_size_multiplier in [0.25, 1.00]`. When `perp_listed = False`, emits `VETO_LONG_BLACKLIST` (`direction = 0`).
- **Short-Cover Behavior (Risk-Reduction Immune):** when `short_open = True` and `H2` emits `COVER_INTO_DUMP` (`bundler_overhang_pct <= 5%` or `unload_supply_pct_per_hour >= 8%/hr`), emits `COVER_SHORT_INTO_DUMP` (`risk_reduction_immune = True`) ahead of all entry gates.

### 2.2 `M7` — Multi-Launchpad Block-0 Sniper (`evaluate_m7_launchpad_sniper`)
- **Primary Launchpads:** `pump.fun`, `raydium_launchlab` (Raydium LaunchLab), `moonshot`, `believe_meteora_dbc` (Believe/Meteora DBC), plus extended cross-chain compatibility (`letsbonk`, `zora`, `clanker`, `four.meme`).
- **Composite Score (`0..100`):**
  - `0.30 * curve_score` (curve migration progress peaking in `15%..85%` + velocity `min(1, velocity / 10)`)
  - `+ 0.30 * buyer_score` (`0.60 * min(1, real_non_bundled_buyers / 40) + 0.40 * real_non_bundled_buyers / total_buyers`)
  - `+ 0.25 * effective_creator_reputation` (`0` if `creator_launches_30d >= 20` or `creator_self_buy_pct > 8%`)
  - `+ 0.15 * safety_lock_score` (`100` iff `liquidity_locked and mint_auth_revoked and freeze_auth_revoked`, else `0`)
- **Cost & Tip Hurdle:**
  - `priority_tip_bp = (priority_tip_sol * sol_price_usd / snipe_notional_usd) * 10000`
  - `total_cost_bp = 2 * venue_fee_side_bp + curve_impact_bp + priority_tip_bp`
  - `net_edge_bp = expected_capture_bp - total_cost_bp`
- **Entry Gates:** `H1/H2` shield clean, `liquidity_locked`, revoked mint/freeze authorities, non-factory deployer (`< 20` launches/30d), creator self-buy `<= 8%`, `real_non_bundled_buyers >= 15`, `creator_reputation_score >= 60`, `priority_tip_bp / expected_capture_bp <= 0.35`, `net_edge_bp >= 50 bp`, and `m7_composite_score >= 65`.

### 2.3 `M8` — CEX-Listing Announcement Sniper (`evaluate_m8_cex_listing_sniper`)
- **Venues & Prior Benchmarks (assumed until live tape recorded):** `upbit_krw` (`1800 bp` base pop, `45 s` optimal chase cutoff, `1200 bp` peak slippage cap), `binance_spot` (`1200 bp`, `30 s`, `900 bp`), `binance_perp` (`750 bp`, `25 s`, `550 bp`), `coinbase` (`650 bp`, `40 s`, `500 bp`), `okx` (`500 bp`, `30 s`, `400 bp`), `bybit` (`450 bp`, `30 s`, `350 bp`).
- **Causality & Public-Only Rule:** announcements with `announced_at_ms > now_ms` return `INVISIBLE_FUTURE_ANNOUNCEMENT` (`visible = False`). Unofficial rumors (`official_announcement = False`) are refused.
- **`H13` Upbit KRW Kimchi Multiplier:** reads `kimchi_premium_pct` from `detective_file_h1_h16_engine.evaluate_signal("H13", ...)`:
  - `upbit_krw`: `1 + clamp(4 * kimchi_premium_pct, -0.25, +0.40)`
  - other CEXs: `1 + clamp(kimchi_premium_pct, -0.10, +0.15)`
- **Latency Decay, Depth Impact & Chase-vs-Fade:**
  - `approved_notional_usd = min(desired_notional_usd, 0.05 * venue_liquidity_depth_usd)` (minimum depth `$50,000`, minimum order `$10`).
  - `total_cost_bp = 2 * (fee_side_bp + bid_ask_spread_bp / 2 + 400 * approved_notional_usd / venue_liquidity_depth_usd)`.
  - `adjusted_pop_bp = base_pop_bp * kimchi_multiplier * exp(-elapsed_seconds / decay_half_life_s)`.
  - **Hard Slippage Refusal:** if `observed_spread_jump_bp > peak_slippage_threshold_bp`, long chase is strictly refused (`REFUSE_CHASE_SLIPPAGE_EXCEEDED`). If `elapsed_seconds > cutoff_s`, perp fade is allowed, and `observed_spread_jump_bp >= 1.20 * peak_slippage_threshold_bp` with `net_fade_edge_bp >= 50 bp`, emits `FADE_POST_SPIKE_SHORT_SHADOW` (`direction = -1`).

### 2.4 `M9` — KOL / Smart-Wallet Copy with Anti-Exit-Liquidity Guard (`evaluate_m9_kol_wallet_copy`)
- **Automatic Front-Exit Trigger (First, Risk-Reduction Immune):** when `position_open = True` and `max(copied_wallet_recent_sell_pct, (initial - current) / initial) >= front_exit_offload_threshold` (default `10%`), immediately returns `FRONT_EXIT_COPIED_WALLET_OFFLOAD` (`exit_fraction = 1`, `risk_reduction_immune = True`) regardless of entry vetoes or stale entry telemetry (while still rejecting future timestamps).
- **Historical Realized Alpha (Net of Copy Lag & Slippage):** requires `>= 5` closed historical trades (`closed_ms <= now_ms`), computes exact time-decayed net alpha (`half_life = 14 days`, `net_bp = gross_return_bp - copy_lag_slippage_bp - fee_bp`), requiring `mean_net_alpha_bp >= 100 bp`, `decayed_net_alpha_bp >= 100 bp`, `net_win_rate >= 0.50`, and `copy_lag_ms <= 3000 ms`.
- **Anti-Exit-Liquidity Vetoes:** rejects wallets with `shared_funder_with_creator = True`, `creator_funding_hops <= 3`, `H1` shared-funder (`>= 0.50`) or wash veto, `H2` bundler overhang `> 25%`, or prior dump-on-followers signature (`>= 2` dumps or rate `> 15%`).
- **Safe Pool-Depth Sizing:** `max_safe_copy_usd = min(desired, 0.02 * pool_depth_usd) * clip(decayed_net_alpha_bp / 500) * net_win_rate`, rejecting if modeled exit impact exceeds `50%` of decayed net alpha.

### 2.5 `M10` — Team / Investor Unlock & `G2` On-Chain Thermal Short (`evaluate_m10_unlock_thermal_short`)
- **Schedule & Causality:** unannounced unlocks (`unlock_announced_ms > now_ms`) return `INVISIBLE_FUTURE_UNLOCK`. Active pre-unlock lead window is `[1 h, 72 h]` before `unlock_timestamp_ms`, requiring `unlock_pct_circulating_float >= 1%`.
- **`G2` Thermal Inflow Confirmation:** routes `UnlockCexInflowEvent` inflows directly through `apex.ground_truth.thermal_and_onchain.score_g2_unlock_inflows` (`min_inflow = $250k`, `vol_ratio >= 5%` or near-unlock `>= 1%` supply within `72 h`). Unconfirmed unlocks skip.
- **Explicit Placebo Window:** computes shifted control bounds `[unlock_ms + 37d - 72h, unlock_ms + 37d]` and supports explicit `is_placebo_window = True` (`PLACEBO_CONTROL_SHORT_SHADOW`) so research studies measure unlock lift strictly against same-coin time placebos.
- **Contemporaneous HL Perp Depth & Carry Sizing:** caps short notional at `min(desired, 0.08 * hl_perp_depth_usd, 0.05 * unlock_notional_usd)` with minimum `$50,000` depth. Charges `2 * (4.5 bp taker + 6.0 bp alt slippage)` plus signed HL funding drag `(-hl_hourly_funding_rate * hold_hours * 10000)` and `borrow_apr_pct` carry; rejects if total carry cost `> 150 bp` or `net_expected_edge_bp < 40 bp`.

---

## 3. Causal `prefix_sha256` Proofs & Negative Leaky Controls

Every module passes suffix truncation, NaN/Inf poisoning, and deterministic shuffling (`seed = 20261130`) with `active_prefix_signals >= 1` AND a verified negative leaky control (`_leaky_evaluate_prefix`) that diverges on both truncation and perturbation:

| Module | `prefix_sha256` (`now_ms = 1796046000000`) | Active Prefix Signals | Prefix Invariant | Negative Leaky Control Caught | Input Origin |
| --- | --- | ---: | --- | --- | --- |
| `M7` | `05951aa8533c353c68caa6775c00dcbfe894b2564101259dbb3b10f1fc528e73` | 2 | `True` | `True` | `SYNTHETIC_VERIFICATION_TAPE` |
| `M8` | `d7fffcfb8eb64249e3f0abae83ec42bc27d6ad4e1e6ec38e8bb90f98cc87bc4e` | 1 | `True` | `True` | `SYNTHETIC_VERIFICATION_TAPE` |
| `M9` | `d6740815269cde685840ad735f71ef1c6b108c9b71faa54a80ea0aca328de5a4` | 2 | `True` | `True` | `SYNTHETIC_VERIFICATION_TAPE` |
| `M10` | `75aacfe0384fbc911915d66c90ebe11f14f5d5f1f15076eff8d0ae3a779817ea` | 2 | `True` | `True` | `LOCAL_UNLOCK_INVENTORY_PLUS_SYNTHETIC_TAPE` |

---

## 4. Honest Local Data Inventory vs Pending Live Feeds

Read-only local discovery via `.git` worktree pointer / `APEX_DATA_DIR` / `APEX_STATE_DIR` (strictly capped before `2025-01-01` to keep registered holdouts sealed):

| Local Source | Observed on This Host | Honest Caveat / Blocker |
| --- | --- | --- |
| `data/unlocks/*.parquet` | **330** files, **1,323** dev-window (`2022–2024`) unlock events `>= 1%` across **140** coins | Current DefiLlama schedules (not point-in-time) and lack contemporaneous `G2` team-to-CEX deposit inflows and HL L2 depth. |
| `data/notices/listings.parquet` | **321** dev-window (`2022–2024`) Binance notices (**110** spot, **211** perp) | Binance-only; lacks second-level execution depth/spread jumps and Upbit/Coinbase/OKX/Bybit feeds. |
| `state/venue_measurements.json` | Fresh public `H13` BTC Upbit Kimchi measurement (`+127.17 bp`, `NEUTRAL`) | Single-asset public sentiment measurement only. |
| **Real-Data Backtests Run** | **`0`** | No live gRPC launchpad stream, live CEX listing WebSocket, real-time KOL tx indexer, or live `G2` CEX-label stream exists on this host; zero P&L is claimed. |

**Exact Blockers to Unblock Shadow Verification Ladder (3–5 day shadow -> owner micro-live approval):**
1. `solana_yellowstone_grpc_laserstream` (Helius/Triton + EU/US VPS) for sub-50ms `M7`/`M9` launchpad and trade events.
2. `jito_block_engine_tip_floor_stream` for live Jito leader schedule and priority tip calibration.
3. `cex_official_listing_announcement_websockets` for second-level Upbit KRW, Binance, Coinbase, OKX, Bybit official notices (`M8`).
4. `kol_smart_wallet_realtime_tx_indexer` for real-time wallet alpha, funding hops, and offload front-exit triggers (`M9`).
5. `g2_team_vc_cex_deposit_thermal_feed` for live team/VC wallet -> CEX deposit alerts paired with point-in-time unlock calendars (`M10`).
6. `hyperliquid_l2_depth_and_funding_recorder` for contemporaneous HL perp L2 depth and funding/borrow sizing (`M7`/`M8`/`M10`).

---

## 5. Reproduce & Verify

```powershell
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD="1"
python -m apex.meme_desk.m7_m10_expansion_engine --now-ms 1796046000000
python -m pytest -q tests/test_wave40h_meme_m7_m10_expansion.py tests/test_wave40a_detective_file_h1_h16.py tests/test_live_reachability.py tests/test_lane_guard.py
python -m apex.security_audit --root .
python scripts/check_lane_guard.py --base feat/agent-desk --head HEAD
```

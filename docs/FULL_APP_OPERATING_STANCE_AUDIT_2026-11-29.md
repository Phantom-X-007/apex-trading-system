# Full-App Operating Stance Audit — `2026-11-29` (Wave 24-A)

> **Mandate:** Re-audit **every existing strategy, engine, standalone bot, Master Strategy desk, paper book, and runtime system** across the entire APEX repository under the **Operating Stance**, **7 Push-Further Levers**, and **Hard Lines 1–5** of [`docs/APEX_MASTER_STRATEGY.md`](APEX_MASTER_STRATEGY.md) (extending Section 14C's `2026-11-21` baseline `d8cb627` and [`docs/SWEEP_14C_LIVE_DELTA_2026-11-29.md`](SWEEP_14C_LIVE_DELTA_2026-11-29.md) through Waves 1–22-B, PRs `#1`–`#291`).
>
> **Audited Repo Revision:** `feat/agent-desk` at `c63673ae` (advancing `a036baa0` with merged Wave 22-A `#290` and Wave 22-B `#291`).
> **Automated Scanner:** `python -m apex.app_stance_auditor --root .` (`apex/app_stance_auditor.py`, Pure Lane A, `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `schema = "apex.app_stance_audit.v1"`).
> **Authoritative Snapshot SHA-256:** `e9b6fcbef6ee3c44be6814070984c72ed40c0cb79047fd613374e064d5f0cff3` (verified deterministic across repeated runs; zero secrets or host paths emitted).

---

## 0. Automated Repo-Wide Scan Summary (`apex.app_stance_audit.v1`)

Running `python -X specialize=0 -m apex.app_stance_auditor --root .` across all 26 audited source scopes (`apex/*.py`, 13 `apex/` sub-packages, `rust/`, all 10 standalone bot folders, and `deploy/`) yields the exact mechanical baseline below:

| Metric | Measured Value (`c63673ae`) | Governance / Stance Implication |
|---|---|---|
| **Total source modules scanned** | **539** (`LANE_A = 471`, `LANE_B = 68`) | Strictly partitioned by `scripts/check_lane_guard.py` (`PASS_LANE_A` / `PASS_LANE_B`). |
| **Execution posture split** | `LIVE_CAPABLE = 32` · `PAPER_SHADOW_ONLY = 392` · `DISARMED_BOT_READY = 58` · `READONLY_AUDIT = 57` | Only the 16 core live files + live/carry/broker helpers sit on money paths; all Wave 1–22 research engines stay strictly offline. |
| **AST live-reachable Python modules** | **164** (from `mainnet.py`, `stack_testnet.py`, `fast_watch.py`, `scripts/fund_tick.py`) | Mechanically verified clean by `tests/test_live_reachability.py` (0 offline leaks). |
| **OMS safety switches (`apex/live/oms_switches.py`)** | **`0 / 21` ON** (`all_ship_off = True`) | **Blocks Track 2 Tuesday DR3–DR7** until owner signs off the 12 DR-required switches. |
| **Sealed MEV Kit (`mev_bot/launch_lock.json`)** | **`18 / 18` files sealed** (`v2.5`, `consistent = True`) | `ApexAtomicFlashExecutor.sol` bytecode SHA-256 **untouched** (`776128b7…2875642`). |
| **Standalone zero-capital bots** | **`10 / 10` disarmed-ready** | Zero default `*_ARMED=1` leaks across all 10 bot codebases & `env.example` templates. |
| **Rust core (`rust/apex-core`) hot-path wiring** | **`wired = False`** (`11` `.rs` files; `hl.rs` optional via `core_bridge.py`) | `30x–700x` verified kernels are **not yet wired** onto live HL or Solana speed hot paths. |
| **Control Center & pending drafts** | **`v21.8.0`** (`apex-shell-v21-8`) · **`156`** pending drafts (`docs/pending/`) | `REGISTRY_TRIALS = 320` (`apex/trials.py`) & `docs/HL_EDGE.md` untouched (protected). |
| **Strategy/desk `prefix_sha256` coverage** | **`6 / 102`** modules under `apex/{strategies,alpha,options,rates,sessions,liq_desk,ground_truth,meme_desk}` | New Wave 21–22 top-level & desk runners enforce `prefix_sha256`; 96 legacy/Wave 1–16 prototypes need `prefix_sha256` before any promotion. |

### Exact Operating Stance Finding Counts (5 Categories)

| Category | Flagged Modules | Meaning Under Operating Stance |
|---|---:|---|
| **(a) `THROTTLED_OR_UNDERSIZED`** | **18** | Artificially throttled (`DD/25%` bind `98.61%`), under-sized (`7%` weekend fade), unstarted (`copy_book`, `whale_exit`), or waiting on switch/demo activation. |
| **(b) `BLOCKED_BY_OWNER_INFRA`** | **78** | Code built & tested; blocked **solely** by named owner accounts, private RPCs, Tokyo / EU-US VPS hosts, or capped hot wallets. |
| **(c) `DUPLICATE_OR_NOISY_VARIANT`** | **18** | Redundant correlated variants (`14` `pm_core`, `13` `full_stack`), `7` offline OMS twins, overlapping super-stacks, and `idea_mill` (`56%` repeat rate) hiding real winners. |
| **(d) `CLEAN_FAILURE_SAVED_MONEY`** | **18** | Empirically failed on real data under fixed bars (`roc_reset`, `buy_the_breakers`, `hour_season` 2026 decay, `xyz_mom`, `stopgrid`, etc.) — **stay closed** (Hard Line 4). |
| **(e) `MISSING_CAUSALITY_OR_HOTPATH_WIRING`** | **110** | Rust `apex-core` off hot path (`11` `.rs` + `core_bridge.py`), home-PC execution lag, S10/S20 plumbing bugs, stale `deploy/README_VPS_FLEET.md`, and legacy strategy modules missing `prefix_sha256`. |

### Scope Breakdown (All 26 Scanned Folders — `539` Modules)

| Scope | Count | Lane | Primary Posture |
|---|---:|---|---|
| `apex` (top-level `.py`) | 253 | Mixed (`LANE_A` + 12 `LANE_B`) | Paper/Research, Core Risk/Ledger & Audits |
| `apex/strategies` | 83 | `LANE_A` | `PAPER_SHADOW_ONLY` (Wave 1–16 engines) |
| `apex/fund` | 58 | Mixed (`ledger*.py` `LANE_B`) | Paper Runners, Routers & Tamper-Evident Ledger |
| `apex/desk` | 22 | Mixed (`execution.py` `LANE_B`) | Live Execution Spine + Offline OMS Twins |
| `apex/live` | 21 | `LANE_B` | `LIVE_CAPABLE` OMS + Read-Only Live Audits |
| `apex/alpha` | 10 | `LANE_A` | `PAPER_SHADOW_ONLY` (4 early-Nov paper sleeves + offline) |
| `apex/carry_exec` | 6 | `LANE_B` | `LIVE_CAPABLE` Binance/HL Pair Executor + Margin Defense |
| `apex/execution` | 4 | Mixed (`brokers.py` `LANE_B`) | Demo/Sandbox Brokers + Offline SOR/TCA |
| `apex/meme_desk` | 4 | `LANE_A` | `PAPER_SHADOW_ONLY` (M1–M10 + H1–H2) |
| `apex/rates`, `sessions`, `liq_desk`, `ground_truth`, `options` | 5 | `LANE_A` | `PAPER_SHADOW_ONLY` (Master Strategy v3 Desks) |
| `rust` (`apex-core/src/*.rs`) | 11 | `LANE_B` | Compiled Fixed-Point / Rounding / Replay / Engine Kernels |
| `mev_bot` (`v2.5`) | 15 | `LANE_B` (sealed `18/18`) | `DISARMED_BOT_READY` (Track 1 Monday + Multi-Chain) |
| 9 Standalone Lane A Node Bots (`sui_mev_bot` … `hypercore_evm_arb`) | 39 | `LANE_A` | `DISARMED_BOT_READY` (Dry-Run Zero-Cap Scanners) |
| `deploy` | 8 | `LANE_A` | Fleet Supervisor, Systemd Unit & Host Launchers |

### Hard Lines 1–5 Verification (All `ENFORCED`)
- **Hard Line 1 (No deception / wash volume / price pushing):** Zero launch-bundling, wash-volume, or oracle-pushing code exists anywhere in the repo; `apex/meme_shield.py`, `apex/liq_desk/cascade_and_radar.py` (`O4`), and `apex/meme_desk/copy_grad_rot.py` (`H1`/`H2`) exclusively detect, defend against, and counter-trade third-party manipulation.
- **Hard Line 2 (Owner alone holds keys, funding & mainnet arming):** `state/mainnet/ARMED` absent; `0/21` switches in `oms_switches.py`; `10/10` standalone bots ship disarmed (`*_ARMED=0`); `apex.security_audit` `7/7 PASS, 0 violations`.
- **Hard Line 3 (Real money needs owner go):** Every live arming step (`APEX_DEPLOY_ARMED=1`, `APEX_MEV_LIVE_ARMED=1`, `ARM MAINNET $30,000`, `MT5` live read-only) remains strictly gated behind explicit owner action.
- **Hard Line 4 (Register before running; never fabricate or loosen bars):** Every Wave 21–22 real-data test (`roc_reset`, `buy_the_breakers`, `hour_season` maker, `S1`/`S2`, `H5`/`H7`, `vol_premium_catbond`, `stop_throttle_study`) was pre-registered in `docs/pending/` and reported failures honestly without re-scoring.
- **Hard Line 5 (Never degrade the running stack):** All Wave 1–24A work ran in isolated worktrees/branches under Two-Lane CI (`check_lane_guard.py`, `test_live_reachability.py`).

---

## A. Live & Testnet Books (`apex/live/*`, `stack_core`, `stack_omni`, `mainnet`, `carry_exec`, `exch_stops`, `oms_switches.py`)

This subsystem holds the **16 core live money-path files** plus `apex/carry_exec/` and `apex/live/oms_switches.py`. Code hardening (Waves 2 & 12: `lookup_first()`, full leverage warmup `LEV_WARM_MAX=45`, unblockable `FLATTEN` on `NaN` equity & Slowloris, exact-`Decimal` NAV/sizing, `0.40%/h` HL cap guard, 4-state `GREEN/AMBER/RED/BLACK` margin defense, unified HYPE spot hedge) is **GREEN**. The bottlenecks holding back real P&L are now **operational, sizing, and throttle plumbing** — textbook Operating Stance Levers 2, 3, 4, 5, and 7:

| Live Component | Exact Current Bottleneck (Measured) | Lever | Concrete Push-Further Action |
|---|---|---|---|
| **Home PC Runtime (`mainnet.py`, `hl_core_exec.py`, `deploy/pc_handover*`)** | PC sleeps overnight (`10.9–16.5h` ledger gaps on 5 of 6 nights); fills land `6–26h` after decision close (S02); Monday `2026-11-16` weights never traded; order books keep only **`~75%`** of scored return (**`25%` implementation shortfall**, S18). | **L3 + L5** | Move HL execution loop to **Tokyo VPS (`ap-northeast-1`)** adjacent to Hyperliquid validators; align orders to decision clock; promote maker-first ALO/split logic from `apex/tuesday_execution_alpha_engine.py` (`#282`) via dedicated Lane B PR. |
| **Carry Signal Lag (`stack_exec.py`, `carry_exec/`)** | Live carry still runs **one day late** (`refresh_carry` `shift(1)`: dev `0.01`, full `0.69`), throwing away `carry_sameday`'s (`#137`) **`SR 1.34`** same-day edge from HL `predictedFundings`. | **L5 + L3** | Start `carry_sameday` forward record immediately on Tokyo VPS; switch live carry to same-day signal on owner go once phase-A coverage clears; pair with `carry_exec` 4-state margin defense & `0.40%/h` cap guard. |
| **Throttle & Exchange Stops (`dynamic.py`, `exch_stops.py`, `stop_throttle_study.py`)** | Legacy continuous `DD/25%` throttle bound **`98.61%`** of dev days (`645/649` in `cap_study`) and flat `10%` stops fired `2,825×` (`691` stops / `420` whipsaws / `366.72 bps` drag in Wave 22-B's 20-coin panel), crushing dev **Sharpe to `-0.1513`**. | **L2 + L4** | **Wave 22-B (`#291`) breakthrough:** `WIDER_ATR_STOP_4X_REGIME_THROTTLE` (`4x ATR(20)` + `BTC < MA200` OR `box_stress >= 100 bp` gate) slashes throttle binding to **`18.64%`** (`-79.97 pp`), cuts stop fires **`95.22%`** (`691 -> 33`, drag `52.43 bps`), and **flips dev Sharpe `-0.1513 -> +1.3239`** (`Calmar 1.67`, CAGR `+46.31%`, beating unthrottled control SR `1.2929` with lower MaxDD `27.73%` vs `30.92%`). Next: merge spec into `HL_EDGE.md`, open locked holdout (`2025-11-11..2026-09-30`) once, then promote via Lane B PR + owner go. |
| **Weekend Fade (`stack_exec.py`, `fade_forward.py`)** | APEX's highest-Sharpe active sleeve (`SR 2.77`, ~50 weekends; forward count live since Sun `2026-11-29`) runs at **`~7%`** of scored size (`0.267` stress × net cap) — too small to earn meaningful P&L. | **L4** | Apply owner's **`2026-11-28` approved Step 1 (`25%`) ramp** (`25% -> 50% @ 6 wk -> 100% @ 12 wk`, automatic step-down on 2× `<-2%` weeks or `>10%` DD) via dedicated Lane B PR, paired with Coupling #11 (`O2` cascade veto) & Coupling #4 (`TWAP` veto). |
| **5× Testnet Carry & Mainnet Pilot Shape (`stack_testnet.py`, `mainnet.py`)** | Opposite error on testnet: `CORE_CARRY_MULT = 5.0` is `3.33×` untested leverage (P1). On mainnet pilot, the `5%` per-coin cap clips `27/32` carry legs into an untested equal-weight book (S01). | **L4 + L5** | Right-size testnet carry to evidence-backed leverage; make mainnet pilot match tested `pilot_twin` (`#139`) shape before arming `$30,000`. |
| **`apex/live/oms_switches.py` (`0 / 21` ON)** | All 21 switches ship `False`. Without the **12 DR-required switches** + `exch_stops=true`, Track 2 drills **DR3–DR7 FAIL** (`docs/TUESDAY_GO_LIVE_RUNBOOK.md` §2.1). | **L7 + L3** | Owner signs off the **safe 12-switch subset** (`FRESH_MID`, `EXIT_BAND`, `FUNDING_STOP_BY_LEVERAGE`, `TRANSFER_ADJUST`, `FOREIGN_WATERMARK`, `FOREIGN_HALT_REDUCE`, `FLATTEN_WITHOUT_HYPE`, `BAK_TRIP_STICKY`, `DAY_STOP_ACROSS_GAP`, `CARRY_NET_CAPS`, `CANONICAL_SPOT_ONLY`, `PARTIAL_ACCOUNT_READ`) + `exch_stops=true`, runs 24h clean testnet soak + fresh dry run -> `ARM MAINNET $30,000`. |

---

## B. Paper & Research Strategies (`apex/strategies/*`, `apex/alpha/*`, `apex/options/*`, `apex/fund/*`, `apex/*.py`)

Across `392` `PAPER_SHADOW_ONLY` modules (`83` in `apex/strategies/`, `58` in `apex/fund/`, `10` in `apex/alpha/`, `1` in `apex/options/`, plus top-level studies) and `156` pending drafts, Operating Stance discipline separates the estate into **four crisp buckets**:

### B1. Push & Upgrade Immediately (High Expected Profit / Hour)
1. **`crypto_book` (`apex/live/crypto_book.py`, `$102.6k` from `$100k` paper):** Currently ranks its carry leg on **HL funding**, where the rule scored `SR 0.07` (Cluster 42). **Lever 6:** Register and switch the carry ranking feed to **Binance funding** (where the signal actually lives, `SR 1.34`).
2. **`stack_dyn` & `stack_combo` (`apex/live/dynamic.py`):** Current admission rule passes a zero-edge sleeve **`34–40%`** of the time (S07). **Lever 2:** Tighten the admission bar (and fix stale `registry.py` S13 description) so genuine winners stand out instead of getting diluted by coin-flip sleeves.
3. **`copy_book` (`#284`, `apex/copy_book.py`) & `whale_exit` (`#281`, `apex/whale_exit.py`):** Built and S05 coverage-fixed, sitting unstarted despite zero account blockers (public HL `wallet_book` feeds). **Lever 3:** Start both forward shadow runners **now** — they are the Hyperliquid twin of Meme Desk `M3` and direct cohort inputs into `O2` liquidation mapping.
4. **`vol_premium_catbond` (`apex/vol_premium_catbond.py`, Wave 22-B `#291`, Track F #4):** Supersedes `#118` (`SR 1.13`, failed `22.3%` MaxDD / `50%` MC95). Wave 22-B proved `12d` OTM wings + `0.5×` vol target + calm-uptrend/box gate slashes matched-cost MaxDD **`22.13% -> 6.41%`**, worst day **`-4.14% -> -0.36%`**, worst week **`-16.48% -> -1.97%`**, preserving **`SR 2.71`** and book-less-control weekly **`t = +3.63`**. Crucially, paying conservative `+15%/+10%` assumed wing skew across 4 taker legs turns net Sharpe negative (`-1.06`) — **Lever 3 + L6:** Holdout (`2025-07..2026-09`) stays LOCKED until **owner opens a Deribit account** and we evaluate `price_iron_condor_from_quotes()` on **real Deribit combo/maker orderbooks**.
5. **`H7` Funding-Cap Convergence (`apex/detective_funding_loops.py`, Wave 22-A `#290`):** Real-data audit across 30 overlap coins proved extreme funding strongly reverts within 24h (`86.9%` HL `>=5 bp/h`, `93.0%` BN `>=20 bp`, `100%` on hard-cap hits), **BUT unhedged directional perp fades lose catastrophically** (`-327.89 bp` at `>=5 bp/h`, `z = -3.04`) because spot trends into the perp! **Lever 6:** Enforce **delta-neutral perp-vs-spot basis execution ONLY** (never unhedged directional perp fades). Likewise, `H5` HL 8h settlement drift (`+4.00 bp` gross, `SR +1.85`, beats control `z = +2.46`) turns negative at 2x base maker (`-2.00 bp`) -> restrict `H5` to **VIP / rebate maker tiers**.
6. **Plumbing Fixes & Unblocked Re-Trials:**
   - **`rotation_calm` (`apex/fund/hl_shadow.py`, S10):** Unexplained `-12.25%` single-day drop (`2026-11-20`, non-canonical `XMR1 Wagyu.xyz` `-99.86%` depeg) -> fix `spot_markets` identity check + enable `CANONICAL_SPOT_ONLY` + restate and restart forward record.
   - **`statarb_band` (`apex/statarb_band.py`, S20):** Fix `judge(..., 0)` holdout-control omission and whole-sample trade-count print bug, then keep parked (`-2.33` holdout).
   - **`lead_lag` (`C243`):** Run maker-only / VIP-rebate re-test (Track F #7 / `H3`).
   - **`absorb_gate` (`#209`):** Lock lifted by owner `2026-11-28`; register fresh-data-only opposite trial.
   - **`holiday_fade` (`#131`) & `lockup_short` (`#296`):** Expand `holiday_fade` to HK/Korea/India/Middle-East closure calendars (months instead of 2028) and feed `lockup_short` from G2's team-wallet CEX inflow stream (`M10`/`H9`).
   - **Idea Mill `VENUE` Re-Triage (`docs/IDEA_TRIAGE.md`):** Re-triage the **9 parked `VENUE` families (`47` entries)** now that Solana, Deribit, OKX, Bybit, Polymarket, and MT5 demo are approved (`kimchi_arb_upbit -> H13`, `product_yield_hedged -> R2`, `stable_peg`/`staked_discount -> I2`, `cfd_triple_swap -> MT5 demo`, `binance_spot_basis`/`okx_binance_gap -> H15`/cross-venue).

### B2. Prune Duplicate & Noisy Variants (Stop Hiding Real Winners)
- **`14` correlated `pm_core` / `multi` variants (`apex/hl_pm.py`)** and **`13` correlated `full_stack` variants (`apex/fund/hl_shadow.py`)** carry weak bars (`P0 = 0.30–0.50` — ~3+ false CANDIDATEs by chance). Judge family-wise and retain only the top 1–2 canonical representatives.
- **`stack_best`** holds 3 picks that failed their own tests (S19): keep strictly labelled as owner's experimental book, **never** counted as promotion evidence.
- **`7` Offline OMS Twins** (`apex/ops_reconcile.py`, `apex/desk/{external_settlement_reconciler,ws_order_lifecycle_mirror,priority_ratelimit_governor,cex_adapters,intafaced_adapter,venue_spine}.py`) and **redundant composite super-stacks/super-engines** (`apex_grand_combined_main_stack`, `apex_prime_superstack`, `omni_market_unified_stack`, `max_profit_live_blueprint`, `builder_markets_super_engine`, `founder_chassis_gold_stable_arb_engine`, `shock_seasonality_whale_twap_engine`): clearly tagged `DUPLICATE_OR_NOISY_VARIANT` so no agent mistakes an offline twin for a live fix.
- **`apex/idea_mill.py`:** `56%` (`296/530`) of queued entries re-propose already-settled `HL_EDGE` questions; feed the closed-family list + Master Strategy §9 desk map into the generator.

### B3. Cleanly FAILED on Real Data & Saved Money (Hard Line 4 — Keep Closed!)
Per Hard Line 4, **"a test that fails has saved money."** Never re-score these with looser bars:

| Closed Study / Module | Verified Real-Data Result | Verdict & Only Valid Next Move |
|---|---|---|
| **`apex/roc_reset.py` (V1, `#289`)** | Crypto dev `SR 1.059` (`0.70` corr with `ma50_trend`) -> holdout opened once & **FAILED** (`SR -0.401`, late `-0.599`, 2x `-0.477`; 2025 `-1.48`); ETF **FAILED** dev (`-0.202`) after `GLD_D1.csv` 2010-04-15 & `CPER` bar-hygiene fix. | **CLOSED solo.** Only registered carry/wallet couplings (NOT BTC-MA200, which was >0 on 73% of 2025) + MT5 D1 export. |
| **`apex/buy_the_breakers.py` (inv `#141`, `#289`)** & **`apex/shock_cross.py` (`#141`)** | `141` dev `t -5.51`; owner lifted lock -> exact inverse opened 141's holdout once (`29` events) & **FAILED** (`+0.081%/event`, `t = 0.26`, double cost `-0.111%`, daily SR `0.18`). | **CLOSED taker family.** Optional strictly forward-only maker paper watch on live HL (`1.5 bp`: `+0.242%`, `t 0.77` holdout / `2.80` dev). |
| **`apex/hour_season.py` (`#241` + Wave 21-C `#286`)** | Maker re-run rescued `2020–2023` (`ETH [21,22]` `-0.19 -> +0.74`, VIP `+1.20`), **but decayed/inverted across all 3 books in 2026** (`y2026` & `live_hl` negative). | **CLOSED multi-period.** Real 2026 alpha decay caught honestly; S3 `21-22 UTC` survives only as a VIP `0 bp` monitoring reference. |
| **`apex/xyz_mom.py` (`#130`)** | Both signs of the 5-day `xyz` momentum rule lose. | **CLOSED** (no inverse exists). |
| **`apex/strategies/stopgrid*.py` (`stopgrid-2026-11-26`)** | 567-config/stream vendor straddle-pyramid EA lost on every stream (only `314 / 7,938` tick runs net-positive; lost before fees on HL). | **CLOSED** (optional zero-capital `XYZ100` replay observation only while growth-mode fees last). |
| **`apex/cascade_fade.py` (`C244`)** | Fading liquidation cascades fails ("cascades continue"). | **INVERTED (L1)** into `apex/liq_desk/cascade_and_radar.py` (`O2`). |
| **`apex/futures_delist.py` (`#140`)** & **`apex/meme_perps.py` (`#117`)** | Futures delisting (`t -1.09`) and generic meme-perp carry/trend failed. | **RE-ROUTED (L6)** to `H10` CEX spot delistings (`flow_calendar_desk.py`) and `M5` on-chain rot (`meme_desk/`). |
| **`dispersion_rev` (`#136`), `statarb_band` (`#295`), `event_blacklist` (`#128`), `peak_skip` (`#129`), `rebalance_clock` (`#294`), `cap_switch` (`#282`)** | Clean negative / null real-data results (`statarb_band` holdout `-2.33`). | **CLOSED** (fix S20 control-print bug in `statarb_band.py`, stay parked). |

### B4. Causality Proof Coverage Audit (`GROUND_TRUTH.md` §6.5)
Our AST scanner checked all `102` modules across `apex/{strategies,alpha,options,rates,sessions,liq_desk,ground_truth,meme_desk}`: only **`6 / 102`** embed explicit `prefix_sha256` causality proof hooks inside the module (while all Wave 21–22 top-level studies `roc_reset`, `buy_the_breakers`, `weather_markets`, `detective_funding_loops`, `flow_calendar_desk`, `vol_premium_catbond`, `stop_throttle_study` do embed `prefix_sha256`). Any legacy Wave 1–16 strategy prototype selected for promotion **must** add a `prefix_sha256` future-permutation proof before touching real-data validation.

---

## C. All 10 Standalone Zero-Capital Bots (`mev_bot` v2.5 + 9 Node ESM Bots)

All **10** standalone zero-capital bots are built, unit-tested, and mechanically verified **`10 / 10 DISARMED_BOT_READY`** (zero default `*_ARMED=1` assignments across source and `env.example`). Total Monday launch budget is **`$171–$211`** with **`$0` trading collateral** (worst-case blast radius strictly capped at hot-wallet gas float).

| # | Bot Folder | Lane | Model | Host Region | Venues / Protocols | Rollout Stage | Exact Owner Unblock |
|---:|---|---|---|---|---|---|---|
| 1 | **`mev_bot/` (`v2.5`, `18/18` sealed)** | **Lane B** | **`$0` Collateral Immediate Cashflow** *(+ Plasma passive watchdog)* | **Tokyo (`ap-northeast-1`)** | HyperEVM (`999`): 31 pools + Morpho `12/12` + HyperLend `779k` + WOOFi PMM + Felix CDP + `chains.mjs` (Avax `43114`, X Layer `196`, Flare `14`, Plasma `9745` watchdog, Robinhood `4663`, Arc `5042`) | **Monday `2026-11-30` Track 1** (HyperEVM first; Avax/XLayer/Flare Wk 2–3) | Tokyo VPS + separate `APEX_HYPEREVM_RPC_URLS` & `APEX_HYPEREVM_INDEX_RPC_URL` + hot deployer (`0.05–0.10 HYPE`, HyperCore active) + hot operator (`1.5–2.0 HYPE`, `<= $100` DR1 cap) -> 24h dry-run -> `deploy:live` -> delete deployer key -> `APEX_MEV_LIVE_ARMED=1` (then `APEX_FELIX_LIVE_ARMED=1`). |
| 2 | **`pga_gas_optimizer/`** | Lane A | **Telemetry Calibrator Support** | **Tokyo** | Pure-PGA chains (`999`, `43114`, `196`, `14`, `9745`) Nash tip & multi-RPC head-race monitor | **Monday `2026-11-30` Companion** | Shares Tokyo VPS + `>= 2` private RPCs/chain to feed tip calibration to `mev_bot`. |
| 3 | **`hypercore_evm_arb/`** | Lane A | **`$0` Collateral Immediate Cashflow** | **Tokyo** | HyperCore `<->` HyperEVM (`999`) L1Read precompile & cross-pool lag arb (`#281`) | **Week 1–2 Tokyo Shadow -> Live** | Shares Tokyo VPS + private HyperEVM RPC; run dry-run soak alongside `mev_bot`, then promote execution via Lane B PR. |
| 4 | **`sol_jito_bot/`** | Lane A | **`$0` Collateral Immediate Cashflow** | **Frankfurt / AMS / NY** *(NOT Tokyo)* | Solana: Kamino, MarginFi, Save, Drift flash-liq + Sanctum LST CLMM + Jito tip engine (`sendBundle` currently hard-blocked) | **Week 1–2 Solana Speed Stack** | Frankfurt/AMS/NY VPS + Helius Business or Triton Yellowstone gRPC + Jito Block Engine + capped Solana hot wallet (after 7d shadow soak). |
| 5 | **`sui_mev_bot/`** | Lane A | **`$0` Collateral Immediate Cashflow** | **Tokyo** | Sui Mainnet (`35834a8a`) zero-contract PTB flash-arb & liquidation | **Week 2 Tokyo Expansion** | Private Sui gRPC/GraphQL RPC (public JSON-RPC retired) + `1.00 SUI` operator floor. |
| 6 | **`keepers_evm/`** | Lane A | **`$0` Collateral Immediate Cashflow** | **Tokyo** | Ethereum (`1`) Curve PegKeeperV2 & Sky `Dog.bark`/`Clipper.redo`; Base (`8453`) Avantis | **Week 2 Tokyo Expansion** | Private Alchemy/QuickNode ETH + Base RPCs + capped ETH gas floor. |
| 7 | **`evm_hidden_edges_bot/`** | Lane A | **`$0` Collateral Immediate Cashflow** | **Tokyo** | Ethereum & Base: Uniswap Firepit basket, Morpho PreLiq, Euler EVC | **Week 2 Tokyo Expansion** | Private ETH + Base RPCs + per-deployment address check in dry-run soak. |
| 8 | **`univ4_fluid_bot/`** | Lane A | **`$0` Collateral Immediate Cashflow** | **Tokyo** | EVM (ETH/Arb/Base): UniV4 Singleton, Fluid DEX/Vault liq, RedStone Atom OEV | **Week 2–3 Tokyo Expansion** | Private ETH/Arb/Base RPCs + RedStone Atom OEV bond economics check. |
| 9 | **`oracle_rebase_bot/`** | Lane A | **`$0` Collateral Immediate Cashflow** | **Tokyo** | EVM: Pyth/Chainlink oracle-lag (`O3`), ERC-4626 rebase-block, Pendle | **Week 2–3 Shadow (`O3`)** | Private EVM RPCs + per-protocol terms check (flag once) + 7d shadow lag-distribution log. |
| 10 | **`stablecoin_depeg_bot/`** | Lane A | **Passive Crash / Depeg Watchdog** | **Tokyo** | Multi-chain EVM: Curve StableSwap-NG & Maker/Sky PSM depeg scanner (`I2`/`H15`) | **Week 2–3 Passive Watchdog** | Private EVM RPCs + verified solvent on-chain redemption rail (never buy unbacked/insolvent depegs). |

### Exact Monday `2026-11-30` -> Week 3 Rollout Sequence
1. **Monday `2026-11-30` (Tokyo VPS #1):** Bootstrap `setup_tokyo_vps.sh` + Tailscale SSH -> verify `18/18` launch lock (`776128b7…2875642`) -> run `mev_bot` (`hyperevm_ws_keeper`) + `pga_gas_optimizer` + `hypercore_evm_arb` in 24h dry-run soak -> verify `DR1/DR2/DR8 PASS` -> owner executes `APEX_DEPLOY_ARMED=1 npm run deploy:live` -> delete deployer key -> arm `APEX_MEV_LIVE_ARMED=1` (then Felix CDP separately).
2. **Week 1–2 (EU/US VPS #2 — Frankfurt/Amsterdam/NY):** Stand up the shared Solana Speed Stack running `sol_jito_bot` (`O1`) + `apex/meme_shield.py` / `apex/meme_desk/` (`M1–M5`) shadow soak against live Yellowstone gRPC + Jito block engine.
3. **Week 2 (Reuse Tokyo VPS #1 via `deploy/fleet_supervisor.mjs`):** Add one dry-run sleeve at a time under `GLOBAL_HALT` supervision — `mev_bot/multichain_evm_keeper.mjs` (`Avalanche 43114` `0.50 AVAX`, `X Layer 196` `0.10 OKB`), `sui_mev_bot` (`1.00 SUI`), `keepers_evm`, `evm_hidden_edges_bot`.
4. **Week 3 (Reuse Tokyo VPS #1):** Add `Flare 14` (`250 FLR`), `univ4_fluid_bot`, `oracle_rebase_bot` (`O3` lag log), plus **passive crash/depeg watchdogs only** (`Plasma 9745` `PASSIVE_CRASH_WATCHDOG` and `stablecoin_depeg_bot`; keep `Robinhood 4663` & `Arc 5042` discovery-only).

---

## D. All 10 Master Strategy Desks (§9 Desk Map)

Every single desk in [`docs/APEX_MASTER_STRATEGY.md`](APEX_MASTER_STRATEGY.md) §9 now has shipped, tested code on `feat/agent-desk` (`c63673ae`):

| # | Desk | Primary Modules on Disk | Current Readiness | Exact Next Step (Owner / Agent) |
|---:|---|---|---|---|
| **1** | **Trend** | `apex/roc_reset.py`, `apex/bayes_v2.py`, `apex/fund/ma_trend.py`, `apex/stop_throttle_study.py` | `bayes_band` live (`0.91` 2020–26, 2025 `-0.53`); **V1 `roc_reset` cleanly FAILED** (`-0.401` holdout, `-0.202` ETF); Wave 22-B `4x ATR + regime throttle` flipped dev SR **`-0.1513 -> +1.3239`**. | Unlock Wave 22-B holdout & promote `4x ATR + regime throttle` (Lane B PR + owner go); export MT5 D1 for V1 Universe 3; test carry/wallet couplings only. |
| **2** | **Carry** | `apex/live/stack_exec.py`, `apex/carry_exec/*`, `apex/live/crypto_book.py`, `apex/cross_venue.py` | Running (day-late); `carry_exec` margin defense + `0.40%/h` cap guard + HYPE unified hedge shipped. | Start `carry_sameday` (`#137`, SR `1.34`) forward -> live switch on Tokyo VPS; re-rank `crypto_book` on Binance funding; fetch Bybit/OKX archives from Tokyo VPS. |
| **3** | **Fade & Shocks** | `apex/fade_forward.py`, `fade_cross_only.py`, `fade_residual.py`, `fade_index_hedged.py`, `apex/buy_the_breakers.py` | Weekend fade running at **`~7%`** (SR `2.77`, fwd since `2026-11-29`); **`buy_the_breakers` cleanly FAILED** taker holdout (`t 0.26`, 2x `-0.111%`). | Apply owner-approved **Step 1 (`25%`) weekend fade ramp** (Lane B PR) + wire `O2`/`TWAP` vetoes; keep taker `shock_cross` closed. |
| **4** | **Meme (`M1–M10`, `H1–H2`)** | `apex/meme_shield.py`, `apex/meme_desk/{recorder,sniper_engine,copy_grad_rot,shadow_runner}.py` | **Built & tested (`#283`, 136 tests);** synthetic fast gate **`3.88 ms` median / `4.30 ms` p95** (`< 50 ms` target). | **Owner:** Frankfurt/AMS/NY VPS + Helius/Triton gRPC + Jito -> 3–5d live slot shadow -> capped Solana hot wallet for micro-live. |
| **5** | **Liquidation & Oracle (`O1–O4`)** | `apex/liq_desk/cascade_and_radar.py`, `mev_bot/` v2.5, `sol_jito_bot/`, `keepers_evm/`, `evm_hidden_edges_bot/`, `univ4_fluid_bot/`, `oracle_rebase_bot/` | **Track 1 `mev_bot` launch-ready;** `O2` cascade-follow & `O4` Mango/JELLY radar built (`#284`). | Launch `mev_bot` Monday on Tokyo VPS; promote `O4 APEX_SELF_DEFENCE_NO_HOLD` live veto (Lane B PR); wire live `wallet_book` into `O2` shadow; run `sol_jito_bot` on EU/US VPS. |
| **6** | **Rate (`R1–R3`)** | `apex/rates/usd_rate_map.py`, `apex/treasury_yield_engine.py` | **Built & tested (`#286`);** exact-Decimal European linear SPX/Deribit box pricer, 4%/yr arb, box-stress leverage cut, R3 `<=50%` financing. | **Owner:** open IBKR (portfolio margin) + Deribit accounts -> run 14-day hourly `R1` recorder + Control Center table -> R2/R3 paper. |
| **7** | **Ground-Truth (`G1–G3`)** | `apex/ground_truth/thermal_and_onchain.py` | **Built & tested (`#284`);** point-in-time G1/G3 AI DC thermal/grid + G2 5-stream on-chain thermal camera. | Start **G2 live on-chain streams NOW** (zero blockers; feeds `M5` & `M10`); owner completes free Google Earth Engine / USGS sign-up for G1 Landsat/ECOSTRESS. |
| **8** | **Session (`S1–S3`)** | `apex/sessions/session_desk.py`, `apex/hour_season.py` | **Measured on real data (`#286`):** `hour_season` 2026 decayed (FAIL); S1 confirmed `+19.3%/yr` gross ON spread eaten by `~10.1%/yr` HL `xyz` funding; S2 maker SR `+0.43` (285d cap). | Export IC Markets **MT5 demo** D1/H1 history for zero-perp-funding multi-year S1/S2 runs; restrict S3 `21–22 UTC` to VIP `0 bp` maker tier. |
| **9** | **Weather / Prediction (`I2`, `H16`)** | `apex/weather_markets.py`, `apex/prediction_arb_engine.py` | **Built & tested (`#284`);** NOAA GFS/NBM + ECMWF ensemble bucket pricer, fractional Kelly caps, Brier Skill Score. | Start daily public NOAA/ECMWF + Polymarket CLOB **shadow recorder NOW** (zero blockers); owner resolves Polymarket/Kalshi jurisdiction before micro-live. |
| **10** | **Flow & Detective (`H1–H16`, TWAP, Depeg)** | `apex/detective_funding_loops.py`, `apex/flow_calendar_desk.py`, `apex/twap_lifecycle.py`, `stablecoin_depeg_bot/` | **Built & measured (`#290`):** H5 gross `+4.00 bp` (needs VIP maker); **H7 delta-neutral basis ONLY** (directional `-327.89 bp`); H9–H13, TWAP-follow & solvent depeg-with-redemption built. | Unblock Bybit/OKX archives on Tokyo VPS for H6/H7 basis & H8; wire Coupling #4 TWAP veto onto weekend fade; deliver H3/H4 feasibility memo before staking. |

---

## E. Core Systems (`rust/apex-core`, Control Center `v21.8.0`, `deploy/fleet_supervisor.mjs`, Data Recorders, MT5 Demo)

| Core System | Measured Status (`c63673ae`) | Push-Further Upgrade |
|---|---|---|
| **Rust Core (`rust/apex-core` + `apex/core_bridge.py`)** | `11` `.rs` files (`30x` `flow_mm`, `700x` `_depth_imbalance`, exact Decimal `hl.rs`, integer `engine.rs`), **but `rust_hot_path_wired = False`** — optional `APEX_RUST_CORE=0` fallback, zero live HL or Solana speed-stack imports. | Run `python -m apex.rust_build` on Tokyo & EU/US VPS, verify parity bench, wire `hl.rs`/`book.rs` onto live HL order/book hot paths (Lane B PR), and extend the crate into the Solana Yellowstone gRPC -> Meme Shield -> Jito bundle hot path. |
| **Control Center (`v21.8.0`, `apex-shell-v21-8`)** | 23 verticals, 7 layouts, Zero-Cap War-Room, Tuesday Go-Live Banner, strict CSP `'self'`, zero CDN, `OWNER_ONLY 403` isolation (`7/7` security audit). **Gap:** Audit A9 phone kill-switch / Telegram alerting still open. | Wire Telegram alert bot + phone tap kill-switch directly to `state/mainnet/HALT` & `state/paper/GLOBAL_HALT` (keeping per-trade approvals OFF once a module has owner go so speed stays intact), plus surface the live `R1` USD Rate Map table. |
| **VPS Fleet Supervisor (`deploy/fleet_supervisor.mjs`, `#287`)** | Hardened dependency-free Node 22 supervisor managing all 10 bots with `GLOBAL_HALT`, deadman watchdogs, crash-loop quarantine, secret scrubbing, triple-lock arming, and `deploy/systemd/apex-mev-fleet.service`. **Catch:** `deploy/README_VPS_FLEET.md` still falsely states `hypercore_evm_arb` is `"not built yet"` and `APEX_MASTER_STRATEGY.md` is untracked — both are already merged (`#281`, `#285`)! | Update `deploy/README_VPS_FLEET.md` immediately before Monday VPS install so operators include `hypercore_evm_arb` in Tokyo's `APEX_FLEET_ONLY` dry-run plan. |
| **Data Recorders & Zero-Copy Lake (`data_catalog.py`, `telemetry_spine.py`)** | `15.9+ GiB` local lake + DuckDB SQL workbench + `replay_harness.py` shipped, **but** home PC cannot resolve OKX DNS and sleeps overnight; zero live server-side recorders running yet. | Run continuous server-side recorders on **Tokyo VPS** (Bybit/OKX funding/klines, HL `wallet_book` / TWAP / `gate_recorder`, Deribit/IBKR hourly `R1`, NOAA/Polymarket `I2`, G2 on-chain) and **EU/US VPS** (Solana Yellowstone gRPC `meme_recorder`). |
| **MT5 Demo (`apex/execution/brokers.py`, `#149`)** | `MT5Broker` demo-only guard shipped (`#149`), owner approved IC Markets demo trading on `2026-11-28` (live MT5 strictly read-only), but `data/mt5_d1/` export not yet populated. | Owner opens IC Markets demo account & exports D1/H1 history + broker swaps -> unlocks multi-year zero-perp-funding `S1`/`S2`, `V1` Universe 3, and `cfd_triple_swap` forward demo runs. |

---

## F. Ranked Top-15 Immediate Profit-Per-Hour Execution Queue

Ranked strictly by expected net profit per hour of owner + engineering work, honoring all 7 Push-Further Levers and Hard Lines 1–5 (synchronized 1:1 with `apex/app_stance_auditor.py` `top_15_actions`):

| Rank | Action | Lever | Owner vs Agent | Exact Unblock / Deliverable | Expected Profit / Risk Impact |
|---:|---|---|---|---|---|
| **#01** | **Launch Track 1 Monday Zero-Capital HyperEVM MEV (`mev_bot` v2.5) on Tokyo VPS** | `L3` | **Owner Action** | `$171–$211` budget: Tokyo VPS + separate `APEX_HYPEREVM_RPC_URLS` & `INDEX_RPC` + hot deployer (`0.05–0.10 HYPE`) + hot operator (`1.5–2.0 HYPE`, `<= $100` DR1) -> 24h soak -> `deploy:live` -> `APEX_MEV_LIVE_ARMED=1` (+ Felix). | Immediate **`$0`-collateral** atomic flash-arb & liquidation cashflow across 31 pools + Morpho `12/12` + HyperLend `779k` + Felix CDP. |
| **#02** | **Move HL Runtime to Tokyo VPS + Switch Live Carry to `carry_sameday` (`#137`) & Cure 25% Execution Shortfall** | `L5` | **Joint (Owner + Lane B)** | Owner provisions Tokyo VPS & approves live signal switch post phase-A coverage; Lane B PR wires `carry_sameday` + `tuesday_execution_alpha_engine.py` ALO/split execution on decision clock. | Recovers `carry_sameday` **`SR 1.34`** (vs `0.01` day-late), ends `10.9–16.5h` PC sleep gaps & missed Mondays (S02), cuts `25%` shortfall (S18). |
| **#03** | **Owner Sign-Off on 12 DR-Required `oms_switches.py` Flags + `exch_stops=true` + 24h Testnet Soak (Track 2)** | `L7` | **Lane B + Owner** | Owner approves flipping 12 DR3–DR7 switches (`0/21` ON today) + `exch_stops=true`, confirms NTP sync, clean 24h testnet soak, DR1–DR8 `PASS`, `pilot_twin` parity -> `ARM MAINNET $30,000`. | Unblocks Tuesday Track 2 funded HL mainnet launch (`$30k -> $60k -> $100k` ladder) with full catastrophe defense. |
| **#04** | **Promote Wave 22-B `4x ATR(20)` + `BTC-MA200/Box` Regime Throttle to Live Books (Track F #5)** | `L2` | **Lane B + Owner** | Code owner merges `stop_throttle_regime_study.md` into `HL_EDGE.md` & opens locked `2025-11..2026-09` holdout once; if green, Lane B PR updates `dynamic.py` & `exch_stops.py` on owner go. | Wave 22-B dev proof: **flips Sharpe `-0.1513 -> +1.3239`** (`Calmar 1.67`), cuts throttle bind `98.61% -> 18.64%` & stop whipsaws `95.22%`. |
| **#05** | **Switch Weekend Fade from `~7%` to Owner-Approved Step 1 (`25%`) Ramp + Wire O2/TWAP Vetoes** | `L4` | **Lane B + Owner** | Lane B config PR applies 2026-11-28 owner Step-1 (`25%`) ramp (`50%`/`100%` forward ladder from `2026-11-29`) + Coupling #11 (`O2` cascade veto) & Coupling #4 (`TWAP` veto). | Right-sizes APEX's highest-Sharpe sleeve (`SR 2.77`, 50 wk) from meaningless `7%` exposure while filtering cascade & TWAP traps. |
| **#06** | **Provision Frankfurt/AMS/NY VPS + Helius/Triton gRPC + Jito for Solana Speed Stack (`sol_jito_bot` + Meme Desk `M1–M5`)** | `L3` | **Owner Action** | EU/US VPS (NOT Tokyo) + Helius Business/Triton Yellowstone gRPC + Jito Block Engine -> 3–5d Meme Desk shadow & 7d `sol_jito_bot` shadow -> capped Solana hot wallet for micro-live. | Single co-located stack unlocks `$0`-collateral Solana flash-liquidations (`O1`) AND aggressive Meme Desk `M1–M5` (`3.88 ms` synthetic shield). |
| **#07** | **Deploy VPS Fleet Supervisor for Week 2 Zero-Capital Multi-Chain Bots (Avax/XLayer/Flare/Sui/ETH/Base/HyperCore)** | `L3` | **Joint (Owner + Agent)** | Reuse Tokyo VPS via `systemd apex-mev-fleet` + private RPCs + gas floors (`0.50 AVAX`, `0.10 OKB`, `1.00 SUI`, `250 FLR`, ETH); add one sleeve at a time; keep `Plasma 9745` passive watchdog only. | Scales `$0`-collateral flash-arb & protocol-keeper cashflow across 8+ chains with unified `GLOBAL_HALT` & zero added VPS cost. |
| **#08** | **Promote `O4` Manipulation Radar Self-Defence Veto + Start `copy_book` (`284`), `whale_exit` (`281`) & `O2` Cascade Shadow** | `L1` | **Agent (Lane A + Lane B veto)** | Start public-feed shadow runners for `copy_book`, `whale_exit`, and `O2` HL liquidation map immediately; wire `O4 APEX_SELF_DEFENCE_NO_HOLD` into live HL guard via Lane B PR. | Protects live HL capital from JELLY-style force-settlement immediately & collects forward data for `O2` (inverse of `C244`) and HL `M3`. |
| **#09** | **Open Deribit + IBKR Accounts to Activate Rate Desk (`R1–R3`) & Re-Test `vol_premium_catbond` on Real Combo/Maker Quotes** | `L6` | **Owner Action** | Open Deribit account (real 4-leg combo/maker book & linear USDC boxes) + IBKR portfolio-margin account (SPX boxes) -> 14d `R1` recorder + re-verify `vol_premium_catbond` before unlocking holdout. | Unlocks ~4–5% box financing / idle-cash lending AND real-chain verification of wing-hedged cat-bond vol selling (MaxDD `22.13% -> 6.41%`, `t +3.63`). |
| **#10** | **Re-Rank `crypto_book` on Binance Funding, Prune 27 Noisy Variants, Tighten `stack_dyn` & Fix S10/S20 Bugs** | `L2` | **Agent (Pure Lane A)** | Switch `crypto_book` carry rank to Binance funding (`SR 1.34`), prune 14 `pm_core` + 13 `full_stack` variants, tighten `stack_dyn` (S07), fix `rotation_calm` (S10) & `statarb_band` (S20), re-triage `VENUE` ideas. | Eliminates plumbing-induced false failures (`rotation_calm -12.25%`), 34–40% false-positive stack admissions, and 56% idea-mill noise. |
| **#11** | **Counsel-Cleared Bybit/OKX Archive Recorders & Enforce `H7` Delta-Neutral Perp-vs-Spot Basis Only** | `L6` | **Joint (Owner + Agent)** | Counsel's written answer on Binance/Bybit/OKX eligibility (a Tokyo VPS is for latency on venues the owner may legally use, never a way past the PC's filter) + accounts -> run archive fetch for `cross_venue` (`270`), `funding_exits` (`287`), `H5–H8`; lock `H7` to basis-only & `H5` to VIP maker. | Unblocks cross-venue carry while enforcing Wave 22-A's proof (`H7` directional `-327.89 bp` -> delta-neutral basis ONLY). |
| **#12** | **Start Daily Weather Ensemble Recorder (`I2`) & Live `G2` On-Chain Thermal Camera Shadow (Zero Account Blockers)** | `L3` | **Agent (Lane A now)** | Run public NOAA GFS/NBM + ECMWF + Polymarket CLOB recorder for `I2` and live `G2` unlock/DeFi-cold-roof streams feeding `M5`/`M10`; owner resolves Polymarket/Kalshi & free GEE sign-up for `G1`. | Daily independent weather events build rapid Brier Skill Score proof; `G2` drives high-conviction Coupling #12 (`G2 x M5`) & `M10`. |
| **#13** | **Wire Compiled Rust `apex-core` onto Live HL Rounding/Book & Solana Speed Stack Hot Paths** | `L5` | **Lane B + Owner** | Build `apex_core` on Tokyo & EU/US VPS (`python -m apex.rust_build`), pass parity bench, wire `hl.rs`/`book.rs` live, and build Rust Yellowstone gRPC -> Meme Shield -> Jito hot path. | Converts built `30x–700x` Rust kernels into a shared sub-50ms edge across `M1–M10`, `O1–O3`, and `H14`. |
| **#14** | **Export IC Markets MT5 Demo History & Run Multi-Year Session Desk (`S1`/`S2`), `cfd_triple_swap` & `V1` MT5 Demo** | `L6` | **Joint (Owner + Agent)** | Owner opens IC Markets demo account & exports `data/mt5_d1/` + swaps (live MT5 stays read-only); Agent runs `S1`/`S2`, `V1` Universe 3, and `cfd_triple_swap`. | Captures Lou-Polk-Skouras `+19.3%/yr` gross overnight spread & `S2` (`SR +0.43`) without HL `xyz` `~10.1%/yr` perp funding drag. |
| **#15** | **Ship Phone Kill-Switch Telegram Alert UX, Fix Stale VPS Fleet Docs & Register Forward Maker-Only Watches** | `L5` | **Agent (Lane A)** | Owner creates Telegram bot token (outside git); Agent wires phone kill/alert UX (Audit A9), fixes stale `deploy/README_VPS_FLEET.md` (`hypercore_evm_arb` is ready!), and registers forward maker watches for `buy_the_breakers`/`lead_lag`. | Fast phone kill-switch unlocks confident scaling of all active desks while keeping closed failures honestly closed. |

---

## Verification Command & Determinism Proof

```powershell
$env:PYTHONMALLOC="malloc"; $env:PYTEST_DISABLE_PLUGIN_AUTOLOAD="1"
python -X specialize=0 -m apex.app_stance_auditor --root .
python -X specialize=0 -m pytest --assert=plain -q --basetemp .pytest_tmp_w24a tests/test_app_stance_auditor.py tests/test_lane_guard.py tests/test_live_reachability.py
python -X specialize=0 -m apex.security_audit --root .
python -X specialize=0 scripts/check_lane_guard.py --base origin/feat/agent-desk --head HEAD
```

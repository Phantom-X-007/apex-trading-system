# APEX Full-App Estate Status Snapshot — Post-Wave 58 / Wave 59 (`2026-12-03`)

> **Supersedes:** [`docs/SWEEP_14C_LIVE_DELTA_2026-11-29.md`](SWEEP_14C_LIVE_DELTA_2026-11-29.md) (stale Nov 29 snapshot).  
> **Baseline Audited:** `feat/agent-desk` at `e72c7fb4` (post-Wave 58 `#484`–`#497`) + Wave 59 PR-A3 readiness doctor (`apex/full_app_readiness_doctor.py`).  
> **Shipped Safety Posture:** **ALL live trading paths ship DISARMED** (`state/mainnet/ARMED` absent, `state/carry/ARMED` absent, every `env.example` `*_ARMED=0`, `APEX_FLEET_LIVE_ARMED="0"` in Compose & Systemd, `apex.security_audit` **7/7 PASS, 0 violations**, `PAPER ($0) + LIVE MAINNET ONLY` — testnet retired).

---

## Executive Readiness Summary

Verify live checkout posture at any time (strictly read-only, viewer-safe):

```bash
python -B -X specialize=0 -m apex.full_app_readiness_doctor          # Full Stage 1-3 ASCII report + 7/7 security audit
python -B -X specialize=0 -m apex.full_app_readiness_doctor --json   # Viewer-safe JSON (apex.full_app_readiness_doctor.v1)
python -B -X specialize=0 -m apex.full_app_readiness_doctor --skip-audit  # Sub-second structural + state check
```

| Stage | Scope | Code & Hardening Status | Default Runtime Posture | Primary Gate Before Arming |
|---|---|---|---|---|
| **Stage 1** | Zero-Collateral MEV, Liquidation & Arbitrage Fleet (14 sleeves, 3 contracts, 16 Rust kernels) | **READY** (`18/18` sealed lock, V3 + Atom contracts, live signers `#484`–`#497`, hardened Docker/Systemd `#493`) | **DISARMED** (`30` `env.example` `*_ARMED=0`, `0` HALTs/locks/journals) | Compile artifact + build `apex-napi` (or Docker `fleet` target), fund operator gas floats, 24h dry-run soak |
| **Stage 2** | Funded Hyperliquid Mainnet, Same-Day Carry & Weekend Fade | **READY** (`16/16` Lane B core files, `19/21` OMS switches signed ON `#424`, `carry_exec/` 8 modules, DR1–DR9) | **DISARMED** (`state/mainnet/ARMED` & `state/carry/ARMED` absent) | Deposit liquid capital, pass live `DR1–DR9` + fresh `--dry-run`, owner creates `state/mainnet/ARMED` |
| **Stage 3** | 7-Rail Universal Fleet, Control Center `v26.1.1` & Governance | **READY** (`7/7` rails standalone disarmed, `v26.1.1`/`apex-shell-v26-1-1` lockstep, `100%` CODEOWNERS parity, `7/7` audit, 3-plane isolated) | **DISARMED & UNWIRED** (`LIVE_ORDER_CAPABLE=False`, `TESTNET_ALLOWED=False`) | Owner-approved Lane B entry-point wiring + per-rail `LIVE_MAINNET_CANARY` (`$15–$50`/order) |

---

## Stage 1 — Zero-Collateral MEV, Liquidation & Arbitrage Fleet

### 1.1 Smart Contracts (`contracts/` — Lane B)
1. **`contracts/ApexAtomicFlashExecutor.sol`** *(Sealed v2.5)*: Untouched sealed executor pinned in `mev_bot/launch_lock.json` (`18/18` locked files verified via SHA-256; source digest `83718c4d...99fb2e79`; `expectedBytecodeSha256 = 776128b7...2875642`).
2. **`contracts/ApexAtomicFlashExecutorV3.sol`** *(Wave 58 PR-B5 `#486`, additive)*: Zero-principal atomic executor exposing 4 paths (`executeUniV4Unlock`, `executeFlashSteps` across Morpho / Balancer / Aave V3 / Euler V2 EVK, `executeMorphoPreLiq`, `executeBatchSteps`), protected by `_isForbiddenSelector` (refuses standing ERC-20/721/6909/Permit2/EVC approvals) and `_checkNoLoss` (enforces non-decreasing balances across native + all named tokens before sweeping profit to cold treasury).
3. **`contracts/ApexRedStoneAtomAdapter.sol`** *(Wave 58 PR-B3 `#490`, additive)*: Option A RedStone Atom OEV adapter fronting a second sealed executor deployment; exposes `executeAtomLiquidation` (operator path) and `onAtomOperation` (callback path requiring operator EIP-191 signature `_requireOperatorSig` over `atomDigest`), enforcing `minProfitPerHype` per-token floor, per-tx/daily bid caps, and single-use `bidId`.

### 1.2 All 14 Stage 1 Sleeves (11 Core Fleet Bots + 3 v3/Atom Keepers)

| # | Sleeve / Bot | Entrypoint | Lane | Arm Flag (Default `"0"`) | Gas Floor | Host Region | Live-Signing & Safety Scope |
|---|---|---|---|---|---|---|---|
| 1 | `mev_bot` | `mev_bot/hyperevm_ws_keeper.mjs` | **B** (sealed) | `APEX_MEV_LIVE_ARMED` | `0.5 HYPE` | Tokyo | Sealed v2.5 HyperEVM DEX/WOOFi/Morpho/HyperLend + Felix CDP + multichain EVM (`#488`) |
| 2 | `mev_bot_v3` | `mev_bot/v3/v3_fast_keeper.mjs` | **B** | `APEX_MEV_V3_LIVE_ARMED` + `APEX_MEV_LIVE_ARMED` | `0.5 HYPE` | Tokyo | Additive WS newHeads low-latency keeper, `.signer_lock_*`, `GLOBAL_HALT`, `v3_pending_tx.json` (`#489`) |
| 3 | `mev_bot_v3_felix` | `mev_bot/v3/v3_felix_ws_keeper.mjs` | **B** | `APEX_MEV_V3_LIVE_ARMED` + `APEX_FELIX_LIVE_ARMED` | `0.5 HYPE` | Tokyo | Additive WS Felix CDP v3 keeper, signer lock & v2.5 armed-conflict guard (`#489`) |
| 4 | `mev_bot_atom` | `mev_bot/v3/atom_oev_solver.mjs` | **B** | `APEX_ATOM_OEV_LIVE_ARMED` + `APEX_MEV_V3_LIVE_ARMED` | `0.05 HYPE` gas + `0.1 HYPE` bond | Tokyo | RedStone Atom OEV solver client, exact BigInt Nash bid & `atom_bid_journal.json` (`#490`) |
| 5 | `sui_mev_bot` | `sui_mev_bot/sui_keeper.mjs` | **B** | `SUI_MEV_LIVE_ARMED` | `2.0 SUI` | Tokyo | Live Ed25519 PTB signer, BCS serializer, Shio soft-bundle, `.signer_lock_sui_*`, `submission_pending` (`#497`) |
| 6 | `keepers_evm` | `keepers_evm/keeper_runner.mjs` | **B** | `KEEPER_LIVE_ARMED` | `0.05 ETH` | Tokyo | Curve PegKeeperV2 / Sky `Dog.bark` & `Clipper.redo` / Avantis live EOA + V3 signer (`#496`) |
| 7 | `evm_hidden_edges_bot` | `evm_hidden_edges_bot/hidden_edges_runner.mjs` | **B** | `HIDDEN_EDGES_LIVE_ARMED` | `0.05 ETH` | Tokyo | Uniswap Firepit, Morpho PreLiq (V3), Euler EVC live signer (`#496`) |
| 8 | `univ4_fluid_bot` | `univ4_fluid_bot/univ4_fluid_runner.mjs` | **B** | `UNIV4_FLUID_LIVE_ARMED` | `0.05 ETH` | Tokyo | Uniswap V4 unlock, Fluid vault/DEX, OEV live V3 signer (`#496`) |
| 9 | `oracle_rebase_bot` | `oracle_rebase_bot/oracle_rebase_runner.mjs` | **B** | `ORACLE_REBASE_LIVE_ARMED` | `0.05 ETH` | Tokyo | Pyth/Chainlink oracle-lag, ERC-4626 rebase, Pendle live V3 signer (`#496`) |
| 10 | `stablecoin_depeg_bot` | `stablecoin_depeg_bot/depeg_runner.mjs` | **B** | `STABLE_DEPEG_LIVE_ARMED` | `0.05 ETH` | Tokyo | Curve StableSwap-NG & Sky PSM atomic depeg live V3 signer (`#496`) |
| 11 | `sol_jito_bot` | `sol_jito_bot/sol_jito_runner.mjs` | **B** | `SOL_JITO_LIVE_ARMED` | `0.5 SOL` | EU / US | Ed25519 v0 tx signer, Kamino/MarginFi flash, Jito `sendBundle`, Hard Line 5 Drift blocklist, `live_journal/` (`#494`) |
| 12 | `meme_jito_bot` | `meme_jito_bot/meme_jito_runner.mjs` | **B** | `MEME_JITO_LIVE_ARMED` | `0.5 SOL` | EU / US | Meme Jito live executor preserving `M2`, 10-bit Rust Meme Shield + Jito EV gate + Drift blocklist (`#494`) |
| 13 | `pga_gas_optimizer` | `pga_gas_optimizer/pga_runner.mjs` | **A** | `PGA_LIVE_ARMED` | `0.5 HYPE` | Tokyo | Non-signing PGA Nash tip & head-race fee advisory (`fee_advisory.json`, `#491`) |
| 14 | `hypercore_evm_arb` | `hypercore_evm_arb/hypercore_arb_runner.mjs` | **A** | `HYPERCORE_ARB_LIVE_ARMED` | `0.5 HYPE` | Tokyo | Non-signing HyperEVM <-> HyperCore precompile & cross-pool lag radar (`#491`) |

### 1.3 Rust 16/16 Kernels & Deploy Hardening
- **Rust Acceleration (`16/16` kernels):** `rust/apex-core` (Python FFI `apex/core_bridge.py`, HL rounding & speed kernels) + `rust/apex-napi` (13 speed-stack/Solana/multichain AMM kernels + 3 `fleet_kernels/1` with exact JS BigInt twins in `fleet_twins.mjs`; Meteora DLMM fee-power bug fixed in `#484`).
- **Container & Systemd Hardening (`#493`):** `.dockerignore` blocks `**/.env*`, `**/*.key`, `state/`, `data/`, and private keypairs; `deploy/Dockerfile` builds a self-contained `fleet` image with `npm ci --omit=dev`, seal verification, and native `apex-napi`; `deploy/compose.yml` mounts zero `mev_bot` repository folders (only `../state/paper`), pins `APEX_FLEET_LIVE_ARMED: "0"`, and enforces `/health` JSON checks; `deploy/systemd/apex-mev-fleet.service` runs `/usr/bin/env node` with `APEX_FLEET_LIVE_ARMED=0` and read-only `state/mainnet` / `state/app`.

---

## Stage 2 — Funded Hyperliquid Mainnet, Same-Day Carry & Weekend Fade

- **Live Money-Path Core (`16/16` Lane B files):** `apex/live/{mainnet,stack_testnet,stack_exec,hl_core_exec,order_gate,inflight,reconcile,exch_stops,dynamic,restart_on_boot}.py`, `apex/desk/execution.py`, `apex/ratelimit.py`, `apex/risk_guardrails.py`, `apex/fsutil.py`, `apex/fund/{ledger,ledger_verify}.py` — hardened in Wave 57 (`#478`, `#479`) with durable writes, tamper-evident ledger verification, unblockable `HALT`/`FLATTEN`, and deterministic pre-send `cloid` lookup-first guarantees.
- **OMS Launch Posture (`apex/live/oms_switches.py`):** Exact **19/21 ON** owner sign-off (`2026-12-01`, `#424`), matching `apex.tuesday_golive_preflight.LAUNCH_POSTURE_ON` (`STAGGER_FULL_PASS` and `TESTNET_HALT_PER_ORDER` OFF). Switches arm nothing; `state/mainnet/ARMED` is the sole mainnet arming latch (currently absent / **DISARMED**).
- **Carry & Weekend Fade:** Cross-venue carry execution package (`apex/carry_exec/` — 8 modules with Binance spot, HL perp, WS book cache, and 4-state margin defense), `apex/carry_sameday_and_glide_study.py`, `apex/fade_forward.py`, `apex/tuesday_golive_preflight.py`, and `apex/dr_drill_verifier.py` (`DR1–DR9`).

---

## Stage 3 — 7-Rail Universal Fleet, Control Center & Governance

- **7-Rail Universal Fleet (Standalone, Mainnet-Only, Disarmed):**
  - `apex/live/universal_fleet_launcher.py` (`LIVE_ORDER_CAPABLE=False`, `TESTNET_ALLOWED=False`, 7 rails: `HL_UNIVERSAL_PERP_HIP3`, `ZERO_CAP_MEV_FLASHLOAN_11BOTS`, `CEX_MULTI_VENUE_PERP_SPOT`, `MT5_GOLD_FX_BRIDGE` [IC Markets live-authorized disarmed], `DERIBIT_OPTIONS_VOL_SURFACE`, `PREDICTION_MARKETS_WEATHER`, `DEFI_YIELD_ACTIVE_CLMM_LP`).
  - `apex/live/mainnet_fleet_wiring.py` (`PAPER_SHADOW` default, `LIVE_MAINNET_CANARY` `$15–$50`/order hard ceiling, `LIVE_MAINNET_FULL`, `STRICT_MAINNET_ONLY=True`).
  - `apex/live/top_profit_live_dispatcher.py` (Tier 0–3 deterministic intent builder, reduction-first priority, permanent retired-loser & bleeder guards, `#465`/`#475`).
- **Control Center (`v26.1.1` / `apex-shell-v26-1-1`):** Atelier Obsidian × Liquid-Glass workstation (`#485`), 3 editions (`PRIME` / `INTAFACED` / `TERMINAL`), 8 workspaces, strict CSP `'self'`, zero external CDNs, server-enforced `OWNER_ONLY 403` isolation (`#473`), SSE `/api/stream` delta bridge, Telegram kill-switch (`#474`), and `sw.js` `SHELL` lockstep.
- **Governance & Three-Plane Isolation:** `scripts/check_lane_guard.py` (`49` `LANE_B_EXACT` + `15` `LANE_B_PREFIXES`) has **100% parity** with `.github/CODEOWNERS` (`63` rules); `apex.security_audit` stands at **7/7 PASS, 0 violations**; Intafaced three-plane isolation (`apex/desk/intafaced_adapter.py` paper-only, `0` customer-order or builder-key cross-contamination markers across `apex/live/*.py`) is mechanically verified.

---

## Owner-Only Deployment & Arming Checklist

> **Zero automated arming:** Every step below requires explicit owner execution and sign-off.

1. **Pre-Flight Verification (Local & VPS):** Run `python -B -X specialize=0 -m apex.full_app_readiness_doctor` and confirm `READY_DISARMED` (`14/14 PASS`) and `apex.security_audit` `7/7 PASS, 0 violations`.
2. **Stage 1 Rung 0/1 (Tokyo VPS — HyperEVM, EVM & Sui; `$0` trading collateral):**
   - Provision isolated root-owned `chmod 600` `/etc/apex/mev-fleet.env` and `/etc/apex/telegram.env` outside the repository.
   - Build Docker `fleet` image (`docker compose -f deploy/compose.yml --profile fleet build`) or compile locally (`npm --prefix mev_bot ci && npm --prefix mev_bot run compile && node mev_bot/verify_launch_lock.mjs --require-artifact` + `cargo build --release --manifest-path rust/apex-napi/Cargo.toml`).
   - Fund hot operator gas wallets above floors (`HYPE >= 0.5`, `SUI >= 2.0`, `ETH >= 0.05`; Atom gas `>= 0.05 HYPE` + bond `>= 0.1 HYPE`), keeping cold owner & treasury offline.
   - Complete 24h disarmed soak -> deploy `ApexAtomicFlashExecutor` (v2.5) / `ApexAtomicFlashExecutorV3` / `ApexRedStoneAtomAdapter` -> delete deployer key -> explicitly opt-in `allowLive: true` and flip selected per-bot `*_LIVE_ARMED=1` + `APEX_FLEET_LIVE_ARMED=1` (never run armed v2.5 and armed v3 on the same key concurrently).
3. **Stage 1 Rung 3 (EU / US VPS — Solana Speed Stack):**
   - Colocate `sol_jito_bot` and `meme_jito_bot` on Frankfurt / Amsterdam / NY with Helius/Triton RPC + Jito Block Engine, verified `apex-napi` binary, and `SOL >= 0.5` hot wallet (separate from Tokyo host and separate keys per bot).
4. **Stage 2 Rung 2 (Funded Hyperliquid Mainnet Pilot):**
   - Configure `/etc/apex/mainnet.env` (`chmod 600`), deposit liquid pilot capital (`$5k–$10k` -> `$30k` cap), verify `19/21` OMS posture untouched, pass live `DR1–DR9` (`apex.dr_drill_verifier`) + fresh `python -m apex.live.mainnet --dry-run` + `apex.tuesday_golive_preflight`, then explicitly arm `state/mainnet/ARMED` in Control Center.
5. **Stage 3 Rung 4 (7-Rail Universal Fleet Expansion):**
   - Wire selected rail entrypoints only via dedicated `lane-b` PRs with owner sign-off, start in `LIVE_MAINNET_CANARY` (`$15–$50`/order durable caps), and promote strategies only after 10-pillar DSR/PBO/walk-forward certification (`apex/fund/benchmark_certifier.py`).

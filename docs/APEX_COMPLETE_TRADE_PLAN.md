# APEX Complete Trade Plan — Zero-Collateral-First to Funded Institutional Scale

> **Document Class:** Lane A Master Operational & Capital Scaling Playbook (Wave 49 / Squad S7-A)  
> **Binding Governance:** Subordinate to `AGENTS.md`, `docs/APEX_MASTER_STRATEGY.md`, `docs/GROUND_TRUTH.md`, and `docs/LEAN_PRO_GOLIVE_RUNBOOK.md`.  
> **Default Shipped Posture:** **ALL live trading paths ship DISARMED** (`state/mainnet/ARMED` absent; every `*_LIVE_ARMED=0`; Wave 1–27 research engines are `PAPER_SHADOW_ONLY`, `live_order_capable = False`). No strategy promotes to live capital without explicit owner approval, causal `prefix_sha256` verification, no-mid-fill realistic execution proof, and the 10-pillar DSR/PBO/walk-forward rubric (`apex/fund/benchmark_certifier.py`).

---

## 1. Strategic Architecture & Hard Lines

APEX scales capital in a strict **zero-collateral-first waterfall**: prove atomic, zero-principal on-chain execution first (`Rung 0` -> `Rung 1`), route verified net surplus into a conservatively capped Hyperliquid mainnet pilot (`Rung 2`), expand into latency-colocated Solana speed sleeves only after shadow proof (`Rung 3`), and scale into institutional multi-venue strategies (`Rung 4`) alongside Pillar 4 Commercial SaaS licensing.

### Non-Negotiable Hard Lines (1–5)
1. **Hard Line 1 — Clean / Legal Edges Only:** Zero sandwich attacks, zero frontrunning, zero toxic user flow, zero market manipulation. Only benign atomic backruns, protocol liquidations, keeper maintenance, cross-pool/cross-venue lag arbitrage, and systematic risk premia.
2. **Hard Line 2 — Exact Fixed-Point Accounting:** All money, reserves, fees, gas floors, and sizing use exact `decimal.Decimal` (Python) or exact `BigInt` integer base units (Node/Rust `apex-core`/`apex-napi`). Zero floating-point drift; fail closed on `NaN`, `Inf`, negative, or stale telemetry.
3. **Hard Line 3 — Explicit Disarmed Defaults & Single-Writer Ownership:** Mainnet ships disarmed (`state/mainnet/ARMED` absent), every bot ships `*_LIVE_ARMED=0`, and `APEX_HOST_ID` host-pinning prevents copied `ARMED` files from firing on another machine.
4. **Hard Line 4 — Three-Plane Isolation (APEX vs. Intafaced):** APEX's unified-mode trading account is strictly isolated from Intafaced's standard-mode builder-fee address. APEX never reads individual customer orders and never holds customer funds.
5. **Hard Line 5 — Permanent Venue Exclusions & Zero-Trust Security:** **Drift Protocol is `PERMANENTLY_BLOCKED`** across all routers and bots. **MT5 / IC Markets is `LIVE_AUTHORIZED_DISARMED`**. Live operation requires explicit owner arming. `python -X specialize=0 -m apex.security_audit --root .` must stay `7/7 PASS, 0 violations`.

---

## 2. Rung-by-Rung Capital Scaling Playbook (Rung 0 -> Rung 4)

| Rung | Collateral Band | Primary VPS Region | Active Sleeves / Bots | Mandatory Gate to Enter | Max Loss / Risk Cap |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Rung 0** | **$0 trading collateral** (gas only) | **Tokyo** (`ap-northeast-1`, profile `tokyo-mev`) | `mev_bot` v2.5 (18/18 lock) or additive `mev_bot/v3/`, `hypercore_evm_arb`, `pga_gas_optimizer` | `verify_launch_lock.mjs` 18/18 PASS, HTTPS-only RPC audit, `HYPE >= 0.5` gas floor, shadow parity green | Atomic tx revert only (gas-only exposure); rolling revert gas breaker |
| **Rung 1** | **$0 trading collateral** (gas only) | **Tokyo** (`ap-northeast-1`, profiles `tokyo-sui`, `tokyo-mev`) | `sui_mev_bot` (PTB atomic flash), `keepers_evm`, `univ4_fluid_bot`, `oracle_rebase_bot`, `stablecoin_depeg_bot`, `evm_hidden_edges_bot` | 11-bot soak report green, `SUI >= 2.0` & `ETH >= 0.05` gas floors, per-bot `allowLive: true` opt-in | Atomic revert / zero principal at risk; per-bot isolated crash-loop quarantine |
| **Rung 2** | **$5,000–$10,000 -> $30,000** funded pilot | **Tokyo** (`ap-northeast-1`, profile `tokyo-hl-core`) | HL Mainnet `stack_core` (`trend_vt`, `frama_regime`, `fast_hull`, `asia_breakout`), `carry_sameday`, Weekend Fade Step-1 (`25%` cap) | 19/21 OMS switches ON (`oms_switches.py`), DR1–DR9 drills passed, `HL_MAINNET_*` in external mode-600 env file, owner Control Center arming | Hard pilot cap `$5k–$30k` (repo hard ceiling `$250k`), `max_day = 3%`, `max_dd = 10%`, gross leverage `<= 2.0x`, single coin `<= 5%`, exchange-native stops |
| **Rung 3** | **Shadow -> Gated Small Pilot** (surplus funded) | **Frankfurt / Amsterdam / New York** (`eu-central-1`, profile `eu-solana-meme`) | `sol_jito_bot` (Jito flash-liq & LST), `meme_jito_bot` (`M1–M4, M7–M9` shadow-gated) | Shadow proof + Rust `apex-napi` 13-kernel parity green + `eval_meme_shield_bitmask` & `eval_jito_ev_lamports` verified + `SOL >= 0.5` | Strict per-bundle EV > 0 lamports; Meme Shield 10-bit hard refusal; `meme_jito_bot` stays shadow-only until explicit owner unlock |
| **Rung 4** | **$30,000+ Institutional Multi-Venue** | **Multi-Region** (Tokyo + EU/US + Edge TLS) | Multi-venue `carry_exec`, `M5`/`M10` (post-shadow promotion), Options `O2`/`O4`, Deribit `vol_premium`, `R1–R3` box financing, Weather/Physical `I2` (P12), MT5 IC Markets `LIVE_AUTHORIZED_DISARMED` | Full 10-pillar DSR/PBO/purged walk-forward certification (`benchmark_certifier.py`), real-data (non-synthetic) evidence seal, explicit owner promotion | Portfolio-level `max_dd = 10%`, cross-venue reconciliation, zero Drift (`PERMANENTLY_BLOCKED`), MT5 disarmed pending owner arming |

---

### Rung 0 — `$0` Collateral HyperEVM Foundation (Tokyo VPS)
- **Objective:** Generate non-custodial, zero-collateral atomic surplus on HyperEVM while keeping the 18-file sealed kit untouched.
- **Core Stack (`APEX_FLEET_PROFILE=tokyo-mev`):**
  1. `mev_bot` (`mev_bot/hyperevm_ws_keeper.mjs`, `APEX_MEV_LIVE_ARMED`): Sealed v2.5 HyperEVM keeper verified by `mev_bot/launch_lock.json` (`18/18` locked files).
  2. Additive `mev_bot/v3/` (`docs/MEV_V3_FAST_KEEPER.md`): Requires BOTH `APEX_MEV_V3_LIVE_ARMED=1` AND `APEX_MEV_LIVE_ARMED=1`. **Operational invariant:** stop v2.5 cleanly before ever arming v3 so two keepers never share one nonce sequence.
  3. `hypercore_evm_arb` (`hypercore_evm_arb/hypercore_arb_runner.mjs`, `HYPERCORE_ARB_LIVE_ARMED`): HyperEVM <-> HyperCore precompile & cross-pool lag arbitrage radar (disarmed by default).
  4. `pga_gas_optimizer` (`pga_gas_optimizer/pga_runner.mjs`, `PGA_LIVE_ARMED`): Priority-gas-auction & Flashblocks/Timeboost fee calibrator writing `fee_advisory.json`.
- **Pre-Arm Checklist:**
  - Verify `18/18` launch lock: `node mev_bot/verify_launch_lock.mjs`.
  - Verify HTTPS-only armed RPC URLs (`validateArmedRpcUrl` — zero remote `http://`, zero embedded credentials).
  - Fund native gas wallet above **2x floor (`>= 1.0 HYPE`)**; watchdog hard floor is **`0.5 HYPE`**.
  - Confirm `pending_tx.json` reconciliation runbook (`deploy/README_VPS_FLEET.md`) is understood before first live tx.

### Rung 1 — Multi-Chain Zero-Collateral Fleet (Tokyo VPS)
- **Objective:** Broaden zero-principal atomic execution across Sui and EVM L1/L2 keeper protocols without introducing directional inventory risk.
- **Core Stack:**
  1. `sui_mev_bot` (`APEX_FLEET_PROFILE=tokyo-sui`, `SUI_MEV_LIVE_ARMED`): Sui Programmable Transaction Block (PTB) atomic flash-borrow arbitrage (`SUI >= 2.0` gas floor).
  2. `keepers_evm` (`KEEPER_LIVE_ARMED`): Curve PegKeeper, Sky/Maker, and Avantis protocol maintenance keepers (`ETH >= 0.05` gas floor).
  3. `univ4_fluid_bot` (`UNIV4_FLUID_LIVE_ARMED`): Uniswap v4 hook safety, Fluid vault liquidation, and OEV capture (`ETH >= 0.05`).
  4. `oracle_rebase_bot` (`ORACLE_REBASE_LIVE_ARMED`): Pendle / Pyth oracle-lag and rebase arbitrage (`ETH >= 0.05`).
  5. `stablecoin_depeg_bot` (`STABLE_DEPEG_LIVE_ARMED`): StableSwap-NG / PSM atomic depeg mean-reversion (`ETH >= 0.05`).
  6. `evm_hidden_edges_bot` (`HIDDEN_EDGES_LIVE_ARMED`): Firepit, Morpho PreLiq, and Euler EVC atomic opportunities (`ETH >= 0.05`).
- **Isolation Guarantee:** Each bot runs in its own state directory (`state/paper/<bot_id>`), with its own `HALT` file, crash-loop breaker (`5` crashes in `5m` -> `QUARANTINED`), exponential backoff (`1s` -> `60s`), and independent `allowLive: true` opt-in in the operator config file.

### Rung 2 — Funded Hyperliquid Mainnet Pilot (`$5k–$10k` -> `$30k`, Tokyo VPS)
- **Objective:** Deploy modest funded capital onto Hyperliquid mainnet using the audited 16-file Lane B money path (`apex/live/*`, `apex/desk/execution.py`, `apex/risk_guardrails.py`, `apex/fund/ledger.py`).
- **Capital Ladder:**
  - **Step 2A (`$5,000–$10,000` Pilot):** Enable `stack_core` (`trend_vt`, `frama_regime`, `fast_hull`, `asia_breakout`) + `carry_sameday` + Weekend Fade Step-1 capped strictly at **`25%` allocation**. Run minimum 14 calendar days with daily `ledger_verify`, zero unreconciled fills, and zero unacknowledged deadman alerts.
  - **Step 2B (`$10,000 -> $30,000` Scale-Up):** Requires owner review of realized slippage vs. model, tamper-evident ledger hash continuity, and zero DR/reconcile regressions.
- **Locked OMS Switch Posture (`apex/live/oms_switches.py` — 19/21 ON, Owner Sign-Off 2026-12-01, PR #424):**
  - **19 Switches ON:** All 18 critical execution, reconciliation and safety switches plus `PRUNE_ACCOUNTED_FILLS`.
  - **2 Switches OFF:** `STAGGER_FULL_PASS` and `TESTNET_HALT_PER_ORDER` remain OFF.
  - **Testnet is retired.** Funded mainnet readiness uses paper evidence, recovery drills, and a fresh mainnet dry run.
  - **Never edit `apex/live/oms_switches.py` without explicit owner sign-off.**
- **Mandatory DR1–DR9 Drills Before Arming `state/mainnet/ARMED` (canonical source: `apex.dr_drill_verifier.DRILL_IDS`):**
  - **DR1 (`DR1_MEV_STOLEN_OPERATOR_KEY`):** Cold `owner`/`treasury` differ from hot operator, `pause()` halts, contract holds zero idle profit, blast radius bounded by hot wallet HYPE gas (<= `$100`).
  - **DR2 (`DR2_MEV_GAS_REVERT_STORM`):** 3 consecutive reverts enter 60 s `COOLDOWN` (or instant `HALT` when `APEX_REVERT_COOLDOWN_S=0`); rolling 1 h revert gas `>= $5.00 USD`, operator HYPE `< 0.15`, timeout, ambiguous send, and pending nonce force instant `HALT`; daily gas cap stops sending.
  - **DR3 (`DR3_MAINNET_FLASH_CRASH_PC_OFF`):** Exchange-resting stops (`exch_stops` 10–50%, 20% default) cap loss while PC is off; `DAY_STOP_ACROSS_GAP`, `TRANSFER_ADJUST`, and `BAK_TRIP_STICKY` catch overnight gap losses on reconnect.
  - **DR4 (`DR4_MAINNET_WITHDRAWAL_FALSE_TRIP`):** `TRANSFER_ADJUST` ensures a 5% withdrawal never reads as a trading loss against the 3% day stop.
  - **DR5 (`DR5_DUAL_HOST_DOUBLE_SPEND`):** Unique `APEX_HOST_ID`, `FOREIGN_WATERMARK`, and `FOREIGN_HALT_REDUCE` bring doubled legs back to target without opening new risk.
  - **DR6 (`DR6_MAINNET_EXIT_LIQUIDITY_CRUNCH`):** `FRESH_MID`, `EXIT_BAND` (`0.5% -> 2% -> 5%`), `FLATTEN_WITHOUT_HYPE`, and `PARTIAL_ACCOUNT_READ` ensure risk-reducing `FLATTEN` completes even if quotes pull >50 bp or optional reads fail.
  - **DR7 (`DR7_CARRY_FUNDING_FLIP_LEVERAGE`):** `FUNDING_STOP_BY_LEVERAGE`, `CARRY_NET_CAPS`, and `CANONICAL_SPOT_ONLY` bound adverse funding bleed (`<= 2%` equity) at 3x–5x leverage and exclude non-canonical spot pairs.
  - **DR8 (`DR8_THREE_PLANE_ISOLATION_BOUNDARY`):** APEX unified account differs from Intafaced standard builder-fee address, zero customer-order fields present, and `apex.security_audit` stands at `7/7 PASS, 0 violations`.
  - **DR9 (`DR9_MEV_CORRUPT_BREAKER_STATE`):** Truncated/invalid JSON or `NaN`/negative values in `breaker_state.json` force `CORRUPT + HALT`, preserve corrupt evidence, and block all sends until repaired.

### Rung 3 — EU / US Solana Speed Stack (Frankfurt / Amsterdam / New York VPS)
- **Objective:** Capture Solana Jito atomic flash-liquidation, LST arb, and shadow-verified meme-launch edges using the compiled Release `rust/apex-napi` native kernels.
- **Core Stack (`APEX_FLEET_PROFILE=eu-solana-meme`):**
  1. `sol_jito_bot` (`SOL_JITO_LIVE_ARMED`): Jito bundle flash-liquidation and LST arbitrage (`SOL >= 0.5` gas floor).
  2. `meme_jito_bot` (`MEME_JITO_LIVE_ARMED`): Strategies `M1–M4, M7–M9` strictly gated behind:
     - Rust `apex-napi` `eval_meme_shield_bitmask` (10-bit rug/honeypot/wash/bundler/concentration hard refusal).
     - Rust `apex-napi` `eval_jito_ev_lamports` (strict positive net EV in exact lamports after tip + priority fee).
     - Documented shadow-wallet out-of-sample profit proof before any `allowLive` opt-in.
- **Host Isolation:** Never run Solana bots on the Tokyo Hyperliquid server; colocate on EU (`eu-central-1` Frankfurt / Amsterdam) or US-East close to Jito Block Engine relays.

### Rung 4 — Multi-Venue Institutional Expansion (`$30k+` Funded)
- **Eligible Expansion Sleeves (ALL `PAPER_SHADOW_ONLY` until promoted via `benchmark_certifier.py`):**
  - Multi-venue `carry_exec` (cross-exchange funding & basis carry).
  - Promoted `M5` / `M10` sleeves (only after shadow & walk-forward DSR/PBO sign-off).
  - Options `O2` / `O4` + Deribit `vol_premium` (strictly hedged vega/gamma bounds).
  - `R1–R3` box-spread / basis financing sleeves.
  - Physical / Weather ground-truth `I2` (P12 STAC/ERCOT real-data feeds; synthetic fallback never credited as live alpha).
  - MT5 IC Markets **`LIVE_AUTHORIZED_DISARMED`** (explicit owner arming required).
- **Hard Exclusions:** Drift Protocol (`PERMANENTLY_BLOCKED`), custody of third-party customer assets, and any mingling with Intafaced customer orders.

---

## 3. Exact Profit Waterfall Flow

Every dollar of verified realized net PnL follows a strict, deterministic priority order (exact `Decimal` / integer base-unit accounting, never discretionary overrides):

```text
[Rung 0 & Rung 1 Atomic Zero-Cap Realized Surplus (HyperEVM / Sui / EVM)]
        │
        ▼  Priority 1: Gas Reserve Auto-Top-Up (Target = 2.0x Watchdog Floor)
        │  - HYPE >= 1.0 (floor 0.5)   | SUI >= 4.0 (floor 2.0)
        │  - ETH  >= 0.10 (floor 0.05) | SOL >= 1.0 (floor 0.5)
        │
        ▼  Priority 2: VPS Infrastructure, RPC & Tax Escrow (25% of Net Surplus)
        │  - Dedicated Tokyo + EU VPS compute, private HTTPS RPCs, tax reserve
        │
        ▼  Priority 3: Rung 2 Hyperliquid Mainnet Pilot Capitalization (50% of Net Surplus)
        │  - Seed $5,000 -> $10,000 -> $30,000 (requires DR1–DR9 + 14d clean paper/pilot)
        │
        ▼  Priority 4: Rung 3/4 Multi-Venue Margin & Cold-Storage Treasury (25% of Net Surplus)
           - Only unlocks Rung 3/4 once Rung 2 is funded & audited; excess swept to owner cold storage
           - Pillar 4 Commercial SaaS MRR (APEX TERMINAL seats) runs in an independent corporate bank plane
```

---

## 4. Native Gas-Floor Watchdog Specification

Enforced mechanically in `deploy/fleet_supervisor.mjs` (`GAS_FLOOR_SPECS`) using exact `BigInt` base units:

| Chain / Asset | Decimals | Watchdog Hard Floor | Target Refill (`2x`) | Supervised Bots Covered | Failure Mode |
| :--- | :---: | :---: | :---: | :--- | :--- |
| **HYPE** (HyperEVM) | `18` | `0.5 HYPE` (`500000000000000000` wei) | `1.0 HYPE` | `mev_bot`, `hypercore_evm_arb`, `pga_gas_optimizer` | Emit `GAS_FLOOR_BREACHED`; halt armed bot + write `HALT` |
| **SUI** (Sui Mainnet) | `9` | `2.0 SUI` (`2000000000` MIST) | `4.0 SUI` | `sui_mev_bot` | Emit `GAS_FLOOR_BREACHED`; halt armed bot + write `HALT` |
| **ETH** (EVM L1/L2) | `18` | `0.05 ETH` (`50000000000000000` wei) | `0.10 ETH` | `keepers_evm`, `evm_hidden_edges_bot`, `univ4_fluid_bot`, `oracle_rebase_bot`, `stablecoin_depeg_bot` | Emit `GAS_FLOOR_BREACHED`; halt armed bot + write `HALT` |
| **SOL** (Solana) | `9` | `0.5 SOL` (`500000000` lamports) | `1.0 SOL` | `sol_jito_bot`, `meme_jito_bot` | Emit `GAS_FLOOR_BREACHED`; halt armed bot + write `HALT` |

- **Fail-Closed Rule:** Malformed, `NaN`, `Infinity`, or negative gas telemetry ALWAYS evaluates as `INVALID_TELEMETRY_FAIL_CLOSED` (`breached = true`). Missing telemetry on a live-armed bot evaluates as `MISSING_TELEMETRY_FAIL_CLOSED` and flips `GET /health` to HTTP `503`.

---

## 5. Unified Kill-Switch Matrix

| Layer | Trigger Mechanism | Scope | Behavior & Guarantees | Recovery Procedure |
| :--- | :--- | :--- | :--- | :--- |
| **Fleet Global File** | Create `state/paper/GLOBAL_HALT` | All `11/11` zero-cap bots | Writes `HALT` markers before `SIGTERM` -> `SIGKILL`; refuses restarts; preserves foreign `HALT` files | Owner deletes `state/paper/GLOBAL_HALT`; supervisor cleans only its own `APEX_FLEET_GLOBAL_HALT` markers |
| **Fleet Signal** | Send `SIGUSR2` to `fleet_supervisor.mjs` | All `11/11` zero-cap bots | Atomically writes `state/paper/GLOBAL_HALT` (`SIGNAL_SIGUSR2`) and halts all managed bots immediately | Same as Fleet Global File |
| **Phone / Telegram** | `/halt all` or `/halt <bot>` (`apex/telegram_killswitch_bot.py`) | Owner-verified chat ID only | Writes `GLOBAL_HALT` or per-bot `HALT`; **never arms, never orders, never clears a HALT** | Owner SSH / local console removal after root-cause audit |
| **Per-Bot Quarantine** | `5` crashes inside `5m` rolling window | Single bot (zero sibling contagion) | Stops restart loop cleanly (`QUARANTINED`) | Owner fixes fault and creates `state/paper/fleet_release/<bot_id>` |
| **HL Mainnet Halt** | `state/mainnet/HALT` or Control Center **HALT** | HL Mainnet execution loop | Blocks all new risk-increasing orders; keeps stops & `reduce_only` exits active | Owner-only Control Center clear after reconciliation |
| **HL Mainnet Flatten** | Control Center **FLATTEN** (`OWNER_ONLY`) | HL Mainnet open positions | Submits `reduce_only` unwinds; **never blocked by rate limit or risk guard** | Confirm flat on exchange + `ledger_verify` PASS |

---

## 6. Copy-Paste Owner Verification Commands (Strictly Read-Only)

Run these commands from the repository root before any VPS rollout or rung promotion. Every command below is **read-only** and touches zero live keys or arming files:

```powershell
# 1. Windows 11 single-command preflight & local health check
powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\apex_preflight_health.ps1

# 2. Zero-trust static security audit (must be 7/7 PASS, 0 violations)
python -X specialize=0 -m apex.security_audit --root .

# 3. Dockerfile & requirements.lock image pin verification (Audit Y15)
python -X specialize=0 scripts/verify_image_pins.py

# 4. 11-bot fleet dry-run plan (must show 11 bots, live_armed_effective == 0)
node deploy/fleet_supervisor.mjs --dry-run-plan --root .

# 5. Multi-region profile dry-run checks (Tokyo MEV / Tokyo Sui / EU Solana)
node deploy/fleet_supervisor.mjs --dry-run-plan --profile tokyo-mev --root .
node deploy/fleet_supervisor.mjs --dry-run-plan --profile tokyo-sui --root .
node deploy/fleet_supervisor.mjs --dry-run-plan --profile eu-solana-meme --root .

# 6. Sealed HyperEVM MEV kit 18/18 integrity lock check
node mev_bot/verify_launch_lock.mjs

# 7. Tamper-evident ledger verification (when state/ledger/ledger.jsonl exists)
python -X specialize=0 -m apex.fund.ledger_verify

# 8. Offline DDQ & Data-Room verification (zero secret reads, zero disk writes)
python -X specialize=0 -m apex.app.ddq_packager --root . --format json

# 9. Lane A / Lane B boundary guard check (CI parity)
python -X specialize=0 scripts/check_lane_guard.py --base origin/feat/agent-desk --head HEAD
```

### Linux VPS Docker Compose Launch Commands (All Disarmed by Default)

```bash
# Tokyo MEV + EVM Zero-Cap Host (disarmed)
APEX_FLEET_PROFILE=tokyo-mev docker compose -f deploy/compose.yml --profile fleet --profile telegram-killswitch up -d

# Tokyo Sui Zero-Cap Host (disarmed)
APEX_FLEET_PROFILE=tokyo-sui docker compose -f deploy/compose.yml --profile fleet --profile telegram-killswitch up -d

# Tokyo HL Core Paper + Control Center + Public Refresh
docker compose -f deploy/compose.yml --profile app --profile frontier-refresh --profile telegram-killswitch up -d

# EU/US Solana Jito + Shadow Meme Host (disarmed)
APEX_FLEET_PROFILE=eu-solana-meme docker compose -f deploy/compose.yml --profile fleet --profile telegram-killswitch up -d

# Commercial APEX TERMINAL TLS Edge (read-only licensed allowlist)
docker compose -f deploy/compose.yml --profile app --profile commercial-terminal up -d
```

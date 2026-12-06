# APEX Stablecoin Depeg, Curve StableSwap-NG & Protocol PSM Scanner (Wave 19-B, Pure Lane A)

Standalone, zero-dependency **Node 22 ESM** read-only multi-chain stablecoin arbitrage and depeg-event scanner.

> **STRICTLY DISARMED & READ-ONLY:** `BROADCAST_CAPABLE === false`, `STABLE_DEPEG_LIVE_ARMED=0` is strictly enforced before any network I/O (any non-`"0"` value exits `2`), and the EVM JSON-RPC client uses a strict read-only method allowlist (any `eth_send*` / signing / admin method throws before `fetch`).

---

## Architecture

| Module | Role |
|---|---|
| `rpc_safety.mjs` | Read-only allowlisted EVM JSON-RPC failover client, pure-`BigInt` Keccak-256 / ABI / Multicall3 helpers, Curve StableSwap-NG / CLMM / PSM read ABI descriptors, EIP-1559 gas costing (`ceilDiv`), `redactUrl()` + secret-token scrubber, `STABLE_DEPEG_LIVE_ARMED=0` guard, `HALT` kill switch, persisted rolling breaker |
| `stableswap_math.mjs` | Exact `BigInt` Curve StableSwap-NG Newton-Raphson invariant (`computeD`, `computeY`), dynamic off-peg fee scaling (`dynamicFee`), `-1 wei` protected `getDy` / `getDyDetailed`, and pure-`BigInt` geometric-seeded golden-section / ternary concave optimal flash-size solver (`findOptimalFlashSize`) |
| `psm_depeg_scanner.mjs` | Evaluates Curve StableSwap-NG ↔ UniV3/V4 `1bp` CLMM cross-venue arb (`CURVE_CLMM_ARB`), Protocol PSM ↔ DEX arb (`PSM_DEX_ARB` — Sky `LitePSM`, Aave `GHO GSM`, Bucket/Felix/BOLD PSM with strict `tin`/`tout` + reserve/mint cap enforcement), and 4-regime Depeg Stress Classifier with fail-closed `> 1000 bp` broken-peg circuit breaker |
| `depeg_runner.mjs` | Unified coalesced dry-run CLI/daemon (`--once`, `--poll-ms`, `--sample`, `--state-dir`), atomic `keeper_status.json` / `keeper_status.sample.json`, size-rotated `events.jsonl` |

---

## Supported Chains & Stablecoin Universe

| Chain | Chain ID | Stablecoins Monitored | Default `0bp` Flash Source |
|---|---:|---|---|
| **Ethereum** | `1` | `USDC`, `USDT`, `USDS`, `DAI`, `crvUSD`, `USDe`, `GHO`, `BOLD` | Morpho Blue / UniV4 Singleton / Balancer |
| **HyperEVM** | `999` | `USDC`, `USDT0`, `feUSD`, `USDH` | UniV4 Singleton |
| **Avalanche** | `43114` | `USDC`, `USDt`, `AUSD` | Balancer Vault |
| **X Layer** | `196` | `USDC`, `USDT` | UniV3 Flash-Swap |
| **Base** | `8453` | `USDC`, `USDbC`, `crvUSD` | Morpho Blue |
| **Plasma** | `9745` | `USDT0`, `USDe` | UniV4 Singleton |

---

## Depeg Stress Regimes & Fail-Closed Guardrails

| Regime | Default Band | Action |
|---|---|---|
| `QUIET_MICRO_ARB` | `< 15 bp` | Quiet-day `1.5–8 bp` Curve ↔ `1bp` CLMM micro-arb (`$50k–$2M` optimal flash) |
| `MODERATE_DISLOCATION` | `15 – 99 bp` | Curve/CLMM + Protocol PSM arb (`LitePSM`, `GHO GSM`, `Felix PSM`) |
| `DEPEG_PANIC_ALERT` | `100 – 1000 bp` | High-priority stress alert with strict PSM reserve/mint cap enforcement |
| `BROKEN_PEG_BLOCKED` | `> 1000 bp` (`> 10%`) | **HARD BLOCKED FAIL-CLOSED** — zero actionable plan emitted (insolvency / unbacked collateral protection) |

---

## Quick Start (Dry-Run & Offline Verification)

No `npm install` required (pure Node 20+/22 ESM built-ins only):

```bash
# 1. Run offline multi-chain sample scan (6 chains, 0 network I/O -> state/paper/stablecoin_depeg_bot/keeper_status.sample.json)
node stablecoin_depeg_bot/depeg_runner.mjs --sample

# 2. Run single dry-run cycle using configured .env / STABLE_DEPEG_POOLS_FILE
node stablecoin_depeg_bot/depeg_runner.mjs --once

# 3. Run continuous coalesced dry-run watcher (3s poll)
node stablecoin_depeg_bot/depeg_runner.mjs --poll-ms 3000

# 4. Run full unit test suite
node --test stablecoin_depeg_bot/test/unit/stable_depeg.test.mjs
```

### Exit Codes (`--once` / `--sample`)

- `0`: Cycle completed cleanly (dry-run only)
- `1`: Internal runtime error
- `2`: Refused (`STABLE_DEPEG_LIVE_ARMED !== "0"`, malformed CLI flag, or invalid config)
- `3`: `HALT` kill-switch file present or rolling revert-gas circuit breaker tripped

### Emergency Kill Switch

Create `state/paper/stablecoin_depeg_bot/HALT` (any text or empty file) to fail closed immediately on the next cycle:

```powershell
Set-Content -Path state/paper/stablecoin_depeg_bot/HALT -Value "manual ops pause"
```

## Wave 58 PR-B8 — live signer (Lane B)

This folder is Lane B (`scripts/check_lane_guard.py`). It still ships disarmed: `STABLE_DEPEG_LIVE_ARMED=0` runs only the
read-only scan plane, which never reads a key, signs or sends. `STABLE_DEPEG_LIVE_ARMED=1` arms the shared signer in
`keepers_evm/evm_live_signer.mjs` only when the whole live block of `env.example` is valid (operator key file, https://
RPCs without user:pass@, private relays on chain 1 / an explicit sequencer on L2s, gas caps, the V3 executor). Anything
missing exits 2 before any I/O, and the offline sample mode is never armed.

- **What it sends:** gate-accepted plans (never a hard knife-catch on a broken peg) with an owner route
  (`STABLE_DEPEG_EXECUTION_ROUTES_JSON`), through `executeBatchSteps` (Sky LitePSM / Curve / Fluid direct legs) or
  `executeFlashSteps`. W67 (R-118 / KEEPERS-B-2): those V3 routes are atomic and end flat with an on-chain `minProfit`, so
  they hold no depeg inventory and are judged by the atomic-route gate (hard broken-peg breaker on the scanned depeg and on
  the verified live-state row of every leg, forbidden algorithmic assets on every leg, the scanner's net hurdle). A route
  counts as atomic only if it binds on an armed V3 executor. The redemption-solvency gate stays in force for every other
  plan.
- **Revert breaker (W67, KEEPERS-B-8):** Ethereum mainnet relay routes and non-L2 chains keep the strict 3-revert latching
  `HALT`. Reverts on an L2 rollup in sequencer mode use a cost lane: the same rolling USD cap or
  `STABLE_DEPEG_L2_MAX_CONSECUTIVE_REVERTS` (10) trips a paged cooldown (`BREAKER_L2_ALERT` event, `PAGE` line) that clears
  when the window rolls; the `STABLE_DEPEG_L2_MAX_COOLDOWNS_PER_DAY`-th (3) cooldown in 24 h, or strict-lane spend helping
  exceed the USD cap, latches `HALT`. A fill clears only its own lane (an L2 fill never resets the mainnet count); an
  unknown submit mode is strict.
- **Before signing:** the halt files (`state/paper/GLOBAL_HALT`, `state/paper/mev_bot/HALT`, this bot's `HALT`; any stat error
  other than ENOENT counts as halted), the bot's circuit breaker, `eth_call` + `eth_estimateGas` of the exact calldata,
  the V3 profit probe (`minProfit = type(uint256).max` -> `InsufficientProfit(actual)`, then `minProfit` just under it),
  the fee / gas-limit / per-transaction cost caps, and the net profit after gas.
- **Signing and sending:** a pure-JS secp256k1 EIP-1559 signature (RFC 6979, low-s), a durable journal record keyed by the
  transaction hash and written with fsync BEFORE the broadcast, and private submission with `X-Flashbots-Signature`.
  On start and every tick the journal is reconciled by receipt, nonce and lookup. A transaction is never blindly resent.
- **One signer per key:** `state/paper/.signer_lock_<chainId>_<address>.lock`, the same lock mev_bot/v3 uses.
- **Supervisor telemetry:** `keeper_status.json` carries `gas_balance_base_units` (exact wei) and `gasObservedAtMs` only while
  the operator balance reading is under 30 s old. A missing or stale reading omits both, so the fleet supervisor fails closed.

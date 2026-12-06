# APEX Stablecoin Depeg, Curve StableSwap-NG & Protocol PSM Scanner (Wave 19-B, Pure Lane A)

Zero-npm-dependency **Node 22 ESM** multi-chain stablecoin arbitrage and depeg-event scanner with an optional live signer (Lane B, see the last section).

> **SHIPS DISARMED:** `STABLE_DEPEG_LIVE_ARMED=0` runs the read-only scan plane only (`BROADCAST_CAPABLE === false`; the scan RPC client has a read-only method allowlist, so any `eth_send*` / signing / admin method throws before `fetch`). `1` arms only with the complete live block of `env.example`; any other value exits `2` before network I/O.

**Deploy layout:** the runner imports the shared signer and route cache, so it runs from a repo checkout, not from this folder alone: it needs `keepers_evm/` (`evm_live_signer.mjs`, `executor_v3_encoder.mjs`, `soak_metrics.mjs`) and `deploy/multichain_route_cache_engine.mjs` beside it (`rust/apex-napi/` is optional: without a built native addon the bit-exact JS twin quotes). Copying only `stablecoin_depeg_bot/` fails at start with `ERR_MODULE_NOT_FOUND`.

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

### Pools file (`STABLE_DEPEG_POOLS_FILE`)

A JSON array of opportunity specs. With `"onChain": true` every pool, PSM and fee field is read from the chain each cycle (one round trip per cycle on the critical path); without it the static numbers in the file are evaluated as given and need a fresh `timestampMs`. Integers may be JSON strings.

```json
[
  { "opportunityId": "eth-usdc-usdt-curve-univ3", "routeKind": "CURVE_CLMM_ARB", "chainName": "ethereum", "chainId": 1,
    "pair": "USDC/USDT", "tokenA": "USDC", "tokenB": "USDT", "onChain": true,
    "curve": { "poolAddress": "0x<curve pool>", "idxA": 0, "idxB": 1, "decimals": [6, 6] },
    "clmm": { "poolAddress": "0x<uniV3 pool>", "decimals0": 6, "decimals1": 6 } },
  { "opportunityId": "eth-usds-usdc-sky-litepsm", "routeKind": "PSM_DEX_ARB", "chainName": "ethereum", "chainId": 1,
    "pair": "USDS/USDC", "protocolStable": "USDS", "reserveGem": "USDC", "onChain": true,
    "psm": { "address": "0x<LitePSM>", "gemAddress": "0x<USDC>", "pocketAddress": "0x<pocket>", "gemDecimals": 6, "mintCapRemainingUsdMicro": "0" },
    "dex": { "kind": "curve_stableswap_ng", "poolAddress": "0x<curve pool>", "idxStable": 0, "idxGem": 1, "decimals": [18, 6] } }
]
```

- `chainName`: `ethereum`, `hyperevm`, `avalanche`, `xlayer`, `base` or `plasma`. Optional per spec: `minFlashUsdMicro`, `maxFlashUsdMicro`, `flashLoanFeeBps`, `gasUnits`, `l1DataFeeUsdMicro` (scan estimate only).
- `curve.decimals` / `dex.decimals` are required for a pool without `stored_rates()` (pre-NG): decimals are never assumed, an unreadable rate with no configured decimals fails the read (`RPC_POOL_READ_FAILED`). CLMM `decimals0` / `decimals1` are read once from the chain when omitted.
- CLMM token order: for `PSM_DEX_ARB` set `dex.stableIsToken0: false` when the protocol stable is the pool's `token1` (USDS or crvUSD against USDC on Ethereum; `token0` is the lower address). For `CURVE_CLMM_ARB`, `tokenA` must be the CLMM pool's `token0` and `curve.idxA` its Curve index: there is no flag for the other order yet.
- `psm.psmType: "gho_gsm"` needs explicit `tinBps` / `toutBps`. A LitePSM mint cap is not read on chain: `mintCapRemainingUsdMicro` defaults to `0`, which keeps the mint direction off.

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
- **Live profit floor and L1 data fee:** the signer judges the probed on-chain profit after gas against
  `STABLE_DEPEG_MIN_NET_PROFIT_USD` on every chain with a native USD price (`STABLE_DEPEG_NATIVE_USD[_<chainId>]`; without
  one the floor is `STABLE_DEPEG_MIN_NET_PROFIT_WEI_<chainId>`, default 1 wei). On an L2 rollup the L1 data fee is read
  from the OP-Stack `GasPriceOracle` (Optimism, Unichain, World Chain, Base), padded 25 %, taken out of the judged profit
  and counted inside `STABLE_DEPEG_MAX_TX_COST_ETH_<chainId>`. Any other chain outside the L1 list (Ethereum, HyperEVM,
  Avalanche) has no fee reader here, so its plans are skipped with `L2_L1_DATA_FEE_UNACCOUNTED`: today that includes
  X Layer, Plasma and Arbitrum.
- **One signer per key:** `state/paper/.signer_lock_<chainId>_<address>.lock`, the same lock mev_bot/v3 uses.
- **Supervisor telemetry:** `keeper_status.json` carries `gas_balance_base_units` (exact wei) and `gasObservedAtMs` only while
  the operator balance reading is under 30 s old. A missing or stale reading omits both, so the fleet supervisor fails closed.

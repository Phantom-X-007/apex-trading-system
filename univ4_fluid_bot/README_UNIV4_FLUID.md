# APEX Wave 18-A — Uniswap V4 Singleton + Fluid DEX/Vault + RedStone Atom OEV Bot

Standalone **Pure Lane A** dry-run scanner & bid calibrator built with **pure Node 22 ESM built-ins only** (zero external runtime dependencies, no `npm install`, no `node_modules`).

## Modules

| File | Purpose |
| --- | --- |
| `rpc_safety.mjs` | Strictly read-only JSON-RPC failover client (`READ_ONLY_RPC_METHODS` allowlist throws before any `fetch()`), pure-`BigInt` Multicall3 ABI encode/decode, `redactUrl()`, `UNIV4_FLUID_LIVE_ARMED=0` fail-closed guard, `HALT` kill-switch & atomic persisted rolling revert-gas circuit breaker. |
| `univ4_scanner.mjs` | Uniswap V4 `PoolManager.unlock()` 0 bp flash-accounting multi-hop scanner (pure V4 and V4↔V3/Fluid cycles), `LPFeeLibrary` dynamic-fee hook flag (`0x800000`) & volatility-spike fee decay detector, exact `BigInt` currency-delta netting (`delta0 == 0 && delta1 == 0` fail-closed), EIP-1559 gas savings vs V3. |
| `fluid_dex_scanner.mjs` | Fluid DEX Smart-Collateral / Smart-Debt pool cross-venue spread evaluator (vs UniV4/V3/Curve) and Fluid Vault branch/tick batch liquidation planner with exact `BigInt` bad-debt caps, shallow-DEX hyperbolic unwind slippage optimization, and batch vs per-user gas efficiency. |
| `oev_bid_engine.mjs` | RedStone Atom / OEV-Share first-price sealed-bid auction calibrator computing exact `bidWei` via Nash shading `(N-1)/N`, strictly capped by `maxBidShareBp` (≤ 9000 bps) and `netAfterBidUsd >= minProfitUsd`, failing closed on `grossEdge <= gasCost`, `N < 1`, or stale/future oracle timestamps. |
| `univ4_fluid_runner.mjs` | Unified coalesced dry-run loop (`--once`, `--sample`, `--poll-ms`, `--state-dir`), atomic `state/paper/univ4_fluid_bot/keeper_status.json`, and size-rotated redacted `events.jsonl`. |

## Safety Posture (Non-Negotiable)

- **Strictly disarmed by default:** `UNIV4_FLUID_LIVE_ARMED=0`. Setting any other value exits non-zero (code `2`) immediately before touching RPC or disk.
- **Zero keys / zero broadcasting:** `LIVE_BROADCAST_CAPABLE = false`. Any state-mutating RPC call (`eth_sendRawTransaction`, `eth_sendTransaction`, `eth_sign`, `mev_sendBundle`, etc.) throws `ReadOnlyRpcError` before any network request is made.
- **Zero leaked secrets:** Every log line, error message, status snapshot, and JSONL event is scrubbed through `redactUrl()`.
- **Kill-switch & circuit breaker:** Create `state/paper/univ4_fluid_bot/HALT` to immediately halt scans. Corrupt `breaker_state.json` fails closed, writes `HALT`, and preserves the corrupt file intact.

## Quick Verification & Dry-Run Operations

```powershell
# 1. Run full unit test suite (pure Node built-ins, zero network)
node --test univ4_fluid_bot/test/unit/univ4_fluid.test.mjs

# 2. Syntax-check all ESM modules
node --check univ4_fluid_bot/rpc_safety.mjs
node --check univ4_fluid_bot/univ4_scanner.mjs
node --check univ4_fluid_bot/fluid_dex_scanner.mjs
node --check univ4_fluid_bot/oev_bid_engine.mjs
node --check univ4_fluid_bot/univ4_fluid_runner.mjs

# 3. Single offline dry-run pass using deterministic built-in sample fixtures
$env:UNIV4_FLUID_LIVE_ARMED="0"
node univ4_fluid_bot/univ4_fluid_runner.mjs --once --sample

# 4. Verify fail-closed exit when armed flag != "0"
$env:UNIV4_FLUID_LIVE_ARMED="1"
node univ4_fluid_bot/univ4_fluid_runner.mjs --once   # exits non-zero (code 2)

# 5. Continuous coalesced dry-run loop (3s poll)
$env:UNIV4_FLUID_LIVE_ARMED="0"
npm --prefix univ4_fluid_bot run watch:univ4
```

## Runtime State Artifacts

Written atomically under `state/paper/univ4_fluid_bot/` (gitignored):
- `keeper_status.json` — latest redacted dry-run summary across UniV4, Fluid, and RedStone Atom OEV.
- `events.jsonl` (rotated `.1`..`.3`) — redacted scan & halt event trail.
- `breaker_state.json` — persisted rolling revert-gas window & consecutive-revert state.
- `HALT` — emergency stop file (remove manually after investigation to resume).

## Wave 58 PR-B8 — live signer (Lane B)

This folder is Lane B (`scripts/check_lane_guard.py`). It still ships disarmed: `UNIV4_FLUID_LIVE_ARMED=0` runs only the
read-only scan plane, which never reads a key, signs or sends. `UNIV4_FLUID_LIVE_ARMED=1` arms the shared signer in
`keepers_evm/evm_live_signer.mjs` only when the whole live block of `env.example` is valid (operator key file, https://
RPCs without user:pass@, private relays on chain 1 / an explicit sequencer on L2s, gas caps, the V3 executor). Anything
missing exits 2 before any I/O, and the offline sample mode is never armed.

- **What it sends:** executable UniV4 / Fluid candidates whose hook-safety gate passed and that carry an owner-verified
  route (`execution` block or `UNIV4_FLUID_EXECUTION_ROUTES_JSON`) through `executeUniV4Unlock` / `executeFlashSteps` /
  `executeBatchSteps`. RedStone Atom OEV bids stay with the mev_bot/v3 solver.
- **Hooks:** a swap through a V4 hook is sent only when the hook is in `UNIV4_FLUID_HOOK_ALLOWLIST`. The gate reads the
  opportunity's own hops, and the route's `v4Swap` / raw swap steps are checked again when the plan is built. The feed's
  `hookVerified` flag is ignored. Dynamic-fee pools are priced and gated with the live `slot0.lpFee`.
- **Costs and floors:** a route off chain 1 must declare `l1DataFeeWei`; it comes off the probed profit and counts against
  the per-transaction cost cap. The lowest configured USD floor is the minimum net profit after gas and bid.
- **Before signing:** the halt files (`state/paper/GLOBAL_HALT`, `state/paper/mev_bot/HALT`, this bot's `HALT`; any stat error
  other than ENOENT counts as halted), the bot's circuit breaker, `eth_call` + `eth_estimateGas` of the exact calldata,
  the V3 profit probe (`minProfit = type(uint256).max` -> `InsufficientProfit(actual)`, then `minProfit` just under it),
  the fee / gas-limit / per-transaction cost caps, and the net profit after gas.
- **Signing and sending:** a pure-JS secp256k1 EIP-1559 signature (RFC 6979, low-s), a durable journal record keyed by the
  transaction hash and written with fsync BEFORE the broadcast, and private submission with `X-Flashbots-Signature`.
  On start and every tick the journal is reconciled by receipt, nonce and lookup. A transaction is never blindly resent.
- **One signer per key:** `state/paper/.signer_lock_<chainId>_<address>.lock`, the same lock mev_bot/v3 uses.
- **What to copy to a server:** this folder does not run alone. It imports `keepers_evm/evm_live_signer.mjs`,
  `keepers_evm/executor_v3_encoder.mjs`, `keepers_evm/soak_metrics.mjs` and `deploy/multichain_route_cache_engine.mjs` by
  relative path (`rust/apex-napi/` is optional). Keep the repository layout, then check with
  `node univ4_fluid_bot/univ4_fluid_runner.mjs --once --sample` (no network, no key).
- **Latency check:** `node univ4_fluid_bot/test/bench/latency_bench.mjs 25` times a discovery cycle against a mock RPC.
- **Supervisor telemetry:** `keeper_status.json` carries `gas_balance_base_units` (exact wei) and `gasObservedAtMs` only while
  the operator balance reading is under 30 s old. A missing or stale reading omits both, so the fleet supervisor fails closed.

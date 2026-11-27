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

# APEX Wave 20-B — HyperCore ↔ HyperEVM Precompile Read & Cross-Pool Lag Arb Radar

Standalone, zero-dependency Node 22 ESM dry-run radar (Pure Lane A) that reads HyperEVM (`chainId = 999`) native HyperCore L1 precompiles alongside HyperEVM DEX pools (`HyperSwap`, `PRJX`, `KittenSwap`, `WOOFi`, `Laminar`) in a **single atomic Multicall3 `aggregate3` call** using exact `BigInt` arithmetic.

## Architecture

1. **`rpc_safety.mjs`** — Strictly read-only JSON-RPC failover client & pure-`BigInt` ABI/Multicall3 layer:
   - Enforces `HYPERCORE_ARB_LIVE_ARMED=0` fail-closed before any network or disk I/O (any other value exits code `2`).
   - Strict 5-method RPC allowlist: `eth_chainId`, `eth_blockNumber`, `eth_getBlockByNumber`, `eth_gasPrice`, `eth_call` ONLY. Any other RPC method throws `RPC_METHOD_FORBIDDEN` before `fetch()`.
   - Verifies `eth_chainId === 999` on every endpoint; wrong-chain endpoints are banned immediately (`RPC_WRONG_CHAIN`).
   - Redacts embedded URLs (`redactUrl()`) and scrubs bearer/API/key tokens (`scrubSecrets()`) across all logs, errors, status JSON, and JSONL events.
   - Manages the fail-closed `HALT` kill switch (`state/paper/hypercore_evm_arb/HALT`), persisted rolling circuit breaker (`breaker_state.json`), atomic `keeper_status.json` writes, and size-rotated `events.jsonl`.

2. **`precompile_reader.mjs`** — Single-Multicall3 HyperCore precompile & HyperEVM DEX pool decoder:
   - HyperCore L1 read precompiles (configurable via env/options):
     - `markPx(uint32 perpIdx)` at `0x0000000000000000000000000000000000000806` → `uint64`
     - `oraclePx(uint32 perpIdx)` at `0x0000000000000000000000000000000000000807` → `uint64`
     - `spotPx(uint32 spotIdx)` at `0x0000000000000000000000000000000000000808` → `uint64`
     - `l1BlockNumber()` at `0x0000000000000000000000000000000000000809` → `uint64` (HyperCore L1 block sanity check: an unreadable, zero or regressed L1 block fails every core price closed)
     - `bbo(uint32 assetIdx)` at `0x000000000000000000000000000000000000080e` → `(uint64 bid, uint64 ask)` (spot uses `10000 + spotIdx`)
   - Exact pure-`BigInt` WAD (`1e18`) normalization (zero floats):
     - Perp: `raw / 10^(6 - szDecimals) * 1e18 = raw * 10^(12 + szDecimals)` (`0 <= szDecimals <= 6`)
     - Spot: `raw / 10^(8 - baseSzDecimals) * 1e18 = raw * 10^(10 + baseSzDecimals)` (`0 <= baseSzDecimals <= 8`)
   - Batched in ONE `Multicall3.aggregate3` call with HyperEVM DEX `slot0()` (V3 / Slipstream), `globalState()` (Algebra / KittenSwap), `getReserves()` (V2 / Laminar), and `querySwap()` (WOOFi PMM).
   - Fails closed on reverted precompile calls, zero/negative prices, `uint64` overflow, or crossed/locked BBO (`bid >= ask` or `bid == 0`).

3. **`dislocation_scanner.mjs`** — Dual-track dislocation & lead-lag detector across `WHYPE/USDC`, `UBTC/USDC`, `UETH/USDC`, `HYPE/USDT0`, `kHYPE/WHYPE`, `PURR/USDC`, plus the Core-cross pairs `WHYPE/UETH` and `WHYPE/UBTC` (synthetic touch `baseBid/quoteAsk` .. `baseAsk/quoteBid`). The pool registry (address, DEX, kind, fee tier, token0 orientation) is aligned with the chain-verified `mev_bot/hyperevm_common.mjs` POOLS list (Wave 58 corrected 7 mislabelled pools):
   - **Track 1 (Zero-Capital Cross-Pool Lag Arb):** Detects when Pool A has repriced toward HyperCore BBO mid while Pool B lags. Computes exact `BigInt` flash-swap edge (`spreadBp - feeA - feeB - flashFeeBp - gasBp`) and ceiling-rounded USD micro gas cost, prioritizing confirmed lead-lag arbs as `IMMEDIATE_LEAD_LAG`.
   - **Track 2 (Read-Only Basis & Funding-Stress Signal):** Measures DEX-vs-Core BBO touch basis (`DEX_DISCOUNT_TO_CORE_BID` / `DEX_PREMIUM_TO_CORE_ASK` / `INSIDE_CORE_BBO` — never mid-fill mirages) and perp `markPx` vs `oraclePx` premium to emit read-only basis and `OI_SQUEEZE` alerts. Cross-domain HyperCore hedges are asynchronous and non-atomic (`nonAtomicReadOnly: true`).

4. **`hypercore_arb_runner.mjs`** — Coalesced non-overlapping CLI dry-run runner (`--once`, `--poll-ms`, `--sample`, `--state-dir`).

## Quickstart (Dry Run Only)

```powershell
# Run full unit test suite (zero npm install required)
node --test hypercore_evm_arb/test/unit/hypercore_arb.test.mjs

# Run offline chain-999 Multicall3 sample scan (zero network I/O)
node hypercore_evm_arb/hypercore_arb_runner.mjs --sample

# Single read-only scan against a HyperEVM chain-999 node with Core state enabled
$env:HYPERCORE_ARB_LIVE_ARMED="0"
$env:HYPERCORE_ARB_RPC_URLS="https://rpc.example.invalid/YOUR_API_KEY_PLACEHOLDER"
node hypercore_evm_arb/hypercore_arb_runner.mjs --once

# Continuous 1s coalesced dry-run loop
node hypercore_evm_arb/hypercore_arb_runner.mjs --poll-ms 1000
```

## Exit Codes & Kill Switch

| Exit Code | Meaning |
|---:|---|
| `0` | Scan completed cleanly (dry-run only) |
| `1` | Unexpected runtime error |
| `2` | Refused (`HYPERCORE_ARB_LIVE_ARMED !== "0"`, invalid CLI/config, forbidden RPC method, or wrong `chainId`) |
| `3` | Halted (`state/paper/hypercore_evm_arb/HALT` present or circuit breaker tripped under `--once`) |

To halt immediately, create `state/paper/hypercore_evm_arb/HALT` (or inside `--state-dir`). Note that HyperEVM RPC nodes without HyperCore state will fail precompile reads (`PRECOMPILE_CALL_FAILED`) and this radar fails closed on those assets rather than fabricating prices.

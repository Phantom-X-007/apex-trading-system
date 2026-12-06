# MEV kit v3.0: low-latency keeper and multi-RPC broadcaster

v3 is **additive**. It adds four modules next to the sealed v2.5 kit and edits none of the v2.5 modules. Since Wave 67 (held PR, owner approval) `mev_bot/launch_lock.json` seals the v3 modules and the v3 contract sources too (28 files). It also leaves `contracts/ApexAtomicFlashExecutor.sol` alone. `node mev_bot/verify_launch_lock.mjs --require-artifact` reports 28/28, so the v2.5 Day-1 soak runs unchanged.

v3 imports the sealed modules read-only. Every send still goes through the sealed gates: `keeper_engine.maybeExecute` and `felix_cdp_keeper.maybeSend`, plus the sealed `Breaker`.

v3 lives in its own folder, `mev_bot/v3/`, rather than at the kit root. The existing kit tests (`morpho.test.mjs`, `v24_felix_algebra_hardening.test.mjs`) require every `.mjs` file at the root of `mev_bot/` to be sealed. Keeping v3 out of the root leaves that rule true: the sealed v2.5 bundle is still complete, and no sealed module imports v3. A v3 test pins both facts.

| File | Role |
|---|---|
| `mev_bot/v3/v3_fast_rpc.mjs` | Transport: fast ethers provider options, armed URL policy, newHeads header reuse, background snapshots, micro-batching, parallel broadcast, nonce cache, pending-tx journal, WS subscription |
| `mev_bot/v3/v3_local_sizer.mjs` | Exact BigInt Uniswap V3 / Algebra / WOOFi sizing; optional Rust N-API behind an exact-parity gate |
| `mev_bot/v3/v3_fast_keeper.mjs` | Arbitrage + HyperLend + Morpho keeper (wraps the sealed `createKeeper`), `FastBreaker`, CLI |
| `mev_bot/v3/v3_felix_ws_keeper.mjs` | Felix CDP keeper on WS newHeads (wraps the sealed `createFelixKeeper`), CLI |

## Audit items (2026-12-01) and what v3 does

1. **ethers batch stall.** Every `JsonRpcProvider` v3 builds uses `{ staticNetwork: true, cacheTimeout: -1, batchMaxCount: 1 }`. The v2.5 arb provider in the sealed `hyperevm_ws_keeper.mjs` still omits `batchMaxCount`. A test pins that finding.
2. **RTT #1.** The scan's gas context is read from the `eth_subscribe("newHeads")` header: number, timestamp, baseFeePerGas and gasLimit. A fresh header costs zero round trips. When the header is stale or incomplete, the scan reads the block from the network instead.
3. **Blocking side reads.**
   - `allMids`, the kHYPE oracle and the hourly WOOFi re-verification run on background timers. A scan never waits on them.
   - A price snapshot older than `APEX_V3_MIDS_MAX_AGE_MS` counts as no price, so nothing is executable.
   - WOOFi legs switch off when their hourly re-verification is overdue.
4. **Synchronous disk reads before signing.**
   - `FastBreaker` is the sealed `Breaker` with its HALT files and state file mirrored in memory (fs.watch plus a debounced async re-validation). In the steady state a pre-sign check reads nothing from disk.
   - The exact sealed synchronous check runs instead when a change event arrives, the mirror is stale, the watcher breaks, or the breaker is not in its steady state (tripped, corrupt, cooldown, unwritable).
   - State transitions still use the sealed synchronous atomic write.
   - A property test drives the sealed and the fast breaker through 420 random operations, and every answer matches.
5. **Nonce.** A pre-send asks the chain for one count, `pending`, and serves `latest` from memory when the two agree. On a mismatch it re-reads `latest`, so the sealed "pending transaction" trip still fires. Head, count, balance and re-simulation go out in one micro-batched POST.
6. **Broadcast.**
   - The signed transaction goes to every verified endpoint at once, and the first acceptance wins (`Promise.any`). An endpoint that answers with another hash is never trusted.
   - A failed broadcast is looked up on every endpoint. It counts as a plain failed send only when all of them answer "not known". Any other result is treated as ambiguous and halts.
   - Logs and errors show only redacted URLs and allowlisted codes.
7. **Sizing waterfall.**
   - Routes are sized locally with exact Uniswap V3 SqrtPriceMath; the tests reproduce the v3-core reference vectors.
   - All executor simulations and gas estimates for the 2-hop, WOOFi and 3-hop routes go out in one batched round trip. The executor's `InsufficientProfit` revert is still the only source of profit numbers.
   - The optional N-API module (`rust/apex-napi/index.mjs`, absent today) is used only if it matches the JS results bit for bit.
8. **Felix.** Felix scans are triggered by WS newHeads (coalesced), with an HTTP heartbeat only while the socket is silent. The header is the gas context. The trove reads stay as two Multicall3 rounds, because round B needs round A's price.
9. **Disarmed by default.** v3 signs only when all of the following hold:
   - **Both** `APEX_MEV_V3_LIVE_ARMED=1` and `APEX_MEV_LIVE_ARMED=1` are set (Felix: `APEX_FELIX_LIVE_ARMED=1`).
   - The launch lock is intact.
   - Every RPC URL is `https://` or loopback `http://`, the WS URL is `wss://` or loopback `ws://`, and no URL carries `user:pass@`.
   - `APEX_TREASURY_ADDRESS` is set, is not the operator key, and matches the executor's `treasury()`.
   - The signer is a local `ethers.Wallet`.
   - Every sealed startup gate passes.

   A durable pending-tx journal (`v3_pending_tx.json`) is written before any endpoint sees a transaction. Every other send is refused until that record reconciles on chain, by receipt or by an advanced nonce, and it is charged once by hash. No keys are hard-coded.

## Measured round trips (simulated chain, `test/unit/v3_fast_keeper.test.mjs`)

Each figure counts sequential network waves for one scan against the same simulated chain with the same sealed `makeRpc` client:

| Scenario | v2.5 sealed `scanOnce` | v3 `scanOnce` |
|---|---|---|
| Executable 2-hop | 5 waves, 12 POSTs | 2 waves, 2 POSTs |
| Nothing executable (both stages searched) | 8 waves, 22 requests | 2 waves, 9 requests |
| Armed pre-send | 1 ethers batch after its stall window | 1 POST, no stall; `latest` nonce from memory after the first send |

These are round-trip counts. Wall-clock latency depends on the endpoint and has not been measured on the VPS.

## State and kill switches

- v3 keeps its own state in `state/paper/mev_bot_v3/`: `breaker_state.json`, `felix_breaker_state.json`, `HALT`, `v3_pending_tx.json`, events and status.
- The v2.5 kill switch `state/paper/mev_bot/HALT` stops v3 as well.
- **Stop v2.5 before arming v3:** v2.5 and v3 share `mev_bot/.env` (`APEX_MEV_LIVE_ARMED=1`) and the operator key, so running both armed simultaneously would double gas/revert budgets and race nonces. Armed v3 preflight fails closed if `state/paper/mev_bot/keeper_status.json` (or `felix_keeper_status.json`) shows a fresh (`<= 5 min`) armed v2.5 keeper or is unreadable.
- Set `APEX_NAPI_DISABLE=1` when running v3 armed until `v3_local_sizer.mjs` is wired to `mc_evm_v3_v4_quote`.
- On first start, v3 seeds its borrower and Morpho index caches from v2.5's caches as read-only copies.

## Running (dry run)

```
node mev_bot/v3/v3_fast_keeper.mjs --once
node mev_bot/v3/v3_felix_ws_keeper.mjs --once
APEX_HYPEREVM_WS_URL=wss://... node mev_bot/v3/v3_fast_keeper.mjs
```

Arming v3, setting the cap, and any reseal that would bring the v3 files under the launch lock all need the owner's explicit approval. The Wave 67 reseal brings the v3 files under the launch lock; the armed Atom solver also refuses a planner module the lock does not seal.

# APEX EVM Hidden Edges Bot (Lane B, ships disarmed)

Watcher for three institutional zero-capital EVM mechanisms, **dry-run by default**, with an armed signer path for two of
them (see "Live signer" at the end). The mechanisms are documented in
[`docs/HIDDEN_ZERO_CAPITAL_EDGES_2026.md`](../docs/HIDDEN_ZERO_CAPITAL_EDGES_2026.md) (edges #5, #7, #8). Its math mirrors the
offline Python spec in [`apex/firepit_preliq_evc_engine.py`](../apex/firepit_preliq_evc_engine.py), redone in exact `BigInt`.

| Scanner | File | What it finds |
|---|---|---|
| Uniswap `UNIfication` `TokenJar` / `Firepit.release()` | `firepit_basket_scanner.mjs` | Prices the whole long-tail ERC-20 basket (Multicall3 balances), drops fee-on-transfer / illiquid / blocked / dust tokens, picks the optimal capped subset where `token_net_unwind > marginal_swap_gas`, and shows how much earlier than a top-4 bot the release clears the fixed UNI burn (`breakevenEarlierPct`, the 5-15 % edge). |
| Morpho Blue `PreLiquidation` + `AdaptiveCurveIRM` | `morpho_preliq_watcher.mjs` | Predicts the **exact block** where interest accrual pushes a borrower's LTV past `preLltv` (and the block where the bonus first clears gas), long before the hard `LLTV` standard-liquidation block. Emits READY (ready `preLiquidate` calldata) and WATCH alerts. |
| Euler V2 `EVC.batch()` | `euler_evc_scanner.mjs` | Expands every owner into all 256 virtual sub-accounts (`owner XOR id`), prices multi-collateral reverse-Dutch liquidations leg by leg (cheapest unwind first), enforces the cool-off and the liquidator sub-account post-check. |

`hidden_edges_runner.mjs` runs all three in one coalesced loop. `rpc_and_safety.mjs` holds the read-only RPC client, ABI /
Multicall3 helpers, `redactUrl`, the HALT switch and the revert-gas circuit breaker.

## Safety posture (read this first)

- **Dry run by default.** `HIDDEN_EDGES_LIVE_ARMED=0` is the shipped value. The scan plane never reads a key and its RPC client
  has a **read-only method allowlist** (`eth_call`, `eth_getLogs`, `eth_getBlockByNumber`, ...): `eth_sendRawTransaction` and every
  other write method throw before any network I/O. `=1` arms only with the complete live block of `env.example`; anything
  missing, malformed, or any other value is **refused with exit 2** before any I/O. Arming is the owner's act.
- **Zero dependencies, one sibling folder.** Node >= 20 built-ins only: no `npm install`, no `node_modules` (the optional
  `HIDDEN_EDGES_WS_URLS` trigger needs Node 22's built-in WebSocket; without it the poll loop runs alone). The runner imports
  the fleet's shared signer, so the deploy unit is **two folders side by side**: `evm_hidden_edges_bot/` and `keepers_evm/`
  (`evm_live_signer.mjs`, `executor_v3_encoder.mjs`, `soak_metrics.mjs`). Copied alone, the bot stops at start with
  `ERR_MODULE_NOT_FOUND ... keepers_evm/evm_live_signer.mjs`. State defaults to `../state/paper/` next to both folders
  (signer lock, HALT files, this bot's own directory); `HIDDEN_EDGES_STATE_DIR` moves the bot's own directory.
- **Fail closed.** Missing, stale (`maxTelemetryAgeMs`), future-dated, negative, `NaN`, overflowing or malformed data skips the
  opportunity; a corrupt breaker file or unreadable HALT counts as tripped / halted.
- **No leaks.** Every log line, error and status/event file goes through `redactUrl()` (URLs shrink to `scheme://host`).
- **Exact math.** All token / wei / USD amounts are `BigInt` (USD micro-units `1e6`, ratios WAD `1e18`, `exp`/`ln` in RAY `1e27`).
  Costs round up, proceeds round down.
- **Clock domains stay separate.** Telemetry freshness uses the receipt clock vs the PC clock; Morpho `lastUpdate` and the Euler
  cool-off use chain time vs chain time. The only cross-domain check is a coarse head-lag guard (`*_MAX_HEAD_LAG_S`, default 90 s).

## Run it

```powershell
cd evm_hidden_edges_bot
copy env.example .env           # .env is git-ignored; fill in RPC URLs and contract addresses
node hidden_edges_runner.mjs --once --offline-sample   # deterministic fixtures, no network (try this first)
node hidden_edges_runner.mjs --once                    # one live read-only cycle
node hidden_edges_runner.mjs --poll-ms 3000            # coalesced loop (also: npm run watch:hidden)
node --test test/unit/hidden_edges.test.mjs            # offline unit suite
```

Exit codes: `0` ok, `1` internal error, `2` refused (armed flag, bad config, bad usage), `3` HALT or breaker tripped (`--once`).

## State and kill switch

Everything lives under `state/paper/evm_hidden_edges_bot/` (git-ignored; override with `HIDDEN_EDGES_STATE_DIR` or `--state-dir`):

| File | Purpose |
|---|---|
| `keeper_status.json` | Atomic per-cycle status: `armed:false`, `dryRun:true`, per-scanner status, breaker, alert count. |
| `events.jsonl` | Alerts (full dry-run plans), halts, scanner errors; rotated at 5 MB, 3 files kept. |
| `HALT` | **Kill switch.** Create the file (any content) and the next cycle scans nothing. Delete it to resume. |
| `breaker_state.json` | Rolling revert-gas ledger. Trips -> writes `HALT` when gas in the window exceeds `HIDDEN_EDGES_MAX_REVERT_GAS_USD` or reverts come `HIDDEN_EDGES_MAX_CONSECUTIVE_REVERTS` in a row. |

Scanners that are not configured report `UNCONFIGURED` (never a crash). Run one instance per chain (separate env and state dir).

## Configuration

`env.example` lists every variable with placeholders only. Operator-supplied inputs are strict-schema JSON files:

- **Firepit:** `FIREPIT_TOKEN_LIST_FILE` (`[{address, symbol, decimals, feeOnTransfer?, illiquid?, blocked?}]`) and
  `FIREPIT_QUOTES_FILE` (your off-chain pricer: UNI price, buy slippage, gas, and per-token `priceUsd`, `unwindSlippageBps`,
  `swapFeeBps`, `marginalGasUsd`; stale quotes fail the scan, a token without a quote is treated as illiquid, never guessed).
- **Morpho:** `MORPHO_TARGETS_FILE` (`{targets:[{marketId, borrower, preLiquidation, loanPriceUsd}]}`, e.g. an indexer export;
  `MORPHO_DISCOVERY_BLOCKS` adds borrowers seen in recent `Borrow` logs: default one day of blocks at `MORPHO_BLOCK_TIME_MS`,
  capped at 10,000 (7,200 at 12 s), `0` = off) plus `MORPHO_NATIVE_PRICE_USD` for gas in USD. A position is priced with the
  `PreLiquidation` contract's own `preLiquidationOracle`, which can differ from the market's oracle. In the loop, discovery is
  incremental: after the first window a market is asked only for its new blocks plus a reorg overlap that is re-read and
  replaced (a `Borrow` a short reorg moved or removed follows it). The overlap is 64 blocks at 12 s kept as time
  (`morphoDiscoveryOverlapBlocks`: 384 at 2 s, 3,072 at 250 ms, never above the window). Every request is at most the span
  the provider accepts (a range-limit answer halves the span and retries, so a lag larger than the provider's cap is walked
  in chunks; every accepted read doubles the span back toward the window, and a refused span is asked again only after 16
  accepted reads, so a burst of range-limit answers never leaves discovery permanently behind). The per-market, per-cycle
  `eth_getLogs` budget is 16, scaled up to cover the overlap at the provider's span (`morphoDiscoveryRequestBudget`, at most
  128). Each cycle reads the tip first: the new blocks plus the previous cycle's new blocks (the hot band, so a reorg of
  the last tip is seen the next cycle), in one wave of up to 8 windows sent together, never probing a span above the one
  the provider last accepted. The overlap re-read and the backfill follow with what is left, also in parallel waves (at
  most 8 waves each per cycle); when the overlap does not fit, the re-read stops, the cycle is not complete, and the next
  cycle resumes where it stopped (a rolling cursor kept on every cut), so the whole overlap is re-read over a few
  consecutive cycles. A steady 12 s / 2 s chain is one request in one wave, as before; 100 ms behind a 10-block cap went
  from ~124 sequential `eth_getLogs` a cycle to ~8 waves with the tip in the first. Each scan reports `discoveryWaves`,
  `discoveryRequests` and per-market `discoveryCoverage` (tip and re-read ranges, `fin`, cursor, complete).
  No window above the cycle's head is ever asked: a lagging endpoint whose head is below the range already
  scanned reads nothing and reports `DISCOVERY_HEAD_LAGGING` (never complete) until its head reaches that range (after 64
  such cycles in a row the window of its own head is read afresh). A "beyond current head" answer is an error, never a
  range limit. Window blocks not read yet are reported as `discoveryBacklogBlocks` and read by
  the next cycles; a failed read is reported in `discoveryErrors` and keeps the borrowers already known. Reorgs deeper than
  the overlap are outside this guarantee. A single `--once` run on a provider that caps the range reads the newest accepted
  span only (the backlog is reported); the loop completes it.
- **Euler:** `EULER_EVC`, `EULER_VAULTS`, and owners via `EULER_OWNERS` / `EULER_OWNERS_FILE`; `EULER_LIQUIDATOR_OWNER` is an
  address only (never a key). Armed, each `HIDDEN_EDGES_EULER_ROUTES_JSON` route names its `profitToken` and where the surplus
  lands (`profitAccount`: `"$OWNER"`, the signer EOA, the default for a plain ERC-20; `"$LIQUIDATOR"`, the default only for a
  route vault's shares). A liquidator sub-account other than 0 (`EULER_LIQUIDATOR_SUB_ID`, default 255) is an address with no
  key: a plain ERC-20 left there is stuck, so `"$LIQUIDATOR"` with a plain token is refused. The armed start checks that every
  `profitToken` answers `balanceOf` (a codeless address or the `0xeeee…` native sentinel refuses it), and a reward reading that
  cannot be taken is charged to the breaker.

## Reading an alert

Alerts are `FIREPIT_RELEASE_PLAN`, `MORPHO_PRELIQ_ALERT` (`READY` or `WATCH`) and `EULER_EVC_BATCH_PLAN`. Each carries
`dryRun:true`, `broadcast:false`, the expected net in USD micro-units (`1000000` = $1), and the plan steps. Morpho's forecast
block fields (`preLltvBreachBlock`, `profitOpenBlock`, `hardLltvBreachBlock`) are exact under three stated assumptions: constant
utilization, constant oracle price (interest-only breach) and constant block time. An oracle move changes them; the next poll
re-predicts.

## Before trusting a live read

The contract function signatures are pinned in each scanner's `ABI` table (Multicall3 `aggregate3`, ERC-20, Morpho Blue,
PreLiquidation, `AdaptiveCurveIrm`, EVC, EVault). They were written from the documented interfaces and exercised only against an
in-repo mock chain. **Verify them against the deployed contracts with `--once` on a read-only RPC before relying on any output**; a
wrong signature fails closed (the call reverts or fails to decode and the position is skipped, never priced).

## Wave 58 PR-B8 — live signer (Lane B)

This folder is Lane B (`scripts/check_lane_guard.py`). It still ships disarmed: `HIDDEN_EDGES_LIVE_ARMED=0` runs only the
read-only scan plane, which never reads a key, signs or sends. `HIDDEN_EDGES_LIVE_ARMED=1` arms the shared signer in
`keepers_evm/evm_live_signer.mjs` only when the whole live block of `env.example` is valid (operator key file, https://
RPCs without user:pass@, private relays on chain 1 / an explicit sequencer on L2s, gas caps, the V3 executor). Anything
missing exits 2 before any I/O, and the offline sample mode is never armed.

- **What it sends:** READY Morpho PreLiquidations through `ApexAtomicFlashExecutorV3.executeMorphoPreLiq` (owner unwind
  route per market), and Euler V2 liquidations through a direct-EOA `EVC.batch` (enableController, enableCollateral,
  liquidate with fresh `checkLiquidation` amounts, then the owner unwind, which must end in `verifyDebtMax(vault, liquidator, 0)`).
  The EVC is never allowlisted on V3. Firepit stays dry-run.
- **Where it sends (armed):** on every chain the shared signer has an L1 fee model for (`l1FeeModelOf` in
  `keepers_evm/evm_live_signer.mjs`, imported by `isArmedExecutionChain` in `hidden_edges_live_plans.mjs`, never copied):
  today Ethereum `1`, HyperEVM `999`, Avalanche `43114`, Sepolia `11155111` (L1), Arbitrum `42161` (fee inside gas), and
  the OP Stack chains OP `10`, Base `8453`, Unichain `130`, World Chain `480`, Base Sepolia `84532`, OP Sepolia `11155420`.
  **The signer charges the rollup L1 data fee** (OP Stack: `GasPriceOracle.getL1FeeUpperBound` + `getOperatorFee`, carried
  over the submission window) and deducts it from the expected profit in every money check; this bot never deducts it
  itself. Any chain the signer has no model for (Blast, Linea, Scroll, zkSync, Holesky, Hoodi, an unknown id) stays
  scan-only when armed: the scan and alerts are unchanged, no plan reaches the signer, each is listed in
  `liveExecution.planSkips` with `L2_L1_DATA_FEE_UNACCOUNTED`, and `liveExecution.scanOnlyChains`, the start line and a
  `LIVE_CHAIN_SCAN_ONLY` event name the chain. No env var, route or plan field adds a chain. An Euler plan whose batch
  simulation reverts in the signer sits out `min(2^n, 64)` cycles after its n-th revert in a row.
- **Morpho everywhere, Euler on L1-fee-free chains only (W68 round 5):** Morpho V3 plans carry an on-chain `minProfit` and
  run on every chain above. An Euler `EVC.batch` has no on-chain profit floor (`verifyDebtMax` only proves the debt is
  repaid) and its expected profit is the scanner's static estimate, so Euler plans are armed only where `l1FeeModelOf` is
  `L1` (`1`, `999`, `43114`, `11155111`) and refused on every rollup with `EULER_ROLLUP_NO_PROFIT_FLOOR`. Every Euler route
  must name its `profitToken` (the token the unwind leaves the surplus in): the plan carries a realized-reward probe
  (`balanceOf(liquidator sub-account)` at the mined block and the block before), so a batch that lands but delivers less
  than its gas is charged to the breaker as `SUCCESS_NET_LOSS`.
- **Minimum net profit per chain:** the signer's `minNetProfitWei` (default 1 wei) is lifted on every armed execution chain
  to the highest of `MORPHO_MIN_NET_PROFIT_USD` / `EULER_MIN_NET_PROFIT_USD` of the engines on that chain, at that chain's
  own native price; a higher `HIDDEN_EDGES_MIN_NET_PROFIT_WEI_<id>` still wins. A chain with no price refuses the armed start.
- **What the owner configures per armed chain** (no address is defaulted or invented): `HIDDEN_EDGES_LIVE_CHAIN_IDS`,
  `HIDDEN_EDGES_LIVE_RPC_URLS_<id>`, a private sequencer endpoint `HIDDEN_EDGES_SEQUENCER_URLS_<id>` (every chain but 1),
  `MORPHO_BLUE` / `EULER_EVC` / `EULER_VAULTS` of that chain, this bot's V3 executor `HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_<id>`,
  route tables whose `chainId` is that chain, and `MORPHO_BLOCK_TIME_MS` (required to arm Morpho on any chain but 1 /
  11155111: the discovery window, its reorg overlap and the alert horizon are counted in blocks). Each chain's native price
  is `HIDDEN_EDGES_NATIVE_USD_<id>`; the un-suffixed `HIDDEN_EDGES_NATIVE_USD` prices only a session whose armed chains and
  enabled scan chains (`MORPHO_CHAIN_ID`, `EULER_CHAIN_ID`, `FIREPIT_CHAIN_ID`) are one chain, and never any other chain.
  `profitTokenIsNative` holds only for the chain's own wrapped native token (`WRAPPED_NATIVE_BY_CHAIN`; Base / OP
  `0x4200…0006`, Arbitrum WETH; the testnets are not listed, so the flag is refused there). Gas caps on rollups are the
  signer's defaults (2 gwei base-fee cap, 0.5 gwei priority, 8 M gas, 0.01 ETH per transaction including the L1 fee):
  no cap row was added or raised.
- **Discovery on fast chains:** the reorg overlap keeps Ethereum's 12.8 min as time (64 blocks at 12 s, 384 at 2 s, 3,072
  at 250 ms) and the alert horizon defaults to one day of blocks. The discovery window stays capped at 10,000 blocks per
  eth_getLogs (about 5.6 h on Base / OP, about 42 min at Arbitrum's 250 ms), so on a rollup use the durable borrower index
  (`HIDDEN_EDGES_MORPHO_INDEX_*`) for full coverage. The per-cycle eth_getLogs budget scales with the overlap at the
  provider's accepted span (`ceil(overlap / span) + 8`, at least 16, at most 128), and the new blocks at the tip are read
  every cycle even when the overlap re-read cannot finish (that cycle reports `DISCOVERY_BEHIND`, never complete). The
  borrower index's reorg re-read keeps its 144 s as time (12 blocks at 12 s, 72 at 2 s, 500 at 250 ms).
- **Before a plan reaches the signer:** a Morpho route is refused unless its `chainId` is the scan chain's integer id and its
  `loanToken` is the market's own. The loan token and its decimals come from the scanner's on-chain read and are what is
  bound: a route's `profitTokenDecimals` may only agree with them, and `profitTokenIsNative` is honoured only when that loan
  token is the chain's wrapped native token. Route numbers are taken as written (a list or a quoted number is refused, never
  converted). Euler plans are read best expected net first, at most 8 `checkLiquidation` calls in flight, and only until
  `HIDDEN_EDGES_MAX_PLANS_PER_CYCLE` plans are built; those reads are at `latest` (the legs of one batch are not pinned to
  one block), which the signer's simulation of the whole batch covers.
- **Before signing:** the halt files (`state/paper/GLOBAL_HALT`, `state/paper/mev_bot/HALT`, this bot's `HALT`; any stat error
  other than ENOENT counts as halted), the bot's circuit breaker, `eth_call` + `eth_estimateGas` of the exact calldata,
  the V3 profit probe (`minProfit = type(uint256).max` -> `InsufficientProfit(actual)`, then `minProfit` just under it),
  the fee / gas-limit / per-transaction cost caps, and the net profit after gas. **RPC failover (W68 round 6):** the
  probe, the final `eth_call` and `eth_estimateGas` are pinned to the head block the plan is signed against (EIP-1898
  `{ blockHash }`, `eth_estimateGas` by number), so a lagging endpoint can only answer for that block or say it does not
  have it. They fail over only on a transport failure or an unknown-block answer; any other JSON-RPC error, whatever its
  shape, is final (`SIMULATION_FAILED`, nothing signed). In the scan plane (`makeFailoverRpc`) an `eth_getLogs` error
  answer is never failed over (the first endpoint's range / size limit reaches Morpho discovery unchanged), and only a
  read pinned to a block number or hash fails over on a provider error; every other read fails over on transport only.
  **Signer head (W68 round 7):** the head the plan is signed against must carry a timestamp no older than
  `HIDDEN_EDGES_MAX_HEAD_AGE_MS` (default 30 s) and a number no lower than the highest head this chain already accepted
  and the plan's scan block (`minBlockNumber`: Morpho's forecast head, Euler's scan head); a head that fails is checked
  against every other read endpoint once before the plan is refused (`STALE_HEAD`). The head read fails over on transport
  only, the read client returns to the primary endpoint 30 s after a failover, Euler `checkLiquidation` is pinned to the
  scan block (an error answer drops the plan; no scan block, `NO_SCAN_BLOCK`), and the OP Stack L1 / operator fee is read
  pinned to the simulation block (any error answer: `L1_FEE_UNAVAILABLE`, nothing signed).
- **Signing and sending:** a pure-JS secp256k1 EIP-1559 signature (RFC 6979, low-s), a durable journal record keyed by the
  transaction hash and written with fsync BEFORE the broadcast, and private submission with `X-Flashbots-Signature`.
  On start and every tick the journal is reconciled by receipt, nonce and lookup. A transaction is never blindly resent.
- **One signer per key:** `state/paper/.signer_lock_<chainId>_<address>.lock`, the same lock mev_bot/v3 uses.
- **Supervisor telemetry:** `keeper_status.json` carries `gas_balance_base_units` (exact wei) and `gasObservedAtMs` only while
  the operator balance reading is under 30 s old. A missing or stale reading omits both, so the fleet supervisor fails closed.

# APEX Wave 17-C — Standalone Zero-Collateral EVM Protocol Keepers (`keepers_evm/`)

> **Lane Classification:** **Lane B** since Wave 58 (B6 promotion, PR-B8 live signer). Ships disarmed (`KEEPER_LIVE_ARMED=0`): the dry-run scan plane (`LIVE_BROADCAST_CAPABLE = false`) never reads a key or sends. The armed EOA signer is described at the end of this file. Zero external runtime dependencies.

## 1. Architecture (Zero Smart Contracts, Zero Flash Loans, $0 Collateral)

All three keepers target permissionless on-chain protocol entrypoints where the protocol pays the EOA caller directly in the same transaction without requiring a custom executor contract, flash loan, or trading collateral:

1. **Curve `PegKeeperV2.update()` (`pegkeeper_v2.mjs`)**
   - Batches `estimate_caller_profit()`, `last_change()`, `action_delay()`, and `debt()` across configured crvUSD / scrvUSD PegKeeperV2 pools in a single Multicall3 (`0xcA11bde05977b3631167028862bE2a173976CA11`) read.
   - Evaluates exact `BigInt` caller reward (`20–50%` of realized peg-defense profit) minus EIP-1559 gas cost (`baseFee + priorityFee`, rounded UP conservatively) and enforces `action_delay` cooldowns.
   - Simulates candidates clearing `minProfitUsd` via `eth_call` + `eth_estimateGas` (with `+15%` gas buffer) and re-validates net profit against actual simulated return value and gas.

2. **Sky / MakerDAO `Dog.bark()` & `Clipper.redo()` (`sky_bark_redo.mjs`)**
   - Computes exact Maker/Sky `1e45` RAD kick bounties: `coin = tip + (tab * chip) / 1e18`.
   - `Dog.bark(ilk, urn, kpr)`: Checks `ink * spot < art * rate` (exact Vat unsafe condition) and available `Dog.Hole - Dog.Dirt` / per-ilk `hole - dirt` capacity before simulating `bark`.
   - `Clipper.redo(id, kpr)`: Detects stale/expired Dutch auctions via elapsed time `block.timestamp - tic >= tail`, price drop `price * 1e27 < top * cusp`, or `Clipper.status(id).needsRedo == true`, then simulates `redo`.

3. **Avantis Base (`8453`) Liquidation & TP/SL Keeper (`avantis_base_keeper.mjs`)**
   - Strictly verifies `eth_chainId == 8453`.
   - Enforces fail-closed oracle freshness (`maxOracleAgeS`, rejecting stale, missing, or future timestamps) and `$0` keeper collateral.
   - Evaluates exact `BigInt` unrealized PnL (net of borrow/rollover fees) with strict trigger precedence: **Liquidation** (`loss >= liqThreshold` or `liqPrice` breach) > **Stop-Loss** > **Take-Profit**.
   - Deducts both Base L2 execution gas and OP-Stack L1 DA fee (`GasPriceOracle.getL1Fee` at `0x420000000000000000000000000000000000000F`), checks `minGasCoverageRatio` (`1.50×` default) and `minProfitUsd`, and simulates execution via `eth_call` + `eth_estimateGas`.

## 2. Verified Keccak-256 4-Byte Function Selectors

| Protocol | Signature | Selector |
|---|---|---|
| Multicall3 | `aggregate3((address,bool,bytes)[])` | `0x82ad56cb` |
| Curve PegKeeperV2 | `estimate_caller_profit()` | `0xd0d18491` |
| Curve PegKeeperV2 | `update()` / `update(address)` | `0xa2e62045` / `0x1c1b8772` |
| Curve PegKeeperV2 | `last_change()` / `action_delay()` / `debt()` | `0x394b146d` / `0x2b9b01e3` / `0x0dca59c1` |
| Sky / Maker Dog | `bark(bytes32,address,address)` | `0xed998908` |
| Sky / Maker Dog/Vat | `ilks(bytes32)` / `Hole()` / `Dirt()` / `urns(bytes32,address)` | `0xd9638d36` / `0xaf7cfeb1` / `0xeda6e121` / `0x2424be5c` |
| Sky / Maker Clipper | `sales(uint256)` / `status(uint256)` / `redo(uint256,address)` | `0xb5f522f7` / `0x42d21ef7` / `0xd843416d` |
| Sky / Maker Clipper | `tip()` / `chip()` / `tail()` / `cusp()` | `0x2755cd2d` / `0xb61500e4` / `0x13d8c840` / `0x49ed5931` |
| Base GasPriceOracle | `getL1Fee(bytes)` | `0x49948e0e` |
| Avantis (Base) | `executeLimitOrder(uint8,address,uint256,uint256,bytes[])` | `0x46f6c8f5` |

W69: PegKeeper rows can come from a file (`KEEPER_PEGKEEPER_POOLS_FILE`, inlined into `KEEPER_PEGKEEPER_POOLS_JSON` at
start so the scan and the signer's `update()` allowlist read the same rows). `env.example` points at the committed,
generated `targets/pegkeeper_pools.json` (crvUSD PegKeeperV2s discovered on chain). Regenerate it with
`node keepers_evm/targets/generate_pegkeeper_targets.mjs`; see `docs/EVM_BOT_TARGETS.md`.
Round 2 (PR #776 review): file and JSON rows go through one validator (`parsePegKeeperPools`: required `lpTokenAddress`,
`decimals` 18, `rewardTokenPriceUsd` in (0, 2], no other keys, no symlinked file) before any I/O; `update()` is allowed
on chain 1 only; an armed start proves every row on chain (crvUSD monetary policy membership, `pool() == lpTokenAddress`)
on every chain-1 signer read URL before anything is signed, else `PEGKEEPER_NOT_VERIFIED` (exit 2).

## 3. Operational Runbook & Commands

Requires **Node.js >= 20** (tested on Node 22). Zero `npm install` or `node_modules` needed.

```bash
# Run full offline unit test suite (zero network)
node --test keepers_evm/test/unit/keepers.test.mjs

# Syntax-check all ESM modules
node --check keepers_evm/evm_rpc.mjs
node --check keepers_evm/pegkeeper_v2.mjs
node --check keepers_evm/sky_bark_redo.mjs
node --check keepers_evm/avantis_base_keeper.mjs
node --check keepers_evm/keeper_runner.mjs

# Single dry-run scan cycle (writes atomic status + events log)
cd keepers_evm
npm run watch:keepers:once

# Continuous coalesced dry-run watch loop (default 3000 ms)
npm run watch:keepers
```

## 4. Safety Invariants & Kill-Switch

- **Strictly Disarmed:** `KEEPER_LIVE_ARMED=0` everywhere; `attemptBroadcastGuard` never broadcasts when disarmed, halted, or in this Lane A package (`LIVE_BROADCAST_CAPABLE = false`).
- **Emergency HALT Kill-Switch:** Touch `state/paper/keepers_evm/HALT` to immediately halt all scan/execution paths. Remove the file only after investigating the cause.
- **Rolling Revert-Gas Circuit Breaker:** Persisted atomically to `state/paper/keepers_evm/breaker_state.json`. Trips HALT automatically when cumulative revert gas within `windowS` reaches `maxRollingGasUsd` or consecutive reverts reach `maxConsecutiveReverts`. Corrupt breaker state fails closed and writes HALT without overwriting forensic evidence.
- **URL & Credential Scrubbing:** Every RPC endpoint, error message, status output, and rotated `events.jsonl` line passes through `redactUrl()` before writing or logging.
- **Arming (Lane B):** the live EOA signer exists since PR-B8 but stays off until the owner sets `KEEPER_LIVE_ARMED=1` with a complete live block, after a 24–48 h dry-run soak with zero unexpected simulation drift and a green `Fast Gate (Security, JS, Live & UI)`.

## Operator notes (W68 engineering pass)

- **Folder layout:** `keeper_runner.mjs` imports `../deploy/multichain_route_cache_engine.mjs`, so deploy `keepers_evm/` with
  `deploy/` beside it (the repo layout, as `deploy/Dockerfile` does). `../rust/apex-napi` is optional: without it the exact
  JS twins decide (`APEX_NAPI_DISABLE=1` forces them).
- **RPC endpoints, three rules** (`evm_rpc.mjs`): (1) *Routing memory is across cycles, verification is per scan.*
  Which endpoint is dead or behind is remembered, so it is not retried every cycle; nothing an endpoint said earlier is
  trusted: every scan starts by reading the chain id of the endpoint that will serve it, in the same round trip as its
  head block. (2) *One scan, one endpoint, one block.* Every read and simulation of a scan goes to that one endpoint and
  is pinned to the head block's hash (EIP-1898, `requireCanonical`). There is no failover inside a scan: a read that
  fails, or a block the endpoint no longer has, skips that pool / vault / scan for the cycle, and the next scan starts
  on another endpoint. (3) *No unbound use.* `keeper_runner` builds its clients with the chain id (1 and 8453); a
  client without one refuses every read, and no client of this module sends a transaction (any method that is not a
  read is refused before a request is made).
- **What to configure:** list at least two URLs in `KEEPER_ETH_RPC_URLS` / `KEEPER_BASE_RPC_URLS`, all on that chain,
  best first. The first scan after start asks every URL for its head in one round trip (2 extra requests per extra URL,
  once; a warm cycle adds none) and takes the highest. A dead endpoint costs one failed round trip (two requests), once; it is re-checked in the background
  with one `eth_chainId` every 60 s. When the serving endpoint's head is stale or its scan failed, the next scan asks
  every endpoint at once and takes the freshest head (the configured order wins within one block); while no endpoint
  is healthy a dead one is therefore asked once per cycle, and a hanging one costs its timeout each cycle. An endpoint
  on another chain is never read from: the switch event (`eth_rpc_failover` / `base_rpc_failover`) carries a reason
  starting with `CHAIN_ID_MISMATCH`, repeated at most once a minute with `kind: "endpoint_refused"` while the URL
  stays misconfigured. When no endpoint on the expected chain answers, the scan fails with `CHAIN_ID_MISMATCH`; when
  the ETH/USD feed cannot be read from a verified endpoint, every keeper that needs the price idles fail-closed.
- **Endpoint requirements:** the node must accept a block-hash parameter (`{ blockHash, requireCanonical: true }`,
  EIP-1898) on `eth_call` and `eth_estimateGas`, and return `hash` and `baseFeePerGas` in its head block. This was
  not checked against the real endpoints (offline fixtures only): confirm it for each URL during the dry-run soak. An
  endpoint that rejects the parameter fails its state read or simulations (`SIMULATION_FAILED`, scan error) and the
  next scan moves to another endpoint; if every endpoint rejects it, nothing is ever ready. `eth_gasPrice` is never
  read (it cannot be pinned): a head without `baseFeePerGas` fails the scan with `HEAD_BASE_FEE_MISSING`.
- **Stale head:** a head older than 30 s (or more than 15 s ahead of the clock) makes every scanner skip every item
  with `STALE_BLOCK_TELEMETRY` / `FUTURE_BLOCK_TIMESTAMP`, PegKeeper, Sky and Avantis alike (each skips on the scan's
  own `staleReason` before any read, so every reason below refuses all three). This PC's wall clock can refuse a head
  but never admit one on its own (review r4): a head more than 2 blocks below the highest attested head of its chain is
  `HEAD_REGRESSED` (any endpoint); a head more than 30 s old on the monotonic anchor (the freshest attested head's
  `timestamp - performance.now()`, decayed 1,000 ppm) is `STALE_HEAD`; a head more than 30 s older than the `Date`
  header of the response that carried it is `STALE_HEAD_HTTP_DATE` (refuse-only, per response).
- **Future head (review r5):** a head more than 15 s ahead of its response's `Date` is `FUTURE_HEAD_HTTP_DATE`; one
  leading the monotonic anchor by more than 45 s (the anchored head may itself have been up to 30 s old) is
  `FUTURE_HEAD_ANCHOR`. Only a head the scan admits, or one ONLY the wall clock calls future (this PC's clock may be
  slow), becomes evidence (raises the floor and the anchor); a head `Date` or the anchor puts in the future never does,
  so a same-chain fork or a lying backup cannot idle an honest endpoint. With several URLs, a head its `Date` or the
  anchor puts in the future is never chosen over one neither does. **Residuals:** a process with no evidence at all
  (fresh start, one answering URL, no `Date` header) is judged by the wall clock alone: a clock as slow as that URL lags
  admits it, and a fork 24 h ahead is attested once as a slow-clock head (round 4 behaviour). If a stale head was ever
  admitted that way, a later honest head leads the anchor (see review r6 below for how that no longer wedges). The
  armed boundary below still holds the signer to the plan's block.
- **The anchor never refuses alone (review r6):** the anchor's own history is not trusted over fresh evidence. A head
  the anchor calls future is admitted when a second chain-verified host (distinct provider, see "Provider identity"
  below) agrees on its time within 30 s, neither future by its own `Date`, and this PC's wall clock agrees (review r7:
  two endpoints glitching to one fork never outvote the anchor and the wall clock), or when its own response `Date`
  says it is current AND this PC's wall clock agrees; a head the anchor calls stale is admitted when its own `Date`
  says it is current and the wall clock agrees. Either way the anchor is RESET to that head once it is attested. On a
  warm scan the other hosts are asked only when the anchor objects (one extra round trip, that path only). A lone host
  with no such evidence stays refused. A refusal by the anchor alone is never silent: the status file gets
  `healthy: false`, `unhealthyReasons: ["HEAD_ANCHOR_BLOCKED"]`, `headEvidence.anchorBlocked` (chain -> reason,
  `sinceMs`, lead / age) and `heartbeat_ms` frozen at the moment the block began, so `deploy/fleet_supervisor`'s
  deadman restarts the keeper after `heartbeatStaleMs` (the anchor is process memory; the restart clears it).
  **Residual:** a lone fork whose own `Date` and this PC's wall clock are both as far off as its head is admitted at
  the scan (on one host it is indistinguishable from a VM pause of that length); its plans still meet the armed
  boundary (`SCAN_SIGNER_HEAD_AHEAD` when its block number is past the signer head + 1).
- **No fork poisons the floor (review r7):** a head the wall clock calls future while the anchor's raw verdict also
  did is never attested (no floor raise, no anchor reset), and with several URLs a head the wall clock puts in the
  future is never chosen over another host whose own current `Date` the wall clock agrees with (cold start included).
  A floor still poisoned (the round-4 residual above: a lone `Date`-less host at cold start) refuses every honest head
  `HEAD_REGRESSED`; while every clock calls that head current this is reported like an anchor-only refusal
  (`anchorBlocked` reason `HEAD_REGRESSED`, `healthy: false`, `HEAD_ANCHOR_BLOCKED`, frozen `heartbeat_ms`), so the
  supervisor's deadman restart clears it instead of a silent wedge.
- **Armed boundary: ONE rule for every plan (review r5):** every plan forwarded to the signer (keeper, cascade, backrun,
  multi-hop) carries its chain id and the block it was priced at (`pricedAtBlock`, a BigInt: the keeper scan's head,
  or the cascade / backrun source snapshot's own block, `src.pricedAtBlock` / a candidate's `pricedAtBlock`), and is
  forwarded only if `-1 <= signerHead - pricedAtBlock <= 3`. `signerHead` is read each cycle that forwards a plan with
  `Multicall3.aggregate3([getChainId(), getBlockNumber(), ...])` on EVERY read URL of the armed chain in parallel; a URL
  on another chain id is refused and the highest chain-verified block wins. Refusals (per plan): `SCAN_FAILED` (this
  cycle's scan of the plan's chain threw or its head was refused: never read as "not scanned"),
  `SCAN_SIGNER_HEAD_UNBOUND` (no chain id or no `pricedAtBlock`: no exemptions), `SCAN_SIGNER_HEAD_AHEAD` (review r6:
  priced past `signerHead + 1`, e.g. a forked scan URL or signer hosts lagging the plan's source; only the one-block
  propagation race is admitted), `SCAN_SIGNER_HEAD_DRIFT`,
  `SCAN_SIGNER_TARGET_BLOCK_STALE` / `SCAN_SIGNER_TARGET_BLOCK_AHEAD` (a backrun's `auctionContext.targetBlock` must be
  after `pricedAtBlock`, at most `signerHead + 1` and at most 3 below it); no URL answering refuses the whole cycle
  (`SCAN_SIGNER_HEAD_UNREADABLE`). The session still reconciles.
- **Two read providers per armed chain (review r5):** `main()` refuses an armed start (exit 2, before any I/O) unless
  every armed chain's `KEEPER_LIVE_RPC_URLS_<id>` (or the scan list it falls back to) names at least two DISTINCT hosts
  (`ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS`): non-expiring submit modes (sequencer, raw relay) can land a stale-priced
  transaction on the live tip, so the signer head is never one provider's word. Review r6: every armed chain this
  runner scans needs its SCAN list (`KEEPER_ETH_RPC_URLS` for chain 1, `KEEPER_BASE_RPC_URLS` for 8453) on two
  distinct hosts as well (`ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS`), so a head the anchor doubts can be corroborated;
  an armed chain with no scan list has no scan plane. **Provider identity (review r7):** hosts are compared by
  registrable domain (eTLD+1 with a small built-in multi-label suffix list: `co.uk`, `com.au`, `co.jp`, ...; no
  network), so `a.base.quiknode.pro` + `b.base.quiknode.pro` or `eth-mainnet.g.alchemy.com` +
  `eth-us-east.g.alchemy.com` are ONE provider; IP literals and RFC 2606 / 6761 fixture names (`.invalid`, `.test`,
  `.example`, `localhost`) keep their full hostname. **Residual:** two registrable domains served by one provider (a
  cross-domain CNAME, a shared load balancer, a white-label reseller) still count as two; nothing offline sees that.
  **Residual:** one load-balanced URL per
  provider can still answer the head read from one replica and the signer's simulation from another; the highest head
  across providers bounds it.
- **PegKeeper cooldown:** a pool whose `last_change` or `action_delay` cannot be read is skipped
  (`LAST_CHANGE_UNREADABLE` / `ACTION_DELAY_UNREADABLE`); `actionDelayS` in the pool's JSON is used when the
  `action_delay` read fails.
- **Scan round trips (sequential RPC waits per scan):** PegKeeper 2 idle / 3 with ready pools, Avantis 1 / 2, Sky 1 to 8
  depending on what is configured (benchmark fixture with vaults, auctions and a Spotter: 6 idle, 7 ready). **One scan
  per chain per cycle:** the runner opens one scan for Ethereum and one for Base (chain id + head, 1 round trip); the
  ETH/USD feed read, the Sky auction discovery and every scanner of that chain read through that same scan (one
  endpoint, one block hash, attested in-batch), so a stale or refused head refuses the price and every item alike.
- **Settings read by the code but not listed in `env.example`:** `KEEPER_SKY_ILKS` (comma-separated ilks whose
  `Dog.ilks(ilk).clip` is checked by discovery), `KEEPER_SKY_MAX_DISCOVERED_AUCTIONS` (default 64, max 256),
  `KEEPER_GAS_BUFFER_BPS` (default 12000), `KEEPER_DROP_AFTER_MS` (default 120000),
  `APEX_TREASURY_ADDRESS` (must equal the V3 executor's `treasury()` when set) and the shared fallbacks
  `APEX_EVM_RELAYS_<chainId>` / `APEX_EVM_SEQUENCER_URLS_<chainId>`.
- **HALT file:** a `HALT` path that cannot be read (any error other than "not found") counts as halted.

## W69 live overdrive inputs (Lane B)

`main()` used to hand `runKeeperCycle` `cascade: null` and `backrunMultihop: null`, so neither W68 planner ran outside tests.

- **Standalone multi-hop flash arb: wired.** With `KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS=1` and
  `KEEPER_BACKRUN_MULTIHOP_POOLS_FILE` set, `multihop_live_source.mjs` builds the planner's `src` from the cycle's
  Ethereum scan: one attested Multicall3 batch at the scan block (pool `slot0` / `liquidity` / `tickSpacing` / `token0` /
  `token1` / `fee`, lender `balanceOf`), the scan block's `baseFeePerGas`, and `pricedAtBlock` / `pricedAtBlockHash` =
  the scan block (#774). It starts as soon as the scans are opened and runs alongside the ETH/USD read and the keeper
  scans: 0 sequential round trips. Each V3 pool is one exact segment (the tick-spacing interval holding the current tick
  at `liquidity()`); beyond it the engine fails closed, so capacity can be understated, never price. Status:
  `backrunMultihop.liveInputs` (pool / lender counts, each dropped pool with its reason). Flag at 0: nothing is read.
  Review r2: a scan whose head was refused (`staleReason`) or that does not attest is never read
  (`MULTIHOP_SCAN_STALE` / `MULTIHOP_SCAN_UNATTESTED`, 0 pool reads), and the armed ranking puts any plan of a chain
  whose scan failed after every other plan without spending the revert budget (`overdriveRanking.unranked`), so it can
  never starve another chain's live plan. The registry holds only its listed keys (plain objects), unique lender names,
  the canonical WETH anchor (never `NATIVE`), and an optional pool `routerVersion` (`"01"` SwapRouter, `"02"` default).
- **Not wired (owner asks, no feed exists):**
  - cascade `aaveV3` candidates: the borrower-discovery feed now exists (W69 Aave v3 below) and reports liquidatable
    accounts and sizes them (planner input + an oracle-marked plan, status only), but the per-asset swap pools and an
    Aave liquidation livePlan are still missing, so no cascade candidate is built from it;
    `compoundV3`: discovery and an absorb + buyCollateral execution plan exist (W69 Compound v3 below);
  - whale backrun targets need a pending-transaction feed (MEV-Share hints or a mempool stream), and the runner
    still refuses them (`BACKRUN_BUNDLE_SIGNER_REQUIRED`); the signer's MEV-Share path below is not routed yet (P5);
  - cascade `skyClipper` candidates: the Sky scan already reads each auction's `sales` / `tail` / `cusp` / `chost`, but
    a snipe also needs the Clipper's abacus (`calc` + `cut` / `step` or `tau`), collateral-to-DAI pools, DssFlash
    capacity and, to be forwardable at all, an owner-approved exchange callee for `Clipper.take(..., who, data)` (an
    EOA take without one needs DAI already in the Vat, i.e. capital);
  - V3 pools beyond one tick interval (tick-bitmap reads), Curve / Fluid pools and USD-stable anchors (an attested
    per-token price) for the multi-hop source.

## W69 Aave v3 borrower discovery (Lane B, read-only)

`aave_v3_borrower_scan.mjs`, behind `KEEPER_AAVE_V3_DISCOVERY=1` (default 0), for the verified Aave v3 Core Pools on
Ethereum (1), Base (8453) and Arbitrum (42161) (addresses, creation blocks and how each was checked are in the module).

- **Discovery:** the W69 Morpho borrower index (`evm_hidden_edges_bot/morpho_borrower_indexer.mjs`) with an Aave event
  profile: every Pool `Borrow` log (borrower = `onBehalfOf`, any reserve), each range read on >= 2 distinct providers
  that must agree and confirm the pin, durable cursor, reorg re-read; zero-debt borrowers are pruned by a pinned,
  quorum-agreed `getUserAccountData`. It runs in the background (at most one run per chain, at most one start per
  `KEEPER_AAVE_V3_INDEX_EVERY_S`), never on the cycle's path.
- **Health scan, per cycle:** `openScanQuorum` (one parallel head round on every provider) and then `getUserAccountData`
  of every indexed borrower in ONE parallel Multicall3 round per provider (up to 9,344 borrowers; more take
  ceil(n / 9,344) rounds), pinned to the agreed block hash and attested. Liquidatable iff `totalDebtBase > 0` and
  `healthFactor < 1e18` (exact BigInt; 1e18 is not liquidatable). `closeFactorBpsMin` is the v3.3 close-factor rule at
  account level (a lower bound per reserve pair).
- **Fail closed:** fewer than 2 fresh providers, a stale / future head, a hash or row disagreement, an unattested batch
  or an unreadable index file give that chain a status code and no candidates. One chain's failure never touches
  another's: a chain configured with fewer than 2 distinct providers is refused alone (`RPC_PROVIDERS_INSUFFICIENT`
  every cycle, no I/O; review r2), never an exit of the keeper.
- **Reorg below the cursor (r2):** an agreed pin below the durable index cursor (`INDEX_AHEAD_OF_HEAD`), or a cursor
  block whose hash changed (`REORG_BELOW_CURSOR`), publishes no candidates and starts the index run at once; it rewinds
  through the reorg lookback (a drop of at most the lookback; deeper stays refused) and re-reads before candidates
  return.
- **Persisted reconciliation (r3):** the index file stores the agreed pin every committed range was confirmed on
  (`anchorBlock` / `anchorHash`, same atomic save as the cursor). Any reorg evidence (a same-height hash change, a pin
  below the anchor, the anchor block off the providers' chain) or a cursor with no anchor (`CURSOR_UNANCHORED`) starts
  a reconciling index run, which first saves `reconciling: true`; while it is set the chain reports
  `RECONCILING_INDEX` with no candidates, across restarts. Only a re-read agreed by >= 2 providers on the pin's hash
  clears it; a failed one (`DISCOVERY_BEHIND`, `RANGE_LIMIT_AT_FLOOR`) leaves it set.
- **Evidence written at once (r4):** the refusing scan itself saves `reconciling: true` (one synchronous atomic
  write) before it returns, even while an ordinary index run is in flight, so a restart in that window still reports
  `RECONCILING_INDEX`. A run that started before the evidence never writes the flag back off when it commits; only a
  reconciling re-read started after it clears it. Ordinary index runs start only once the pin's ancestry holds the anchor.
- **Memory (r2):** every RPC reply is stream-read under a 2 MiB cap (`AAVE_V3_MAX_RPC_RESPONSE_BYTES`); a larger reply
  is `RPC_RESPONSE_TOO_LARGE`, and a Borrow-log range is halved down to the 500-block floor (`RANGE_LIMIT_AT_FLOOR`).
- **Output:** `aaveV3Discovery` in `keeper_status.json` (per chain: block, block hash, scanned, unreadable,
  candidates, index status, timing). It is a disarmed target list: nothing is signed or sent from it.
- **Sizing (W69 PR 2, `aave_v3_liquidation_inputs.mjs`, no new env var):** the top 16 candidates, through the SAME
  quorum and pinned block, in ONE more parallel Multicall3 round per provider (a shared batch plus one batch per
  candidate, all in flight together; the first cycle also reads a reserve / eMode catalog in 2 rounds). It reads the
  wiring (`POOL_REVISION() == 12` = aave-v3-origin v3.8, PoolAddressesProvider `getPool` / `getPriceOracle` /
  `getPoolDataProvider` == the address-book values), every reserve's configuration bitmap (decoded exactly), grace
  period, virtual balance, aToken `totalSupply()`, underlying `decimals()` and underlying `balanceOf(aToken)`, AaveOracle `BASE_CURRENCY_UNIT` (1e8)
  and `getAssetsPrices`, eMode bonus + collateral bitmap, and each user's configuration bitmap, eMode and aToken /
  variable-debt balances. No sized value comes from the catalog cache (round 2): each cached field is re-read in the
  pinned round and compared (`AAVE_CATALOG_CHANGED`) or used from that round. It picks the (debt, collateral) pair
  and request with the largest oracle-valued net (collateral received - actual repayment - flash fee) of what v3.8
  EXECUTES: `aaveV38Executed` (planner) is the one step-1 model (close factor: 50 % of the ACCOUNT's total debt when
  HF > 0.95e18 and both reserve positions are >= $2,000; the collateral limit, which can REDUCE the repayment below the
  request; protocol fee; MUST_NOT_LEAVE_DUST; round 4: the underlying collateral must not exceed what the collateral
  reserve can pay out at the pin — its virtual balance and the aToken's underlying cash, less the repayment when it is
  flash-borrowed from that same reserve — else `COLLATERAL_LIQUIDITY_SHORT`), and the flash capacity bounds the ACTUAL
  repayment, never the request (round 3: a request above the capacity that seizes the whole balance can repay within
  it). Every comparison is `compareAaveChoices`, one total order: higher net, smaller actual repayment, LARGER
  request, then the debt and the collateral reserve's index in `getReservesList()` at the pin. The search is exact
  (`bestAaveV38Request`; property-tested against a brute-force reference), then `sizeEvmFlashloanLiquidation` runs
  with the exact `AAVE_V3_8` ruleset (searching requests up to the close-factor cap, seeded with the chooser's), the Pool's own
  flash loan (FLASHLOAN_ENABLED bit 63, active, not paused; capacity = min(virtual balance, aToken totalSupply,
  underlying cash); fee =
  `FLASHLOAN_PREMIUM_TOTAL`) and an ORACLE_MARK valuation: `candidate.sizing.plan.swapLeg.breakevenOut` is what a real
  swap must return. Costs round up and proceeds down (gas once over the exact WETH / debt price ratio). A shared-read
  failure or disagreement refuses every candidate of that chain with its code (`WETH_PRICE_ZERO` included); a
  candidate's own refuses only it (`FLASHLOAN_DISABLED`, `FLASHLOAN_NO_CAPACITY`, `FLASHLOAN_CAPACITY_SHORT`,
  `COLLATERAL_LIQUIDITY_SHORT`, `MUST_NOT_LEAVE_DUST`, `ORACLE_NET_NOT_POSITIVE`, `SIZING_SEARCH_BUDGET`, ...).
  Receiving aTokens instead of underlying (`receiveAToken = true`, no payout limit) is not modelled (follow-up).
- **Execution plan (W69 PR 3, `aave_v3_liquidation_exec.mjs`, no new env var):** each SIZED candidate becomes one
  sealed `ApexAtomicFlashExecutorV3.executeFlashSteps` call with `FLASH_AAVE`: the Pool's `flashLoanSimple` of the
  debt asset for the sized ACTUAL repayment (`plan.borrowAmount`, never the request), step 0 `Pool.liquidationCall`
  (fixed debtToCover request, approved as an allowance; seized collateral measured), step 1 SwapRouter02
  `exactInputSingle` back to the debt asset at the live amount; profit token = the debt asset. Aave v3.8 allows the
  nesting (`flashLoanSimple` is `onlyNotReentrant`, `liquidationCall` `nonReentrant`). On the same quorum and pin:
  ONE round quotes the seized collateral on Uniswap V3 QuoterV2 (fee tiers 100 / 500 / 3000 / 10000; the router and
  quoter `factory()` are re-checked) and refuses `QUOTE_SHORTFALL` below repayment + premium + 1 atom; ONE round runs
  `eth_call` (minProfit = MAX -> `InsufficientProfit(actual)`, from the executor's `operator()`, at the pin's hash) and
  `eth_estimateGas` at the pin on every provider: >= 2 must agree byte for byte (`SIM_PROVIDER_DISAGREEMENT`,
  `SIM_QUORUM_UNMET`, `SIM_REVERTED`, `GAS_ESTIMATE_UNAVAILABLE`). Net = profit (wei at the pinned oracle) - gas x 1.2
  x pinned base fee (`GAS_EXCEEDS_PROFIT`), then the cascade bid rule (`computeKeeperPriorityBid`, the
  `KEEPER_CASCADE_*` settings). The executor is `KEEPER_EXECUTOR_V3_ADDRESS_<chainId>` (else
  `APEX_EXECUTOR_V3_ADDRESS_<chainId>`, as the signer reads it); unset -> `EXECUTOR_NOT_CONFIGURED` with the quote
  recorded. `candidate.execution` is status only (no calldata). Only with `KEEPER_LIVE_ARMED=1` AND
  `KEEPER_CASCADE_LIVE_PLANS=1` does a `SIMULATED_READY` plan reach the live signer, which re-simulates, caps, journals
  and submits it like every cascade plan (a chain not armed in the session is refused `CHAIN_NOT_ARMED`).
  Pre-review hardening (`EXEC_PLAN_RULES` R1-R6 at the top of the module, from the #842 / #845 / #850 reviews):
  `eth_estimateGas` is pinned by the pin's HASH too, and a provider's replies count only after its `confirmPin`
  succeeds; ONE classifier (`classifyPinnedReply`) treats only transport failures, a refused pin hash and a failed pin
  confirmation as no answer: every JSON-RPC error is an answer that must agree (`GAS_ESTIMATE_MISMATCH` past 2 % or on
  any error, `GAS_ESTIMATE_OUT_OF_RANGE`, costed at the highest estimate), from >= 2 DISTINCT providers
  (`rpcProviderKey` rule). Costs round up (gas units = ceil(estimate x 1.2)), `KEEPER_CASCADE_MIN_NET_PROFIT_ETH`
  must be > 0, step 0 approves exactly the sized pull and the pull is measured (the same call approving pull - 1 must
  fail at step 0 on every provider, else `SIM_PULL_MISMATCH`); the status records only `calldataKeccak` + `calldataBytes`.
## OEV P4 — MEV-Share backrun bundles in the signer (Lane B, disarmed)

`createBackrunBundleSubmitter({ ..., signerAddresses }).submitBackrunBundle({ targetTxHash, rawTx, block, maxBlock,
headBlock, coinbaseBidWei })` sends one
`mev_sendBundle` v0.1 to the pinned `https://relay.flashbots.net`: `inclusion: { block, maxBlock }` (hex, at most 4
blocks) and `body: [{ hash: target }, { tx: ours, canRevert: false }]`, our one tx strictly after the target, with no
`privacy` field (Flashbots forbids it with `{hash}` bodies). `X-Flashbots-Signature` uses `<PREFIX>_RELAY_AUTH_KEY_FILE`;
`signerAddresses` lists every funds/signing address of the bot, the reputation key may be none of them
(`RELAY_AUTH_IS_FUNDS_KEY`) and the tx must be signed by one of them (`BACKRUN_TX_SIGNER_UNKNOWN`). Chain 1 only.
- **Arming:** `<armedKey>=1` AND `<PREFIX>_BACKRUN_BUNDLE_ARMED=1` (ships 0), read at every call. Otherwise
  `BACKRUN_BUNDLE_DISARMED` before anything is journaled or sent. HALT files refuse too. Flags and HALT are read again
  after the journal write, immediately before the POST; a late refusal settles the never-sent record.
- **Caps:** `<PREFIX>_BUNDLE_ONLY_MAX_BID_WEI_<chainId>` (ships 0, and 0 refuses) bounds `gasLimit x maxPriorityFee +
  coinbaseBidWei`. `coinbaseBidWei` (the plan's direct fee-recipient payment) must be declared, `0n` when none
  (`BACKRUN_COINBASE_UNDECLARED`), and must cover the tx's native value (`BACKRUN_COINBASE_UNBOUNDED`). The worst-case
  fee `gasLimit x maxFeePerGas` must fit the chain's per-transaction cost cap.
- **Idempotency:** bundle id = `keccak256(target || ourTxHash || uint256(block))`. Lookup first: the pending journal
  record is written before the POST. After a restart the same bundle is `BACKRUN_ALREADY_SENT`, and any other
  unresolved record blocks. An O_EXCL claim file `.backrun_claim_<chain>_<bundleId>.json` next to the journal lets
  one process past (`BACKRUN_ALREADY_CLAIMED`) and outlives the record. The POST never follows a redirect: a 3xx is
  `REDIRECT_REFUSED`. A failed send counts as spent and is never resent.
- **`eth_sendBundle` never carries `{hash}`** (`BUNDLE_HASH_NEEDS_MEVSHARE`). This holds in the signer and in
  `buildMultiBuilderFanoutPlan`, where only the `mev-share` builder gets a payload and the others are `REFUSED`.
- **Not yet:** no runner source calls this path. `keeper_runner.mjs` still refuses 2-tx bundles until P5 routes
  `svr_oracle_backrun`.

## W69 Compound v3 (Comet) borrower discovery (Lane B, read-only)

`compound_v3_borrower_scan.mjs`, behind `KEEPER_COMPOUND_V3_DISCOVERY=1` (default 0), for every Comet in Compound's
`deployments/{mainnet,base,arbitrum}/*/roots.json` (comet @ f766f515): 6 on Ethereum, 5 on Base, 4 on Arbitrum. Each
was checked on two public providers (same `baseToken()`, `numAssets()` and every `getAssetInfo(i)`), and its creation
block by `eth_getCode` on two archive providers. The base token is re-checked every cycle (`COMET_WIRING_CHANGED`).

- **Discovery:** the shared borrower index with a Comet event profile: `Withdraw` (borrower = `src`, topic1),
  `Supply` (`dst`) and `AbsorbDebt` (`borrower`) in ONE `eth_getLogs` per range (topic0 OR-list, the indexer's new
  `shapes` option), one index file per Comet (`compound_v3_borrowers_<chainId>_<comet>.json`), each range agreed by
  >= 2 providers that confirm the pin, durable cursor, reorg re-read; zero-debt accounts are pruned by a pinned,
  quorum-agreed `borrowBalanceOf`. Background only (at most one run per chain, one start a minute).
  **Residual:** `transferBase` can open a borrow without any of these events (comet `CometWithExtendedAssetList.sol`
  :866-901); such an account is found when it next withdraws, repays or is absorbed.
- **Health scan, per cycle:** `openScanQuorum`, then ONE pinned multicall round per provider: per Comet
  `baseToken()`, `baseTokenPriceFeed()`, `numAssets()`, `getAssetInfo(0..23)`; per indexed account `isLiquidatable` +
  `borrowBalanceOf`. Only when some account is liquidatable, ONE more round reads `userCollateral(account, asset)` for
  its Comet's assets.
  Candidates: each Comet's largest debt first, round-robin over Comets (base units of two Comets are never compared),
  at most 64 per chain.
- **Fail closed:** fewer than 2 fresh providers, a stale / future head, a hash or row disagreement (`isLiquidatable`,
  balances, collateral) or an unattested batch give that chain a code and no candidates. A reverted row is
  `unreadable`; `isLiquidatable` true with zero debt is `inconsistent`; neither is ever a candidate.
- **Round 2 (same fixes as the Aave scan's round 2, shared code):** a chain with fewer than 2 distinct providers is
  refused alone (`RPC_PROVIDERS_INSUFFICIENT` every cycle, no I/O, no candidates); the other chains and the keeper keep
  running. The agreed pin must contain every Comet's index cursor: a pin below one is `INDEX_AHEAD_OF_HEAD`, a cursor
  block with another hash (at the pin, or on both scan providers via the Aave scan's `cursorOnChain`, in the health
  round) is `REORG_BELOW_CURSOR`; either publishes no candidates and starts the index at once, which rewinds through
  the reorg lookback (`rewindBelowCursor`; a deeper drop stays refused). Every RPC reply is stream-read under the Aave
  scan's 2 MiB cap (`aaveV3Rpc`): a larger log reply is `RPC_RESPONSE_TOO_LARGE`, its range is halved down to the
  500-block floor, then `RANGE_LIMIT_AT_FLOOR` with the cursor unchanged.
- **Round 3 (same fix as the Aave scan's round 3, #830):** no reorg state in memory. Each Comet's index file stores its
  anchor (the agreed pin its committed range was confirmed on) and, once reorg evidence is seen, `reconciling: true`,
  through the shared indexer (`quorum.headHash`, `reconcile`). Over every Comet of the chain, in the Aave order:
  `INDEX_AHEAD_OF_HEAD`, `RECONCILING_INDEX`, `CURSOR_UNANCHORED` (a pre-r3 file), `REORG_BELOW_CURSOR`; each publishes
  no candidates on that chain and starts a reconciling run at once. A failed, short or interrupted re-read
  (`DISCOVERY_BEHIND`, `RANGE_LIMIT_AT_FLOOR`, a restart) leaves the flag set; only an agreed re-read on the pin's hash
  clears it.
- **Round 4 (same fix as the Aave scan's round 4, #830):** the refusing scan itself saves `reconciling: true` into every
  indexed Comet's file before it returns, even while an index pass is in flight, so a restart in that window still
  reports `RECONCILING_INDEX`. A pass pinned before that evidence never clears a flag, including on the Comets it reaches
  only afterwards (all its runs share the pass's `evidenceSeq`); ordinary passes start only once every anchor is confirmed.
- **Settings:** `KEEPER_COMPOUND_V3_CHAINS` (default `1,8453,42161`), `KEEPER_COMPOUND_V3_RPC_URLS_<chainId>` (else the
  Aave scan's `KEEPER_AAVE_V3_RPC_URLS_<chainId>`; >= 2 distinct providers, else that chain alone is refused),
  `KEEPER_COMPOUND_V3_START_BLOCK_<chainId>` (only later than each Comet's creation) and
  `KEEPER_COMPOUND_V3_INDEX_CHUNKS_PER_RUN` (default 32 ranges of 10,000 blocks per Comet per run; Arbitrum's backfill is
  ~44k ranges for its oldest Comet, so raise it or set a later start block).
- **Output:** `compoundV3Discovery` in `keeper_status.json`: a disarmed target list (PR 1).
- **Execution plan (PR 2, `compound_v3_liquidation_exec.mjs`, no new env var):** per Comet with candidates, one sealed
  `ApexAtomicFlashExecutorV3.executeFlashSteps` call with `FLASH_MORPHO` (Morpho Blue, 0 fee): step 0
  `Comet.absorb(executor, accounts)` (up to 8 liquidatable accounts; the absorber earns nothing), step 1
  `Comet.buyCollateral(asset, out, baseAmount, executor)` at the storefront price, step 2 SwapRouter02
  `exactInputSingle` back to the base token at the live amount; profit token = the base token. Neither selector is on
  the executor's forbidden list. On the scan's quorum and pin, three parallel rounds:
  - STOREFRONT: `storeFrontPriceFactor`, `targetReserves`, `getReserves`, `baseScale`, `getPrice` (base and every
    asset), `getCollateralReserves`, Morpho's base balance, and `quoteCollateral(asset, 1e30)`, which must equal the
    exact model (comet `CometWithExtendedAssetList.sol`:1149-1161, else `MODEL_MISMATCH`). Reserves after the absorb
    (:1056-1112, `reserves - max(debt, deltaBalance)` per account) at or above `targetReserves` -> `NOT_FOR_SALE`
    (:1126): nothing is quoted. An asset whose views revert is not bought (live: deUSD, sdeUSD and pumpBTC on Ethereum
    revert `quoteCollateral`); a Comet that prices no WETH (and whose base is not WETH) is `NO_NATIVE_PRICE`.
  - QUOTE: QuoterV2 of all / half / a quarter of each asset's buyable collateral (the Comet's inventory plus the absorbed
    amount, capped by the flash capacity; a leg worth under the minimum net profit is skipped), one batch per leg at fee
    tiers 100 / 500 / 3000 / 10000; best leg must return >= baseAmount + 1, else `QUOTE_SHORTFALL`.
  - SIMULATE: the Aave plan's 2-provider `eth_call` (minProfit = MAX -> `InsufficientProfit(actual)`) and
    `eth_estimateGas`, then net = profit (wei at the Comet's own WETH / base prices) - gas x 1.2 x pinned base fee and
    the cascade bid rule. Executor: `KEEPER_EXECUTOR_V3_ADDRESS_<chainId>` (else `APEX_EXECUTOR_V3_ADDRESS_<chainId>`).
  Only with `KEEPER_LIVE_ARMED=1` AND `KEEPER_CASCADE_LIVE_PLANS=1` does a `SIMULATED_READY` plan reach the live signer
  (re-simulated, capped, journaled before send). The executor's owner must allowlist Morpho Blue as a flash provider and
  each Comet plus SwapRouter02 as targets; until then the simulation reverts `ProviderNotAllowed` / `TargetNotAllowed`.

## Wave 58 PR-B8 — live signer (Lane B)

This folder is Lane B (`scripts/check_lane_guard.py`). It still ships disarmed: `KEEPER_LIVE_ARMED=0` runs only the
read-only scan plane, which never reads a key, signs or sends. `KEEPER_LIVE_ARMED=1` arms the shared signer in
`keepers_evm/evm_live_signer.mjs` only when the whole live block of `env.example` is valid (operator key file, https://
RPCs without user:pass@, private relays on chain 1 / an explicit sequencer on L2s, gas caps). Anything
missing exits 2 before any I/O, and the offline sample mode is never armed.

- **What it sends:** direct-EOA keeper calls, with no contract and no flash loan: Curve `PegKeeperV2.update(beneficiary)`, Sky `Dog.bark(ilk, urn, kpr)`,
  `Clipper.redo(id, kpr)` and owner-configured `Clipper.take(...)` through an exchange callee (`KEEPER_SKY_TAKES_JSON`). Only
  SIMULATED_READY opportunities qualify, and each is re-encoded with the live beneficiary. Avantis on Base stays dry-run.
- **Before signing:** the halt files (`state/paper/GLOBAL_HALT`, `state/paper/mev_bot/HALT`, this bot's `HALT`; any stat error
  other than ENOENT counts as halted), the bot's circuit breaker, `eth_call` + `eth_estimateGas` of the exact calldata,
  the fee / gas-limit / per-transaction cost caps, and the net profit after gas.
- **Signing and sending:** a pure-JS secp256k1 EIP-1559 signature (RFC 6979, low-s), a durable journal record keyed by the
  transaction hash and written with fsync BEFORE the broadcast, and private submission with `X-Flashbots-Signature`.
  On start and every tick the journal is reconciled by receipt, nonce and lookup. A transaction is never blindly resent.
- **One signer per key:** `state/paper/.signer_lock_<chainId>_<address>.lock`, the same lock mev_bot/v3 uses.
- **Supervisor telemetry:** `keeper_status.json` carries `gas_balance_base_units` (exact wei) and `gasObservedAtMs` only while
  the operator balance reading is under 30 s old. A missing or stale reading omits both, so the fleet supervisor fails closed.
- **Realized profit (W69):** while armed, the status of every bot on this signer carries a `realizedProfit` block
  (`apex.realized_profit.v1`) beside `soakMetrics`. `soakMetrics.simulated*` is what scans estimated. `realizedProfit` is
  what landed: for each chain with a V3 executor, `sweptByToken` sums the executor's own `ProfitSwept` logs in token base
  units, `gasPaidWei` is the gas those transactions paid (rollup fee included), and `netNativeWei` is the native and
  wrapped-native sweeps minus that gas. Other tokens stay in their own units (no price is applied). It is recorded once
  per transaction hash in `realized_profit_<chainId>_<address>.json`, before the pending record is settled. A reverted
  transaction, a log from another address and a malformed log record nothing. Gas burned by reverted transactions is
  not in this block (the circuit breaker counts it). If the file is unreadable the next sweep is not settled until the
  file is moved aside (`realizedProfit.chains.<id>.problem` says so).

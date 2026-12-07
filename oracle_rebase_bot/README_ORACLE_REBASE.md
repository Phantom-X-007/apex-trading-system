# APEX Oracle-Lag, Rebase-Block & Pendle Bot (Wave 18-B, Pure Lane A)

Standalone, **strictly disarmed, read-only** Node.js ESM watcher implementing three zero-capital deterministic
state-transition scanners matching our verified Nov 2026 quant spec in
[`apex/oracle_lag_and_rebase_arb_engine.py`](../apex/oracle_lag_and_rebase_arb_engine.py) and
[`apex/oev_oracle_engine.py`](../apex/oev_oracle_engine.py) in pure exact `BigInt`:

| Scanner | Module | What It Detects |
|---|---|---|
| **Oracle-Lag Deviation & Heartbeat Pre-Stager** | [`oracle_lag_watcher.mjs`](oracle_lag_watcher.mjs) | Compares off-chain reference mids (`CEX / Hyperliquid allMids`) vs on-chain feeds (`Chainlink` / `RedStone` `latestRoundData()` or `Pyth` `getPriceUnsafe()`). Computes exact `divergenceBp`, predicts imminent oracle pushes when `\|divergenceBp\| >= deviationThresholdBp` OR `nowS - updatedAtS >= heartbeatS - preStageLeadS`, and pre-stages zero-capital liquidation / PMM backrun bundles in exact `BigInt`. |
| **LST & Yield-Token Rebase-Block Arb Scanner** | [`rebase_arb_scanner.mjs`](rebase_arb_scanner.mjs) | Tracks on-chain `convertToAssets(1e18)` / `getPooledEthByShares(1e18)` / `getRate()` for `wstETH`, `weETH`, `kHYPE`, `sUSDe`, `sUSDS` against lagging DEX `sqrtPriceX96` or reserve spot ratios. Detects exact rebase-block rate jumps (`deltaRateBp`) and sizes concave optimal zero-capital flash-swaps with buffer-capped zero-excess-revert protection. |
| **Pendle `SY <-> PT + YT` Flash-Mint & Maturity Scanner** | [`pendle_arb_scanner.mjs`](pendle_arb_scanner.mjs) | Checks exact `PT + YT == 1.0 SY` parity (`FLASH_MINT_AND_SELL_PT_YT` when `pt + yt > 1`, `FLASH_BUY_PT_YT_AND_REDEEM` when `pt + yt < 1`) net of mint/redeem fee, swap fee, slippage, quadratic impact, and gas; plus near-maturity PT pull-to-par mispricing and post-maturity atomic 1:1 SY redemption. |

[`oracle_rebase_runner.mjs`](oracle_rebase_runner.mjs) runs all three scanners in one coalesced dry-run loop.
[`rpc_safety.mjs`](rpc_safety.mjs) provides the read-only JSON-RPC failover client, pure-`BigInt` Keccak-256 / ABI /
Multicall3 helpers, `redactUrl()`, HALT kill switch, and persisted rolling revert-gas circuit breaker.

---

## Non-Negotiable Safety Posture

1. **Strictly Disarmed (`ORACLE_REBASE_LIVE_ARMED=0`):** Any value other than `"0"` (e.g., `"1"`, `"true"`, `"yes"`)
   is refused immediately with `SafetyError("LIVE_ARMED_REFUSED")` and exit code `2` before any network or disk I/O.
2. **Read-Only RPC Allowlist:** Only read methods (`eth_call`, `eth_getBlockByNumber`, `eth_chainId`, `eth_gasPrice`,
   `eth_getLogs`, etc.) are allowed. Any write/send method (`eth_sendRawTransaction`, `eth_sendTransaction`, `eth_sign`,
   `mev_sendBundle`, ...) throws `SafetyError("RPC_METHOD_FORBIDDEN")` before touching the network.
3. **Zero External Dependencies:** Pure Node `>=20` / Node 22 ESM built-ins only (`node:crypto`, `node:fs`, `node:path`,
   `node:url`, `node:buffer`, `node:test`, `node:assert/strict`, global `fetch`). Never requires `npm install`.
4. **Exact `BigInt` Arithmetic & Fail-Closed Guards:** All WAD (`1e18`), USD-micros (`1e6`), bps (`1e4`), Q64.96
   `sqrtPriceX96`, and timestamps use exact `BigInt`. Proceeds round down (`mulDivFloor`), costs round up (`mulDivCeil`).
   Stale, future-dated, zero, negative, incomplete-round, wide-confidence, or malformed data fails closed.
5. **URL & Secret Redaction:** Every log line, error message, status JSON, and event entry passes through `redactUrl()`
   (reducing embedded URLs to `scheme://host` or `scheme://host/***`). Zero keys or private tokens in tracked files.

---

## Quickstart & Dry-Run Commands

```powershell
# Run deterministic offline fixture cycle (zero network required)
node oracle_rebase_bot/oracle_rebase_runner.mjs --once --offline-sample

# Run full unit test suite (pure node:test, zero dependencies)
node --test oracle_rebase_bot/test/unit/oracle_rebase.test.mjs

# Syntax check all modules
node --check oracle_rebase_bot/rpc_safety.mjs
node --check oracle_rebase_bot/oracle_lag_watcher.mjs
node --check oracle_rebase_bot/rebase_arb_scanner.mjs
node --check oracle_rebase_bot/pendle_arb_scanner.mjs
node --check oracle_rebase_bot/oracle_rebase_runner.mjs

# Live read-only single cycle or coalesced loop (after copying env.example -> .env)
cd oracle_rebase_bot
copy env.example .env
npm run watch:oracle:once
npm run watch:oracle
```

Exit codes:
- `0`: completed cleanly
- `1`: unexpected internal runtime error
- `2`: refused (`ORACLE_REBASE_LIVE_ARMED !== "0"`, invalid config, or invalid CLI flags)
- `3`: halted (`HALT` file present or circuit breaker tripped under `--once`)

---

## State Layout & Kill Switch

All runtime artifacts live under `state/paper/oracle_rebase_bot/` (git-ignored; override with `ORACLE_REBASE_STATE_DIR`
or `--state-dir`):

| File | Purpose |
|---|---|
| `keeper_status.json` | Atomically written per-cycle telemetry (`armed: false`, `dryRun: true`, `broadcastCapable: false`, per-scanner counts, breaker state). |
| `events.jsonl` | Alert plans, halts, and scanner errors (size-rotated at 5 MB, keeping 3 archives). |
| `HALT` | Operator kill switch. Create this file (any contents) to immediately pause all scanners; delete it to resume. |
| `breaker_state.json` | Atomically persisted rolling revert-gas breaker. Trips and writes `HALT` if rolling revert gas exceeds `ORACLE_REBASE_MAX_REVERT_GAS_USD` within `ORACLE_REBASE_REVERT_WINDOW_S` or consecutive reverts hit `ORACLE_REBASE_MAX_CONSECUTIVE_REVERTS`. Corrupt/unreadable state fails closed (tripped). |

---

## Operator JSON Config Schemas (Read-Only Live Mode)

- `ORACLE_LAG_FEEDS_FILE`: JSON array of `{ opportunityId, asset, chain?, oracleKind ("chainlink"|"redstone"|"pyth"), feedAddress, priceId? (pyth bytes32), decimals?, deviationThresholdBp, heartbeatS, preStageLeadS, pmmOpportunity? }`.
- `REBASE_ARB_VAULTS_FILE`: JSON array of `{ opportunityId, vaultProtocol, vaultSymbol, assetSymbol, vaultAddress, rateMethod ("convertToAssets"|"getPooledEthByShares"|"getRate"), poolAddress, poolKind ("v3_slot0"|"v2_reserves"), token0Decimals, token1Decimals, vaultIsToken0 (all three required, no default), dexPoolLiquidityUsd, vaultInstantCapacityUsd, maxFlashLoanUsd, gasCostUsd, flashLoanFeeBps?, dexSwapFeeBps?, vaultFeeBps? }`.
- `PENDLE_ARB_MARKETS_FILE`: JSON array of `{ opportunityId, marketSymbol, sySymbol, marketAddress, oracleAddress?, twapDurationS?, ptPriceInSy?, ytPriceInSy?, syPriceUsd, ptAmmLiquidityUsd, ytAmmLiquidityUsd, maxFlashLoanUsd, gasCostUsd, mintRedeemFeeBps?, swapFeeBps?, swapSlippageBps?, benchmarkApyBps?, borrowCostApyBps? (both required for a pull-to-par evaluation), maturityS? (cross-check only: maturity is the market's own `expiry()`) }`.

> Unconfigured scanners report `UNCONFIGURED` cleanly without crashing other scanners. Any future live-execution adapter
> belongs in a separate small **Lane B** PR with explicit owner sign-off, never by flipping flags in this Lane A package.

## Deploy unit, clocks and refusals (W69)

**Files to copy.** This folder does not run alone: it imports four files from its siblings. A host needs
`oracle_rebase_bot/` plus `keepers_evm/evm_live_signer.mjs`, `keepers_evm/executor_v3_encoder.mjs`,
`keepers_evm/soak_metrics.mjs` and `deploy/multichain_route_cache_engine.mjs`, at the same relative paths. No `npm install`.
`rust/apex-napi` is optional (the BigInt twin answers without it). Dry run first:
`node oracle_rebase_bot/oracle_rebase_runner.mjs --once --offline-sample`, then `--once` with the read-only env filled in.

**Clocks.** Three clocks exist and they are never mixed: block time (the timestamp of the block a value was read at),
publisher time (a Pyth Hermes `publish_time`; an RPC endpoint's HTTP `Date` header is that endpoint's own clock and is
used refuse-only) and this PC's clock.
- **Oracle and reference ages are block time only.** Oracle age is the oracle's own update time against the block it was
  read at. A Hermes reference is judged against that same block time: more than 30 s past it
  (`REF_PUBLISH_AHEAD_OF_BLOCK`), more than `ORACLE_LAG_MAX_REF_AGE_MS` (+1 s) behind it (`REF_STALE_VS_BLOCK`), or at or
  before the oracle's own update (`REF_OLDER_THAN_ORACLE`; the SAME second refuses, because two 1 s stamps cannot prove
  the reference came second). The evidence record (`buildOracleLagEvidence`) takes `nowS` = block time and refuses a PC
  clock (`WALL_CLOCK_REFUSED`); the runner feeds it the oracle-lag scan's own head time.
- **Is our own read live? (head liveness, `createHeadLiveness` in `rpc_safety.mjs`).** Nothing the RPC under test
  says about itself, and nothing this PC's clock says, can prove a head is current; they can only show it is not. So:
  - **Refuse-only signals** (each can veto a head, none can admit one): `HEAD_REGRESSED` (a newer block number dated
    before the newest block seen on the client); the monotonic age floor (the largest `eventTime - monotonicClock` over
    blocks first seen on the client in the last 10 minutes and the times handed in with this read, so a head is at
    least `anchor + monotonicNow - blockTime` old; above `ORACLE_LAG_MAX_HEAD_AGE_MS` / `*_MAX_TELEMETRY_AGE_MS` (30 s)
    it is `STALE_HEAD`: a frozen head, a failover to a lagging endpoint, a head older than the publisher's clock); the
    RPC endpoint's HTTP `Date` header, captured per response (an answer without one leaves none), which can only raise
    that anchor; and the PC-clock window (more than 30 s behind or 15 s ahead of this PC: `STALE_HEAD` /
    `HEAD_AHEAD_OF_CLOCK`). A newer block arriving proves nothing either: a steadily lagging RPC keeps producing them.
  - **Positive proof, required:** a fresh `publish_time` from Pyth Hermes, a publisher independent of the RPC, within
    30 s of the head (publish time plus how long we have held it, measured on the monotonic clock, so a wall-clock step
    cannot stretch or drop it). The Hermes stream hands over only frames that were held at most
    `ORACLE_LAG_MAX_REF_AGE_MS`, are strictly newer than every `publish_time` in the first accepted frame of each price
    id after connecting (the snapshot Hermes replays on subscribe is never proof), and pass the PC-clock bounds: a frame
    more than 5 s ahead of this PC or older than `ORACLE_LAG_MAX_REF_AGE_MS` (+1 s) is rejected when it arrives, counted
    (`rejectedPublishTime`), and changes nothing else (not the cached quote, not the connect snapshot), so one bad frame
    does not stop the scanners.
  - **The bot does not plan without Hermes.** With no `pyth_hermes` stream, or no fresh frame after its connect
    snapshot, every scanner reports `ERROR HEAD_LIVENESS_UNPROVEN` and emits nothing; that is the accepted cost.
    `--once` opens the Hermes stream, waits up to 15 s for such a frame, runs its one cycle and closes the stream; with
    none in time it logs `refused: HEAD_LIVENESS_UNPROVEN`, every scanner refuses, and it exits 1.
  - **Bound:** an admitted head is at most 30 s behind the publisher's clock at its last frame; against true time that
    is 30 s plus Hermes delivery latency (sub-second to ~2 s), and a correct PC clock caps it at 30 s.
- **One block, one or two round trips.** On Ethereum and the OP Stack chains listed in
  `MULTICALL_HEAD_FAST_PATH_CHAIN_IDS` (each with its source in the code) the head rides in the same Multicall3 call as
  the data. Every other chain, including every Arbitrum-family chain, Base and any unknown id, reads the head with
  `eth_getBlockByNumber` and pins the data to it. The oracle-lag reference request runs concurrently with the chain read.
- **Reference hold time:** a stream price is also dropped when we have held it longer than `ORACLE_LAG_MAX_REF_AGE_MS`
  (two readings of the PC clock, an interval), and a Hermes frame that this PC sees as more than 5 s in the future is not
  served (refuse-only).

**The chain of a plan.** A plan executes on the chain its scanner's RPC was verified to be (`eth_chainId`; the failover
client checks every endpoint against `*_CHAIN_ID`), never on a chain named by a row, a plan, a route or `*_CHAIN_NAME`.
A row that states another chain is refused (`ROW_CHAIN_MISMATCH` / `ROW_CHAIN_UNKNOWN`); a route on another chain is
refused (`ROUTE_CHAIN_MISMATCH`). Gate decisions travel with the plan object: the signer path is handed
`[{ scanner, chainId, plan, profitCap }]` and nothing is looked up by opportunity id. A duplicate opportunity id fails
closed: inside one file the scan errors (`INPUT_FILE_INVALID`), across scanners every plan carrying it is vetoed
(`DUPLICATE_OPPORTUNITY_ID`).

**Refusals an operator will meet.**
- `ORACLE_LAG_WS_PROTOCOL=pyth_hermes` without `ORACLE_LAG_WS_URL`, with no feed (empty `ORACLE_LAG_WS_PRICE_IDS_JSON`
  and `ORACLE_LAG_WS_PRICE_SYMBOLS`), a symbol with no built-in id, or with a
  price id that is not 32 bytes of hex, or that maps two price ids to one symbol (or lists one id twice): exit 2
  (`BAD_CONFIG`). A Hermes `publish_time` must be a JSON integer of seconds;
  a string, an array, a fraction or a millisecond value rejects the frame. A keyed Hermes endpoint carries its key in
  the URL path; it is redacted in every log line.
- `*_CHAIN_NAME` naming a different chain than `*_CHAIN_ID`: exit 2 (`BAD_CONFIG`). Leave it blank.
- Armed, plan on a rollup: the rollup L1 data fee is charged ONCE, by the shared signer (W70). It reads the fee for the
  exact transaction it is about to sign (`l1FeeModelOf` / `readOpStackFee` in `keepers_evm/evm_live_signer.mjs`: the OP
  Stack GasPriceOracle on Base / Optimism / Unichain / World Chain; Arbitrum's is inside gas) and subtracts it in the
  net-profit, bid and per-transaction cost checks. A chain off its verified table is refused `NO_L1_FEE_SOURCE`; a
  missing, zero or malformed fee read is refused `L1_FEE_UNAVAILABLE`; nothing is signed. The bot does not subtract the
  fee itself (an `l2.l1DataFeeWei` in evidence is ignored; its profit cap is gross of the fee), because doing both
  refused plans that were profitable after one charge. Chain-identity vetoes are unchanged (`PLAN_CHAIN_*`,
  `L2_CHAIN_MISMATCH`, `ROUTE_CHAIN_MISMATCH`, `DUPLICATE_OPPORTUNITY_ID`).
- Oracle-lag and pull-to-par plans need verified Pyth + Chainlink evidence and a simulation record. W69: the CLI now
  produces the oracle evidence from live reads (`oracle_lag_live_inputs.mjs`): each oracle-lag plan's Chainlink /
  RedStone `latestRoundData()` + `decimals()` are read in one Multicall3 call per provider at the scan's own block,
  whose hash and time at least 2 distinct providers in `ORACLE_LAG_RPC_URLS` must confirm (one URL per provider
  counts; list two providers or every plan is refused `ONCHAIN_UNATTESTED`). Each read is paired with the newest
  Hermes quote at or before that block's time. Any doubt refuses that feed with a coded reason in `keeper_status.json`
  `oracleEvidenceVerdicts` (`ONCHAIN_PROVIDER_DISAGREE`, `ONCHAIN_BLOCK_NOT_CANONICAL`, `ONCHAIN_ROUND_STALE`,
  `HERMES_STALE`, `HERMES_WIDE_CONFIDENCE`, `HERMES_NONE_AT_BLOCK`, `DECIMALS_MISMATCH`, `CLOCK_SKEW`, ...).
- W69: the simulation record is produced from live reads too (`oracle_lag_sim_evidence.mjs`), read-only in a dry run
  and an armed run alike. For each oracle-lag plan with verified evidence it builds the exact V3 plan an armed run would
  send (owner route in `ORACLE_REBASE_EXECUTION_ROUTES_JSON`, executor in `ORACLE_REBASE_EXECUTOR_V3_ADDRESS_<chain>`)
  and `eth_call`s it from the executor's on-chain `operator()` at the evidence's own block hash on at least 2 distinct
  providers: the profit probe must revert `InsufficientProfit(actual, max)` and the exact calldata must not revert. A
  revert, a provider disagreement, a head past that block, another block at that number, no executor or no route each
  leave no record and a coded reason in `keeper_status.json` `simulationEvidence` (`SIM_REVERTED`,
  `SIM_PROVIDER_DISAGREE`, `SIM_BLOCK_STALE`, `SIM_BLOCK_MISMATCH`, `SIM_NO_EXECUTOR`, `SIM_NO_ROUTE`,
  `SIM_UNATTESTED`, ...); the plan then stops at `NO_SIMULATION_EVIDENCE`. Without an executor and a route an
  oracle-lag plan is never sent. Rebase, Pendle parity and matured-PT plans on an owner route keep the signer gate.
- Nothing defaults: a failed `decimals()` read, or a stated `decimals` that is not a plain integer, skips the feed
  (`INVALID_ORACLE_DECIMALS`); a vault row without `token0Decimals`, `token1Decimals` and `vaultIsToken0` is skipped
  (`POOL_DECIMALS_REQUIRED`); a failed Pendle PT oracle read skips the market (`INVALID_PT_PRICE`); a failed `expiry()`
  read skips it (`INVALID_MATURITY`) and a typed `maturityS` that disagrees with `expiry()` skips it
  (`MATURITY_CONFIG_MISMATCH`); a pull-to-par row without both yields is skipped (`PULL_TO_PAR_RATES_REQUIRED`). Pool
  rates are rounded against us (up on the buy side, down on the sell side).

## Hermes witness runbook (W70)

- **What the witness is.** A Pyth Hermes price frame carries a `publish_time` set by Pyth's publishers, who are
  independent of the RPC this bot reads. A fresh one (received after the connect snapshot, within 30 s of the block) is
  the only thing that can prove the RPC head is current (see "Is our own read live?" above). Hermes prices are also the
  oracle-lag scanner's reference mids for the symbols in `ORACLE_LAG_WS_PRICE_IDS_JSON`.
- **Shipped default.** `env.example` ships `ORACLE_LAG_WS_PROTOCOL=pyth_hermes`, `ORACLE_LAG_WS_URL=wss://hermes.pyth.network/ws`
  (public, no key) and `ORACLE_LAG_WS_PRICE_SYMBOLS=ETH,BTC,HYPE`, resolved to Pyth mainnet ids by the built-in
  `PYTH_MAINNET_FEED_IDS` table (copied from `apex/live_public_feeds.py`; a test checks they match). A feed row whose
  `asset` is not subscribed has no Hermes mid: add its id to `ORACLE_LAG_WS_PRICE_IDS_JSON` from Pyth's published
  price-feed id list before arming. The code's own default when the variable is unset is still `hyperliquid_allmids`
  (no witness), so copy `env.example`. An armed run (`ORACLE_REBASE_LIVE_ARMED=1`) without the witness (protocol not
  `pyth_hermes`, no URL, or no price id) is refused with `LIVE_ARMED_REFUSED`, exit `2`, before the key is read, the
  signer lock taken or any RPC opened, whatever `ORACLE_LAG_ENABLED` says (rebase and pendle need the witness too).
  Under the fleet supervisor the forwarded `deploy/.env` values win over this bot's own `.env`.
- **Choosing an endpoint.** The public endpoint is rate-limited and best-effort: fine for the read-only plane, a
  soak, or a small armed run. For a sustained armed run use a paid / private Hermes provider: same protocol, its
  `wss://` URL with the key in the path (never `user:pass@`; it is redacted in every log line). One stream serves all
  three scanners; a dropped stream reconnects, and until a fresh post-connect frame arrives nothing is planned.
- **`HEAD_LIVENESS_UNPROVEN` operationally.** The scanner could not prove its RPC head is current, so it emitted no plan
  this cycle (`ERROR HEAD_LIVENESS_UNPROVEN` in `keeper_status.json`; `--once` exits 1). It is a refusal, not a fault in
  the chain data. Check in order: the protocol is `pyth_hermes` and the URL is set; the host can reach the endpoint
  (`ws ref stream warning` lines); frames are not all rejected (`rejectedPublishTime` climbing means the PC clock is
  off: fix NTP); the RPC is not lagging (`STALE_HEAD` beside it). Persistent on a healthy host: switch to a private
  Hermes endpoint. Never work around it by changing the protocol; nothing else can admit a head.

## Wave 58 PR-B8 — live signer (Lane B)

This folder is Lane B (`scripts/check_lane_guard.py`). It still ships disarmed: `ORACLE_REBASE_LIVE_ARMED=0` runs only the
read-only scan plane, which never reads a key, signs or sends. `ORACLE_REBASE_LIVE_ARMED=1` arms the shared signer in
`keepers_evm/evm_live_signer.mjs` only when the whole live block of `env.example` is valid (operator key file, https://
RPCs without user:pass@, private relays on chain 1 / an explicit sequencer on L2s, gas caps, the V3 executor). Anything
missing exits 2 before any I/O, and the offline sample mode is never armed.

- **What it sends:** gate-accepted plans with an owner route (`ORACLE_REBASE_EXECUTION_ROUTES_JSON`), through
  `executeFlashSteps` / `executeBatchSteps`. The oracle-lag ranking is unchanged. W67 (KEEPERS-B-1): rebase, Pendle parity
  and matured-PT redeem plans on those atomic routes are judged by the signer's own simulation of the exact calldata
  (no separate `revm` record, no Pyth + Chainlink pair; positive net profit required; the route must bind on an armed V3
  executor). Oracle-lag and pull-to-par plans keep the full Pyth / Chainlink latency, Pendle spread and simulation-evidence
  gate. A matured-PT redeem sizes a `FROM_PLAN` flash from its `optimalNotionalUsdMicro`.
- **Revert breaker (W67, KEEPERS-B-8):** Ethereum mainnet relay routes and non-L2 chains keep the strict 3-revert latching
  `HALT`. Reverts on an L2 rollup in sequencer mode use a cost lane: the same rolling USD cap or
  `ORACLE_REBASE_L2_MAX_CONSECUTIVE_REVERTS` (10) trips a paged cooldown (`BREAKER_L2_ALERT` event, `PAGE` line) that clears
  when the window rolls; the `ORACLE_REBASE_L2_MAX_COOLDOWNS_PER_DAY`-th (3) cooldown in 24 h, or strict-lane spend helping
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

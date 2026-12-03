# APEX MEV kit v2.5 (`mev_bot/`)

Zero-capital, direction-neutral extraction on HyperEVM (chain 999): cross-pool flash-swap arbitrage (2-hop spreads and
3-hop WHYPE triangles), HyperLend liquidations and Morpho Blue liquidations, through one audited contract that either
makes money in a transaction or reverts it.

## What protects the money
- **Atomic invariants** (`contracts/ApexAtomicFlashExecutor.sol`): every path repays the lender or pool, then requires
  the profit token to be up by `minProfit` (> 0) and every other token the plan touched to be no lower than it started.
  Otherwise the whole transaction reverts, so the only possible loss is gas.
- **Roles**: the owner and treasury are cold wallets, and the operator is the hot key on the server. The operator can
  only execute trades and pause. Profit is swept to the treasury at the end of each trade, so the contract holds
  nothing between trades. A stolen operator key can waste gas but cannot take money.
- **Callback authentication**: a callback is accepted only from the exact lender or pool the contract just called,
  only for the kind it expects, only with byte-identical data (keccak256), and at most once. A pool can never be paid
  more than the step's input amount.
- **Startup checks** (`keeper_engine.mjs`, fail closed): the executor's runtime bytecode equals the sealed artifact;
  its `treasury()` equals `APEX_TREASURY_ADDRESS` when that is set; HyperLend's `AddressesProvider.getPool()` equals the
  pool in the address book; armed, the key is the on-chain operator, the executor is unpaused, and
  `eth_usingBigBlocks(operator)` is false (an RPC without that method is reported and tolerated).
- **Keeper gates**: every trade is priced by simulation first, which is free. A scan keeps evaluating candidates until
  one is executable (an unprofitable best-priced row never ends it). Before signing, the winner is re-simulated at
  `latest` and dropped if its profit no longer clears the on-chain floor and `APEX_MIN_PROFIT_USD`, or if the head is
  older than `APEX_MAX_BLOCK_AGE_S` or more than `APEX_MAX_BLOCK_LAG` blocks past the block it was priced at. The keeper
  also enforces a gas-price cap, a per-transaction gas ceiling under the small-block limit, a minimum profit after gas,
  one transaction in flight, a 30 s mining timeout, and an operator HYPE floor (`APEX_MIN_OPERATOR_HYPE`).
- **Circuit breaker** (persisted across restarts; a trip writes `state/paper/mev_bot/HALT`, deleting it resumes):
  hard halts on a stuck or ambiguous transaction, a pending nonce, the operator's HYPE below the floor, a corrupt
  breaker state file, and the gas burned by reverted transactions reaching `APEX_MAX_ROLLING_REVERT_GAS_USD` ($75) in
  `APEX_REVERT_WINDOW_S` (1 h). Competitive reverts are normal and cheap (~$0.002): `APEX_MAX_CONSECUTIVE_REVERTS` (3)
  in a row only pause sending for `APEX_REVERT_COOLDOWN_S` (60 s). The daily gas budget blocks every send until UTC
  midnight.
- **Integrity**: the compiler is pinned (`solc 0.8.39`, paris), the lockfile is shipped, and `npm ci` installs it. The
  launch lock seals every runtime file plus the bytecode hash. The keeper refuses an executor whose on-chain runtime
  bytecode differs from the sealed artifact.
- **Secrets in logs**: private RPC/WS URLs carry their API key in the path or query. Every console line,
  `ws_events.jsonl` and `keeper_status.json` keep only `scheme://host` of any URL.

## Tests
- `npm test`: contract unit and adversarial tests plus keeper tests on an in-process EVM and fake RPCs (no network).
- `npm run test:fork`: the real v2 bytecode on a hardhat fork of live HyperEVM state: deploy gas (needs big blocks),
  ProjectX/HyperSwap V3 flash arbitrage (incl. `hyperswapV3SwapCallback`), an Algebra flash from the real Nest pool, and
  role checks. The two HyperLend cases (flashLoanSimple arbitrage and the end-to-end liquidation) are **skipped on the
  fork**: HyperLend uses MCOPY (Cancun) and hardhat/EDR forks of HyperEVM run Shanghai rules.
- `npm run test:live`: read-only `eth_call`s with state overrides against the real node. This is where the HyperLend
  flash loan round-trip, the Morpho flash loan round-trip and a zero-capital liquidation of a real HyperLend borrower
  are verified. Nothing is signed or sent.

## Multi-chain EVM keeper (kit v2.5)

Run `npm --prefix mev_bot run preflight:multichain` for six read-only readiness rows, then
`npm --prefix mev_bot run watch:multichain:once` for a single pass over enabled chains. Continuous scanning uses
`watch:multichain`. To select a single chain, run `node mev_bot/multichain_evm_keeper.mjs --chain plasma --once`.
The preflight checks configured RPC chain IDs and deployment roles without touching keeper state or loading operator
keys. The template ships every chain disabled with `APEX_MULTICHAIN_LIVE_ARMED=0`.

| Chain | ID | Native reserve floor | Routes |
| --- | ---: | ---: | --- |
| Avalanche | 43114 | 0.50 AVAX | Aave V3 liquidation (C), compatible V3 flash swap (D) |
| X Layer | 196 | 0.10 OKB | Aave V3 liquidation (C), V3 flash swap (D), Morpho Blue liquidation (E) |
| Flare | 14 | 250 FLR | SparkDEX Algebra flash swap (D), Morpho Blue FXRP/WFLR liquidation (E) |
| Plasma | 9745 | 1.0 XPL | Aave V3 liquidation only (C), with a 15-second minimum poll interval |
| Robinhood Chain | 4663 | 0.02 ETH | Morpho Blue (E) when a verified market and unwind route are supplied |
| Arc | 5042 | 25 USDC | Morpho Blue (E) when a verified market and unwind route are supplied |

Use the `APEX_CHAIN_<NAME>_` settings in `env.example`. Give each enabled chain its own RPC list and configure an
explicit route inventory via `ROUTES_JSON` (a JSON array of up to 64 routes). Paths C and E use borrower addresses
from that inventory. Plasma reads Aave's health factor and debt at the simulation block before evaluating a
liquidation. It requires outstanding debt, HF strictly below 1, and simulated net profit at or above the threshold.
Path D requires an executor-compatible V3 or Algebra callback. LFJ Liquidity Book and Uniswap V4 pools use different
interfaces.

Each route takes `path`, `profitUsdFeed`, and `steps`. For each step supply `kind` (1 for V3, 2 for Algebra),
`target`, `tokenIn`, `tokenOut`, and `zeroForOne` (JSON boolean). Amounts are decimal strings in token raw units.

| Path | Additional route fields |
| --- | --- |
| C | `borrower`, `collateralAsset`, `debtAsset`, `debtToCover`. The Aave pool and flash lender come from the chain profile. Use empty `steps` when collateral and debt are the same token. |
| D | `pool`, `zeroForOne` (JSON boolean), `borrowToken`, `repayToken`, `amountOut`. |
| E | `morpho`, `loanToken`, `collateralToken`, `oracle`, `irm`, `lltv` (18 decimals), `borrower`, `repaidShares`. |

Set `NATIVE_USD_FEED` and each route's `profitUsdFeed` to verified USD feeds exposing `decimals()` and
`latestRoundData()`. A quote must have a completed positive round no more than one hour old. The minimum
on-chain payout includes the buffered EIP-1559 gas cost, `ROLLUP_FEE_WEI` where applicable, and `MIN_NET_USD`
(default: the chain profile's floor, $0.25 on Avalanche and $0.08 on X Layer, Flare and HyperEVM, else $1). Path C
uses the fee-free Morpho flash when `MORPHO` holds the debt at the priced block; if that simulation reverts for any
reason other than `InsufficientProfit`, the route is re-priced once on the Aave flash. `MORPHO=none` disables it.
On X Layer and Robinhood Chain, supply a conservative native-wei allowance for rollup costs.
On Arc the native RPC balance and fee accounting use 18 decimals. The profit token decimals are read separately.

In dry run, a blank `EXECUTOR` uses the sealed runtime in state overrides. The RPC must support overrides for both
`eth_call` and `eth_estimateGas`. A configured executor is checked for runtime, operator, pause state, and its
configured treasury. Live mode requires the sealed artifact, a deployed executor, a matching `OPERATOR` and
`OPERATOR_KEY`, and a positive `MAX_DAILY_GAS_WEI`. The reserve floor and full projected send cost must both fit
in the operator's balance. Armed reads and sends use the same verified primary endpoint, with one send attempt per
signed transaction.

State is under `state/paper/mev_bot/chains/<chain>/`. `HALT` there stops that chain. The parent `HALT` and the
fleet's `state/paper/GLOBAL_HALT` stop every chain. Status and rotated events report fixed error codes and route
indexes. A pending transaction blocks all sends on that chain until its exact mined receipt is validated and charged
to the breaker; a nonce consumed without a receipt reconciles only once the node no longer knows the transaction.
A dead process's `keeper.lock.<pid>.<id>` claim is removed on the next tick. If a killed process leaves
`keeper.lock`, verify its PID is no longer running before removing that lock. Keep `pending_tx.json` for receipt
recovery.

## Launch checklist
1. **Wallets.** Choose a cold **owner** address and a cold **treasury** address; their keys never touch the server.
   Create a fresh hot **deployer/operator** wallet and fund it with $50–$100 of HYPE on HyperEVM.
2. **Activate HyperCore for the hot wallet.** Move a small amount of HYPE from HyperEVM to HyperCore. The
   deployment needs the one-time "big blocks" switch, which is a HyperCore action.
3. **Server.** Tokyo Ubuntu VPS with Tailscale up, plus a private HyperEVM RPC/WS. As root, once, over a tailnet SSH
   session: `sudo --preserve-env=SSH_CONNECTION bash mev_bot/setup_tokyo_vps.sh --bootstrap-system` (from the
   provider's console instead: `sudo bash mev_bot/setup_tokyo_vps.sh --bootstrap-system --console`). It installs
   security upgrades, Node.js pinned by SHA-256, pm2, and the non-root `apex` user with your SSH keys (forced-command
   lines dropped), then allows SSH by key only and only on the tailnet. Then as `apex`, from its own checkout:
   `bash mev_bot/setup_tokyo_vps.sh` (locked dependencies, sealed-bytecode check, `.env` mode 600, pre-flight).
4. **Dry run first.** With `APEX_EXECUTOR_ADDRESS` empty, start the keeper:
   `pm2 start hyperevm_ws_keeper.mjs --name apex-hyperevm-mev -- --poll-ms 1000`.
   It prices a virtual copy of the sealed contract against live state and logs what it *would* capture
   (`state/paper/mev_bot/keeper_status.json`). Nothing is sent. Optional failover: `APEX_HYPEREVM_RPC_URLS`.
5. **Deploy.** `APEX_DEPLOY_ARMED=1 npm run deploy:live`. This switches big blocks on for the deployer, deploys
   (about 4.0M gas, which does not fit a 3M small block), switches big blocks off, and then verifies the runtime
   bytecode and every role on chain. Arming refuses to start while the operator is still on big blocks.
6. **Arm.** Add `APEX_EXECUTOR_ADDRESS` (and keep `APEX_TREASURY_ADDRESS` set) and set `APEX_MEV_LIVE_ARMED=1` in
   `.env`, then `pm2 restart apex-hyperevm-mev`.
7. **Stop at any time.** `touch state/paper/mev_bot/HALT` stops sending immediately. From a cold wallet, the owner
   can also `pause()` the contract on chain.

## Felix CDP keeper (kit v2.4, `felix_cdp_keeper.mjs`)

A separate process that liquidates Felix (feUSD, a Liquity V2 fork) troves straight from its own EOA with
`TroveManager.batchLiquidateTroves(uint256[])`: no flash loan, no collateral and no contract (the sealed executor is
not used). It reads every trove id from the TroveManager's id array, so zombie troves (status 4, left below
`MIN_DEBT` by a redemption, hidden by frontends) are found too. Trove state comes from `getLatestTroveData`, the price
only from a healthy `fetchPrice()`. Felix pays no ETH gas compensation (`ETH_GAS_COMPENSATION = 0`), so the reward is
the 0.5 % collateral compensation; every batch is priced by a Multicall3 probe of what the chain actually pays, and is
sent only if that minus the worst-case gas clears `APEX_FELIX_MIN_PROFIT_USD` and its gas fits the 2,500,000
small-block cap.

1. **Address book.** It ships with the HYPE / UBTC / kHYPE branches and **no addresses**: every branch is skipped until
   you set each branch's Felix `AddressesRegistry` in `APEX_FELIX_TROVE_MANAGERS`
   (`branch:addressesRegistry:decimals:mcrBp[:troveManager:priceFeed:collToken]`, or JSON with an `addressesRegistry`
   key), and check `APEX_FELIX_MIN_DEBT_FEUSD`. The keeper reads the branch's `troveManager()`, `borrowerOperations()`,
   `activePool()`, `priceFeed()` and `collToken()` from that registry (each must have code); any troveManager / priceFeed
   / collToken you also configure must match them, and `ActivePool.collToken()` must equal the registry's. The payout
   token's `decimals()` must match the descriptor: the UBTC branch pays the 18-decimal feUBTC wrapper, so it says 18.
   A branch that is not provably live stays off: `shutdownTime()` must be 0 and `BorrowerOperations.isTemporaryShutdown()`
   false, at every scan and before signing; an LST feed's `priceSource()` must be 0, a legacy feed's
   `priceFeedDisabled()` false where the feed exposes it. Felix's deployed WHYPE / UBTC legacy feeds expose neither, so
   those branches are scanned and simulated in the dry run but **never sent** (`LEGACY_FEED_ENABLED_UNVERIFIABLE`).
2. **Dry run.** `npm run watch:felix` (or `pm2 start felix_cdp_keeper.mjs --name apex-felix -- --poll-ms 1000`) with
   `APEX_FELIX_LIVE_ARMED=0`: it simulates, gas-estimates and probes every profitable batch and writes
   `state/paper/mev_bot/felix_keeper_status.json` and `felix_events.jsonl`. Nothing is signed.
3. **Arm.** Fund a separate fresh hot wallet (`APEX_FELIX_KEEPER_KEY`, at least 0.15 HYPE: no setting lowers that
   floor), keep it on small blocks (`eth_usingBigBlocks` must answer `false` at startup and before every send), then
   set `APEX_FELIX_LIVE_ARMED=1`. `state/paper/mev_bot/HALT` and `state/paper/GLOBAL_HALT` stop it too (it only reads
   them). A trip of its own breaker (`felix_breaker_state.json`) writes `state/paper/mev_bot/felix_HALT`, never the
   shared `HALT`, so a contested Felix revert cannot stop the arbitrage keeper; delete `felix_HALT` to resume Felix.
   Its all-in fee (base fee + bid) is capped by `APEX_FELIX_MAX_GAS_GWEI` (500, the crash-day cap).
4. **An unclear send.** Each signed transaction is recorded in `state/paper/mev_bot/felix_pending_tx.json` before it is
   broadcast. If the broadcast fails and the endpoint cannot show the transaction, or no receipt arrives in time, the
   keeper halts and sends nothing more until that record reconciles on chain (its receipt, or a later nonce mined). A
   corrupt record blocks too: check the wallet, then remove it.
   A mined transaction is charged to the breaker once, by its hash, and its record is removed only after that charge
   is on disk: if `felix_breaker_state.json` cannot be saved, the keeper halts and keeps the record for a restart.

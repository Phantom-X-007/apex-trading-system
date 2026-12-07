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
| **Arbitrum** | `42161` | `USDC`, `USDT0`, `crvUSD` | Morpho Blue |

These seven are the chains `main()` scans (one RPC list per chain, below). Armed, the shared signer prices five of them:
Ethereum, HyperEVM and Avalanche (no L1 data fee), Base (OP-Stack `GasPriceOracle`) and Arbitrum (the parent-chain fee
is bought as L2 gas). X Layer and Plasma are scanned but their plans are skipped before the signer
(`L2_L1_DATA_FEE_UNACCOUNTED`). An `onChain` pool whose `chainId` is not its `chainName`'s chain, or whose RPC answers
another chain, is refused (`POOL_CHAIN_MISMATCH`).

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

W69: `env.example` points at the committed, generated `targets/depeg_pools.json` (on-chain-verified specs on chains 1 and 42161, with per-address provenance). Regenerate it with `node stablecoin_depeg_bot/targets/generate_depeg_targets.mjs`; see `docs/EVM_BOT_TARGETS.md`.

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

- `chainName`: `ethereum`, `hyperevm`, `avalanche`, `xlayer`, `base`, `plasma` or `arbitrum` (RPCs: `STABLE_DEPEG_<ETH|HYPEREVM|AVAX|XLAYER|BASE|PLASMA|ARBITRUM>_RPC_URLS`). Optional per spec: `minFlashUsdMicro`, `maxFlashUsdMicro`, `flashLoanFeeBps`, `gasUnits`, `l1DataFeeUsdMicro` (scan estimate only).
- `curve.decimals` / `dex.decimals` are required for a pool without `stored_rates()` (pre-NG): decimals are never assumed, an unreadable rate with no configured decimals fails the read (`RPC_POOL_READ_FAILED`). CLMM `decimals0` / `decimals1` are read once from the chain when omitted.
- CLMM token order: for `PSM_DEX_ARB` set `dex.stableIsToken0: false` when the protocol stable is the pool's `token1` (USDS or crvUSD against USDC on Ethereum; `token0` is the lower address). For `CURVE_CLMM_ARB`, `tokenA` must be the CLMM pool's `token0` and `curve.idxA` its Curve index: there is no flag for the other order yet.
- `psm.psmType: "gho_gsm"` needs explicit `tinBps` / `toutBps`. A LitePSM mint cap is not read on chain: `mintCapRemainingUsdMicro` defaults to `0`, which keeps the mint direction off.
- A failed read that feeds a price or a capacity refuses the pool for that cycle; nothing is defaulted. `psm.gemDecimals` is required whenever the pocket balance (or a GSM) is read, and a failed `balanceOf(pocket)` is `RPC_PSM_READ_FAILED` even when a static `reserveAvailableUsdMicro` is configured. A failed CLMM `fee()` needs a configured `feePips`; a failed Curve `offpeg_fee_multiplier()` needs a configured `offpegFeeMultiplier` (a pre-NG pool without the method sets `"offpegFeeMultiplier": 0`). Otherwise the read is `RPC_POOL_READ_FAILED`.
- Static (not `onChain`) specs that price a CLMM from `sqrtPriceX96` must carry token decimals: `dex.decimalsStable` / `dex.decimalsGem`, or `dex.decimals0` / `dex.decimals1` (mapped by `stableIsToken0`) for `PSM_DEX_ARB`; `clmm.decimalsA` / `clmm.decimalsB` (or `decimals0` / `decimals1`) for `CURVE_CLMM_ARB`. No decimals is `INVALID_INPUT`.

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
  counts as atomic only if it binds on an armed V3 executor, which includes passing the token rule below. The
  redemption-solvency gate stays in force for every other plan.
- **Which tokens a live route may touch (W69 review round 2).** An algorithmic stablecoin's collapse must never be
  traded as a depeg arbitrage. The rule is positive: a route binds only when *every* token it touches is on the
  operator's allowlist for its chain. Three things make that question answerable:
  1. *The token allowlist is required to arm.* `STABLE_DEPEG_TOKEN_ALLOWLIST_JSON={"<chainId>": ["0x...", ...]}` must
     name at least one token for every armed chain, or the armed start is refused (`BAD_CONFIG`, exit 2) before any key
     is read. A route touching an address that is not listed is skipped (`TOKEN_NOT_ALLOWLISTED`); a chain the list does
     not name allows nothing; with no allowlist nothing binds (`TOKEN_ALLOWLIST_REQUIRED`). Malformed JSON, a bad address
     or a forbidden token on the list refuses the armed start (`TOKEN_ALLOWLIST_INVALID`). List the profit token, the
     flash loan token and every step token, including vault shares and wrapped native. The disarmed scan and the sample
     mode do not need it.
  2. *Only step kinds whose every token is named are allowed in a route* (`DEPEG_STEP_TOKEN_OPERANDS` in
     `depeg_live_plans.mjs`). Each token operand is checked:

     | step `kind` | token operands checked |
     | --- | --- |
     | `uniV3ExactInputSingle` | `tokenIn`, `tokenOut` |
     | `curveExchange` | `tokenIn`, `tokenOut` |
     | `psmSellGem` | `gem`, `outToken` |
     | `psmBuyGem` | `inToken`, `gem` |
     | `fluidSwapIn` | `tokenIn`, `tokenOut` |
     | `erc4626Deposit` | `asset`, `vault` (the share token) |
     | `erc4626Redeem` | `vault` (the share token), `asset` |

     plus the route's `profitToken` and, on `FLASH_STEPS`, `flash.loanToken`. Any other kind is refused
     (`STEP_KIND_NOT_ALLOWED`): `raw` carries pre-encoded calldata (a multi-hop path, an aggregator call) whose tokens
     cannot be read, and `v4Swap` / `v4Take` / `v4Sync` / `v4Settle` name their tokens as `currency*` inside calldata and
     only work inside a PoolManager unlock, which is not a depeg path. A multi-hop swap is written as one
     `uniV3ExactInputSingle` step per hop.
  3. *Nothing is skipped.* A token operand that is missing, the zero address or not an address refuses the route
     (`ROUTE_TOKEN_MISSING` / `ROUTE_INVALID`); it is never ignored. The built steps are compared with the declared
     operands, so the executor approves and measures only tokens that were checked. `route.chainId` must be a positive
     integer or its decimal string (`true`, `"0x1"` and `" 1 "` are refused).

  Two more layers stay behind the allowlist:
  - *Forbidden token addresses.* Every route token is also compared with `FORBIDDEN_TOKEN_ADDRESSES_BY_CHAIN` in
    `redemption_par_arb_gate.mjs` (`FORBIDDEN_TOKEN_ADDRESS`), and a forbidden address cannot be put on the allowlist.
    The set holds only addresses read from a published source (Wormhole token list, Terra asset list, Axelar asset
    config, Ampleforth contracts README, CoinGecko token list; cited per entry in the code): UST / USTC / aUST bridged
    to Ethereum, BNB Chain, Polygon, Fantom, Moonbeam and Avalanche, AMPL / WAMPL, Neutrino USDN, Basis Cash and TITAN.
    It is a blocklist and so never complete: Base, Arbitrum, HyperEVM, X Layer and Plasma have no entries at all.
  - *Symbols.* Tickers are normalised (Unicode NFKC, zero-width / format characters removed) and a ticker that is not
    plain ASCII afterwards is refused. A forbidden base name (`UST`, `USTC`, `IRON`, `TITAN`, `USN`, `USDN`, `AMPL`,
    `ESD`, `BAC`) is refused bare, as a separator-delimited part (`UST.e`, `axl_UST`) or inside any run of wrapper /
    bridge / version tags on either side (`wUST`, `aUST`, `axlUST`, `USTpo`, `USTv2`, `WAMPL`, `sUSDN`, `wsUST`,
    `axlwUST`, `USTv2po`, `wUSTwhv2`, `TERRAUST`, `USTclassic`). `USTB` and `TRUST` are not matched. The ticker cannot
    tell Neutrino `USDN` from Noble / SmarDex `USDN`, or the NEAR `USN` from Noon `USN`: all are refused by symbol.

  What the allowlist does not prove: for `curveExchange` (`i` / `j`), `fluidSwapIn` (`swap0to1`), the PSM steps and the
  ERC-4626 steps the token that actually moves is decided by the pool, PSM or vault contract, not by the template. The
  builder checks the declared operands; it does not read `coins(i)` or `asset()` on chain. A mis-declared step cannot
  spend a token the executor was not told about (it approves only the declared token and measures only the declared
  output), so it reverts on chain instead of trading, but the owner still verifies each route's targets.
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
  `STABLE_DEPEG_MIN_NET_PROFIT_USD` (default 2) on every armed chain, converted with `STABLE_DEPEG_NATIVE_USD[_<chainId>]`.
  A value of `0` is `BAD_CONFIG`, and an armed chain with no native USD price refuses the armed start (exit 2): the floor
  never falls back to the signer's 1 wei default. A higher `STABLE_DEPEG_MIN_NET_PROFIT_WEI_<chainId>` still wins. On an
  L2 rollup the shared signer charges the L1 data fee once, at signing (`l1FeeModelOf`: the OP-Stack `GasPriceOracle` on
  Base; on Arbitrum it is bought as gas, inside `eth_estimateGas`), takes it out of the judged profit and counts it inside
  `STABLE_DEPEG_MAX_TX_COST_ETH_<chainId>`. The bot never deducts it again; a flashloan sizing source's L1 fee is a
  sizing estimate only. A chain the signer has no fee model for (X Layer, Plasma) is skipped before the signer with
  `L2_L1_DATA_FEE_UNACCOUNTED`. A plan whose chain id is not a positive safe integer is skipped (`CHAIN_ID_INVALID`),
  never treated as an L1.
- **Still open (W69 review):** (1) done: the L1 data fee is charged once, by the signer. (2) done: the signer prices
  the calldata it signs. (3) `computeD` division order (the live simulation refuses an overstated plan). (4) Forbidden
  addresses not yet verified from a published source: IRON (Polygon), ESD, NEAR / Aurora USN. (5) Scan reads are not
  pinned to one block (the live `eth_call` is). (6) A route's declared tokens are not compared on chain with the pool's
  `coins(i)` / the vault's `asset()` (see above).
- **One signer per key:** `state/paper/.signer_lock_<chainId>_<address>.lock`, the same lock mev_bot/v3 uses.
- **Supervisor telemetry:** `keeper_status.json` carries `gas_balance_base_units` (exact wei) and `gasObservedAtMs` only while
  the operator balance reading is under 30 s old. A missing or stale reading omits both, so the fleet supervisor fails closed.

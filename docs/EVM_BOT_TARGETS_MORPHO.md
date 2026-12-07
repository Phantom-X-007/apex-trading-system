# Morpho Blue targets for evm_hidden_edges_bot (W69, item 4)

The Morpho scanner reported `UNCONFIGURED` (no `MORPHO_BLUE`, no `MORPHO_TARGETS_FILE`), and the loader could not take a
markets-only file: `parseTargets` needed a `borrower` on every row (#776). This adds the loader change, per-chain
on-chain-verified `MORPHO_BLUE` values and a committed Ethereum market file, following the #776 pattern. Everything ships
**disarmed**.

## Files

| file | variable | loader | rows |
| --- | --- | --- | --- |
| `evm_hidden_edges_bot/targets/morpho_markets_1.json` | `MORPHO_TARGETS_FILE` | `checkMorphoTargetsFile` (start) / `scanMorpho` (each cycle) -> `parseTargets` | 12 market-only rows, chain 1 |
| `evm_hidden_edges_bot/targets/morpho_targets.provenance.json` | - | - | every address, 7 chains, every exclusion |
| `evm_hidden_edges_bot/targets/morpho_owner_book.markets.json` | `scripts/generate_bot_routes.mjs --owner-book` | route generator | 12 `morphoMarkets` + loan tokens |
| `evm_hidden_edges_bot/env.example` | `MORPHO_BLUE` (+ per-chain list) | `morphoConfigFromEnv` | chain 1 value |

Regenerate (read-only): `node evm_hidden_edges_bot/targets/generate_morpho_targets.mjs [--chains 1] [--verify-chains ...]`.

## Loader change (markets-only rows)

`MORPHO_TARGETS_FILE` is `{ [chainId], [morphoBlue], targets: [...] }`. A row without `borrower` is **market-only**
(`{ marketId, preLiquidation, loanPriceUsd, [exitCpmm], [label] }`): it is the market's template (PreLiquidation contract
and loan price), and the market's borrowers come from the bot's own Borrow-log discovery (`MORPHO_DISCOVERY_BLOCKS`, on
by default) and durable index (`HIDDEN_EDGES_MORPHO_INDEX_*`), exactly as discovered borrowers of a per-borrower row's
market always did. Per-borrower rows load and scan unchanged (always scanned, first).

Fail closed (nothing skipped): plain objects; only the documented keys (a typo such as `borower` would otherwise turn a
borrower row into a market row); non-zero addresses; no duplicate `(marketId, borrower)`; one market-only row per market;
a top-level `chainId` / `morphoBlue` must equal `MORPHO_CHAIN_ID` / `MORPHO_BLUE`. The file is read with lstat (symlink,
non-regular or > 1 MiB refused); a relative path is resolved against the repo root, from any working directory. `buildConfig` validates it once at start (a bad file is a `SafetyError`: exit 2 before
any I/O); each cycle re-reads it. There is no JSON form of this variable, so there is no file + JSON conflict to refuse.

## How each address is verified

- **Morpho deployment per chain** (from morpho-org/sdks `packages/morpho-ts/src/addresses.ts`), on chain at one pinned
  block: code; `owner()` non-zero; `isIrmEnabled(AdaptiveCurveIRM)`; `PreLiquidationFactory.MORPHO() == Morpho`; code at the
  Chainlink oracle factory. Verified for 1, 8453, 42161, 10, 130, 480, 999 (env.example lists them all).
- **Markets (Ethereum)**: all 122 `CreatePreLiquidation` logs of the PreLiquidationFactory, from its first block with code
  (21,414,664, binary search on archive `eth_getCode`) to the pinned block. Per PreLiquidation contract:
  `factory.isPreLiquidation()`, `MORPHO()`, `ID()` and `preLiquidationParams()` equal the log;
  `keccak256(abi.encode(idToMarketParams(id))) == id`; IRM is the AdaptiveCurveIRM the bot models; `preLltv < lltv`; the
  loan token is a USD stablecoin of the depeg generator's `TOKEN_ANCHORS` (so `loanPriceUsd: "1"` is true); the market
  oracle and the PreLiquidation oracle are `MorphoChainlinkOracleV2` instances of the chain's factory, `price() > 0`, within
  5 % of each other; supply >= 100k and borrow >= 50k USD; at least one borrower currently authorizes it (984
  `SetAuthorization` logs, each pair re-checked with `Morpho.isAuthorized`). One contract per market: the most opt-ins.
- Left out (110 contracts, each with its reason): loan token not a USD stablecoin (60, e.g. WETH loans: the row needs a
  static loan price), liquidity under the floors (37), oracle not factory-verified or unreadable (5), no current opt-in (6),
  a second contract on a market with fewer opt-ins (2).

Rows: DAI/sUSDe, USDC/LBTC, USDC/OETH, USDC/RLP, USDC/USR, USDC/cbBTC (2 markets), USDC/siUSD, USDC/weETH, USDC/wstETH,
USDT/cbBTC, USDT/sUSDS. Opt-ins per kept contract: 1 to 71.

## Execution (routes)

Unchanged: a READY plan executes only through `executeMorphoPreLiq` on this bot's own V3 executor with an owner route in
`HIDDEN_EDGES_MORPHO_ROUTES_JSON` (keyed by marketId; on-chain `minProfit`). The route machinery already keys by market,
so market-only rows need nothing new, but a route needs owner facts (unwind fee tier, `minProfit` floor, router / flash
settings) that are not on chain. `morpho_owner_book.markets.json` carries what is on chain (loan / collateral token, loan
decimals, price 1) for `scripts/generate_bot_routes.mjs --bot evm_hidden_edges_bot --owner-book <copy>`; its drafts stay
`needs_owner` until the owner adds the rest. No route is written here.

## Evidence (2026-12-07, disarmed, public RPC)

`node evm_hidden_edges_bot/hidden_edges_runner.mjs --once` (`HIDDEN_EDGES_LIVE_ARMED=0`, Firepit / Euler off, publicnode):
- without the file: `morpho=UNCONFIGURED` (missing targetsFile).
- with the env.example `MORPHO_BLUE` / `MORPHO_TARGETS_FILE`: `morpho=OK`, `templateMarkets 12`, `marketOnlyRows 12`,
  `discoveryRequests 12` (12/12 one-day windows complete), 27 discovered borrowers evaluated on 5 markets, 0 plans, 0
  errors.

## Owner asks

1. **Base / Arbitrum markets.** `MORPHO_BLUE` is verified there, but no key-free endpoint serves the factory's years of
   logs (Tenderly's public gateway caps recent ranges at 1,000 blocks; publicnode refuses archive reads; others cap at
   10-100 blocks). Run `--chains 1,8453 --rpc-8453 <archive url>` with your own RPC to produce `morpho_markets_8453.json`
   (then `MORPHO_CHAIN_ID=8453`, `MORPHO_BLOCK_TIME_MS=2000` on that instance).
2. **Routes.** Per market `unwindFee`, per chain `minProfit.<loanToken>`, router / flash settings (see above).
3. **Borrower index.** Set `HIDDEN_EDGES_MORPHO_INDEX_PATH` + a start block to scan every opted-in borrower, not only those
   that borrowed in the last day.
4. **Floors / loan tokens.** 100k supply / 50k borrow USD; USD-stablecoin loans only. Non-stable loan markets need a live
   loan price in the row format first.
5. **Deprecation.** morpho-org/sdks marks pre-liquidation deprecated ("removed in the next major"); the contracts stay on
   chain. Regenerate before arming.

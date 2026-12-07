# EVM bot target files (W69)

The EVM bots were scanning nothing: their target inputs were empty (`STABLE_DEPEG_POOLS_FILE` unset, so
`stablecoin_depeg_bot` reported `IDLE_NO_CONFIG`; `KEEPER_PEGKEEPER_POOLS_JSON=[]`, so `keepers_evm` reported
`NO_PEGKEEPER_POOLS`). This page covers the committed, generated target files that fix that, how they were verified, and
how to regenerate them.

Everything ships **disarmed**. The files are scan targets only: nothing executes without the owner's routes, allowlists
and `*_LIVE_ARMED=1`.

## Files

| file | variable | bot loader | targets | chains |
| --- | --- | --- | --- | --- |
| `stablecoin_depeg_bot/targets/depeg_pools.json` | `STABLE_DEPEG_POOLS_FILE` | `buildConfig` -> `scanStableDepegs` | 5 specs (4 + 1) | 1, 42161 |
| `stablecoin_depeg_bot/targets/token_allowlist.proposed.json` | the proposal the active allowlist below is checked against | `loadDepegTokenAllowlist` | 7 tokens | 1, 42161 |
| `stablecoin_depeg_bot/targets/token_allowlist.json` | `STABLE_DEPEG_TOKEN_ALLOWLIST_FILE` (active, owner-approved) | `resolveDepegTargetFiles` -> `loadDepegTokenAllowlist` | 7 tokens | 1, 42161 |
| `stablecoin_depeg_bot/targets/depeg_routes.json` | `STABLE_DEPEG_EXECUTION_ROUTES_FILE` (owner-approved) | `resolveDepegTargetFiles` -> `loadDepegRoutes` | 9 V3 routes | 1, 42161 |
| `stablecoin_depeg_bot/targets/owner_book.tokens.json` | `scripts/generate_bot_routes.mjs --owner-book` | route generator | 7 tokens | 1, 42161 |
| `keepers_evm/targets/pegkeeper_pools.json` | `KEEPER_PEGKEEPER_POOLS_FILE` (new; or paste into `KEEPER_PEGKEEPER_POOLS_JSON`) | `loadRunnerConfig` -> `scanPegKeepersV2` | 2 PegKeeperV2 rows | 1 |

Each data file has a `*.provenance.json` next to it. For every address it records the chain id, role, source, block
number, verification date and the on-chain checks that passed. It also lists what was left out and why, and the owner
asks. Both `env.example` files point at the committed paths, which are relative to the repo root (the fleet
supervisor's working directory).

`KEEPER_PEGKEEPER_POOLS_FILE` is the only product-code change. `keeper_runner.main()` (and `loadRunnerConfig`) inline
the file into `KEEPER_PEGKEEPER_POOLS_JSON` before anything reads the env, so the scan and the live signer's
`PegKeeperV2.update()` allowlist (`buildEvmCallPolicy`) read the same rows. Setting both the file and a non-empty JSON is
refused (exit 2 before any I/O).

Round 2 (cross-vendor review P1-1 / P1-2): every row, from the file or from `KEEPER_PEGKEEPER_POOLS_JSON`, goes through
one validator (`evm_live_signer.parsePegKeeperPools`) before any I/O, so the scanner and the signer always agree: a plain
object; `address` and `lpTokenAddress` required, non-zero, EIP-55 checksummed or one-case hex, distinct, no duplicate
addresses; `decimals` 18; `rewardTokenPriceUsd` in (0, 2] USD; optional positive integer `actionDelayS`; any other key
(`rewardTokenPriceUsdWad`, `estimateCallerProfitSelector`, `beneficiary`, ...) refused. A symlinked, non-regular or
over-256 KiB file is refused. The call policy grants `update()` on chain 1 only and throws `CALL_POLICY_INVALID` on a
bad row instead of skipping it. At an armed start, before anything is signed, `openKeeperLive` re-walks
`crvUSD.minter() -> controllers -> monetary_policy().peg_keepers(i)` on every chain-1 signer read URL (chain-verified,
pinned to that URL's head) and requires each row to be listed and its `pool()` to equal its `lpTokenAddress`; otherwise
the session closes and the runner exits 2 (`PEGKEEPER_NOT_VERIFIED`). Measured against mainnet (publicnode, drpc): the
two committed rows verify in 1.3-2.1 s per URL (40 `eth_call`s in 6 sequential stages, URLs in parallel), once per
armed start, never on the scan or signing path.

## Depeg routes and the active token allowlist (owner-approved)

The owner approved routes and the token list for `stablecoin_depeg_bot`. `generate_depeg_routes.mjs` builds one V3 route
per (pool, scan direction) from the committed pools file and owner book, keyed `"<opportunityId>:<DIRECTION>"` with a
matching `direction`. The bot binds a plan only to the route for the direction the scanner chose (`resolveDepegRoute`;
`ROUTE_DIRECTION_MISMATCH` otherwise), so a plan never runs the reverse leg order. A plain `"<opportunityId>"` key without
`direction` keeps its old any-direction meaning.

| pool | chain | directions | flash (primary, sized among MORPHO / BALANCER / UNIV4) | legs |
| --- | --- | --- | --- | --- |
| USDC/USDT Curve x UniV3 1 bp | 1 | both | USDC, FROM_PLAN | Curve `exchange(0,1)` / UniV3 via SwapRouter02, fee 100 |
| BOLD/USDC Curve x UniV3 5 bp | 1 | both | BOLD, FROM_PLAN | Curve `exchange(0,1)` / UniV3 fee 500 |
| USDe/USDC Curve x UniV3 1 bp | 1 | both | USDe, FROM_PLAN | Curve `exchange(0,1)` / UniV3 fee 100 |
| DAI LitePSM x UniV3 1 bp | 1 | REDEEM_VIA_PSM only | DAI, fixed 10,000 | `buyGem(gemAmt 10,000 USDC)` at tout 0, then UniV3 USDC->DAI |
| USDC/USDT0 Curve x UniV3 1 bp | 42161 | both | USDC, FROM_PLAN | Curve `exchange(0,1)` / UniV3 fee 100 |

The LitePSM route borrows DAI (not USDC as the scanner models it) because `buyGem` takes a fixed `gemAmt` and has no
live-amount patch: borrowing DAI makes every amount exact (`gemAmt x to18ConversionFactor x (1 + tout)` = the loan). The
flash sizer skips fixed routes (`NOT_SIZED`). The PSM mint direction (`sellGem`) has no route; the pools file keeps
`mintCapRemainingUsdMicro: "0"`.

New addresses (each verified on chain at the pinned block; rows in `depeg_routes.provenance.json`): Uniswap SwapRouter02
(`factory()` = the verified UniswapV3Factory, `WETH9()` = the canonical wrapped native), Morpho Blue (`DOMAIN_SEPARATOR()`
= the EIP-712 domain of the chain id and the address), Balancer V2 Vault (`WETH()`, `getProtocolFeesCollector()` = the
balancer-deployments value) and the Uniswap V4 PoolManager (code, `owner()`; listed in the Uniswap v4 deployments page).
Per pool: `token0()` / `token1()`, `fee()`, `factory.getPool(token0, token1, fee)` = the scanned pool (so SwapRouter02's
`(tokenIn, tokenOut, fee)` resolves to it), Curve `coins(i)` and both `get_dy` directions plus the `exchange(int128,
int128,uint256,uint256)` selector in the bytecode, LitePSM `gem()` / `dai()` / `pocket()` / `tin()` / `tout()` /
`to18ConversionFactor()`. `tests/node/w69_depeg_routes_generator_crosscheck.test.mjs` shows
`scripts/generate_bot_routes.mjs` (unchanged) drafts the same Curve x UniV3 steps.

`STABLE_DEPEG_TOKEN_ALLOWLIST_FILE` / `STABLE_DEPEG_EXECUTION_ROUTES_FILE` follow the `KEEPER_PEGKEEPER_POOLS_FILE` rules:
`main()` inlines them into the `*_JSON` variables before anything reads the env; a file plus a non-blank `*_JSON`, a
symlink, a non-regular or over-256 KiB file, invalid JSON or a table the loader refuses exits 2 before any I/O.

Arming still needs the owner's yes, `STABLE_DEPEG_LIVE_ARMED=1` and this bot's own deployed V3 executor
(`STABLE_DEPEG_EXECUTOR_V3_ADDRESS_<id>`; none exists) whose `allowedTargets` include the Curve pools, SwapRouter02 and
the LitePSM. All existing gates are unchanged.

## Regenerate

```
node stablecoin_depeg_bot/targets/generate_depeg_targets.mjs [--rpc-1 URL] [--rpc-8453 URL] [--rpc-42161 URL] [--min-tvl-usd 50000]
node keepers_evm/targets/generate_pegkeeper_targets.mjs [--rpc-1 URL] [--action-delay 0xPegKeeper=seconds,...]
node stablecoin_depeg_bot/targets/generate_depeg_routes.mjs [--rpc-1 URL] [--rpc-42161 URL]
```

Both are read-only: `eth_chainId`, `eth_blockNumber`, `eth_getBlockByNumber`, `eth_getCode` and `eth_call` through the
depeg bot's `rpc_safety.makeRpc`, whose method allowlist refuses anything else before any I/O. They never read a key,
sign or send. All reads for one chain are pinned to one block (head minus 5). Off-chain sources are untrusted hints, and
a value is written only after an on-chain read agrees with it. Requests carry a generic User-Agent. The defaults are
public, key-free RPCs. Regenerating moves the block numbers and TVL figures and may add or drop pools: review the diff.

## How each address is verified

- **Stablecoin tokens.** Each token is pinned by address in `TOKEN_ANCHORS`, limited to the scanner's own
  `SUPPORTED_CHAINS[...].stablecoins`. The address must appear in the Uniswap default token list and/or the CoinGecko
  per-chain token list with that symbol, and on chain: code, `symbol()`, `decimals()`.
- **Curve pools.** The Curve API (`api.curve.finance`) is used for discovery only. On chain: `coins(0)` and `coins(1)`
  equal two anchors, there is no `coins(2)`, `gamma()` reverts (not a crypto pool), and `get_balances()`,
  `A_precise()`, `fee()`, `stored_rates()` and `offpeg_fee_multiplier()` are read. On-chain TVL (balances at $1) must be
  at least 50,000 USD.
- **Uniswap V3 pools.** `UniswapV3Factory.getPool(token0, token1, fee)` for fees 100 and 500. The factory address is
  checked against `Uniswap/sdk-core src/addresses.ts` and must have code. The pool must have code, a matching
  `factory()`, `token0()`, `token1()` and `fee()`, `liquidity() > 0`, a readable `slot0()`, and TVL of at least 50,000
  USD. The highest-TVL tier is kept.
- **Sky LitePSM (chain 1).** On-chain ChainLog `0xdA0A…740F`, checked with `getAddress("CHANGELOG") == self` and
  against `chainlog.sky.money`. `MCD_LITE_PSM_USDC_A` and `WRAPPER_USDS_LITE_PSM_USDC_A` are read from it. Each must
  have `gem()` == USDC, `dai()` / `usds()` == the anchor, and `pocket()` == the chainlog `MCD_LITE_PSM_USDC_A_POCKET`,
  with `tin()` and `tout()` readable.
- **crvUSD PegKeepers (chain 1).** Fully on chain, starting from the crvUSD anchor: `crvUSD.minter()` gives the
  ControllerFactory, which must satisfy `stablecoin() == crvUSD`. From it: `controllers(i)` ->
  `monetary_policy()` -> `peg_keepers(i)`, read until the zero address. Each PegKeeper is checked with the keeper's own
  reads (`estimate_caller_profit()`, `last_change()`, `action_delay()`, `debt()`; selectors asserted equal to
  `PEG_KEEPER_SELECTORS`) plus `pool()`, `regulator()` and `caller_share()`. Its pool must hold crvUSD and be an
  18-decimal LP token.

Live evidence (2026-12-07):
- The bot's own `scanStableDepegs` hydrated all 5 depeg specs from public RPCs: status `OK`, 0 errors.
- `depeg_runner.mjs --once` (disarmed): `status=OK evaluated=5`.
- `keeper_runner.mjs --once` (disarmed) with `KEEPER_PEGKEEPER_POOLS_FILE`: `curve_pegkeeper_v2` `status=ok scanned=2`.

## Left out (and why)

- **Base (8453), depeg.** No Curve stableswap pool of anchored stables (USDC / USDbC / crvUSD) is anywhere near the TVL
  floor; the largest is about $213. Spark PSM3 on Base and Arbitrum is a `swapExactIn` pool with no `tin` / `tout` /
  `pocket`, so it does not fit the `PSM_DEX_ARB` reader.
- **Uniswap V4 pools.** The scanner's CLMM reader calls `slot0()` / `liquidity()` on a pool contract. A V4 pool lives
  inside the PoolManager singleton and has no such contract.
- **Ethereum crvUSD/USDC `0x4dec…` and crvUSD/USDT `0x390f…` Curve pools.** These pre-NG factory pools have no
  `get_balances()`, which the bot's Curve reader requires.
- **Curve pools with no Uniswap V3 pool of the same pair at or above the floor.** USDT/USDe, GHO/crvUSD, USDe/DAI,
  USDe/crvUSD, GHO/USDe, and Arbitrum crvUSD/USDT0 and crvUSD/USDC. Each is listed in the provenance `excluded` with
  the tiers tried.
- **USDS LitePSM wrapper.** Its Uniswap V3 1 bp USDS/USDC leg has zero in-range liquidity.
- **crvUSD PegKeepers `0x9201…` (USDC pool), `0xfb72…` (USDT pool) and `0x3fa2…` (PYUSD pool).** They are verified on
  chain, but they have no `action_delay()` getter. The keeper skips them (`ACTION_DELAY_UNREADABLE`) unless the row
  carries an owner-set `actionDelayS`. Rather than guess a delay, the generator leaves them out. Confirm the
  `ACTION_DELAY` constant from verified source, then regenerate with `--action-delay <PegKeeper>=<seconds>`.

## Owner asks (defaults are conservative)

1. **Trade vs watch.**
   - Depeg specs now have owner-approved routes (`depeg_routes.json`, section above); they still execute only once armed
     with this bot's own executor.
   - PegKeeper rows have no watch flag: armed, every row is an allowed `update()` target. Remove a row to stop acting on
     it.
2. **Size caps.** No spec sets `minFlashUsdMicro` / `maxFlashUsdMicro`, so the scanner defaults apply
   (10k-2M / 5k-2M USD, capped by depth). `KEEPER_PEG_MIN_PROFIT_USD` and the gas breakers are unchanged.
3. **Tokens allowed.** Owner-approved: `token_allowlist.json` (all 7 proposed tokens) is the active allowlist through
   `STABLE_DEPEG_TOKEN_ALLOWLIST_FILE`.
4. **PSM mint direction.** It is off: `mintCapRemainingUsdMicro: "0"`.
5. **TVL floor.** 50,000 USD per leg. Lower it with `--min-tvl-usd` to watch thinner pools.
6. **PegKeeper reward valuation.** `rewardTokenPriceUsd: "1"` slightly undervalues LP tokens with a virtual price
   above 1.

## Plan for items 3 (Sky) and 4 (Morpho): next PRs

**3. Sky / Maker (`KEEPER_SKY_*`).**
- Generate `keepers_evm/targets/sky_targets.json` from the same on-chain ChainLog: `MCD_DOG`, `MCD_VAT`, `MCD_SPOT`,
  and every `MCD_CLIP_<ILK>`. Verify each clipper with `Dog.ilks(ilk).clip == clipper`, `Clipper.ilk() == ilk`,
  `Clipper.dog() == Dog` and `Clipper.vat() == Vat`, plus code at the pinned block.
- The Dog, Vat and Spotter addresses map 1:1 onto `KEEPER_SKY_{DOG,VAT,SPOTTER}_ADDRESS` (env.example values plus
  provenance).
- Clippers need a design decision first. Discovery (`skyConfiguredClippers`) deliberately lists only the clippers the
  signer may call `redo` on (`KEEPER_ALLOWED_CALLS_JSON` redo rows plus `KEEPER_SKY_AUCTIONS_JSON`, #632 parity). A
  clipper file would therefore widen the signer's call policy, which is the owner's call. The proposal: a
  `KEEPER_SKY_CLIPPERS_FILE` read by both discovery and the policy (like the PegKeeper file), or a generated
  `KEEPER_ALLOWED_CALLS_JSON` redo-row proposal the owner pastes.
- `KEEPER_SKY_VAULTS_JSON` (urns) and `KEEPER_SKY_AUCTIONS_JSON` (live auction ids) are live state, not static targets.
  They should come from discovery (`Clipper.list()` is already read per cycle), not from a committed file.

**4. Morpho Blue (`MORPHO_BLUE`, `MORPHO_TARGETS_FILE`).**
- `MORPHO_BLUE` per chain: `0xBBBB…FFCb` on Ethereum and Base, to be verified on chain (code, `idToMarketParams` of a
  known market, `owner()`), and the Arbitrum deployment by the same checks.
- The current loader cannot take a markets-only file. `parseTargets` requires a non-empty `targets[]` where every row
  carries a `borrower`, a `preLiquidation` and `loanPriceUsd`. So item 4 needs a small loader change first: accept
  market rows (`marketId`, `preLiquidation`, oracle) whose borrowers come from the bot's own indexer
  (`HIDDEN_EDGES_MORPHO_INDEX_*`).
- After that, generate the market rows from on-chain PreLiquidationFactory `CreatePreLiquidation` logs (`eth_getLogs`,
  read-only). Verify each with `Morpho.idToMarketParams(id)` and `market(id)`, `PreLiquidation.MARKET_ID()` and its
  params, oracle code, and a readable `oracle.price()`.
- Euler account discovery (`EULER_OWNERS`) is out of scope here.

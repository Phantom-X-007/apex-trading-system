# Bot route generator (`scripts/generate_bot_routes.mjs`)

Four EVM bots execute an armed plan only when the owner has written an execution route for that opportunity. This
Lane A script drafts those routes from what the bots already produce, checks every draft with the bot's own route code,
and writes a review folder. **It never writes a `.env*` file and never changes bot config.** The owner reviews the
table and pastes the JSON. It never signs, sends, arms or calls an RPC. The bot modules it imports (read-only) do no
file, env or network I/O at import time.

```powershell
node scripts/generate_bot_routes.mjs --bot stablecoin_depeg_bot --bot-config <pools.json> --owner-book <book.json>
node scripts/generate_bot_routes.mjs --all --owner-book <book.json>          # reads state/paper/<bot>/events.jsonl
node --test scripts/generate_bot_routes.test.mjs
```

Options: `--candidates FILE` (with `--bot`; default `<state-root>/<bot>/events.jsonl`), `--state-root DIR` (default
`state/paper`), `--bot-config FILE` (with `--bot`), `--owner-book FILE`, `--out DIR` (default `state/route_review`,
created if missing), `--force` (needed to overwrite existing review files). Exit code 2 means a refused argument or
input. The script will not open any `.env*`, `*.key`, `*.pem` or secret-named file, or anything under `state/mainnet/`.

## Per bot

| bot | variable (key) | validated with (in-process, offline) | filled from data | needs the owner |
| --- | --- | --- | --- | --- |
| `stablecoin_depeg_bot` | `STABLE_DEPEG_EXECUTION_ROUTES_JSON` (opportunityId) | `loadDepegRoutes`, `assertDepegRouteTokens` (owner allowlist), `buildDepegLivePlans` | chain, `FLASH_STEPS`, flash `FROM_PLAN` + `flashUsdMicroToRaw` (10^(decimals-6)), Curve legs (pool, i/j from the pools file), LitePSM `psmSellGem`, CLMM leg fee, `$EXECUTOR` recipients | token addresses not in the pools file, flash provider, SwapRouter02, `minProfit`, `profitTokenPriceUsd`; `REDEEM_VIA_PSM` (`psmBuyGem` takes fixed amounts); non-LitePSM PSMs (GHO GSM, Felix, BOLD); a scan that assumed the UniV4 singleton flash needs `defaultFlashKind` |
| `oracle_rebase_bot` | `ORACLE_REBASE_EXECUTION_ROUTES_JSON` (opportunityId) | `loadOracleRebaseRoutes`, KEEPERS-B-7 `lintOracleRebaseV3Route`, `buildOracleRebaseLivePlans` | `LST_REBASE_ARB_PLAN` on an ERC-4626 vault (`rateMethod` `convertToAssets`) with a UniV3 pool: flash, `erc4626Redeem` / `erc4626Deposit`, CLMM leg (fee = `dexSwapFeeBps` x 100), `flashUsdMicroToRaw` = floor(10^decimals / owner price) | asset address, router, flash provider, `minProfit`, price; non-ERC-4626 vaults (wstETH, rETH...), V2 pools; all Pendle and oracle-lag plans (Pendle legs need `raw` calldata, which the lint refuses) |
| `evm_hidden_edges_bot` | `HIDDEN_EDGES_MORPHO_ROUTES_JSON` (marketId) | `loadHiddenEdgesRoutes`, `buildMorphoPreLiqPlans` on the READY plan itself | chain, collateral -> loan unwind step, `$EXECUTOR` recipient | market `loanToken` / `collateralToken` / unwind fee (`morphoMarkets`), router, `minProfit`, decimals, price |
| `evm_hidden_edges_bot` | `HIDDEN_EDGES_EULER_ROUTES_JSON` (liability vault) | `loadHiddenEdgesRoutes`, the live signer's own Euler route parse (`buildEvmCallPolicy`), `buildEulerUnwindItems` | chain, `collaterals` (union of every plan's `Vault.liquidate` legs on that vault), final `verifyDebtMax($LIABILITY_VAULT, $LIQUIDATOR, 0)` | SwapVerifier address and the unwind items (`eulerUnwinds`): the swap from collateral to the liability asset is owner-chosen |
| `univ4_fluid_bot` | `UNIV4_FLUID_EXECUTION_ROUTES_JSON` (opportunityId) | `loadUniv4FluidRoutes`, `buildUniv4FluidLivePlans` | a candidate that carries its own `execution` block is validated and copied; otherwise a skeleton: chain, path (`UNIV4_UNLOCK` / `FLASH_STEPS`), PoolManager, profit token | steps: the opportunity feeds name tokens by symbol and pools by label, and V4 swap / take / settle steps need PoolKeys and fixed amounts the feeds do not carry. Discovery routes (`FROM_SOURCE`, `FROM_LEG_i`) are out of scope |

Every route field records its source in the review: `candidate`, `bot-config`, `bot-constant` (for example the
bots' `CHAIN_IDS_BY_NAME`), `owner-book` or `derived`. A field with no source is left out, and the route is
`needs_owner`. It is shown as a draft in the review but never written to the paste file. A route the bot's code refuses
is `rejected` with the bot's own reason. Validation passes the builders a placeholder executor that is never written
to any output; gate acceptance (redemption gate, latency gate, hook gate) is a runtime decision and is not simulated.

## Inputs

- **Candidates:** the bot's dry-run `events.jsonl` (each `ALERT` line's `plan`; other event types are ignored), a JSON
  array of plans, `{ "plans": [...] }`, or for `univ4_fluid_bot` the opportunity feed
  (`{ "univ4Opportunities": [...], "fluidDexSpreads": [...], "fluidVaultLiquidations": [...] }`). The last line per
  opportunityId wins. Two Euler plans on one liability vault merge into one route.
- **Bot config (`--bot-config`):** the same JSON array the bot reads: `STABLE_DEPEG_POOLS_FILE`
  (`README_STABLE_DEPEG.md`, "Pools file") or `REBASE_ARB_VAULTS_FILE`. Rows join candidates by `opportunityId`.
- **Owner book (`--owner-book`, optional, non-secret):** addresses and floors the owner chooses. Nothing here is
  guessed by the script.

```json
{
  "chains": {
    "1": {
      "tokens": { "USDC": { "address": "0x...", "decimals": 6, "priceUsd": "1" } },
      "flashProviders": { "MORPHO": "0x...", "BALANCER": "0x..." },
      "defaultFlashKind": "MORPHO",
      "uniV3Router": "0x... (SwapRouter02)",
      "univ4PoolManager": "0x...",
      "eulerSwapVerifier": "0x...",
      "minProfit": { "0x<profit token>": "<raw units, decimal string>" }
    }
  },
  "depegTokenAllowlist": { "1": ["0x..."] },
  "morphoMarkets": { "0x<marketId>": { "loanToken": "0x...", "collateralToken": "0x...", "unwindFee": "500" } },
  "eulerChainId": 1,
  "eulerUnwinds": { "0x<liability vault>": [ { "kind": "raw", "targetContract": "0x<swapper>", "data": "0x..." } ] }
}
```

`depegTokenAllowlist` must match what you set as `STABLE_DEPEG_TOKEN_ALLOWLIST_JSON`. Without it the depeg bot binds no
route (`TOKEN_ALLOWLIST_REQUIRED`), and the review reports that.

## Outputs (`state/route_review/` by default; git-ignored)

- `<bot>.<VARIABLE>.json`: one line, the paste-ready value (keys sorted, addresses lower-case, amounts as decimal
  strings, no floats). It is written only when at least one route is `ready`. Merge it with the routes you already have.
- `<bot>.review.md`: the table (opportunity id, route key, chain, status, contracts touched, tokens, `needs_owner` /
  reason), the per-field sources, notes (for example "confirm SwapRouter02 resolves to the scanned pool"), drafts of
  every route that is not ready, and skipped candidates. The input files are identified by their SHA-256.
- `<bot>.review.json`: the same, machine-readable.

Output is deterministic: the same inputs give byte-identical files.

## Open PRs that change these seams (re-check after they merge)

- **#733** (`univ4_fluid_bot`): `buildUniv4FluidLivePlans` gains per-chain hook allow-lists
  (`UNIV4_FLUID_HOOK_ALLOWLIST_<chainId>`), route-to-gate PoolKey matching and an L2 refusal
  (`L2_L1_DATA_FEE_UNACCOUNTED` outside chains 1 / 999 / 43114 / 11155111). After it merges, validating a univ4 route
  also needs the gate entries and the allow-list, and routes on L2s will be reported as rejected.
- **#738** (`evm_hidden_edges_bot`): `buildMorphoPreLiqPlans` takes the scan `chainId`. The script already passes it.
- **#731** (`keepers_evm`): no change to `parseRouteTable`, `bindV3Route` or the step builders was seen in its diff.

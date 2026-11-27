# Wave 17-B Sui PTB keeper

Run from the repository root with Node 22. The keeper uses existing Move packages through a programmable transaction block (PTB). There is no contract deployment or package installation.

~~~shell
node --test sui_mev_bot/test/unit/sui_ptb.test.mjs
node sui_mev_bot/sui_keeper.mjs --once
node sui_mev_bot/sui_keeper.mjs --poll-ms 1000
~~~

Set process environment variables using [env.example](env.example) as a template. The default public RPC is Sui mainnet. For a different network, set both the RPC endpoints and the expected chain identifier. Use HTTPS endpoints you trust. The keeper checks each endpoint's chain identifier before sending reads or simulations to it.

With no candidate feed, a healthy dry run reports `NO_CANDIDATES`. To simulate routes, set the public operator and treasury addresses and `SUI_MEV_CANDIDATES_FILE`. The operator needs at least `1000000000` MIST on the configured chain by default. The standalone CLI consumes configured routes and snapshots from this feed. The route publisher supplies deployed package IDs, pool references, ABI arguments, targets and quotes. Refresh the JSON atomically at the configured checkpoint cadence, or inject a programmatic candidate source that receives the verified RPC, checkpoint number and checkpoint time.

## Feed format

The feed is an array of at most 100 entries. Each entry carries a route kind (`lst` or `lending`), `checkpoint` (decimal string), `oracleMs` (UTC epoch milliseconds), and `plan`. For non-SUI repayment assets, provide `valuation.numerator` and `valuation.denominator` as positive decimal strings expressing MIST per smallest unit of the asset. Use a conservative oracle valuation. `oracleMs` must be fresh for every route.

- Every plan provides `flash` (`packageId`, mutable `pool` with `objectId` and `initialSharedVersion`, `baseType`, `quoteType`, `side` and `amount`) and `minProfitUnits`. Specify smallest-unit amounts as decimal strings. The keeper supplies the configured treasury.
- LST plans provide `protocol` (`spring_sui`, `haedal`, `alphafi` or `volo`), `dex` (`cetus`, `deepbook_v3`, `turbos`, `aftermath`, `bluefin` or `momentum`), `direction` (`discount` or `premium`), `conversion` and `swap`. The discount route buys the LST and unstakes it. The premium route mints the LST and sells it. Both repay in SUI.
- Lending plans provide `protocol` (`current`, `suilend`, `navi`, `fluid_sui` or `bucket_v2`), `liquidation` and one to three `unwind` legs. For a Bucket PSM route, set `action` to `psm` and provide the PSM calls as the first leg.
- Each leg specifies its `inputType`, `outputType` and ordered `calls`. Each call contains `target` (`package::module::function`), `typeArgs` and `args` in ABI order. Use `"$coin"` for the leg's input coin, or `{"call":0,"index":1}` for a prior call's nested result within the leg. Omit `index` for a single return value. Supply other arguments as `shared` or `owned` object inputs, or `pure` inputs of type `u64`, `address`, `bool` or `bcs` (hex bytes). Set the leg's `output` to select a specific result. It defaults to the last call's single return value. Consume any additional non-droppable outputs in the leg.

The composer splits the exact principal for DeepBook repayment and passes the matching receipt to the same pool and flash-loan side. A separate split and merge enforces the configured profit floor in the PTB. Dev-inspect then reads the remaining coin's value before the treasury transfer. A profitable report includes that value in MIST, the exact gas cost after storage rebate, and the projected direct and Shio net values. Failed simulations consume zero revert-gas allowance. [DeepBook flash-loan ABI](https://www.docs.sui.io/onchain-finance/deepbook/deepbookv3/contract-information/flash-loans)

## HALT and recovery

The default state directory is `state/paper/sui_mev_bot/`. The keeper atomically writes `keeper_status.json` and rotates `sui_events.jsonl` to `.1` at 1 MiB. `HALT` blocks new simulations and external handoffs. Use the actual configured state directory when creating it.

~~~powershell
New-Item -ItemType Directory -Force state/paper/sui_mev_bot | Out-Null
New-Item -ItemType File -Force state/paper/sui_mev_bot/HALT | Out-Null
~~~

Confirmed external reverts accumulate in `breaker_state.json`. The breaker latches at the configured gas limit, even when writing `HALT` fails. Stop the keeper and reconcile external execution before resetting a latched breaker. Remove the operator-created `HALT` only after reviewing the cause. If `submission_pending` exists, reconcile the transaction in the external signer using the recorded PTB fingerprint before clearing the marker.

## Shio and external execution

`SUI_MEV_SHIO_BID_BPS` sizes a hypothetical bid from the gross edge, rounded down and capped to retain the minimum net profit. Direct net uses the simulated computation and storage costs less the storage rebate. Shio net subtracts the hypothetical bid. A real SIP-19 bid requires its own transaction with Shio's payment call, matching opportunity gas price and bundle simulation. [Shio submission requirements](https://docs.getshio.com/searcher-guides/submit-bid)

The CLI is disarmed and has no signer. An authorized external integration must verify the treasury and exact PTB bytes using the injected `verifyTreasury` callback. The injected `signer` receives a frozen request containing the same bytes, chain, sender, treasury, gas price, gas budget and expiry. It must validate the complete transaction and treasury balance delta, respect the expiry, submit at most once, and return a finalized `{ status: "success" }` or `{ status: "failure", gasUsed }`. A missing result, timeout or ambiguous outcome requires reconciliation. The repository's separate owner approval and soak requirements apply before any live use.

# Sui PTB MEV Keeper — GraphQL / gRPC-Ready Transport, Live Ed25519 Signer (Lane B, Disarmed by Default)

Run from the repository root with Node 22 (zero external npm dependencies — Node 22 built-ins only). The keeper uses existing Move packages through a programmable transaction block (PTB) with no contract deployment or npm installation.

**Deploying this folder on its own:** `sui_keeper.mjs` imports 2 files from sibling folders, so copy them next to `sui_mev_bot/` at the same relative paths: `deploy/multichain_route_cache_engine.mjs` and `keepers_evm/soak_metrics.mjs` (both dependency-free). Without them the keeper stops at start-up with `ERR_MODULE_NOT_FOUND`. State defaults to `../state/paper/` beside the folder (`SUI_MEV_STATE_DIR`, `SUI_MEV_SIGNER_LOCK_DIR` and `--state-dir` move it). Rehearse disarmed first: `node sui_keeper.mjs --once` prints one JSON report and exits `0` (`SCAN_COMPLETE` / `NO_CANDIDATES` / `HALT`), `1` on a failed scan, `2` on a refused configuration.

~~~shell
node --test "sui_mev_bot/test/unit/*.test.mjs"
node sui_mev_bot/sui_keeper.mjs --once
node sui_mev_bot/sui_keeper.mjs --poll-ms 250
node sui_mev_bot/sui_keeper.mjs --stream --poll-ms 250
~~~

## Posture (Lane B since Wave 58 PR-B6; live signer since PR-B7)

- `SUI_MEV_LIVE_ARMED=0` (or unset) is the default: full scan + simulation + paper telemetry, zero key loads, zero signing, zero broadcast. `LIVE_BROADCAST_CAPABLE` (the static module posture in `ptb_signer_seam.mjs`) stays `false`.
- The CLI runs `enforceLiveArmingPreflight` **before any disk or network I/O**. Any value other than `0` / `1` exits `2`. `1` exits `2` unless every static gate holds: exactly one key source (`APEX_SUI_PRIVATE_KEY` or `APEX_SUI_PRIVATE_KEY_FILE`), `SUI_MEV_OPERATOR` + a distinct `SUI_MEV_TREASURY`, HTTPS-only RPC / GraphQL URLs (no plaintext, not even loopback), a GraphQL execution endpoint (or `APEX_SUI_ALLOW_LEGACY_JSONRPC=1`), a candidate source and a package allowlist.
- Armed start-up then loads the key, requires its address to equal `SUI_MEV_OPERATOR`, and takes the exclusive signer lock `state/paper/.signer_lock_sui_<operator>.lock` (atomic hard link; a dead holder is reaped under `<lock>.reap`; released on stop, `SIGINT` / `SIGTERM`, process exit and any start-up failure).
- `APEX_SUI_GRPC_URL` is reserved: no gRPC client ships here. With it set, checkpoints still arrive by GraphQL polling and the labels say so (`transport: "graphql"` in `keeper_status.json`; `grpcStreamClient: "NOT_BUNDLED_POLLING_ONLY"` in the transport's `getTelemetry()`).
- A live signer is `broadcastCapable` only while armed + lock held + zero `state/paper/GLOBAL_HALT`, `state/paper/sui_mev_bot/HALT` and `<stateDir>/HALT` (fail-closed probes: any error other than `ENOENT` halts) + fresh SUI gas above the floor; every transaction must also pass an exact dry run of the bytes it signs.

## Exact Sui crypto & BCS (`sui_ed25519_signer.mjs`, `sui_bcs_ptb.mjs`)

- Pure-JS RFC 7693 BLAKE2b (BigInt). Sui uses BLAKE2b-256, which is not truncated BLAKE2b-512.
- Keys: Sui Bech32 `suiprivkey1...` (33-byte payload, Ed25519 flag `0x00`), 32-byte hex, or 32 / 33-byte base64. The seed lives only inside a `node:crypto` `KeyObject` closure; errors, JSON and `inspect` never show it.
- Address `0x || blake2b256(0x00 || pubkey)`; signature `base64(0x00 || sig64 || pubkey32)` over `blake2b256([0,0,0] || TransactionData)`; pre-send digest `base58(blake2b256("TransactionData::" || TransactionData))`.
- `TransactionData::V1` BCS (Pure / ImmOrOwned / Shared / Receiving inputs; MoveCall with generic TypeTags, TransferObjects, SplitCoins, MergeCoins, MakeMoveVec; GasData; `None` / `Epoch` expiration) with a strict decoder (no Publish / Upgrade, canonical ULEB128, no trailing bytes). Verified on 2026-12-03 against Sui mainnet GraphQL: `simulateTransaction` accepted the serializer's bytes and returned an `effects.digest` equal to the local pre-send digest, and `verifySignature(intentScope: TRANSACTION_DATA)` accepted the signer's signature.

## Live submission (`ptb_signer_seam.mjs`, `sui_rpc.mjs`)

lease a disjoint gas coin (`SuiGasCoinPoolN16`, real chain refs) → frozen request → PTB safety policy (every transfer goes to the treasury, the gas coin is never an argument, MoveCalls only into allowlisted packages, framework calls only from `FRAMEWORK_CALL_ALLOWLIST`) → `prepare`: TransactionData, pre-send digest, exact GraphQL `simulateTransaction(checksEnabled: true, doGasSelection: false)` (success, digest parity, gas within budget, profit ≥ floor, and the dry run's `balanceChanges`: the treasury gains at least the floor in the profit asset and the operator loses nothing but gas. This check cannot be skipped: a transport reply with a missing, truncated or malformed list is `LIVE_SIMULATION_UNAVAILABLE`, and a simulation that reaches the signer with no list, a non-list or an empty list is `LIVE_SIMULATION_BALANCE_CHANGES_MISSING` / `_INVALID` / `_EMPTY`; nothing is signed) → freshness + HALT re-check → **durable pre-send journal** `submission_pending` (fsync'd temp file published by an exclusive hard link + directory fsync, keyed by the pre-send `txDigest`) → sign → broadcast → settle from effects.

- Broadcast: GraphQL `executeTransaction(transactionDataBcs, signatures)` (the live schema; the retired beta `executeTransactionBlock` does not exist) in a single attempt with no failover. JSON-RPC `sui_executeTransactionBlock` is used only with `APEX_SUI_ALLOW_LEGACY_JSONRPC=1`.
- Exact dry run: GraphQL endpoints are asked first on every call and a JSON-RPC fullnode only when they fail. A GraphQL endpoint whose dry run fails or times out is asked after the ones that answer, so a hanging endpoint costs its timeout once, not on every dry run; after 30 s it is sent the same read in the background and takes its place back when it answers. JSON-RPC is never preferred. `sui_dryRunTransactionBlock` returns the whole `balanceChanges` list (parsed by the same rules, refused when absent) but no command return values, so on that reply the keeper's profit-checked routes end in `SIMULATION_RESULTS_MISSING`: a JSON-RPC-only deployment does not trade.
- Gas-coin pool ids: every coin and object id is stored, leased, refilled, released and compared as `0x` + 64 lower-case hex, so another case or a short form is the same object. One coin listed twice under any spelling is refused at construction and at load (`DUPLICATE_COIN_ID`). The `0X` prefix, the bare 64-hex spelling and any other `0x` string that is not `0x` + 1..64 hex are refused (`INVALID_OBJECT_ID`; a reservation returns `SUI_OBJECT_ID_SPELLING_REFUSED`). Non-hex fixture labels exist only in a pool built with `offlineFixture: true` (the keeper builds one only when no `SUI_MEV_OPERATOR` is set, and it cannot sign); a pool loaded from chain or given real coins refuses them, including in the `ownedObjects` / `sharedObjects` of a `SUI_MEV_CANDIDATES_FILE` entry. The JSON-RPC `suix_getCoins` page is validated row by row like the GraphQL one. A candidate whose object list is malformed (for example version `0`) is skipped with `SUI_CANDIDATE_OBJECTS_MALFORMED`; dry-run leases are released on every exit path of a scan.
- Preflight refuses a configured `APEX_SUI_SHIO_ENDPOINT` with `SHIO_ENDPOINT_REMOVED`.
- The keeper can spend up to `SUI_MEV_GAS_BID_BPS` of simulated net on priority fees (default 2,000 bps), or clear an observed shared-object congestion floor (`SUI_MEV_CONGESTION_FLOOR_MIST`, default 0). It keeps the price at or above the epoch's reference gas price and at or below `SUI_MEV_GAS_PRICE_MAX_MULTIPLE` (default 10, maximum 20). The premium must fit the gas budget and preserve the minimum net profit before storage rebates. The on-chain floor covers the full budget, and exact simulation checks the chosen price, gross charged gas, and the returned profit before signing. A simulation transport that omits command results cannot satisfy the profit check.
- Ambiguous outcomes keep the journal and gas lease until the digest lookup resolves or the 120 s reconciliation grace elapses. At expiry of the grace period the keeper records the unresolved submission in `breaker_state.json` and durably persists the gas coin quarantine in its own `coin_quarantines.json` ledger (atomic temp → fsync → rename `0600`; any legacy quarantines in `breaker_state.json` are migrated on first load), then clears the pre-send journal. Three consecutive unresolved submissions latch `HALT`. Use `resetBreakerTripState()` (or reset `breaker_state.json` + `HALT`) during recovery without touching active epoch coin quarantines in `coin_quarantines.json`. Quarantined coins are resynced directly by exact object ID (`multiGetObjects` / `sui_multiGetObjects`, dust-griefing proof), stay unavailable until a fresh checkpoint is past their signed expiration epoch, and charge the journaled gas budget once on a version increase unless digest lookup confirms success.
- Gas telemetry: `keeper_status.json` carries the exact MIST string `gas_balance_base_units` + `gasObservedAtMs` (alongside `nativeBalanceBase`) only while the reading is ≤ 30 s old (`SUI_MEV_BALANCE_CACHE_TTL_MS` is capped ≤ 25 s, and operator balance is also refreshed during `SUBMISSION_RECONCILIATION_REQUIRED` ticks), so an armed fleet supervisor never false-halts mid-reconciliation and still sees `MISSING_TELEMETRY_FAIL_CLOSED` on genuine telemetry loss.
- Scan simulations wrap the dev-inspect TransactionKind into TransactionData with 1 real chain gas coin ref when loaded (so `doGasSelection: true` is a no-op and never smashes operator coins into phantom `storageRebate`; empty-payment scans clamp `storageRebate ≤ storageCost` and fall back to `checksEnabled: false, doGasSelection: false` only in disarmed paper mode). GraphQL `chainIdentifier` accepts either the 8-hex prefix or the live 32-byte Base58 mainnet genesis digest (`4btiuiMPvEENsttpZC7CZ53DruC3MAgfznDbASZ7DR6S`). Owned SUI gas coins come from `Address.objects(filter: { type: Coin<SUI> })`, because the live schema has no `Address.coins`.

## Live candidate producer (`sui_live_candidate_producer.mjs`)

`SUI_MEV_REGISTRY_FILE` (JSON `{ "schema": "apex.sui_mev_bot.route_registry.v1", "routes": [...] }`) declares atomic routes:

- **LST arbitrage** (`kind: "lst"`): a DeepBook V3 flash borrow, a swap on Cetus / Turbos / Aftermath / Bluefin / Momentum / DeepBook, and an LST mint / redeem (haSUI `haedal`, afSUI `aftermath`, vSUI `volo`, sSUI `spring_sui`, stSUI `alphafi`).
- **Liquidations** (`kind: "lending"`): Suilend / NAVI / Scallop / ... followed by 1–3 unwind swaps.

Each route then repays the loan, enforces the minimum-profit floor on chain, and sweeps the profit to the treasury.

Per tick, the referenced objects are read through `multiGetObjects`. Shared objects take their `initialSharedVersion` from chain and are cached; owned objects must belong to the operator. The producer checks declared types and that the flash pool is `pool::Pool<Base, Quote>`. Optional exact-BigInt gates compare on-chain fields (for example LST redemption rate vs a CLMM `sqrt_price²`, or obligation borrow value vs the unhealthy threshold). The producer emits one candidate per borrow size; the keeper simulates each, keeps net profit > gas + floor and, when armed, hands the winner to the live signer.

## Feed Format, HALT & Recovery

- Feed format (`SUI_MEV_CANDIDATES_FILE`, still supported next to the registry): JSON array of at most 100 `lst` or `lending` entries with `checkpoint`, `oracleMs`, `plan`, optional `valuation`, optional `deepbookPool`, and optional `ownedObjects` / `sharedObjects`.
- Default state directory: `state/paper/sui_mev_bot/` (`keeper_status.json`, rotated `sui_events.jsonl`, `breaker_state.json`, `coin_quarantines.json`, `HALT`, `submission_pending`).
- Create `HALT` inside the configured state directory (or `state/paper/GLOBAL_HALT` for the whole fleet) to immediately block all simulations, signing and handoffs:

~~~powershell
New-Item -ItemType Directory -Force state/paper/sui_mev_bot | Out-Null
New-Item -ItemType File -Force state/paper/sui_mev_bot/HALT | Out-Null
~~~

# Sky (Maker) keeper targets (W69, item 3)

`keepers_evm` reported `sky_bark_redo: idle_unconfigured / NO_SKY_TARGETS`: no Dog / Vat / Spotter address and no
clipper. This adds the on-chain-verified Sky addresses and a committed clipper file, following the #776 pattern
(generator, committed data, provenance for every address, strict loader, armed on-chain proof). Everything ships
**disarmed**.

## Files

| file | variable | loader | rows |
| --- | --- | --- | --- |
| `keepers_evm/targets/sky_clippers.json` | `KEEPER_SKY_CLIPPERS_FILE` (new; or paste into `KEEPER_SKY_CLIPPERS_JSON`, new) | `resolveKeeperTargetFiles` -> `parseSkyClippers` | 7 clippers (chain 1) |
| `keepers_evm/targets/sky_clippers.provenance.json` | - | - | 11 addresses, 36 exclusions |
| `keepers_evm/env.example` | `KEEPER_SKY_DOG_ADDRESS`, `KEEPER_SKY_VAT_ADDRESS`, `KEEPER_SKY_SPOTTER_ADDRESS` | `loadRunnerConfig` | ChainLog `MCD_DOG` / `MCD_VAT` / `MCD_SPOT` |

Rows: ETH-A, ETH-B, ETH-C, WBTC-A, WBTC-C, WSTETH-A, WSTETH-B (`{ ilk, clipper, chainlogKey }`). Regenerate (read-only):
`node keepers_evm/targets/generate_sky_targets.mjs [--rpc-1 URL] [--min-debt-dai 100000]`.

## How each address is verified (one pinned block, head - 5)

- **ChainLog** `0xdA0A…740F` (the root, pinned in code): `getAddress("CHANGELOG") == self`; `chainlog.sky.money` must agree
  on every address used (an untrusted cross-check, never the source).
- **Dog / Vat / Spotter**: `getAddress("MCD_DOG" | "MCD_VAT" | "MCD_SPOT")`, code, `Dog.vat() == Spotter.vat() == Vat`.
- **Clippers**: every ChainLog key `MCD_CLIP_<ILK>` (not `MCD_CLIP_CALC_*`) and `LOCKSTAKE_CLIP` from `ChainLog.list()`
  (43 keys). Kept only if: code; `Clipper.ilk()` is the key's ilk; `Dog.ilks(ilk).clip == clipper`; `dog()`, `vat()`,
  `spotter()` are the ChainLog's; the scanner's reads answer (`tip chip chost tail cusp list count`, selectors asserted
  equal to `SKY_SELECTORS`); `sales(0)` is the 6-word Sale the scanner decodes; `stopped() < 2`; `Dog.ilks(ilk).hole > 0`;
  ilk debt (`Art * rate`) >= 100,000 DAI. Ranked by debt, capped at 16 (discovery's `SKY_DISCOVERY_MAX_CLIPPERS`).
- Left out (36, each with its reason in the provenance): 34 ilks with zero debt, `USDC-B` and `LSEV2-SKY-A`
  (Lockstake) with `stopped() = 3`; none failed an identity check.

## What a row grants (call policy)

`buildEvmCallPolicy` (KEEPER prefix, `KEEPER_ENABLE_SKY != 0`) adds, per clipper row, exactly one rule:
`(chainId 1, clipper, Clipper.redo(uint256,address) = 0xd843416d) -> maxValueWei 0`. Only when chain 1 is armed; never on
8453 or any other chain; never `take`, never `bark`; no owner (value-bearing) row. The rest of the Sky policy is unchanged:
`Dog.bark` on `KEEPER_SKY_DOG_ADDRESS` (still granted on every armed chain, as before), `redo` on `KEEPER_SKY_AUCTIONS_JSON`
clippers, `take` on `KEEPER_SKY_TAKES_JSON` clippers with `who` on `KEEPER_SKY_TAKE_CALLEES`, the chain-1 Multicall3
poke+bark shape check. Every plan is still gated exactly as before: SIMULATED_READY, `KEEPER_SKY_MIN_PROFIT_USD`, gas caps,
the breaker, the realised-reward (vat.dai) check.

Discovery (`skyConfiguredClippers`) lists exactly the chain-1 redo clippers of the policy, so the rows are what it reads
`Clipper.list()` on, labelled with their ilk; the rows' ilks are added to the `Dog.ilks(ilk).clip` check (`KEEPER_SKY_ILKS`
adds more).

## Safety model (#776's, applied to these rows)

- **Strict rows** (`evm_live_signer.parseSkyClippers`, shared by scan config and policy): plain objects with exactly
  `ilk` (`[A-Z0-9-]`, 1..31 chars), `clipper` (non-zero, EIP-55 or one case), `chainlogKey` (`MCD_CLIP_<ILK, - as _>` or
  `LOCKSTAKE_CLIP`); no duplicate ilk or clipper; at most 16. Scan config: `CONFIG_INVALID` (exit 2 before I/O); policy:
  `CALL_POLICY_INVALID`.
- **File loader** (`resolveKeeperTargetFiles`, now table-driven for both target files): lstat; symlink, non-regular, over
  256 KiB or non-array refused; file + non-empty `KEEPER_SKY_CLIPPERS_JSON` refused (exit 2).
- **Chain 1 only** (above).
- **Armed-start proof** (`keeper_runner.verifySkyClippers`, in `openKeeperLive` before anything is signed): on every
  chain-1 signer read client, pinned to its head, from the pinned ChainLog: `CHANGELOG == self`; `MCD_DOG`, `MCD_VAT`,
  `MCD_SPOT` (a configured `KEEPER_SKY_*_ADDRESS` must equal them); per row `getAddress(chainlogKey) == clipper` and
  `Dog.ilks(ilk).clip == clipper` first (an unproven address is never called), then `Clipper.ilk() == ilk`,
  `Clipper.dog() == Dog`, `Clipper.vat() == Vat`. Anything else: `SKY_CLIPPER_NOT_VERIFIED`, the session closes, the
  runner exits 2. 3 sequential round trips per client, clients in parallel, once per armed start.

Tamper / injection repro (`keepers_evm/test/unit/w69_sky_clippers.test.mjs`, armed `main --once` on the in-memory chain):
a fake clipper in the file or the JSON, a fake clipper that answers `ilk()` / `dog()` / `vat()` like the real one, and a
tampered `KEEPER_SKY_DOG_ADDRESS` are each refused at armed start (exit 2, `SKY_CLIPPER_NOT_VERIFIED`), 0 relay calls,
signer lock released; the control (real clippers) arms and logs `SKY_CLIPPERS_VERIFIED` (2 read clients).

## Evidence (2026-12-07, disarmed, public RPC)

`node keepers_evm/keeper_runner.mjs --once` (`KEEPER_LIVE_ARMED=0`, publicnode + drpc, PegKeeper / Avantis off):
- without the file: `sky_bark_redo: idle_unconfigured, NO_SKY_TARGETS`
- with `KEEPER_SKY_CLIPPERS_FILE=keepers_evm/targets/sky_clippers.json` and the env.example addresses:
  `status ok, discovery { clippersListed: 7, notConfigured: 0, errors: 0, discovered: 0 }`, 0 broadcasts (no auction is
  active on any of the 7 clippers today).

## Owner asks

1. **Trade vs watch.** Armed, every row allows `Clipper.redo` on its clipper (chain 1, value 0). Remove a row to stop.
2. **Bark targets.** `KEEPER_SKY_VAULTS_JSON` stays `[]`: urns are live state and the keeper has no urn indexer. List urns
   to watch, or ask for an indexer PR.
3. **Take.** `KEEPER_SKY_TAKES_JSON` / `KEEPER_SKY_TAKE_CALLEES` stay empty: a take needs your exchange callee contract
   with an on-chain minProfit.
4. **Dog.bark scope.** `Dog.bark` on `KEEPER_SKY_DOG_ADDRESS` is still granted on every armed chain (unchanged by this
   PR, now that env.example fills the address). Sky exists on chain 1 only; restricting it like the clipper rows is a
   one-line follow-up if you want it.
5. **Floors.** 100,000 DAI ilk debt and the 16-clipper cap (`--min-debt-dai`).

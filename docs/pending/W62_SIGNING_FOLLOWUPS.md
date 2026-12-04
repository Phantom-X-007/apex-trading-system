# W62 signing audit: follow-ups not shipped in the W62 key-isolation wave

Status: **pending**, 2026-12-04. These items come from the independent W62 signing audit. They are proposals only:
nothing here arms anything, and every bot still ships `*_LIVE_ARMED=0`.

## Shipped in this wave (for context)

| Finding | PR | What changed |
|---|---|---|
| B2 / B4 / B5 (EVM) | #595 (lane-b) | Each of the five EVM bots needs its own `<PREFIX>_PRIVATE_KEY[_FILE]` when armed. The shared `APEX_EVM_OPERATOR_PRIVATE_KEY` is refused, and so is the shared relay auth key. Relays mode needs a dedicated `<PREFIX>_RELAY_AUTH_KEY[_FILE]` that is never the funds key. The key-file rule applies (below). The supervisor passes no shared EVM key to any child. |
| B2 / B5 (Solana) | #600 (lane-b) | `meme_jito_bot` signs only with `MEME_JITO_PRIVATE_KEY[_FILE]`. `sol_jito_bot`'s `APEX_SOL_*` key is refused there and is never passed to it. The Solana key-file rule applies. |
| C4 / C8 (meme) | #602 (lane-b) | Token-2022 mints are checked against an extension policy (fail closed on unknown types). With no live tip floor, the tip is calibrated from the static P50 floor, never the cap. |
| B5 (Sui) | #603 (lane-b) | `sui_mev_bot` uses the same key-file rule. |

Key-file rule (all three signers):
- lstat, and refuse a symlink;
- the file must be a regular file of at most 4 KiB;
- on POSIX, the owner must be the process uid and `mode & 0o077 == 0`;
- open with `O_NOFOLLOW`, then fstat; the file index must match the lstat result;
- on Windows the owner/mode rule is skipped. The error text says so; restrict the file's ACL instead.

## Skipped items and what each needs

### C2 / C3: v3 manifest and fleet seal manifest
- **Why skipped:** both live in the sealed MEV kit (`mev_bot/`, `contracts/`) and its seal manifests. Any change means a reseal.
- **Needs:** explicit owner consent naming the exact files, a reseal with evidence (`node mev_bot/verify_launch_lock.mjs` at 18/18 after the reseal), and the Lane A harness lock-hash pin updated in the same change (see the reseal ripple notes). One dedicated lane-b PR, with no other changes.

### B7: deployer key in the keeper environment
- **Why skipped:** the v2.5 / v3 HyperEVM keepers (`mev_bot`, `mev_bot_v3`) still receive `APEX_DEPLOYER_KEY` through their child-env policy because the sealed kit reads it. Removing it from the running keeper needs a change inside the sealed kit, so the deploy step can use a separate one-shot process.
- **Needs:** owner consent and a reseal (same process as C2/C3). After that, a lane-b supervisor change drops `APEX_DEPLOYER_KEY` from the `mev_bot*` policies. Until then, keep the deployer key out of `/etc/apex/mev-fleet.env` on keeper hosts and load it only for a deploy.

### C5: post-state profit check for EOA plans
- **Why skipped:** a design change in `keepers_evm/evm_live_signer.mjs`. EOA plans are checked with `eth_call` plus a gas/profit cap on the *expected* profit. The simulated post-state balance of the beneficiary or treasury is not compared with that profit before signing. (V3 plans already have the on-chain `minProfit` revert.)
- **Needs:** a math spec for each plan source (which token, which account, which decimals). Then a simulation that returns balance deltas (`eth_simulateV1` / `debug_traceCall` with a state diff, or a multicall that wraps the call between two `balanceOf` reads), and a refusal when the measured delta is below `expectedProfitWei × (1 − tolerance)`. This needs regression vectors per plan source and one focused review.

### C6: independent simulation
- **Why skipped:** today the pre-sign simulation runs on the same RPC set that serves reads and nonces, so one compromised or lagging provider can pass a bad plan. Fixing this needs a second provider family per chain and a policy for when the two disagree.
- **Needs:** a `<PREFIX>_SIM_RPC_URLS_<chainId>` list (a different provider from `<PREFIX>_LIVE_RPC_URLS_<chainId>`). Both simulations must agree on success and on the return data or balance deltas (with C5), or the plan is refused. Fail closed when the second simulator is missing or stale. The operator must provision the second provider (a cost decision).

### C7: constant-time secp256k1
- **Why skipped:** the zero-dependency EVM signer does its scalar multiplication on BigInt Jacobian coordinates. That is not constant time, so a co-tenant with fine timing access could in principle learn nonce bits. RFC 6979 nonces and the low-s rule limit the impact but do not remove it.
- **Needs:** one of two options:
  - a vetted constant-time implementation (for example `@noble/secp256k1` vendored with a pinned hash, or node's `crypto` once it exposes raw secp256k1 ECDSA with a caller-supplied digest);
  - a fixed-window Montgomery-ladder rewrite with a timing test.

  Either way, cross-check vectors against ethers, and get owner sign-off on adding a dependency to the zero-dependency signer. Until then, run the EVM bots on dedicated hosts or VMs with no untrusted co-tenants.

## Operator checklist before arming any of these bots
1. One funds key file per bot. Never reuse a key across bots, and never set `APEX_EVM_OPERATOR_PRIVATE_KEY` or put `APEX_SOL_*` in meme's environment.
2. One relay auth key file per EVM bot that uses relays mode. It must hold no funds.
3. Every key file must be `chown <service user>`, `chmod 600`, and not a symlink.
4. Every `*_LIVE_ARMED` stays `0` until the owner arms through the Control Center (`state/mainnet/ARMED`).

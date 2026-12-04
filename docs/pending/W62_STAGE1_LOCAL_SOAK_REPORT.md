# W62 A16 — Stage 1 DISARMED soak on the owner's PC: NOT RUN (disk guard)

Date: 2026-12-04 (UTC ~10:30–10:55). Host: owner's Windows 11 PC (not a VPS). Base: `feat/agent-desk` @ `f5701cf5`.

**Verdict: no soak sleeve was started. There is no PASS, FAIL or per-sleeve verdict to report.** The PC run was stopped
before anything started because free disk on `C:` was below the 12 GB start threshold set for this task. Nothing was
armed. No key, wallet or secret was used, and no transaction or bundle was built or sent.

Even a completed run here would not replace the owner's 24 h VPS soak (runbook §4). This would have been a PC run of
about 2 × 55 min on public, rate-limited RPCs: the wrong region for Tokyo/EU latency, much shorter than the 86 400 s
`duration` gate (so every sleeve would read `INCOMPLETE`), and with no paid endpoints.

## 1. Disk guard (why it stopped)

| Time (UTC) | Free on C: | Note |
|---|---|---|
| ~10:30 | 18 GB | task start (`df -h /c`) |
| ~10:46 | 10.3 GB | after the builds (this task used ~0.4 GB: node_modules copy 310 MB, rust target 77 MB) |
| 10:48–10:51 | 10.07 → 9.93 → 9.98 GB | 20 s samples over 3 min: stayed flat at about 10 GB |
| 10:52 | 9.74 GB | last check |

Other agents were running at the same time (several full `pytest` runs writing to `%TEMP%`). They used about 7.5 GB in
about 15 minutes and kept the disk below 12 GB. Deleting other agents' worktrees or temp data needs owner approval, so this
task did not try to free space.

## 2. What was done and verified (read-only / offline)

| Step | Result |
|---|---|
| `mev_bot/node_modules` | copied (not a junction) from the main checkout, 310 MB, `ethers` present |
| `npm --prefix mev_bot run compile` | `APEX SOLC BUILD PASS` (solc 0.8.39, 17 957 / 24 576 bytes) |
| `node mev_bot/verify_launch_lock.mjs --require-artifact` | `[LAUNCH_LOCK_VERIFIED] 18/18 sealed launch files intact + compiled bytecode verified` (no sealed source touched) |
| `cargo build --release --locked --manifest-path rust/apex-napi/Cargo.toml` | built in 19.6 s; `rust/apex-napi/target/release/apex_napi.dll` |
| `python -m apex.stage1_dry_run_soak preflight --plan tokyo-v3 --require-build` | **OK** (exit 0), all checks PASS except WARN `secret_env` (below) |
| `... preflight --plan tokyo-v25 --require-build` | **OK** (exit 0), same |
| `... preflight --plan eu-solana --require-build` | **OK** (exit 0), same |
| Refusal check: `SOL_JITO_LIVE_ARMED=1 APEX_FOO_ALLOW_LIVE=yes ... run --plan eu-solana` | `REFUSED: ENV_ARMED:APEX_FOO_ALLOW_LIVE, ENV_ARMED:SOL_JITO_LIVE_ARMED`, **exit 2**, no supervisor started, no `state/paper` created |
| Build outputs | deleted afterwards: worktree `mev_bot/node_modules`, `mev_bot/artifacts`, `rust/apex-napi/target` |

`secret_env` WARN: the agent shell holds 3 secret-named variables (an assistant API key, a messaging token, an MT5
password; names only, never values). The soak tool removes them from the supervisor's environment, as designed. An owner
VPS shell should have none.

## 3. Public RPC reachability from this PC (one read-only call each, 10:51 UTC)

| Chain / service | Endpoint (public, no key) | Call | Result |
|---|---|---|---|
| Solana | `api.mainnet-beta.solana.com` | `getSlot` | 200, 185 ms |
| HyperEVM (999) | `rpc.hyperliquid.xyz/evm` | `eth_blockNumber` | 200, 193 ms |
| Ethereum (1) | `ethereum-rpc.publicnode.com` | `eth_blockNumber` | 200, 331 ms |
| Base (8453) | `mainnet.base.org` | `eth_blockNumber` | 200, 322 ms |
| Sui | `graphql.mainnet.sui.io/graphql` | `checkpoint` query | 200, 1 124 ms |
| Sui | `fullnode.mainnet.sui.io` JSON-RPC | `sui_getLatestCheckpointSequenceNumber` | 200 with error *"Method not found. JSON-RPC on public fullnode…"*: public JSON-RPC is retired; `sui_mev_bot` defaults to GraphQL |
| Jito | `bundles.jito.wtf/api/v1/bundles/tip_floor` | GET (read-only) | 200, 358 ms |

Every chain the 14 sleeves need answered from this PC. A rerun with enough disk could start all three plans on public
endpoints. Expected limits of such a run, so a reader does not over-read it:

- **`duration`**: a 50–60 min window is `INCOMPLETE` against the 86 400 s gate by design.
- **`rpc_errors` / `latency_p95`**: public endpoints rate-limit. At 1 s (`--poll-ms 1000`) HyperEVM / Solana polling,
  expect 429s and WARN/FAIL on these gates. That would be an artifact of the endpoints, not evidence about the bots.
- **Region**: the latency ceilings (850 ms for mev_bot / v3 / felix, 1 000 ms for sol / meme) assume Tokyo / EU co-location.
  PC numbers would not show VPS latency.
- **Sleeve defaults**: `meme_jito_bot` makes no network probe unless `MEME_JITO_RPC_URLS` is set (and
  `MEME_JITO_READ_TIP_FLOOR=1` for the tip floor). The EVM scanners (`keepers_evm`, `evm_hidden_edges_bot`,
  `univ4_fluid_bot`, `oracle_rebase_bot`, `stablecoin_depeg_bot`) have no built-in Ethereum endpoint (`keepers_evm` only
  references `mainnet.base.org` for Base) and need `*_RPC_URLS` set to a public node. `mev_bot_atom` exits `IDLE_DISARMED` by design (observe mode is still a Lane B proposal).

## 4. Finding for the next run (Windows only; static read, not proven by a run)

`NodeSupervisorLauncher.stop()` calls `Popen.terminate()`. On Windows this is `TerminateProcess`. It skips the supervisor's
graceful `SIGBREAK` / `SIGINT` shutdown (`deploy/fleet_supervisor.mjs` registers `SIGBREAK` on win32), so the final status
and `fleet_supervisor.lock` are not cleaned up. Children should still die through libuv's kill-on-close job object, and
the next `--run` recovers the stale lock because its pid is dead. A graceful Windows stop would start the supervisor with
`CREATE_NEW_PROCESS_GROUP` and send `CTRL_BREAK_EVENT` before falling back to `terminate()`. **This is not changed here**:
the task allows only fixes that a real run proved necessary. The fix is a candidate for the first PC run that gets past the
disk guard. The Linux VPS path (`SIGTERM`) is unaffected.

## 5. What is needed to actually run it

1. Free disk on `C:` to ≥ 12 GB (owner: prune merged clean worktrees / temp; see the disk-full note of 2026-12-04), or run
   on the VPS. The soak itself needs little: logs and samples are well under 500 MB for 2 h.
2. Rerun this task: `run --plan eu-solana` then `run --plan tokyo-v3`, `--duration-s 3300 --interval-s 30`, with
   public URLs in a temporary env (no keys). Include a disk monitor (stop under 8 GB) and the Windows stop fix from §4 if
   the run shows a non-graceful exit.
3. The owner's real gate remains the 24 h VPS soak with paid read-only RPCs (runbook §1 items 1–2).

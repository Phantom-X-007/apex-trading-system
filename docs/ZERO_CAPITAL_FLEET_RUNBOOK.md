# Zero-capital fleet runbook

## Monday, 2026-11-30 | HyperEVM Track 1

The **$171–$211** all-in launch budget covers the Tokyo VPS, private RPC and separated deployer and operator gas float. Use the existing Tokyo deployment procedure and restrict SSH to the tailnet. Keep the cold contract owner and cold treasury off the VPS. Use separate hot deployer and operator accounts, and keep at least **0.15 HYPE** in the operator account. Track 1 approval covers the HyperEVM deployment and its explicitly approved sleeves. The funded Hyperliquid account has its own [go-live runbook](TUESDAY_GO_LIVE_RUNBOOK.md). [Monday budget and VPS setup](MONDAY_ZERO_CAPITAL_LAUNCH.md)

1. **Separate indexing from execution RPCs.** Configure `APEX_HYPEREVM_INDEX_RPC_URL` for historical indexing and `APEX_HYPEREVM_RPC_URLS` for private low-latency reads and failover. Keep the indexer off the hot path. Put RPC credentials only in the runner's restricted configuration. The fleet CLI uses built-in public endpoints for its optional probe.
2. **Verify the sealed release.** From its repository root, install pinned dependencies, compile and verify the owner-sealed files and artifact.

   ```bash
   npm --prefix mev_bot ci
   npm --prefix mev_bot run compile
   node mev_bot/verify_launch_lock.mjs --require-artifact
   npm --prefix mev_bot run preflight
   ```

   Expect `[LAUNCH_LOCK_VERIFIED] 15/15` and artifact SHA-256 `776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642`. Check chain 999, configured roles, whitelisted pools and HyperLend's addresses provider. [Sealed MEV kit deployment](../mev_bot/README_DEPLOY.md)
3. **Complete a 24-hour dry-run soak.** Start the keeper with the live flags disabled and the executor address empty for virtual simulation. Require median scan latency below 400 ms, no sustained RPC or WS failures, non-zero profitable simulations, the DR gates and a clean security audit. Check the relay, breaker and operator balance independently if the fleet CLI reports an unavailable input. Dry-run start and acceptance thresholds are in the [Monday launch checklist](MONDAY_ZERO_CAPITAL_LAUNCH.md).
4. **Deploy after the owner approves the target and signer.** Confirm the operator address is separate from the deployer and the deployer is activated on HyperCore. Run the read-only preflight again with the planned roles. The sealed `deploy:live` script implements the `big-blocks:on` → deployment → `big-blocks:off` sequence for a deployment requiring a big block. It manages the switches on the deployer account.

   ```bash
   APEX_DEPLOY_ARMED=1 npm --prefix mev_bot run deploy:live
   ```

   If confirmation times out, reconcile the deployment transaction by hash and nonce before retrying or toggling again. After it lands or is confirmed dropped, use the owner's authorized recovery command if the deployer still has big blocks enabled.

   ```bash
   APEX_DEPLOY_ARMED=1 npm --prefix mev_bot run big-blocks:off -- --broadcast
   ```

   Check `state/paper/mev_bot/deployed_executor.json` for the expected bytecode hash and all verification flags, then verify small-block mode for both hot accounts. Remove the temporary deployer key from the host and reset `APEX_DEPLOY_ARMED=0` before arming.
5. **Arm only the verified runners via the canonical fleet supervisor procedure.** Set the verified `APEX_EXECUTOR_ADDRESS` and cold `APEX_TREASURY_ADDRESS`. Under `deploy/fleet_supervisor.mjs`, `buildChildEnv()` strips and zeros every child `*_ARMED` flag unless **all three** supervisor gates are explicitly set: (a) a systemd drop-in (`sudo systemctl edit apex-mev-fleet`) setting `Environment="APEX_FLEET_LIVE_ARMED=1"` and passing `--config /etc/apex/fleet.json` on `ExecStart`, (b) `/etc/apex/fleet.json` opting in ONLY the owner-approved bot with `"enabled": true` and `"allowLive": true` (for example `{"bots": {"mev_bot": {"enabled": true, "allowLive": true}}}`), and (c) the per-bot armed flag (`APEX_MEV_LIVE_ARMED=1`) in the supervisor's restricted `chmod 600` `/etc/apex/fleet.env`, followed by `sudo systemctl daemon-reload && sudo systemctl restart apex-mev-fleet`. With any bot armed the supervisor also refuses to start (exit 2, #645) unless (d) `APEX_FLEET_HOST_ID` is set explicitly to an id that is not the machine hostname: install `deploy/systemd/apex-mev-fleet.service.d/host-id.conf.example` as `/etc/systemd/system/apex-mev-fleet.service.d/host-id.conf` with this host's own id (for example `tokyo-mev-1`; the unit's `%H` is only the disarmed default), and, if the supervisor already ran here under the hostname, stop it and delete `state/paper/fleet_owner.json` once before the armed start; and (e) no two armed bots share a key or an executor on one chain (`SIGNER_COLLISION`): every armed bot has its own `<PREFIX>_PRIVATE_KEY_FILE` and, for V3 bots, its own `<PREFIX>_EXECUTOR_V3_ADDRESS_<chainId>` deployed with that bot's key as `operator()` (`deploy/README_VPS_FLEET.md`, "Keys, executors and sweeps"). Set `APEX_FELIX_LIVE_ARMED=1` only in a separately approved Felix runner that demonstrably honors it and has passed its dry-run and HALT checks. If the Felix runner is unavailable on the deployed revision, keep that sleeve disarmed. For the first hour, inspect heartbeats, transaction receipts, rolling revert gas and balances every 15 minutes.

## Weeks 2–3 | Reuse the Tokyo VPS

Add one shadow sleeve at a time on the existing host. Record CPU, memory, disk, RPC rate-limit headroom, and the HyperEVM heartbeat and latency before and during its soak. Keep per-sleeve RPC budgets, gas funding, allowlists and HALT checks explicit. Separate provider fees and native gas costs from incremental VPS expense.

| Week | Network | Operator checklist |
| --- | --- | --- |
| 2 | Avalanche C-Chain `43114`, X Layer `196` | Verify chain IDs, protocol deployments and sealed-adapter compatibility in dry run. Use floors of **0.50 AVAX** and **0.10 OKB**. |
| 2 | Sui Mainnet `35834a8a` | Rehearse zero-contract PTB construction and dry-run simulation from `sui_mev_bot/`. Verify the external signer boundary, gas coin and **1.00 SUI** floor. Use gRPC or GraphQL for public network verification. |
| 2 | Ethereum `1`, Base `8453` | Rehearse Curve PegKeeperV2 and Sky `Dog.bark` / `Clipper.redo` on Ethereum, and Avantis on Base, from `keepers_evm/`. Verify protocol addresses and simulate the exact call against the target chain. Set owner-approved ETH floors before any live pilot. |
| 2 | Ethereum and Base | Use `evm_hidden_edges_bot/` to dry-run Uniswap Firepit, Morpho PreLiq and Euler EVC on deployments verified individually. Match the receipt path to the treasury destination before promotion. |
| 3 | Flare `14` | Verify RPC identity, allowed deployments and **250 FLR** floor. Rehearse the local kill switch before any approved pilot. |
| 3 | Plasma `9745` | Run a passive crash watchdog for head lag and RPC faults. Leave execution disabled. |
| 3 | Robinhood Chain `4663`, Arc `5042` | Validate RPC identity, chain access, deployment addresses, liquidity and simulation. Keep these in discovery until the chain-specific release and operator sign-off. |

Network references. [HyperEVM](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/hyperevm), [Avalanche](https://docs.avax.network/docs/primary-network), [X Layer](https://web3.okx.com/vi/onchainos/dev-docs/xlayer/developer/rpc-endpoints/rpc-endpoints), [Sui](https://docs.sui.io/develop/sui-architecture/networks), [Flare](https://dev.flare.network/network/overview), [Plasma](https://www.plasma.to/insights/plasma-mainnet-beta-and-xpl), [Base](https://docs.base.org/base-chain/api-reference/ethereum-json-rpc-api/eth_chainId), [Ethereum](https://ethereum.org/en/developers/docs/apis/json-rpc/), [Robinhood](https://docs.robinhood.com/chain/connecting/), [Arc](https://docs.arc.io/).

## Fleet audit and incident response

```bash
python scripts/zero_cap_fleet_cli.py --sample
python scripts/zero_cap_fleet_cli.py --audit --out reports/zero_cap_fleet_audit.json
python scripts/zero_cap_fleet_cli.py --live-probe
python scripts/zero_cap_fleet_cli.py --show-halt-commands
```

- The audit exit code is `2` for degraded or halted fleet telemetry, an invalid launch seal or a treasury discrepancy. The report can still be written for incident evidence. The source seal is verified independently of the artifact. Require the existing Node verifier with `--require-artifact` for the deployment gate.
- `HALTED` takes precedence over `DEGRADED`, then `LIVE_ACTIVE`, then `READY_DRY_RUN`. Every row needs a current heartbeat and a current breaker record. Absent, corrupt, future-dated or stale data blocks a ready verdict. An incomplete one-hour gas total is reported as unknown, with a separate sum of known rows. Zero native burn leaves runway unestimated. Runway values are rounded down to six decimal places.
- The public EVM probe checks chain ID, block height and latency. The Sui Foundation retired its public mainnet JSON-RPC methods. The Python probe supports the requested legacy Sui methods with a compatible transport, and the CLI skips the retired public service. [Sui RPC migration status](https://docs.sui.io/references/sui-api)

| Sleeve | HALT path relative to deployed root |
| --- | --- |
| HyperEVM MEV, Felix CDP, multichain EVM | `state/paper/mev_bot/HALT` |
| Sui PTB | `state/paper/sui_mev_bot/HALT` |
| EVM protocol keepers | `state/paper/keepers_evm/HALT` |
| EVM hidden edges | `state/paper/evm_hidden_edges_bot/HALT` |

Run the printed PowerShell or Linux command from the active runner's repository root. If its state directory or HALT path is overridden, use the path the deployed process actually checks. The CLI prints the commands without creating markers. Confirm the process acknowledges the stop. For suspected operator-key compromise, use the separate cold-owner contract pause procedure. For a pending submission, reconcile the nonce or external signer fingerprint before clearing any marker.

A fleet supervisor hard kill (`hardKillBot()`, or a global halt with `hardKill: true`) is durable: it writes `state/paper/<bot>/HARD_KILL` (one bot) or `state/paper/HARD_KILL` (the fleet) before any process is signalled, and while either file exists nothing with that key starts, reduce-only or not, across supervisor restarts and reboots. Removing `GLOBAL_HALT` or the bot's `HALT` does not undo it. To undo a hard kill, the owner deletes the `HARD_KILL` file after the key has been rotated or cleared; delete the bot's `HALT` too if the hard kill wrote one (first line `APEX_FLEET_HARD_KILL_HALT`). If the supervisor could not write the file (disk full), it keeps the kill in memory, retries every tick and starts nothing.

A `HARD_KILL` file the owner creates by hand while the supervisor runs is adopted on the next tick, just like one the supervisor wrote. While any `HARD_KILL` file exists, the status file shows `hard_kill_latch` and `hard_kill_file` for the bot (and under `global_halt` for the fleet), the bot's alert reads `HARD_KILLED` and names the file, and `/health` returns HTTP 503 with status `HARD_KILLED` and the file under `hard_kill_files`. A hard kill made inside a `GLOBAL_HALT` also rewrites the bot's `HALT` as `APEX_FLEET_HARD_KILL_HALT`. Lifting `GLOBAL_HALT` never removes a hard-killed bot's `HALT` or `ENTRIES_OFF`.

Manual wind-down of a hard-killed bot that still holds inventory (for example meme tokens in its wallet):

1. **Key compromised or suspected compromised.** Do not restart the bot with that key, reduce-only or not. Rotating the key file does not move the tokens: they stay in the old key's token accounts. With the owner present, sweep the old key's token accounts to a safe wallet, or sell them from the old key, using a separate, owner-run tool. Close the emptied token accounts. Record every transaction signature. Then install the new key, check that the bot's ledger matches the chain, and only then delete `HARD_KILL` and the bot's `HALT`.
2. **Key not compromised, reduce-only wind-down wanted.** Keep the bot's `HALT` (create it if it is missing; the hard kill normally wrote it) and delete only `HARD_KILL`. The supervisor then restarts the bot reduce-only (`APEX_FLEET_REDUCE_ONLY=1`, `ENTRIES_OFF`): it sells what it holds and opens nothing. Watch `last_reduce_only` in the status file until the bot reports flat.
3. **Resume normal trading.** Delete both `HARD_KILL` and the bot's `HALT`. Do this only after the owner approves it.

For a fleet hard kill (`state/paper/HARD_KILL`), lift `GLOBAL_HALT` and delete `state/paper/HARD_KILL`. Each bot's `GLOBAL_HALT` marker is removed once both files are gone. A bot with its own `HARD_KILL` stays held until that file is deleted too.

When the rolling revert-gas breaker trips, preserve the HALT file, receipts, breaker state and logs. Diagnose the gas burn and verify the current balance, RPC chain, block lag and pending submissions. Recheck the configured window and streak policy. Repair corrupt state using the runner's documented procedure and retain the original incident evidence. Resume with explicit owner approval, first disarmed, then with fresh telemetry and a new successful simulation.

### Telemetry files

The default audit reads `keeper_status.json` and `breaker_state.json` from the listed state directories. The Felix and multichain rows use `felix_status.json` / `felix_breaker_state.json` and `multichain_status.json` / `multichain_breaker_state.json` under `mev_bot`. They each require independent telemetry even when their HALT path is shared.

The normalized status fields are `heartbeat_ms`, `mode` (`DRY_RUN` or `LIVE`), `chain` (fleet chain key), `operator_balance_native` and `operator_gas_burn_native_1h`. The breaker fields are `updated_ms`, `tripped`, `consecutive_reverts`, `rolling_revert_gas_usd_1h` and `rolling_revert_gas_limit_usd`. Amounts on disk are decimal strings or integers. Use one authoritative recorder per logical sleeve and count each gas receipt once across shared runners. Record normalized exports in an audit mirror with the same relative paths if the producer uses a different schema, and pass that directory with `--root`. The mirror must include the sealed release files and the applicable HALT markers to provide the full audit view.

The reader also recognizes the sealed HyperEVM keeper's UTC heartbeat and persisted breaker receipts. Its native status may omit operator balance or hourly native gas burn, and native Sui and EVM sibling telemetry may require normalization. A missing native value, missing fresh breaker state or fractional JavaScript JSON money field keeps the audit degraded. Source the exact amounts from the public balance and receipt evidence when building the audit mirror.

## Daily treasury sweep reconciliation

At the UTC close, export confirmed profit, gas, sweep, and operator top-up entries. Deduplicate by chain and transaction/log identity in `event_id`. Record successful transaction gas in `gas_spent_usd` and failed transaction gas in `revert_gas_usd` so neither is counted twice. For each sweep, record both the sent amount and the independently confirmed cold treasury credit at the same valuation. For the sealed executor, the contract's automatic profit transfer is the sweep. Reconcile it from the original receipt before considering a separate transfer.

```json
{
  "opening_treasury_usd": "20.00",
  "observed_operator_working_capital_usd": "19.75",
  "events": [
    {
      "event_id": "hyperevm:confirmed-receipt:0",
      "chain": "hyperevm",
      "strategy": "arb",
      "gross_profit_usd": "4.00",
      "gas_spent_usd": "0.20",
      "revert_gas_usd": "0.05",
      "swept_to_treasury_usd": "4.00",
      "treasury_received_usd": "4.00",
      "operator_topup_usd": "0.00"
    }
  ]
}
```

```bash
python scripts/zero_cap_fleet_cli.py --audit --ledger reports/treasury_receipts.json --out reports/zero_cap_daily_close.json
```

`opening_treasury_usd` is the opening capital allocated to the operator working pool. Top-ups from within that allocation are internal transfers and are attributed separately. External funding needs to be reflected in the opening allocation for the period. Expected closing working capital is opening allocation plus net profit minus outgoing sweeps. Compare it with an independently observed closing balance, and match each outgoing sweep to the confirmed treasury receipt. Review every discrepancy before approving the close. Archive the export, report and ledger SHA-256 together. The hash makes changes detectable against a separately retained hash.

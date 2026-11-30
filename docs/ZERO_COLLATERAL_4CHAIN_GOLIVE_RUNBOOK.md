# Four-track zero-collateral go-live runbook

The four tracks cover seven mainnets. The preflight is paper/shadow only. Its readiness percentage is the share of listed checks passed for each track. A clean report means the recorded dry-run gates are complete. Deployment, funding, and per-bot arming each require the owner's explicit approval for the target. The Solana and Sui runners in this checkout refuse live arming.

## Provision gas and private RPCs

1. Create a separate hot gas-only operator for each target network. Store the keys in the owner-controlled secret manager or signer. Keep cold treasury, deployment/admin keys, and the Hyperliquid trading account separate, with no shared keys or seed phrases. Verify the chain and destination in the owner wallet before each approved transfer.
2. Choose one gas allocation. Keep trading collateral at $0. Leave the Hyperliquid and yield allocation for its separate approval after the Stage 1 gas and RPC work.

   | Network | Native gas | Starter USD | Full USD |
   | --- | --- | ---: | ---: |
   | Arbitrum One | ETH | 15 | 25 |
   | Base | ETH | 15 | 25 |
   | Optimism | ETH | 0 | 25 |
   | Ethereum Mainnet | ETH | 0 | 65 |
   | Solana | SOL | 75 | 150 |
   | Sui | SUI | 15 | 60 |
   | HyperEVM | HYPE | 30 | 100 |
   | **Total** | | **150** | **450** |

   These are gas allowances within the $50–$500 Stage 1 cap. Private RPC subscriptions are a separate expense. Use $30–$100 across the three EVM L2s before L1. For native-unit planning, price 0.5–1.5 SOL (historical planning equivalent $75–$225, including rent and Jito tips) and 15–40 SUI (planning equivalent $30–$80) at the time of funding. The $15 starter Sui allocation is a pilot allowance below that reference range. It requires a measured runway pass before use. Budget $30–$100 for HYPE gas. Reprice using owner-local quotes and defer a route if its gas, rent, or tip runway falls short.
3. Provision authenticated read access and test the archive depth, method support, and timeout behavior for the intended pinned state. Keep private RPC credentials in the owner tooling. Load only the named format inputs and attestations into the preflight process. These settings never provision a wallet or configure a runner.

   | Track | Provider options and access | Preflight process variables |
   | --- | --- | --- |
   | EVM | Authenticated Alchemy archive RPC per network | `EVM_RPC_ARB`, `EVM_RPC_BASE`, `EVM_RPC_OP`, `EVM_RPC_ETH` as HTTPS URLs. `EVM_FLASH_EXECUTOR_ADDR` as a contract address format check. `EVM_GAS_WALLET_CONFIGURED=1` after setup. `EVM_MEV_LIVE_ARMED=0`. |
   | Solana | Helius or Triton private HTTP RPC and gRPC stream. Provision Jito Block Engine access separately and confirm BAM access for the intended region and path. | `SOLANA_PRIVATE_RPC_CONFIGURED=1`, `JITO_BLOCK_ENGINE_CONFIGURED=1`, `SOLANA_GAS_WALLET_CONFIGURED=1` after setup. `SOLANA_BOT_LIVE_ARMED=0`. |
   | Sui | Private Sui fullnode or managed gRPC/GraphQL. Confirm transaction simulation supports the target checkpoint and packages. | `SUI_PRIVATE_RPC_CONFIGURED=1`, `SUI_GAS_WALLET_CONFIGURED=1` after setup. `SUI_PTB_LIVE_ARMED=0`. |
   | HyperEVM | Authenticated HyperEVM archive RPC, such as Alchemy. Keep execution HTTP/WS and historical indexing capacity independent. | `HYPEREVM_RPC_CONFIGURED=1`, `HYPEREVM_GAS_WALLET_CONFIGURED=1` after setup. `HYPEREVM_BOT_LIVE_ARMED=0`. |

   See [Alchemy chain support](https://www.alchemy.com/docs/reference/node-supported-chains), [Helius LaserStream](https://www.helius.dev/docs/laserstream), [Triton Dragon's Mouth](https://docs.triton.one/solana/real-time-streaming/dragon-s-mouth-grpc), [Jito bundle access](https://docs.jito.wtf/bundles/), [Sui RPC status](https://docs.sui.io/references/sui-api), and [HyperEVM mainnet](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/hyperevm).

4. Keep the runner flags at `0` during preflight. Check both the environment of the host running this command and the owner-local configuration that the runner actually loads.

   - The sealed EVM kit uses `APEX_MULTICHAIN_LIVE_ARMED` and `APEX_DEPLOY_ARMED`. Verify the target adapter supports the intended network. The current sealed multichain keeper allowlist does not include Arbitrum, Base, Optimism, or Ethereum.
   - Solana shadow uses `SOL_JITO_LIVE_ARMED`, `SOL_RPC_PRIMARY_URL`, `SOL_RPC_FALLBACK_URL`, and `JITO_BLOCK_ENGINE_URL` in the runner environment.
   - Sui shadow uses `SUI_MEV_LIVE_ARMED`, `APEX_SUI_RPC_URL` or `APEX_SUI_RPC_URLS`, `SUI_MEV_OPERATOR`, and `SUI_MEV_TREASURY`. Confirm the runner transport supports the chosen Sui node before starting a shadow soak.
   - HyperEVM uses `APEX_MEV_LIVE_ARMED`, `APEX_FELIX_LIVE_ARMED`, `APEX_DEPLOY_ARMED`, `APEX_HYPEREVM_RPC_URLS`, `APEX_HYPEREVM_WS_URL`, and `APEX_HYPEREVM_INDEX_RPC_URL`. The Firepit/EVC scanner uses `HIDDEN_EDGES_LIVE_ARMED` and is dry-run only.

## Step 1. Local Rust and pinned-state dry run

From the repository root, use the release Rust build in the Python environment that will run preflight. If the extension is missing, activate the local virtual environment and run `maturin develop --release --manifest-path rust/apex-core/Cargo.toml`.

```powershell
python -X specialize=0 -m apex.core_bridge status
node mev_bot/verify_launch_lock.mjs
python -X specialize=0 scripts/run_4chain_zero_cap_preflight.py --json
```

Expect 13 native routes (3 speed stack, 5 Solana AMM, 5 multichain AMM). The two four-hop solver benchmarks and the three-call speed stack fixture use local workloads and 300 timed samples each. Check that each solver's p99 is below 1,000 µs on the target host. Build and verify the pinned executor artifact in an isolated checkout using the sealed compile command, with arming flags set to `0`. The preflight checks the executor source and local creation-bytecode fingerprint separately.

Use a local fork or a provider's read-only simulator, with no production signer attached. Pin an EVM block, Solana slot, or Sui checkpoint and record the observed chain identity. On the fork, run both a profitable case and a loss/break-even case with the same route. Confirm that the profitable case repays principal and fees and meets the net floor. Confirm that the losing case reverts or aborts with no residual position. Include lender fees, base and priority gas, rollup data fees where applicable, and Jito tips or Sui bids. Calibrate the wallet runway from a latest confirmed balance and a conservative fee/revert budget. A live reverted transaction can still charge gas.

The audit floors are $1.00 for EVM and HyperEVM, $0.01 for Solana and $0.50 for Sui. Apply any higher venue-native runner floor as well. A deterministic atomic route should use the after-cost threshold and atomic abort guard without a directional Sharpe filter. Continue to enforce the repo's evidence requirements on directional strategies.

`--probe-public-rpcs` adds fixed unauthenticated read-only smoke tests. The Sui Foundation mainnet endpoint has retired JSON-RPC and can fail the legacy probe. Use the owner-reviewed private gRPC/GraphQL simulation for Sui readiness. Smoke tests do not establish private RPC access, gas runway, or execution readiness. [Sui RPC status](https://docs.sui.io/references/sui-api)

### Record evidence and run preflight

Once you have reviewed the traces, enter the minimal numeric and boolean results in the ignored file `reports/zero_cap_4chain_fork_evidence.json`. Keep raw RPC logs, credentials, wallet addresses, transaction data and host paths out of this file. The harness checks this record's shape, age, chain identity, and exact net economics. Its booleans are owner-recorded results of the external tests.

Use the schema `apex.zero_cap_4chain_fork_evidence.v1` and `checked_at_unix_s` as the integer UTC time of the oldest check in `networks`. The report expires after 24 hours and must be refreshed after any relevant artifact, route, wallet or endpoint change. Each network row uses the following shape (illustrative amounts only).

```json
{
  "schema": "apex.zero_cap_4chain_fork_evidence.v1",
  "checked_at_unix_s": 0,
  "networks": {
    "arbitrum": {
      "chain": 42161,
      "pinned_height": 1,
      "reads_only": true,
      "gas_runway_verified": true,
      "executor_bytecode_match": true,
      "profitable_case_succeeded": true,
      "unprofitable_case_reverted": true,
      "principal_repaid": true,
      "no_residual_exposure": true,
      "no_directional_sharpe_gate": true,
      "gross_profit_usd": "3.00",
      "flash_fee_usd": "0.50",
      "gas_usd": "0.25",
      "tip_usd": "0.00"
    }
  }
}
```

Use plain nonnegative decimal strings for costs and gross surplus after returning principal but before fees. Use gas greater than zero. For each network replace the chain, height and checks with observed values. Leave missing or failed cases absent or false. The EVM track summarizes all four of its networks, so a starter run covering Arbitrum and Base can have passing network simulation rows while the full EVM track remains blocked.

| Network key | `chain` | Additional required true fields |
| --- | --- | --- |
| `arbitrum` | `42161` | `executor_bytecode_match` |
| `base` | `8453` | `executor_bytecode_match` |
| `optimism` | `10` | `executor_bytecode_match` |
| `ethereum` | `1` | `executor_bytecode_match` |
| `solana` | `"mainnet-beta"` | `kamino_reserve_verified`, `jito_tip_and_compute_verified` |
| `sui` | `"35834a8a"` | `deepbook_pool_params_verified`, `flash_receipt_repaid` |
| `hyperevm` | `999` | `executor_bytecode_match`, `hyperlend_repaid`, `felix_liquidation_simulated`, `firepit_evc_simulated`, `small_block_gas_verified` |

```powershell
python -X specialize=0 scripts/run_4chain_zero_cap_preflight.py --json --fork-evidence --write-state
```

Exit `0` means all four dry-run evidence tracks cleared. Exit `2` means a track is blocked or an explicitly requested public probe failed. Exit `1` means the report write failed. `--write-state` writes the ignored `reports/zero_cap_4chain_preflight.json` report only. The snapshot SHA-256 covers its canonical JSON content.

## Step 2. Sui PTB and EVM L2 executor

1. For Sui, build an unsigned native PTB using the existing DeepBook V3, Cetus and Bucket USDB packages as needed. Verify each pool's on-chain `lot_size` and `min_size` at the checkpoint against the package source. DeepBook floors base quantity to a multiple of `lot_size` and returns input coins if that amount is below `min_size`. The local kernel fixture refuses the same undersized fill. Use gRPC `SimulateTransaction` or GraphQL `simulateTransaction` with checks enabled. Require the full simulated PTB to abort when the minimum net-out or repay condition fails. Verify flash receipt consumption and the final custody of proceeds. Custom contract deployment costs $0 for this route. [DeepBook pool source](https://github.com/MystenLabs/deepbookv3/blob/main/packages/deepbook/sources/pool.move), [DeepBook pool metadata](https://www.docs.sui.io/onchain-finance/deepbook/deepbookv3/deepbookv3-indexer), [Sui simulation](https://www.docs.sui.io/develop/accessing-data/graphql/query-with-graphql)
2. For Arbitrum and Base, start a separate loopback-only Anvil or Hardhat fork at each pinned block. Dry-deploy the pinned executor to the local fork, retrieve runtime bytecode with `eth_getCode`, verify the role configuration, and run both profitable and revert cases through that target lender and DEX. Derive the on-chain minimum profit in the output token from the full cost estimate plus the approved margin. The sealed executor checks the post-repayment token profit against that minimum. After explicit owner deployment approval, compare mainnet runtime bytecode with the pinned build using a read-only code check. Repeat the full gate on Optimism and Ethereum before funding those networks. Keep deployment blocked where the reviewed target adapter is missing. [Anvil fork mode](https://www.getfoundry.sh/anvil/index.html)

## Step 3. Solana Jito BAM and Kamino

At the pinned slot, verify the reserve, lending market, enabled flash flag, decoded fee, borrow and repay instruction relationship, compute budget and Jito tip. Use `simulateTransaction` with signature verification off for the unsigned Kamino borrow, swap or liquidation, repayment and profit guard in one transaction. Verify the returned simulation context matches the state used for the evidence. A minimum-context-slot setting gives a lower bound and can return a later slot. Refuse Drift by venue and program. Refuse unverified zero-bp Kamino input. The conservative default is 1 bp rounded upward in raw units, and the checked planner's configured assumed-fee ceiling is 500 bp. Decoded fees above 1 bp are possible, so use the verified reserve and apply its actual fee. Keep `SOL_JITO_LIVE_ARMED=0` on the current scanner. [Solana simulation](https://solana.com/developers/docs/rpc/http/simulatetransaction), [Jito BAM overview](https://bam.dev/docs/bam/bam-overview/), [Jito bundle access](https://docs.jito.wtf/bundles/)

## Step 4. HyperEVM HyperLend, Felix and Firepit/EVC

Run the sealed HyperEVM local-read fork test with the owner-local `APEX_FORK_RPC` and `APEX_FORK_BLOCK`: `npm --prefix mev_bot run test:fork`. Use an isolated checkout with pinned Node dependencies. Verify HyperLend repayment, Felix liquidation, and Firepit/EVC independently against their actual contracts and network. Mark a route blocked if the deployment or an executable same-domain path is missing. Confirm transaction gas stays below APEX's 2,700,000 small-block route cap and any stricter route-specific limit. Contract deployment may require a big block.

The CoreWriter and read precompile identity checks establish the expected addresses. HyperCore settlement from CoreWriter is delayed. Keep cross-domain CoreWriter execution blocked in the zero-directional-risk track. A successful same-domain simulation cannot shorten that settlement delay or roll back a subsequent CoreWriter action. [Interacting with HyperCore](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/hyperevm/interacting-with-hypercore), [HyperEVM dual-block architecture](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/hyperevm/dual-block-architecture)

## Step 5. Explicit per-bot approval and live telemetry

1. Review the per-network evidence, artifact hashes, disarmed shadow soak and gas cap with the owner. Obtain explicit approval naming the bot, network, signer role, cap and action. Use the reviewed Lane B procedure for any supported live bot and leave missing or shadow-only adapters disarmed.
2. After an approved launch, verify chain identity, gas runway, heartbeat age, revert spend, end-to-end net profit and cold treasury receipts. Confirm HALT and disarm work before increasing scope. Halt when telemetry is stale, an unexpected balance remains, or gas spend exceeds the approved cap.
3. Review and approve any Hyperliquid or yield deposit separately. Keep those funds, credentials and account identifiers outside this fleet.

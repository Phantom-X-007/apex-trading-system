# APEX MEV kit v2 (`mev_bot/`)

Zero-capital, direction-neutral extraction on HyperEVM (chain 999): cross-pool flash-swap arbitrage and HyperLend
liquidations, through one audited contract that either makes money in a transaction or reverts it.

## What protects the money
- **Atomic invariants** (`contracts/ApexAtomicFlashExecutor.sol`): every path repays the lender or pool, then requires
  the profit token to be up by `minProfit` (> 0) and every other token the plan touched to be no lower than it started.
  Otherwise the whole transaction reverts, so the only possible loss is gas.
- **Roles**: the owner and treasury are cold wallets, and the operator is the hot key on the server. The operator can
  only execute trades and pause. Profit is swept to the treasury at the end of each trade, so the contract holds
  nothing between trades. A stolen operator key can waste gas but cannot take money.
- **Callback authentication**: a callback is accepted only from the exact lender or pool the contract just called,
  only for the kind it expects, only with byte-identical data (keccak256), and at most once. A pool can never be paid
  more than the step's input amount.
- **Keeper gates** (`keeper_engine.mjs`): the keeper prices every trade by simulation first, which is free. It also
  enforces a gas-price cap, a per-transaction gas ceiling under the small-block limit, a minimum profit after gas, one
  transaction in flight, and a 30 s mining timeout. A circuit breaker trips on 3 reverts in a row, a stuck transaction
  or a daily gas budget. A HALT file stops all sending.
- **Integrity**: the compiler is pinned (`solc 0.8.39`, paris), the lockfile is shipped, and `npm ci` installs it. The
  launch lock seals every runtime file plus the bytecode hash. The keeper refuses an executor whose on-chain runtime
  bytecode differs from the sealed artifact.

## Tests
- `npm test`: contract unit and adversarial tests plus keeper tests on an in-process EVM.
- `npm run test:fork`: the real v2 bytecode on a fork of live HyperEVM state. It covers ProjectX, HyperSwap and Nest
  pools, real HyperLend flash loans, and an end-to-end HyperLend liquidation.

## Launch checklist
1. **Wallets.** Choose a cold **owner** address and a cold **treasury** address; their keys never touch the server.
   Create a fresh hot **deployer/operator** wallet and fund it with $50–$100 of HYPE on HyperEVM.
2. **Activate HyperCore for the hot wallet.** Move a small amount of HYPE from HyperEVM to HyperCore. The
   deployment needs the one-time "big blocks" switch, which is a HyperCore action.
3. **Server.** Tokyo Ubuntu VPS plus a private HyperEVM RPC/WS, then `bash mev_bot/setup_tokyo_vps.sh`.
4. **Dry run first.** With `APEX_EXECUTOR_ADDRESS` empty, start the keeper:
   `pm2 start hyperevm_ws_keeper.mjs --name apex-hyperevm-mev -- --poll-ms 1000`.
   It prices a virtual copy of the sealed contract against live state and logs what it *would* capture
   (`state/paper/mev_bot/keeper_status.json`). Nothing is sent.
5. **Deploy.** `APEX_DEPLOY_ARMED=1 npm run deploy:live`. This switches big blocks on for the deployer, deploys
   (about 4.0M gas, which does not fit a 3M small block), switches big blocks off, and then verifies the runtime
   bytecode and every role on chain.
6. **Arm.** Add `APEX_EXECUTOR_ADDRESS` and set `APEX_MEV_LIVE_ARMED=1` in `.env`, then `pm2 restart apex-hyperevm-mev`.
7. **Stop at any time.** `touch state/paper/mev_bot/HALT` stops sending immediately. From a cold wallet, the owner
   can also `pause()` the contract on chain.

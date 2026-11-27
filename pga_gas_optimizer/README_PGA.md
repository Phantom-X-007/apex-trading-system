# PGA Gas Optimizer (Wave 18-C)

Real-time, **read-only, advisory-only** PGA tip calibration for the pure-PGA zero-SVR chains (HyperEVM `999`,
Avalanche `43114`, X Layer `196`, Flare `14`, Plasma `9745`). Pure Lane A: zero npm dependencies (Node >= 20 built-ins),
no keys, no signing, no sending. Ships with `PGA_LIVE_ARMED=0`; any other value makes the runner exit `2`.

| File | Role |
|---|---|
| `rpc_race_monitor.mjs` | Races read-only RPCs on `eth_getBlockByNumber` + `eth_feeHistory`; EWMA RTT, head-first-seen win rate, lag/stale blocks, quarantine. Six-method allowlist enforced **before** any network I/O; `redactUrl()` on every string that can be logged. |
| `pga_calibrator.mjs` | Pure exact-`BigInt` EIP-1559 Nash tip optimizer + gas-war spiral detector. No I/O, no clock. |
| `pga_runner.mjs` | CLI. Writes `state/paper/pga_gas_optimizer/fee_advisory.json` atomically + rotated `events.jsonl`. |
| `env.example` | Placeholder config (zero secrets). |
| `test/unit/pga_optimizer.test.mjs` | Unit, end-to-end and mutation-checked guard tests (`npm test`). |

## Quick start

```
node pga_gas_optimizer/pga_runner.mjs --sample                 # offline fixtures, no network
cp pga_gas_optimizer/env.example ../pga.env                    # edit RPC URLs + native prices, keep it out of git
node pga_gas_optimizer/pga_runner.mjs --once --env-file ../pga.env
node pga_gas_optimizer/pga_runner.mjs --poll-ms 1000 --env-file ../pga.env
node --test pga_gas_optimizer/test/unit/pga_optimizer.test.mjs
```

Exit codes: `0` ok, `1` no chain produced advice, `2` usage / config / armed refusal, `3` HALT file present.
`--sample` writes `fee_advisory.sample.json` / `events.sample.jsonl` (`"mode":"sample"`) so a fixture can never overwrite a live advisory.
Kill switch: create `state/paper/pga_gas_optimizer/HALT` (or the MEV keeper's `state/paper/mev_bot/HALT`): all RPC stops and a `halted:true` advisory is published.

## The math (matches `apex/mev_gas_and_pga_game_theory.py`)

```
V     = grossProfitWei - baseFeeWei * estGas            surplus before any tip
cost  = tip * estGas,   s = cost / V
P_win = f_inc * G(tip)^n                                n = competitorCount (rivals; Python's rival_count k = n + 1)
EV    = P_win * (V - cost) - (1 - P_win) * (baseFee + tip) * estGas * revertBp / 1e4
```

* `G` = one rival's tip CDF: `symmetric` (G = s, Bayes-Nash `s* = n/(n+1)`, revert-adjusted `s* * (1 + R/V)`), `empirical`
  (piecewise-linear over the median `eth_feeHistory` reward percentiles) or **`conservative`** (default: the min of both).
* The tip is searched exactly over `[minTip, cap]` (global grid + Nash/percentile candidates + integer refinement; ranges
  <= 2,048 wei are scanned wei by wei) and capped by **all** of: `maxBidShareBp` of `V`, `maxGasGwei` on the effective gas
  price, the profit floor `minNetProfitUsdMicros`, and on `999` the **2.5M-gas small-block ceiling**.
* Decisions: `BID`, `BACKOFF_GAS_WAR` (top-percentile tip surging above the tip we could profitably pay, a strictly rising
  run, 3 consecutive reverts, or >= 50% reverts over >= 4 outcomes), `REJECT_NEGATIVE_EV`, `REJECT_GAS_CAP`.
  Corrupt, stale, negative or overflowing input **throws** (`PgaInputError`); the runner turns that into `NO_ADVICE` for the chain.

## Keeper integration (zero extra RPC calls)

Read `fee_advisory.json`. Act on a tier only when **all** hold: `mode === "live"`, `halted === false`, `Date.now() <= validUntilMs`,
`chains[id].status === "OK"`, `tier.decision === "BID"`, and the file's `sha256` verifies (`verifyAdvisory` in `pga_runner.mjs`).
Use the tier at or below your opportunity's USD profit, or import `calibrate()` and feed it the advisory's `market` block for your exact profit.
To feed the gas-war detector, keepers may maintain `outcomes.json` (`{"chains":{"999":{"recentReverts":[false,true]}}}`).

## Honest limits

* `eth_feeHistory` rewards describe **all** transactions, not only rival MEV bots: they are a proxy for the rival tip CDF; `conservative` hedges by also assuming the symmetric Bayes-Nash share.
* Block-time and max-gas defaults per chain are conservative guesses, and the native token price is a static env value: verify and refresh them.
* `--sample` fixtures are synthetic, not market data. Nothing here arms, signs, sends or touches a wallet.

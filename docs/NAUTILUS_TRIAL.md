# The NautilusTrader trial, and QuantLib for options

APEX 2.0 phase 2 starts by trying two of the best existing engines against what APEX already does. **NautilusTrader** 1.231.0 is a Rust trading core with a Python API (LGPL-3.0) and a Hyperliquid adapter. **QuantLib** 1.44 is the C++ pricing library, used here through QuantLib-Python. Both are optional: `requirements-optional.txt` pins them, and nothing that runs today imports them. Install them with the Control Center job in `docs/pending/ntq_wiring.md`.

**Windows wheels (PyPI, checked 2026-11-20).** NautilusTrader 1.231.0 has `cp313-cp313-win_amd64`, about 113 MB, plus cp312 and cp314. QuantLib 1.44 has `cp39-abi3-win_amd64`, which covers Python 3.13. Both were installed and tested here on Linux Python 3.13. Nothing has been run on Windows yet.

Code: `apex/nautilus_trial/` (stages A to C) and `apex/options_ql.py`. The brief's `apex/venues/nautilus/` cannot be a package because `apex/venues.py` is a module; the wiring note explains why.

## Stage A: market data only, no keys

`python -m apex.nautilus_trial.stage_a run --minutes 10` (research job `nautilus_stage_a`). It runs two processes at once, both reading testnet quotes, trades and the L2 book for BTC, ETH and SOL:

- Nautilus's Hyperliquid data client, through a counting actor;
- APEX's recorder path: `hl_recorder.subscriptions`, `Recorder.handle` and `Tape` on the testnet URL, with a tap that logs every message before the recorder thins it.

The comparison skips the first 30 s, then covers the window both feeds recorded. It measures message counts per stream, trade coverage by trade id, gaps (more than 5 s of silence on a quote or book stream), latency (arrival time less exchange time, on the same PC clock) and reconnects. Nautilus keeps no reconnect counter, so its log is counted.

**Pass, fixed before any run.**
- Every quote and book stream arrives in Nautilus.
- Nautilus sees at least 99.9 % of the trades either feed saw.
- Nautilus has no more gaps than APEX on any stream (a gap in both is the venue's).
- Nautilus's book latency is at most APEX's + 5 ms at the median and + 50 ms at p99.
- Nautilus has no more reconnects than APEX.

Output goes to `reports/nautilus_trial/stage_a/<time>/summary.json`. This stage has not run yet: the cloud cannot reach the testnet.

## Stage B: backtest parity

`python -m apex.nautilus_trial.stage_b run [--start 2026-01-01 --end 2026-06-30]` (research job `nautilus_stage_b`). It runs the weekend fade (cluster 62; `stack_exec.fade_targets` trades it) in two engines on the same `hl_xyz.load()` bars:

- APEX: `hl_xyz.weekend_fade`, broken into legs with APEX's own helpers;
- Nautilus: the strategy `WeekendFade`, on 4-hour and daily bars stamped at their close.

The report compares legs and sides, entry and exit fills, weights, fees, slippage, funding and P&L weekend by weekend. Five differences are expected and reported separately:

- **Slippage:** APEX charges 3 × slip_bp. Nautilus fills at the bar close with none.
- **Funding:** APEX charges it. Nautilus 1.231's backtest has no funding.
- **Fees:** APEX charges the fee twice on the entry notional. Nautilus charges it on each fill's own notional.
- **Size:** Nautilus rounds quantities to the market's size increment.
- **Hindsight:** APEX enters only where an exit price exists. Nautilus cannot know that.

**Pass.**
- The same legs and sides every weekend.
- Fills equal to 1e-6.
- An unexplained gross difference of 1e-6 or less.

On synthetic bars (`tests/test_nautilus_trial.py`) all three hold. The gross difference is about 1e-7, from quantity rounding.

## Stage C: tiny testnet orders (OFF)

`python -m apex.nautilus_trial.stage_c run`. **Owner switches:** it runs only if `state/testnet/NAUTILUS_TRIAL` exists AND `HL_TESTNET_ADDRESS` and `HL_TESTNET_KEY` are set in the process, which is how stack_testnet gets them from keepalive's environment. It never reads `state/*/run.ps1`. It also starts only between :25 and :45 past the hour. `... stage_c status` shows what the gate sees.

The account is the one stack_testnet trades. stack_testnet refuses to start if it finds an order it did not make, so the trial keeps clear of it:

- **Orders:** post-only buys 20 % under the bid, about $15 each. They never fill. The risk engine refuses anything over $50.
- **Lock:** the order part holds the runners' lock.
- **Clean-up:** at the end, a sweep cancels by id any order the trial's journal names, before the lock is released.
- **Never cancel-all:** in 1.231, Nautilus's Hyperliquid cancel-all cancels every cached open order for the instrument, including stack_testnet's resting closes and stops, which reconciliation loads as EXTERNAL.

The trial runs in three phases:

1. **Orders.** Nautilus reconciles against the venue's order list (timed). It rests one order on each of BTC, ETH and SOL, cancels BTC and SOL, then kills its own process with ETH still resting.
2. **Recover.** A fresh node with no saved state reconciles. Does the ETH order come back, under which ids? It then cancels that order.
3. **Soak.** After the lock is released, a node with no orders runs 30 minutes, and its reconnects are counted.

**Pass.**
- Every venue order is reconciled at start.
- All three orders rest.
- After the kill, exactly one order rests.
- Recovery finds it and cancels it.
- Nothing is left for the sweep.

Results go to `reports/nautilus_trial/stage_c_<time>/report.json`. This stage is unverified against the live adapter; only its gate and config are tested offline.

## QuantLib: `apex/options_ql.py`

- **Pricing:** Black-Scholes on spot, Black-76 on the forward, and Deribit's inverse (coin-settled) options. A call pays max(S_T − K, 0)/S_T coins, and its coin price is D × Black(F)/S. Each comes with greeks; inverse greeks come in coin, with the premium-adjusted delta and the linear delta both given.
- **Implied volatility:** QuantLib's solver, to 1e-12 in standard deviation.
- **Volatility surface:** `VolSurface.from_quotes`. Each expiry gets QuantLib's SVI calibration, or a linear fit with fewer than 5 quotes or an RMS above 2 vol points. Expiries are joined linearly in total variance, and the surface flags calendar arbitrage.
- **Tests:** prices and greeks against hand-written closed forms to 1e-8, and inverse greeks against finite differences.

**vol_premium flag:** `python -m apex.vol_premium run --pricer ql` prices through QuantLib; the proxy stays the default. The two agree to 1e-10 except on a day with no volatility. There the proxy prices at intrinsic and books the payoff as a loss (a bug, reported in the wiring note), while QuantLib gives NaN.

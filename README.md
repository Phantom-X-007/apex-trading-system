# APEX: unified research-to-live trading system

APEX combines what worked across your trading estate (the MT5 gold EAs, FRAMA-V3, the SMC
Pine work and the crypto-bot execution stack) into one system. It does not trust a backtest
until the backtest survives walk-forward testing and overfitting checks.

**Rules generate. ML filters and sizes. Risk decides. Lifecycle harvests. Validation gates.**

See [`docs/BLUEPRINT.md`](docs/BLUEPRINT.md) for the forensic inventory and design rationale.

Agent workflow: [`AGENTS.md`](AGENTS.md), [Astra configuration](docs/AGENT_WORKFLOW.md), and [current handoff](docs/AGENT_HANDOFF.md).

Current priorities and known gaps: [project-wide operations and rules audit](docs/PROJECT_AUDIT_2026-11-12.md).

Control Center: double-click `APEX Control Center.bat` for the live dashboard and operator controls ([docs/CONTROL_CENTER.md](docs/CONTROL_CENTER.md)).

Recent completion: [testnet tracking and order gates](docs/TESTNET_TRACKING.md), [xyz opening-range research](docs/XYZ_ORB.md), and [closed-day tape compaction](docs/TAPE_COMPACTION.md).

## Components

| Layer | Module | Origin |
|---|---|---|
| Alphas | `alpha/fast_hull.py` | Port of `algo_v1.3-fast-hull` (XAUUSD M5): Hull+Donchian flip, session SL/TP/trail, 6-rung ladder. Defaults are decoded from your 7 613-pass `.opt` cache |
| | `alpha/frama_regime.py` | Port of FRAMA-V3: ADX regime switch, FRAMA trend vs Fisher mean-reversion, causal HTF filter |
| | `alpha/smc.py` | Pine SMC concepts made causal: daily bias + BoS/CHoCH + order-block/FVG pullback; SuperTrend/MACD/EMA confluence |
| Context | `features/` | Causal indicators (MT5 smoothing conventions), lag-confirmed pivots, regime classifier, GMT sessions |
| Arbiter | `ensemble/arbiter.py` | Regime-weighted merge with conflict margin; reversals handled by the owning lifecycle (fixes the crypto-bot arbiter gap) |
| Meta-model | `ml/meta.py` | Labels each signal by simulating it through the real lifecycle, then a calibrated GBM trained on purged walk-forward folds predicts p(win). Replaces direction-LSTMs |
| Risk | `risk/governor.py` | 0.5 % base risk × session weight × fractional Kelly(p) × drawdown throttle; daily-loss halt, 20 % DD kill, loss-streak cooldown, same-direction exposure cap |
| Lifecycle | `trade/lifecycle.py` | One exit engine for backtest and live: stop, TP ladder, BE, trail, profit-lock, time stop, thesis decay, structure-failure exit |
| Backtest | `backtest/` | Event-driven; next-open fills; bid/ask aware; stop-first intrabar ordering; commission, slippage, swap |
| Validation | `validation/overfit.py`, `research.py` | Walk-forward + plateau selection, CPCV purge/embargo, PBO (CSCV), PSR/Deflated Sharpe, Monte-Carlo drawdown, go-live gates |
| Execution | `execution/brokers.py` | Paper/replay, MetaTrader 5 (filling-mode detect, lot split, retries, broker-side SL), ccxt futures (reduce-only stop) |
| Live | `live/runner.py` | Reconcile → tick management → bar-close decisions, crash-safe state, JSONL journal, `KILL` file |

## Quick start

```bash
pip install -e .[dev,mt5,crypto]
pytest                                                 # 34 tests: causality, fills, sizing, purging, PBO, live replay

apex fetch --source ccxt --symbol PAXG/USDT --timeframe 5m --since 2024-06-01T00:00:00Z --out data/PAXGUSDT_M5.csv
apex fetch --source mt5  --symbol XAUUSD --timeframe M5 --out data/XAUUSD_M5.csv     # terminal must be open

apex backtest -c configs/gold_paxg.yaml --alpha fast_hull   # single alpha
apex backtest -c configs/gold_paxg.yaml                     # regime-weighted ensemble
apex wfo      -c configs/gold_paxg.yaml --alpha fast_hull   # walk-forward + gates
apex research -c configs/gold_paxg.yaml                     # all alphas → reports/research_*.json
apex meta     -c configs/gold_paxg.yaml                     # meta-labels, OOS evaluation, saves model
apex paper    -c configs/gold_paxg.yaml --replay 5000       # offline paper replay through the live runner
apex paper    -c configs/xauusd_mt5.yaml                    # paper-trade on the live MT5 feed
```

Reports (HTML tear sheets) are written to `reports/`. The journal and crash-safe state go to `state/`.

## Going live (deliberately hard)

1. `apex research` must pass every gate for each enabled alpha: OOS PF > 1.2, WF efficiency > 0.4,
   DSR > 0.90, PBO < 0.30, Monte-Carlo 95th-percentile DD < 25 %, at least 100 OOS trades.
2. Set `live.live: true` in the config **and** `export APEX_LIVE_CONFIRM=I_UNDERSTAND`.
3. `apex live -c configs/xauusd_mt5.yaml`. Create `state/<name>/KILL` at any time to flatten and stop.

Start on a demo account. Every position carries a broker-side stop that is moved as the trail
ratchets, so a crash or disconnect never leaves exposure unprotected.

# Estate ledger: every trading system on the PC, what it is, what it showed, what APEX does with it (2026-11-08)

Owner's ask: check every system and algorithm built on this PC at full depth, finish and fix what was left unfinished, and bring it into the stack.

**How "bring it over" works.** Originals are never edited: Throne and the crypto bot sit inside INTAFACED, which is read only, and the rest are the owner's own copies. Anything worth keeping is vendored or rebuilt inside APEX, fixed there, and tested on real prices with real venue costs. Each one then runs **forward in shadow** on the live hourly job, scored on the same terms as the funded books. A shadow earns capital only on its forward record, so a losing strategy cannot pull the stack down. That is the rule the current books passed under.

Earlier coverage, kept in docs/MASTER_PLAN.md section 1 and docs/THRONE_AUDIT.md, is not repeated here, only referenced.

## New this round

### TradingView work (HQ/03_TRADING/Backtests, Docs, Params_and_Algos), never read before

| Item | What it is | Finding |
|---|---|---|
| 372 optimizer exports, 98,077 settings | Strategy Tester optimizer output, mostly XAUUSD 5m and 15m on IC Markets | **99 % run with 0 % commission.** The strongest families (Unified Trading System Ultra Pro, SuperATR 7-Step, V2 Strategy, Chaos Synchronization) are profitable on nearly every setting before cost. Ultra Pro and V2 have no source on the PC, so they cannot be rebuilt or tested |
| 5 Strategy Tester workbooks with full trade lists | SuperATR (2), TTrades Daily Bias, Professional DMI, Ultra-Advanced Super-Strategy | All 0 % commission and no bar magnifier. Professional DMI: 48,861 trades at 0.0 bp each. Ultra-Advanced: 13,382 trades at 0.8 bp. Both are below any real cost. TTrades: 246 trades at +11 bp, 89 % wins. SuperATR: 86 % "wins", explained below |
| 18 Pine sources inside .docx strategy notes, plus 8 .pine files | Never extracted before | Scanned for Pine's usual backtest flaws: no `lookahead_on` in any strategy (DOM.pine, an indicator, has three). Several use pyramiding 10 |
| **SuperATR 7-Step** | Short-term trend entry, seven take-profit slices, **no stop loss** | The 86 % "win rate" counts each 10 % profit slice as a trade. Losses sit in the remainder, closed on a trend flip. Rebuilt in `apex/tv_gold.py`, cluster 211, result below |
| **Chaos Synchronization (CSS)** | EMA/SMA/HMA alignment, QQE, Bollinger short | Defects: trend switch compares ATR in dollars to 1.5; lower band misses its multiplier; size divides by ATR but the stop is 2 ATR. Rebuilt as written: **+0.39 bp a trade before cost on 1,269 development trades, Sharpe -11.9 at 10 bp. Fails** |
| Ai-gold-sense V1.1 (.mq5) | MT5 port of a Pine script | **Cannot have worked:** `iATR` and `iMA` return handles, not values, so stops and targets were sized on handle numbers; `PositionsTotal() < 0` never runs; `max_pyramiding` is never checked, so it may open a trade every tick. The Pine original joins the family test |
| algo_2025, AGBK v1.0 to v3.3 (.ex5, .set, .opt) | Owner's MT5 EAs | Compiled only, no source, except v1.3 FastHull and FRAMA, which were ported earlier (MASTER_PLAN). MT5 is outside the venue list |

### Throne, the parts the first audit did not run

| Item | Finding |
|---|---|
| Throne's retrained LSTMs (April 2026), 31 checkpoints | Training defect: labels are the next **1-minute** bar's sign, built on "Pipeline A", whose higher timeframes carry the finished bar's high, low and volume at every minute. Per-coin models trained on **488 samples (7 days)** at 48 to 54 % validation accuracy. The asset-class `model_crypto` reached 52.6 % on 40,180 samples, which is what the leak would produce. Scored live-style on October 2026 minutes in `apex/throne_lstm.py`, cluster 212, result below. Code vendored into `apex/throne/{lstm_model,pipeline_a,ti}.py` |
| `crypto_bot_strategy` (Throne #13) | A wrapper around the original crypto bot. Both of the bot's engines, breakout and continuation, only trade when the LSTM score agrees, so the bot's edge is the LSTM's |
| The bot's own learned memory (`logs/adaptive_memory.json`) | Its real demo record, 2026-03-24 to 04-03: **28 trades, 6 wins, -2.36 R** |

### The Binance crypto bot (HQ/03_TRADING/Bots/trade_bot/crypto-trading-bot)

The ancestor of Throne's copy. New parts: a coin screener that blends 60 % LSTM score with 40 % S/R and Fibonacci score and ranks coins, and its own backtester. Both inputs are measured: the LSTM is too small to pay costs (MASTER_PLAN), and Throne's S/R-Fibonacci strategy, built on the same `sr_fibo` library, lost -0.32 R a trade (THRONE_AUDIT). Only the same two checkpoints exist here, and both are in cluster 212's run.

### bak_poket (HQ/02_PLUG_OS/History/.../intake/bak_poket)

The "CNN", "transformer", "MCN" and "GAN" model files are all **one GAN that generates synthetic price data**, saved under 13 names: 5 distinct files, each a generator and discriminator. None predicts anything. The trading engine around them is empty files, except a Binance and an MT5 connector. Nothing to bring over as a strategy.

## Results

### Cluster 212: Throne's LSTMs on October 2026 minutes (`python -m apex.throne_lstm`, reports/throne_lstm_212.json)

| Model | IC next minute, live features BTC / ETH | Trades at Throne's +/-0.7 | Verdict |
|---|---|---|---|
| `model_crypto` and its two retrains | +0.014 / +0.029 | **0**: outputs never reach 0.7 | Real signal, out of sample, leak not the cause (leaky +0.013 / +0.026). Unusable as Throne trades it |
| rejected crypto retrains (3) | +0.017 / +0.021 | 0 | as above |
| per-coin BTC, ETH, `production`, `lstm_retrain` | -0.014 to +0.016 | 0 | noise |
| `original_btc_lstm` (the crypto bot's 2025-06-30 checkpoint) | +0.008 / +0.005 | 1,630 / 1,667 | **-8.6 / -8.9 bp a trade net, t -16** |

No model passes. The asset-class model carries the strongest learned signal in the estate, but at a horizon, one minute, where its expected move is a fraction of a basis point against 9 bp of cost. Its fix is a new trial: leak-free features, a 30 to 60 minute target, labels net of cost.

### Cluster 214: the gold rules made slower, with a stop (`tv_gold.report_214`)

The 5-minute versions lose because the move per trade is smaller than the cost. Registered fix: 1-hour and 4-hour bars, SuperATR with a 2 ATR stop and no stacking, CSS with its three defects fixed. Same dates, cost and bar, plus cluster 211's random-entry control.

| Rule | Development trades | Before cost a trade | Sharpe at 10 bp | Controls (95th pct) | Verdict |
|---|---|---|---|---|---|
| SuperATR, stop, 1h | 24 | **+31.7 bp** (was -7.8 at 5m) | 0.67 | random side -0.83, random long -1.32 | **Beats every control, misses the 0.75 bar.** Holdout stays locked and unread |
| SuperATR, stop, 4h | 4 | +482 bp | 1.74 | 0.65 | Passed on 4 trades, so the holdout opened: **48 trades, -11.9 bp before cost, Sharpe -0.46** against buy and hold's +37 %. Fails, holdout spent |
| CSS fixed, 1h | 99 | -12.1 bp | -2.79 | | fails |
| CSS fixed, 4h | 33 | -3.3 bp | -0.51 | | fails |

What made SuperATR better is real: a stop and a slower clock turned its sign. What it has is not yet an edge that survives a new period. Its 1-hour version is the one worth a forward record, as it never saw its holdout. It runs in shadow on Hyperliquid's PAXG perp, where it would trade, and must earn the bar there.

### PLUG X INTA (C:/Users/User/PLUG X INTA), read past the market-making kill switch

It is an exchange platform: matching, funding, liquidation, ADL, mark from depth, copy trading, TWAP. It holds no trading signal. Three parts are useful to APEX:
1. `services/svc-trade/src/algo/twap-engine.ts` and `volume-plan.ts`: TWAP, VWAP and participation slicing. APEX sends each rebalance as one taker order, and its capacity estimate (about $250k for hl_core) comes from one-sweep slippage. **Top execution port**, before size passes $100k.
2. `futures/adl-last-resort.ts`, `maintenance-ladder.ts`, `liquidation-tick.ts`: a worked model of auto-deleveraging and margin tiers. APEX's books do not model ADL yet (HL_EDGE section 29).
3. `packages/execution-arb/src/arbitrage.ts`: a cost and refusal rule for cross-venue arbitrage (no invented spread, refuse on any missing cost). APEX's cross-venue tests already follow it, and `venue_gap` failed.

### Not trading code

sovreign-ai (GMaster, a Human Design app), worldmonitor (open-source news dashboard, a possible event data source), orca (empty), EPINZZ (casino platform), AutoGPT (third-party), OpenAlgo (third-party Indian-broker platform).

### Cluster 213: the LSTM finished (`python -m apex.lstm_v2`, reports/lstm_v2_213.json)

The owner's ImprovedLSTM unchanged, retrained on BTC and ETH 2024 to 2025 with leak-free Pipeline A features and a 60-minute, volatility-scaled target. Validation on late 2025 reached IC +0.035. **On October 2026: IC -0.008 BTC and -0.011 ETH; 129 and 127 trades at +1.6 and +2.0 bp before cost, -7.4 and -7.0 after. Fails.** The crypto bot's LSTM line is now tested at one minute and one hour, leaky and not, original and retrained: the information is real at one minute and too small to pay for, and gone at an hour.

### Cluster 215: TTrades Daily Bias on gold

APEX ported the bias rule in 2026-10 (`features/structure.py`) and tested it on crypto in clusters 26 and 27. The owner's export traded it on gold. The strategy file with its exact take-profit is not on the PC, so the registered test is the bias itself: trade it at the UTC day's open, hold to the close, on PAXG. **212 development days, 50.0 % right, +3.3 bp a day before cost, Sharpe -1.38 at 10 bp, under the random control's 95th percentile (-0.31). Fails.** The export's 89 % came from a tight take-profit.

### Cluster 216: Scalp Slayer V2

Defect: it passes its stop and target to `strategy.entry(stop=, limit=)`, which in Pine price the *entry*, so it enters at once and exits on closes beyond the 20-bar swing high (target) or low (stop): a small target against a wide stop, hence 87 % wins at 0.34 win to loss in the optimizer files. As written on 5m: **106 trades, 74.5 % wins, +2.1 bp before cost, Sharpe -3.2 at 10 bp.** Fixed (stop at the swing low, target 1.5 x risk, 1h): **25 trades, -17 bp, Sharpe -0.82, under its control. Fails both ways.**

### Cluster 217: V2 Strategy (Trend Scalper V2), the optimizer files' best performer

Pullback below the fast EMA in an uptrend, Parabolic SAR under the bar, MACD histogram crossing up, above the 200 EMA; 1 % stop, 2 % target. No defect found. As written on 5m: **38 development trades, 31.6 % wins, +7.3 bp before cost, Sharpe -0.14 at 10 bp, under its control (0.55).** Same rule on 1h: 8 trades, -63 bp. **Fails.** The optimizer files show about 50 % wins at 2.9 to 1 for this name; the five V2 exports may hold tuned settings not on the PC.

### Defects read in the remaining Pine sources (before any test)

| Source | Defect |
|---|---|
| Neural Trade Grid (NTG) | Enters on `close >= close + grid_size`: **can never trade** |
| Bayesian Trend [ChartPrime] | Stop distance is 1 % of account equity in dollars, used as a price distance: $100 on gold, growing with the account |
| Refined Gold Strategy (Fast-trend-custom), Ai-gold-sense | `close > 1.5 x ATR` is always true, so the stop is replaced every bar by a 1 ATR trail; the "posterior" can go negative |
| UTQF, CSS | ATR in dollars against a fixed 1.5 decides trend or range |
| Super-Volume-AI | Its "SuperTrend" is only the upper band (SMA plus 3 ATR) |

### Cluster 211: SuperATR as the owner ran it, 5m (`python -m apex.tv_gold`, reports/tv_gold_211.json)

| Settings | Lots | Before cost a lot | Sharpe before cost / at 2 bp / at 10 bp | Random control at 10 bp, 95th pct | Verdict |
|---|---|---|---|---|---|
| Source defaults | 376 | -7.8 bp | -2.93 / -3.63 / -6.18 | -17.2 | fails before cost |
| Owner's tuned run (slow averages, 5 stacked lots) | 672 | **+6.6 bp** | **1.08 / 0.75 / -0.56** | -24.9 | fails at 10 bp |

The owner's tuning found something that roughly pays at 2 bp, about IC Markets' raw cost, but it was tuned on these same dates and that broker is off the venue list. At Hyperliquid's 10 bp it fails. Cluster 214's slower, stopped version is the one carried forward.

(more results filled in as each test finishes)

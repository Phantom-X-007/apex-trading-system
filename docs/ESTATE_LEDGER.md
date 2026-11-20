# Estate ledger: every trading system on the PC, what it is, what it showed, what APEX does with it (2026-11-08)

Owner's ask: check every system and algorithm built on this PC at full depth, finish and fix what was left unfinished, and bring it into the stack.

**How "bring it over" works.** Originals are never edited: Throne and the crypto bot sit inside INTAFACED, which is read only, and the rest are the owner's own copies. Anything worth keeping is vendored or rebuilt inside APEX, fixed there, and tested on real prices with real venue costs. Each one then runs **forward in shadow** on the live hourly job, scored on the same terms as the funded books. A shadow earns capital only on its forward record, so a losing strategy cannot pull the stack down. That is the rule the current books passed under.

Earlier coverage, kept in docs/MASTER_PLAN.md section 1 and docs/THRONE_AUDIT.md, is not repeated here, only referenced.

## Task list (owner, 2026-11-08: check everything at full depth, fix what is weak, combine pieces into new strategies, bring them into APEX live)

Status: DONE, NEXT, OPEN. Worked top to bottom. Each test is registered before its result and counted in FIRM_TRIALS.

**A. Find and read everything**
1. DONE. Machine scan: 23,112 code files, 13,361 distinct, 66 hold strategy logic (scratchpad strategy_files.tsv), listed below
2. DONE (exits in cluster 221). Throne's untested parts: `smart_exit_manager` (502 lines), `hft_wrapper` (782), `lstm_sub_strategies` (829), `optimizer/engine` (480)
3. DONE (cluster 222 and below). Remaining Pine: UTQF (rest), KIO_SEER_ALPHA, DTFX-Fib-Zones, Scalper + DD limits, state_of_the_art and its optimizer, AI-Gold-sense (Pine), Enhanced_Trading_Strategy. Indicators only: Mxwll, Candle-patterns, DOM, Ghost-Tange, Lorentzian-ML
4. DONE. Crypto bot versions: crypto-bot-binance `live_trading.py` (3,152 lines, its own variant), crypto-bot-NEW, -NEW1, -PYDANIC, "befor edit with default sizing": diff the logic that differs (continuation add-ons, thesis decay, sizing)
5. DONE. ai-trading-robot `order_generator.py` (1,729), `signal_validator.py`, `momentum_indicators.py`
6. DONE. Written plans: Docs/AI Trading Bot - Complete Project Context.md, THRONE_PHASE3_STRATEGY_DEPTH.md, ULTRADEX_MEETING_BRIEF.md, research & Plan (Alur Algoritma, Research robot trading PDFs), the n8n agent workflows
7. DONE. Not trading: sovreign-ai, worldmonitor, orca, EPINZZ, AutoGPT, OpenAlgo

**B. Fix and strengthen what is weak**
8. DONE. SuperATR (211, 214, 219, 220), CSS (211), TTrades (215), Scalp Slayer (216), V2 (217), eight more entries screened (218), the LSTM line (212, 213)
9. DONE (cluster 221, fails). Throne momentum, the closest of Throne's seven (gross +0.067 R, net -0.001 R): its own smart exit manager and partial exits, never tested
10. DONE (cluster 237, none passes). Any rule from tasks 2 to 5 with an entry that carries direction gets the same treatment: slower clock, a real stop, then breadth

**C. Combine pieces into new strategies**
11. DONE. SuperATR on many markets (219): passed development and holdout on 10 coins; on 21 fresh coins Sharpe 0.38, beats random, fails the bar
12. DONE (cluster 223). superatr_breadth beside the funded books: correlation and the stacked return on shared dates, before any capital question
13. DONE (slicing); ADL NOT AVAILABLE, see below. Execution pieces: PLUG X INTA's TWAP and participation slicer into `desk/execution.py`; its ADL and margin-tier model into the stack's margin check

**D. Into APEX live**
14. DONE. `apex/fund/estate_shadow.py` on both hourly jobs: superatr_stop_1h (PAXG perp) and superatr_breadth (10 perps), forward from 2026-11-09
15. DONE. Show the estate shadow in `hl_status` and `hl_scoreboard`; alert on its faults; add its parts to `apex/registry.py`

**E. Round three (owner, 2026-11-08: "only trade certain strats when the market conditions are good", run Throne's strategies, rebuild Bayesian)**
16. DONE (none passes). Throne's seven in the lab design, judged on 2020-23 and 2026 both (cluster 228, `apex/throne_lab.py`)
17. DONE (fails). Bayesian Trend rebuilt three ways, 18 variants (cluster 230, `apex/bayes_v2.py`)
18. DONE (passes). The vol-targeted trend mode as a blend of lengths, one shot on 2020-23 (cluster 231); forward as `bayes_band`, in stack_lab
19. DONE (fails). Regime gate: each strategy only in its own good form, or only in the market states it suits (cluster 229, `apex/regime_gate.py`)
20. DONE (passes). bayes_band unchanged on 20 fresh perps, 2020-23 (cluster 232)

**F. Round four (owner, 2026-11-08/09: "max out", "deploy more", "more creative and building ones"; 18 agents, then 5 more)**
21. DONE (passes). bayes_band unchanged on 30 more unseen Binance perps 2020-26, delisted coins kept (cluster 238b, `apex/bayes_fresh2.py`): 0.63 vs control p95 0.15, 29 of 30 coins up, 2025 a losing year (-13.7 %)
22. STOPPED. Cross-venue funding spread (239) would repeat cluster 46 (venue_gap, holdout -1.69); only a maker or OKX version would be new
23. DONE (fails). Sleeve allocators: inverse vol, risk parity, a 20 % vol book (cluster 240, `apex/meta_alloc.py`); fixed weights stay
24. DONE (fails). Hour of day (241, `apex/hour_season.py`): late-US drift of 4 to 8 bp, under one round trip
25. DONE (fails). Open interest against price (242, `apex/oi_div.py`): build 1.63, test 0.60, 2026 -1.25; 22-24 %/yr of cost
26. DONE (fails). BTC leads alts (243, `apex/lead_lag.py`): real before cost, negative after
27. DONE (fails). Liquidation-cascade fade (244, `apex/cascade_fade.py`): 2020-23 1.48 vs p95 0.45, 2026 0.00; the squeeze mirror loses everywhere
28. DONE (fails). Crypto pairs (245, `apex/pairs_arb.py`): 2 of 55 pairs cointegrated on build, negative everywhere
29. DONE (fails). Long on a Binance listing notice (246, `apex/listing_long.py`): the jump is over before the first full hour; 20 and 1 held events
30. DONE (fails). alt/BTC trend (247) and BTC-residual trend (248) on bayes_band's chassis (`apex/trend_spread.py`): pass 2020-23, lose in 2026
31. DONE (fails one check). Vol-managed bayes_band (249, `apex/vol_band.py`): Sharpe up in all three periods and the longest drawdown halved, but max drawdown on test -20.3 % vs -19.6 %, so not adopted
32. DONE. Crash stress test of the five stacks (reports/stress_238.md): no kill or liquidation as held; flipped books trip the 8 % day kill in stack_max and stack_lab. Fixed: sleeves' net crypto and xyz capped at 0.10, stack_max margin target 0.70 with an hourly check, weekend fade sized so a 15 % move costs 4 % and held to the exit
33. DONE. Audit fixes: estate records append-only, every rule held to its market, funding/FAILED/margin alerts, stale coins (TON) skipped, live gate fails closed, ccxt kept from signing its own referrer and builder-fee actions, a hermetic hl_status test, `apex.dashboard`, `apex.live.testnet_check` (one command for the owner's signed testnet order)
34. PARTLY DONE (2026-11-20, built OFF; wiring in docs/pending/ledger2_wiring.md). (a) bayes_band in the forward ledger: a `registry` line that can only add a book, written by `ledger.registry_change`, read by `ledger_verify`; old chains verify unchanged, a chain with the new line verifies (tests/test_ledger.py `test_task34_*`); it joins only when the owner or main agent runs the one-off call, after the band numbers are filled in (OPEN: annual and vol of the registered record). (b) ADL estimate: `apex/adl.py`, alert only, formula and bands UNVERIFIED, docs link a placeholder; the hl_status call is in the wiring doc (OPEN until it is added). (c) Maker version of 46/243: the tape holds trades, bbo and depth and maker_exec already fills from them, so the registration draft is docs/pending/maker_46_243.md with `apex/maker_46_243.py`; a verdict waits for 8 weeks of tape and 30 decision times, and 46's Binance leg cannot be modelled. (d) Throne hft_wrapper test: BLOCKED until the tape holds 8 weeks (from 2027-01); reminder in the wiring doc
35. DONE (owner, 2026-11-09). stack_max runs eight parts: carry and unlocks netted (full_stack_n targets), the HYPE hedge, the weekend fade, trend, ML, macro and bayes_band at 0.12. The added sleeves give way to the stress-sized fade in the margin fit. Margin target 0.80 (owner; the stress test suggested 0.70), hard cap 0.90 kept. reports/stack_full_250.md: every registered stack reproduced exactly; 108 configs and 4 weightings on the seen ten months, none distinguishable (worst-half Sharpe all within one standard error), so fixed weights and the live config stay. The fade crash limit (4 % now; 6 % adds about 6 %/yr) is for the owner after a few real fade weekends
36. READY, needs the owner. `APEX_STACK_TESTNET=stack_max` plus `python -m apex.live.stack_testnet --loop` runs a testnet copy with real fills beside the paper book; needs a funded testnet account and an API wallet

**G. Round five (owner, 2026-11-16: "statistical arbitrage across all on Hyperliquid, cross asset, creative pairs; build and test it")**
37. DONE (fails). Cross-asset spreads on builder markets (254 `xa_pairs`, 255 `xa_pairs_gated`, `apex/statarb.py`, HL_EDGE section 72): commodities, indices, an index against its megacap basket, currencies and sector peers; development -1.99 and -0.47, both under zero before cost, holdouts locked. Both run forward on paper from 2026-11-16
38. DONE (fails, with a lead). Gated same-asset gaps (256 `twin_gated`, 257 `lever_gated`, HL_EDGE section 74): twin gaps close, Sharpe 1.80 before cost, -0.20 after; lever drift does not. Next: resting-order execution for twin gaps on the tape once it holds four weeks
39. DONE (owner, 2026-11-16). `stack_all` (HL_EDGE section 73): stack_max plus the two chassis rules, its own paper record, and the testnet account switched to it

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

### Clusters 219 and 220: SuperATR across many markets, a combination built from what held up

Cluster 214's piece that beat its controls, run as one book. 10 coins (data/m1), equal weight, 9 bp. **Development 2024-01 to 2025-06: 1,459 trades, Sharpe 0.92 against a control 95th percentile of 0.31. Holdout 2025-07 to 12: Sharpe 1.06, +12.0 %.** Over both, +23.8 % a year at 25 % volatility, drawdown -12.6 %, correlation -0.07 with a trend book on the same coins and 0.01 with holding them. DSR at 216 trials 0.007 under the firm's spread, PSR 0.93.

The check that matters: **21 fresh Hyperliquid coins never used (cluster 220), 2024 to 2025: Sharpe 0.38, 2024 1.18 and 2025 -0.33, 15 of 21 positive before cost, against a control 95th percentile of -0.08. Fails the 0.75 bar.** The effect beats random on new coins but is weaker than the first ten showed. superatr_breadth runs forward in the estate shadow from 2026-11-09 with that expectation, no capital.

### Tasks 2 to 6 and 13, read in full

**Throne HFT wrapper.** Needs tick VPIN and order-book imbalance at 5, 25 and 50 levels. APEX's own tape starts 2026-11-06, too short to test. The same signals failed as `depth_skew` (cluster 206) and in the positioning tests. It is scored once the recorder holds 8 weeks.

**Throne LSTM sub-strategies (4).** They fire on LSTM scores beyond 0.30 to 0.80. `model_crypto`'s largest output over five weeks of October 2026 minutes is **0.103** (median 0.05), so **none of the four can ever trade on it.** Rescaled to fire, they would trade the same small signal clusters 212 and 213 measured.

**Crypto bot versions.** One lineage, not separate strategies: crypto-bot (20 files), then crypto-bot-binance (adds a feature contract, a parity check and telemetry), then NEW1 (47), then NEW (62), the version Throne wraps. The parity check compares feature names and order, not timing, so it could not see the leak. **Defect: the contract says the model was trained on BTC futures only and allows BTCUSDT live, yet the multi-coin trader and screener run it on many coins.**

**ai-trading-robot.** `signal_generator.py` holds three complete rules (momentum, reversion and breakout consensus, screened in cluster 218, all fail); its swing and scalping modes are empty. `order_generator.py` and `signal_validator.py` are plumbing with Kelly sizing; APEX's Risk Officer covers the gates, and APEX sizes by volatility because Kelly on an estimated edge over-bets.

**Unified platform's `sovereign_signal_aggregator.py` (1,022 lines, not seen before).** Eleven weighted sources. **The top-weighted one, "Lead-Lag (Binance to MT5)", is broker stale-quote arbitrage, outside the house rules and the venue list.** The rest are signals tested one by one (order flow, microprice, BTC to ETH lead, LSTM, S/R and Fibonacci, technicals), and voting them together is cluster 32, which failed. Its one idea, weighting each source by its own hit rate, is in task 12's combination work.

**Remaining Pine.** State-of-the-Art is an unfinished template: its long condition is `true`, and its long target sits below the entry. KIO_SEER_ALPHA rests on a Lorentzian kernel it switches off (`use_kernels = false`). DTFX is SMC structure, the family clusters 26 and 27 failed against random entries. The rest are indicators. **Cluster 222** screened the last two complete rules: UTQF fails (+2 to +4 bp, inside every control); **Scalper + DD clears on BTC (27 trades, +108 bp a trade at 24 h, t 2.62, control 76) and just misses on ETH (20, +122 bp, t 2.0, control 127)**: one market of three, so no rebuild. It is the one estate entry worth a wider test across many coins, as its own registered trial.

**Written plans.** Throne Phase 3 and the AI-trading-bot task log describe code already covered. **UltraDEX brief:** a plan to make markets and arbitrage on a zero-fee DEX. Not on the venue list, no data here, so it is the owner's call. It matters because several verdicts above turn on cost: at a true 0 bp, the BTC to ETH lead (cluster 7) and the owner's tuned SuperATR at 5 minutes (+6.6 bp an entry) change sign. The brief's own red flags (whether zero fees last, real depth, an API) come first.

**Execution pieces from PLUG X INTA.** Slicing is in `apex/desk/execution.py`: an order above `slice_usd` goes out as up to five children 12 seconds apart, each with a fixed id and a fresh mid; on for the testnet runner above $50k, off on paper. **Its ADL module is exchange-side policy that refuses to act without owner parameters and has no ranking model, so there is nothing to port.** APEX still needs Hyperliquid's own ADL ranking (profit times leverage): the carry book's winning shorts in a squeeze are the first positions it picks. Open risk item.

### Cluster 223: the SuperATR basket beside the funded carry book (shared dates 2024 to 2025, all seen)

| Basket | Correlation with binance_carry | carry alone | carry + 0.25 basket | carry + 0.5 basket |
|---|---|---|---|---|
| the 10 coins the rule passed on (219) | 0.06 | Sharpe 1.08, +10.9 % | **1.39**, +16.8 %, DD -14.1 % | 1.38, +22.8 % |
| 21 fresh coins (220) | 0.08 | 1.08 | **1.08**, +13.3 %, DD -17.1 % | 0.93, +15.7 % |

The benefit appears only with the coins the rule was found on. With fresh coins it adds return and drawdown but no Sharpe. So nothing joins the funded books on this; superatr_breadth's forward record from 2026-11-09 decides.

### Cluster 221: Throne's own exit management (`python -m apex.throne_exits`, reports/throne_exits_221.json)

The same entries as cluster 30 (the fixed-exit column matches it to the fourth decimal), managed by each strategy's profile from `throne/execution/smart_exit_manager.py`: breakeven, a trail at a share of the best move, a partial close, a time exit.

| Strategy | Trades | Net R fixed (30) | Net R smart | Control smart |
|---|---|---|---|---|
| momentum | 6,788 | -0.001 | **-0.056** | -0.050 |
| breakout_rr125 | 10,079 | -0.136 | -0.127 | -0.133 |
| liquidity_sweep | 8,823 | -0.179 | -0.176 | -0.142 |
| scalping | 24,702 | -0.130 | -0.140 | -0.153 |
| trend_continuation | 7,325 | -0.201 | -0.222 | -0.224 |
| sr_fibo | 17,239 | -0.316 | -0.304 | -0.277 |
| mean_reversion | 59 | -0.496 | -0.481 | -0.256 |

**None passes. Momentum, the closest, gets worse: its 8-bar time exit cuts the winners.** Under the smart exits every strategy sits by its random-direction control. Exits reshape losses; they cannot make edge an entry lacks. Throne's strategies keep running in the forward shadow (`apex/desk/shadow.py`) as before.

### Cluster 224: Scalper + DD as a BTC-only rule, on BTC history it never touched

The owner asked for it on BTC alone, as some rules are built for one market. Choosing BTC because it cleared there (cluster 222) is choosing after the result, so the screen's dates cannot test it. Registered test: BTC perp 1-hour bars **2020-01 to 2023-12**, unseen by this rule; entries as the Pine source; its own 2 % target and 3 % position drawdown stop; 9 bp. **57 trades, +6.8 bp net, t 0.21, Sharpe 0.11, against a random control's 95th percentile of 0.74. Fails.** By year -31, +66, +3.5, -9 bp. ETH on the same dates for information: +0.5 bp, t 0.02. The 2024 to 2025 result on BTC was chance.

**Design market.** Each estate rule now records the market it was written for (`estate_screen.DESIGN_MARKET`, `estate_shadow.RULES[...]["market"]`), and the shadow refuses to score a rule on another one. Gold rules (SuperATR, CSS, TTrades, Scalp Slayer, V2, Refined Gold, UFATF, UTQF) were tested on gold; crypto rules (the crypto bot, ai-trading-robot, Throne's set) on crypto. None failed for being run on the wrong market.

### Cluster 225: the strategy lab, every rule rebuilt and judged on years none had seen (`python -m apex.strat_lab`, reports/strat_lab_225.json)

The owner asked for every strategy to be tweaked and made smarter. 14 families x 2 clocks (1h, 4h) x 3 exits (ATR bracket 2/4, 2 ATR stop then 3 ATR trail, fixed hold) x 3 filters (none, with the 200-bar trend, calm markets) = **252 variants, chosen on 31 coins in 2024-25, then the best of each family run once on 14 coins in 2020-23**, beside 100 random-entry baskets through the same exit and filter.

| Family | Best rebuild | Build 2024-25 | **Test 2020-23** | Control 95th pct | A year | Drawdown | Verdict |
|---|---|---|---|---|---|---|---|
| **bayesian_trend** (ChartPrime) | 4h, bracket, with-trend | 1.89 | **1.45** | 0.68 | +21.4 % | -11.7 % | **PASS** |
| **scalp_slayer** | 4h, trail, calm | 1.41 | **1.30** | 0.95 | +9.2 % | -5.5 % | **PASS** |
| **super_volume** | 4h, hold, with-trend | 1.88 | **1.12** | 1.03 | +13.8 % | -6.2 % | **PASS, narrow** |
| **scalper_dd** | 1h, 24-bar hold | 2.77 | **0.88** | 0.58 | +4.3 % | -5.6 % | **PASS** |
| **robot_momentum** | 4h, trail, calm | 1.84 | **0.81** | 0.78 | +17.9 % | -25.3 % | **PASS, narrow** |
| utqf | 4h, trail, calm | 1.93 | 0.74 | 0.74 | | | fails |
| refined_gold | 4h, hold, trend | 0.33 | 0.73 | 0.84 | | -55 % | fails |
| robot_breakout, superatr, css_fixed, ufatf, linreg, robot_reversion, v2 | | | 0.25 to -0.23 | | | | fail |

Fourteen families tested at once would give fewer than one false pass by chance, and five pass. The build-to-test drop (scalper_dd 2.77 to 0.88) is the selection the lab exists to measure. The five are mostly independent: correlations -0.07 to 0.42, the highest between scalp_slayer and robot_momentum. **Equal-weight blend: test Sharpe 1.85, +13.3 % a year, drawdown -5.2 %; correlation with the funded carry book 0.08.** The blend's weights were set after the test, so it is forward only. DSR of the single best build result over the grid: 0.76.

What made the difference: the source rules ran on clocks too fast for their costs with no real exits. On 4-hour bars with an ATR stop, and trading only with the trend or in calm markets, several carry direction on years they never saw.

**Into APEX live:** `apex/fund/estate_shadow.py` scores all five and the blend on 20 Hyperliquid perps from the venue's own 1-hour candles, from 2026-11-09, verdict at 26 weeks under the lab's bar. The verdict-time control is built from the start date only (fixed 2026-11-08).

### Cluster 226: the same lab on gold (`python -m apex.strat_lab --gold`, reports/strat_lab_226_gold.json)

Built on PAXG 2024-06 to 2025-02, tested once on PAXG 2020-08 to 2023-12. **None passes.** Best: refined_gold, a rule written for gold, 4h bracket calm: test 0.41 against a control of -0.14, under the 0.75 bar. One market gives each variant 13 to 320 trades, and 2020 to 2023 gold was mostly range. superatr_stop_1h keeps its forward record on the PAXG perp.

### stack_lab: the lab's five rules stacked beside the funded book, as paper orders

`stack_exec.hourly(lab=True)`, state in `state/hl_core_exec/stack_lab`: full_stack_c (capped carry, HYPE hedge, weekend fade) plus the five lab rules as one sleeve at 1.0 of capital, each family a fifth and each of the 20 coins a fixed slot of that (`estate_shadow.lab_extras`), so a coin without fresh bars never levers up the others. The automatic margin fit trims the fade first, then this sleeve, then carry. On both hourly jobs and in hl_status. First live cycle 2026-11-08: traded, margin use 0.46, nothing trimmed, hedge exact; the sleeve held 9 coins, net short. Paper only; the lab's verdict stays in the estate shadow.

### Cluster 227: the five lab rules, unchanged, on 2026 (the locked year, spent once for this)

The five exactly as chosen in cluster 225, on the 20 Hyperliquid coins, Binance 1-hour bars 2026-01 to 2026-10 (October to December 2025 for warm-up only), 9 bp, 100 random-entry baskets each.

| Rule | Trades | Sharpe | Total | Control 95th pct |
|---|---|---|---|---|
| bayesian_trend | 366 | 0.59 | +5.0 % | 1.27 |
| super_volume | 117 | 0.31 | +1.5 % | 1.27 |
| scalp_slayer | 185 | -0.57 | -2.4 % | 0.83 |
| scalper_dd | 187 | -0.97 | -3.8 % | 1.55 |
| robot_momentum | 923 | -1.92 | -21.6 % | 0.59 |
| **blend** | | **-1.06** | **-4.3 %**, DD -7.1 % | |

**All five fail 2026.** Across three separate periods: strong in 2024-25 (where they were chosen), passing in 2020-23, failing in 2026. That is an edge that comes and goes with market conditions, not a durable one, and random entries through the same trend filter did well in 2026's market. bayesian_trend is the one positive in all three (1.45 in 2020-23, 0.59 in 2026) and the one to watch. The forward records registered before this result keep running to their verdict, unchanged, as dropping the losers now would be choosing after the result. **stack_lab stays on paper as a demonstration that the stacked book runs; it is not expected to add return, and nothing of the lab goes near real money on this evidence.**

### Cluster 228: Throne's seven in the lab (`python -m apex.throne_lab`, reports/throne_lab_228.json)

The lab's grid (126 variants) on Throne's entries, chosen on build, judged on 2020-23 and 2026 (warmed up on build's last three months, as 227).

| Strategy | Build (design) | 2020-23 (p95) | 2026 (p95) |
|---|---|---|---|
| momentum | 1.47 (4h trail calm) | 0.55 (0.50) | -2.24 (0.33), -34.6 % |
| scalping | 0.94 (4h trail calm) | 1.10 (0.70) | -0.94 (0.40) |
| breakout_rr125 | 0.88 (4h hold calm) | 0.34 (0.38) | -0.34 (1.11) |
| liquidity_sweep | 0.71 (4h hold trend) | 0.96 (0.95) | -0.20 (1.64) |
| sr_fibo | 0.58 (4h trail calm) | 0.23 (0.73) | 0.72 (0.60), +9.8 % |
| trend_continuation | 0.34 (1h trail calm) | 0.28 (0.42) | -0.54 (0.83) |
| mean_reversion | 0.25 (4h bracket calm) | -1.41 (0.86) | -0.69 (1.69) |

**None passes both.** Scalping and liquidity_sweep pass 2020-23 and fail 2026; sr_fibo the reverse. The same shape as the lab's five: rule entries
that worked in the 2024-25 and 2020-23 markets fail in 2026's falling one. A first launch without the 2026 warm-up was stopped before any result.

### Cluster 230: Bayesian Trend rebuilt (`python -m apex.bayes_v2`, reports/bayes_v2_230.json)

18 variants (cross with a slower-clock agreement, band, vol-targeted band; lengths 30/60/120; 4h or 1d). Build chose cross_mtf 30 4h (1.50):
2020-23 0.851 against a control of 0.855, 2026 -2.05 (-19.7 %). **Fails.** Read for the record, not for choice: every vol-targeted band variant on
4h was positive in 2026 (0.90 to 1.09), and that mode was third on build. A first run had 2026 cold (no warm-up); its numbers are kept in the report.

### Cluster 231: the vol-targeted trend book, one shot on 2020-23 (reports/bayes_band_231.json)

Registered after reading build and 2026 (so neither is evidence), before 2020-23: band_vt on 4h, equal blend of lengths 30, 60 and 120 (no length
picked), 9 bp a round trip. Funding was not in the first run; Binance's public archive was then fetched for 2020-23 (data/funding_early, all 14
coins) and the run repeated with it. The funded run is the verdict.

| | Sharpe | Annual | Max DD |
|---|---|---|---|
| 2020-23, with funding (control 95th pct 0.91) | **1.07** | +28.9 % | -19.6 % |
| by year | 2020 +38.9 %, 2021 +35.6 %, 2022 +11.6 %, 2023 +29.6 % | | |
| 2026 (seen when picking) | 1.02 | +28.0 % | -22.4 % |
| 2024-25 build (seen; 8 of 31 coins have no funding file) | 0.47 | +9.9 % | -19.9 % |
| 2020-23 without funding | 1.23 (control 0.95) | +33.3 % | |

**Passes.** The only estate rule positive in all three periods, and up in 2022's bear market because it holds shorts. The control keeps each
coin's long and short time and turnover and only moves the timing, so a long bias in a rising market cannot pass it. Its last 60 days on
Hyperliquid's own candles: -2.7 %. Forward as `bayes_band` in the estate shadow from 2026-11-09 (verdict at 26 weeks), and a sleeve of stack_lab.

### Cluster 232: bayes_band unchanged on 20 perps it never saw (reports/bayes_band_232.json)

Registered before the data was read: SOL AVAX DOT UNI AAVE NEAR FIL MATIC ALGO VET THETA XTZ ZEC DASH COMP SNX MKR SUSHI AXS SAND, Binance
USD-M 1-hour bars and funding 2020-01..2023-12 from Binance's public archive (data/lab/fresh2020, data/funding_early), each from its listing.

**Sharpe 1.20 net of 9 bp and funding, against a random-timing 95th percentile of 0.30; +26.8 % a year, max DD -20.4 %.** By year: 2020 +7.9 %
(most coins listed mid-year, cash before), 2021 +46.8 %, 2022 +12.2 %, 2023 +37.9 %. Passes. Beside binance_carry on 1,004 shared days (seen):
correlation 0.22; carry 1.34 alone, 1.40 with the trend book at a quarter or half its risk.

**What it does not clear:** deflated over the firm's 231 trials at their Sharpe spread, DSR is 0.013 on the fresh coins (from 2021), 0.001 on
2020-23, 0.07 on 2026. It passes every test registered for it, on four sets of dates and coins, but the firm has searched too much for any
backtest alone to prove it. The forward record decides; no capital before its verdict and the owner's decision.

### Cluster 229: trade a strategy only when conditions suit it (`python -m apex.regime_gate`, reports/regime_gate_229.json)

The owner's idea, two ways: own_form (trade only while its last 90 days made money) and market_state (BTC trend x volatility, allowed states
learned on build). 22 candidates, each against 200 random gates at the same on-rate. **No candidate passes with either gate, and both gated books
are worse than ungated on 2020-23** (own_form 1.04, market_state 1.15, against 1.55) without rescuing 2026 (-2.13 and -1.58 against -2.03).
Switching these rules on and off does not find their good periods. What did work across periods is a rule that changes sides with the market
(bayes_band), which is the regime-awareness built into the strategy rather than bolted on. Build had only 34 days of falling, quiet market, so the
state map could not learn the market 2026 turned out to be; that is a real limit of a two-year build, reported, not fixed after the fact.

### Cluster 235: every entry rule on the trend-book chassis (`python -m apex.chassis_lab`, reports/chassis_lab_235.json)

The hypothesis after 231: the entries were not empty, the lab's chassis (fixed ATR exits, equal size) was wrong for a changing market. All 21
entries (14 lab, 7 Throne) on bayes_band's chassis: hold the last signal's side, size to 40 % vol, filter none or trend (56 variants, chosen on
build), judged on 2020-23 and 2026 against 100 random-timing controls.

**Two pass both, thinly:** robot_breakout (4h trend): test 0.99 (p95 0.60) +29 %/yr, 2026 1.10 (p95 1.05) +33 %/yr; refined_gold (4h trend):
test 0.88 (0.76), 2026 0.79 (0.77). Each clears its 2026 control by 0.02 to 0.05. Test-only passes: robot_momentum 0.79, scalping 0.83,
superatr 1.06; bayesian_trend's raw cross held this way passes 2026 only. **The 18-entry book passes test (0.90 vs 0.85) and fails 2026
(0.30 vs 0.54).** The chassis lifts several entries on 2020-23 and partly supports the hypothesis; it does not make the rules durable. 21 entries
judged with no deflation, so two marginal passes is only a little above chance. Both run forward as chassis_* records in the estate shadow
(no capital, in no stack); their last 60 days on Hyperliquid candles: -1.6 % and -0.9 %.

### Cluster 234: how big bayes_band should be beside carry (`python -m apex.band_sizing`, reports/band_sizing_234.md)

A proposal on seen dates (2024-01 to 2026-09), not evidence. Correlations: band with carry 0.22 (rolling 90-day -0.27 to 0.64), with hype_carry
-0.02, with the weekend fade 0.03. Carry alone: Sharpe 1.34, 13.7 %, bootstrap 95th pct DD 19.0 %. With band at 0.12 of equity (about 20 % of
risk): 1.40, 15.6 %, 19.6 %. Risk parity (band about 0.47): 1.45, 24.3 %, 24.9 %, at the 25 % gate. At 1.0, as stack_lab first held it: 1.09,
30.2 %, 40.8 %, and the margin fit keeps only 0.29 of a weekend fade. **Proposal for the owner:** no capital before the 26-week verdict
(2027-05-10); if it passes, 0.12 of equity with a 0.25 gross cap; kill to zero on a 25 % drawdown of its own record or a failed verdict; cut to 0.05
for review if its 90-day correlation with carry passes 0.6. stack_lab's paper sleeve now runs at 0.12 (`stack_exec.STACK_BAND_WEIGHT`).
The proposal's numbers were set after the first run's table, as the code says.

### Cluster 237: the last direction-carrying bot rules, task 10 (`python -m apex.bot_rules`, reports/bot_rules_237.json)

Six rules not yet tested, from the Binance crypto bot (crypto-bot-NEW breakout engine and contextual score, LSTM gate removed) and
ai-trading-robot (signal_generator's momentum, reversion and breakout votes as written; momentum_indicators' consensus). Each through the lab
grid and the trend chassis (24 variants, 144 in all), chosen on build, judged on 2020-23 and 2026. **None passes.** Closest:
robot_breakout_vote (long only, 4h hold trend) test 1.37 (p95 1.00), 2026 1.35 under its control 1.63; bot_breakout test 0.74 (0.81), 2026
1.53 (0.50). The same edge that comes and goes. **Defects in the source:** the bot's breakout engine can never fire (sr_fibo.get_all_levels
splits levels at the last close, so close > resistance + 0.2 % is impossible; the port judges against the previous bar's levels), and the
robot's Donchian breakout condition includes the current bar, so it never fires. Not ported, no entry of their own: continuation add-ons and
thesis decay (LSTM-driven), crypto-bot-binance's zone logic (direction from the LSTM; the rest is the sr_fibo bounce tested as Throne sr_fibo),
signal_validator and order_generator (plumbing). Throne's hft_wrapper, lstm_sub_strategies and sovereign_signal_aggregator exist only inside
INTAFACED and were not opened.

### Cluster 233: bayes_band beyond crypto (`python -m apex.bayes_nonc`, reports/bayes_nonc_233.json)

The fixed design on gold, stocks, indices and commodities. **Fails in every group:** PAXG 2020-23 (spot, no perp then) -0.11; Hyperliquid's
PAXG perp 2025-04..2026-11 0.63 against a control of 0.60, no better than holding gold (0.62); xyz:GOLD 2026 0.16; 45 xyz stock, index and
commodity markets in 2026 -0.70 (18 of 45 positive; still negative at growth-mode fees). Hyperliquid keeps only about 5,000 hourly candles,
so its own 4-hour candles were used; delisted xyz markets return nothing, so the basket is survivors only; stock oracles barely move at
weekends. **bayes_band is a crypto rule**: `estate_shadow.MARKET_OF_RULE` says so and its sleeve trades only the 20 crypto perps.

### Cluster 236: bayes_band stress and live fidelity (`python -m apex.bayes_band_audit`, reports/bayes_band_audit_236.json)

Reproduces 0.465 / 1.067 / 1.015 / 1.195 (build / test / 2026 / fresh) exactly, then stresses the fixed design; nothing re-picked.
- **Costs:** Sharpe stays at or above 0.75 up to 26 bp a side on 2020-23, 41 bp on fresh coins, 18 bp on 2026 (design pays 4.5). Turnover 27 to
  55 times a year; funding takes 1.2 to 4.4 % a year; funding x1.5 costs at most 0.08.
- **A plateau:** target vol, thresholds (0.55 to 0.65) and drift (0.1 to 0.5) move held Sharpes by 0.06 at most; 4h to 6h clocks agree; a 2h clock
  breaks on 2026 (0.43), so the fast side is the fragile one.
- **What it is:** a long-trend book. Long side Sharpe 1.37 on 2020-23, short side about zero except 2026 (0.46). Strong with BTC above its 200-day
  EMA (1.59 to 1.85), weak below (0.28 to 0.45, but 0.86 in 2026). No coin carries it: worst leave-one-out 0.99 / 1.11 / 0.93. Longest drawdown
  497 days on 2020-23, long for its Sharpe.
- **Execution:** first-hour fills cost 1 to 2 bp per unit of turnover; a one-bar delay costs 0.06 to 0.08 Sharpe.
- **Live fidelity:** Hyperliquid candles against the Binance backtest, June to October 2026: signs agree 98.3 %, weight correlation 0.986,
  daily return correlation 0.998. Two faults found and fixed: live decided on an unfinished 4-hour bar (now `estate_shadow.complete_4h`, which
  cost about 2.4 % a year in extra turnover), and XLM had no Hyperliquid funding file, so it was charged none (now `refresh_funding`, paged;
  `funding_through` reports the stalest coin and `no_funding` names any gap).

### Operations, 2026-11-08 afternoon

- **4-hour sleeves trade within the hour** (f845eb6): stack_lab and stack_max had re-traded only every 20 hours, so bayes_band's decisions could
  have reached the venue up to a day late. `stack_exec.sleeves_moved` now triggers a cycle when a sleeve's weight moves 1 % of equity or flips.
- **stack_lab trades bayes_band only.** The lab's five failed 2026 and the regime gate rescued none, so they no longer place orders
  (`stack_exec.LAB_FIVE_IN_STACK = False`); their forward records continue unchanged to their verdicts.
- `hl_status` now shows a stack runner that has not traded yet (stack_max waits for trend and ML targets from the daily scoring pass).
- A completeness audit against every owner request: open items needing the owner are a signed testnet order, the server and phone alerts
  (`deploy/`, `APEX_ALERT_URL`), and Windows Search's memory use; the margin cut meets its first live weekend fade tonight (Sunday 20-22 UTC).

(more results filled in as each test finishes)

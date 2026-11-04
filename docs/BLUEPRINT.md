# APEX — Blueprint

> Self-prompt and design record for the unified trading system. Written after a full
> forensic sweep of every trading system on this machine and on GitHub (2026-10-31).

## 0. Mission (the prompt I gave myself)

Build one research-to-live trading system that:

1. **Keeps every piece of real edge** already discovered across the estate (the MT5 gold
   algos, the FRAMA regime switcher, the SMC/bias Pine concepts, the crypto-bot lifecycle).
2. **Fixes the failure modes** those systems proved in practice (overfit GA params, an LSTM
   direction model with no live edge, client-side-only stops, 3.7 % risk per trade,
   train/live feature drift, arbiter that could not reverse).
3. **Refuses to trust any backtest** that has not survived walk-forward, purged CV,
   Probability-of-Backtest-Overfitting and Deflated-Sharpe gates.
4. **Runs the exact same code** in research, backtest, paper and live. No re-implementation
   anywhere, so there is no drift between them.
5. Is **safe by default**: paper mode, broker-side protective stops, kill switch, daily/peak
   drawdown governors.

Core thesis: **Rules generate. ML filters and sizes. Risk decides. Lifecycle harvests. Validation gates.**

## 1. What was found (inventory)

| System | Where | What is genuinely valuable | What failed / is weak |
|---|---|---|---|
| `algo_v1.3-fast-hull` (MQL5) | MT5 data dir `Include/algo.mqh`, `gold_5m_algo.mqh`, `.ex5`, `.opt` files | XAUUSD M5 **Hull(55) + Donchian-ribbon(20) colour flip after a 6-bar opposite band**, RSI 35/65 exhaustion filter, **session-specific SL/TP/trail** (Tokyo/London/NY/NY-London overlap/other), ATR add-on, **6-rung TP ladder weighted 6:5:4:3:2:1**, trailing after TP1, lot splitting above vol-max, HWM-based lot growth | Stops are virtual (client side only); GA-optimised on one year (7 613 passes) with Sharpe 7–8, a strong overfit signal; `EnterShort` uses long lot weight; short `GetExpectedProfit` bug; `max_hold` never enforced; order-block/recovery source lost (only `.ex5`) |
| `FRAMA-V3.mq5` | MT5 `Experts/` | **ADX regime switch**: FRAMA trend-following when ADX>25, Fisher-transform mean reversion otherwise; partial exits 30/30/40, break-even after TP1, profit-lock giveback, ATR-adaptive risk sizing | Indicator handles re-created every bar; HTF filter is a placeholder; scaling-in averages price incorrectly |
| `.opt` optimisation caches | `Desktop/SHARP PARAM`, `Desktop/param set` | Decoded: 7 613 passes, Apr 2025 → Jan 2026, $1 000 start. Robust centre (median of top-50 by recovery factor): NY session **SL 32 / TP 260 / trail 182 bp** (tight stop, convex payoff), tp-interval 1.65, ATR factor ≈ 4 | Single period, no OOS: these are priors to re-validate, not truths |
| Pine scripts | `Downloads/*.pine` | SMC concepts (BoS/CHoCH, order blocks, FVG), TTrades daily bias (prior-day high/low raids), SuperTrend+MACD+EMA-slope confluence, session filter | Mostly scaffolds/placeholders, no testable logic |
| `crypto-bot-NEW` (Python, MT5/IC Markets, BTC/ETH) | `~/crypto-bot-NEW` (+5 copies, GitHub `crypto-bot`) | Best production plumbing: guarded single execution path, 11-check risk gate, pure position sizer (floor to step), structure engine (pivots/SR/fib SL anchors), dynamic stop selector, **staged lifecycle** (anchor → TP1 → protected → runner), **thesis-decay engine**, strategy arbiter, reconciler, journal, operator console, ~50 forensic fix reports | **Live demo record: 65 trades, PF 0.79.** The bot's own trades net ≈ +$4 (flat), so the LSTM signal had **no edge**. 7-feature LSTM trained on Binance and run on MT5 (distribution drift). Arbiter cannot approve reversals; no structure-failure exit; 3.7 % risk/trade default |
| `ai-trading-robot` | `~/ai-trading-robot` | HMM regime detector, Kelly calculator, circuit breaker, drawdown monitor, TWAP executor, MT5/Binance connectors | Very large, enterprise-shaped, weakly integrated; synthetic regime targets |
| `plug-os` | `~/plug-os` | Pre-trade gate (stop policy, daily loss, frequency, discipline), capital control/interventions, discipline engine | Advisory product layer, not an alpha engine |
| `PLUG X INTA` services | `svc-execution`, `svc-trade/algo`, `svc-matching` | Venue adapters, OMS spine, TWAP engine, matching engine: exchange infrastructure | Exchange infrastructure, not a strategy engine |
| `openalgo-crypto`, `quant-dash` (VisualHFT) | GitHub | Broker abstraction (Binance/Bybit/Coinbase), microstructure visualisation | Third-party bases |
| `polymarket-bot`, `trading_research` (Gemini), `enigma_ai_system`, `OKX_AI_trading`, `QuantumTraderPro`, `the_plug`, `oraculus` | various | LLM news scoring with budget caps (polymarket); misc prototypes | Prototypes / stubs |

## 2. Lessons that drive the design

1. **Direction-prediction ML failed live; rule-based edges survived optimisation.** So the
   primary signals are interpretable rules, and ML is used for **meta-labelling** (predicting
   *whether a rule signal will pay*, then sizing on that probability). This is López de
   Prado's approach and fits this estate exactly.
2. **The GA found convex exits** (tight stop, wide trail, laddered TPs). Exits matter more
   than entries, so the lifecycle engine is first-class and shared by backtest and live.
3. **One-period genetic optimisation overfits.** Every parameter choice goes through
   walk-forward + plateau selection, and the final strategy set is scored with PBO and DSR.
4. **Client-side stops are a risk.** Every live position carries a broker-side stop that is
   moved as the trail ratchets.
5. **Risk per trade must be small and adaptive**: 0.5 % base, fractional Kelly from meta
   probability, drawdown throttle, daily loss halt, peak-DD kill.

## 3. Architecture

```
data ─► features (indicators, structure, regime, sessions)
          │
          ▼
alphas (FastHull, FramaRegime, SMC-Bias, Breakout) ──► arbiter (regime-weighted, reversal-aware)
          │                                                   │
          ▼                                                   ▼
labeling (path-dependent triple barrier using the REAL lifecycle) ─► meta-model (purged walk-forward, calibrated)
                                                              │ p(win)
                                                              ▼
                     risk governor (sizing: risk%, Kelly·p, session weight, DD throttle; limits; kill)
                                                              │
                                                              ▼
                     lifecycle (stop, TP ladder, BE, trail, profit-lock, time stop, thesis decay, structure fail, reversal)
                                                              │
                         ┌────────────────────────────────────┼─────────────────────────┐
                         ▼                                    ▼                         ▼
                 backtest engine (costs, conservative   paper broker            MT5 / ccxt brokers
                 intrabar ordering)                                             (broker-side stops, lot split,
                         │                                                      filling-mode detect, reconcile)
                         ▼
     validation: walk-forward, CPCV, PBO, DSR/PSR, Monte-Carlo, plateau selection ─► HTML tear sheet
```

### Non-negotiable invariants

- Features at bar *t* use data ≤ *t* only. Pivots are confirmed with lag. Signals act at *t+1* open.
- If stop and target are both touched in one bar, the **stop is assumed first**.
- Costs always on: spread, commission, slippage, swap.
- Lots floor to the volume step and never round up risk.
- Live mode requires `live: true` in config **and** `APEX_LIVE_CONFIRM=I_UNDERSTAND`.

## 4. Session model (inherited from the MQL code, GMT)

Tokyo 00–09, London 07–16, New York 13–22, **NY-London overlap 13–16** (checked first).
Precedence: overlap › NY › London › Tokyo › other. Units: the MQL "pip" was `price × 0.0001`,
i.e. **one basis point of price**, so all distance params are in bp, plus `atr_factor × ATR`.

## 5. Validation gates before anything goes live

| Gate | Threshold |
|---|---|
| Walk-forward OOS profit factor | > 1.2 |
| Walk-forward efficiency (OOS/IS annualised) | > 0.4 |
| Deflated Sharpe Ratio (trial-count aware) | > 0.90 |
| Probability of Backtest Overfitting (CSCV) | < 0.30 |
| Monte-Carlo 95th-pct max drawdown | < 25 % |
| Minimum OOS trades | ≥ 100 |

## 6. Roadmap after v1

- Pull native XAUUSD M5 history from the IC Markets terminal (`apex fetch --source mt5`) and
  re-run WFO on real broker data (PAXG is a proxy).
- Re-implement the lost v1.3 order-block "recovery" mode once its intent is confirmed.
- Portfolio layer: risk-parity across symbol×strategy sleeves with correlation caps.
- News/LLM event filter (reuse polymarket-bot's budgeted scorer) as a blackout feature.

## 7. Validation results (2026-10-31)

Data: Binance spot 5-minute klines 2024-06-01 → 2026-10-31 (PAXG 254k bars, BTC, ETH). Gold was
run on PAXG price paths with IC Markets XAUUSD CFD costs (spread 0.20, $7/lot round trip, 0.05
slippage per market fill). Crypto was run with Binance USD-M costs (~4 bp/side). $10k start,
0.5 % base risk.

### Gold: FastHull is the edge; nothing else survives costs

| Alpha (full period, with costs) | Trades | PF | E[R] | Notes |
|---|---|---|---|---|
| **fast_hull** (frozen GA priors) | 235 | 1.46 | +0.29 | Edge holds with zero costs (+0.24R) and with costs; trailed runners average +1.9R |
| frama_regime | 238 | 0.51 | −0.39 | Gross +0.08R; costs flip it: stops too small for M5 |
| smc_pullback | 259 | 0.35 | −0.41 | ≈0R before costs: no edge |
| confluence | 287 | 0.47 | −0.39 | ≈0R before costs: no edge |

**Frozen priors on data the GA never saw**: Jun 2024 → Mar 2025 PF 1.30 (+0.23R, 47 trades);
Jan 2026 → Oct 2026 PF 1.69 (+0.31R, 111 trades). Combined unseen: 158 trades, PF 1.57,
Sharpe 1.33, **PSR 0.98**, Monte-Carlo 95th-percentile DD 12 %, P(loss over a comparable period) 4 %.
Deflating by all 7 613 GA trials makes the DSR inconclusive (0.49 → 0.01 depending on assumed
trial dispersion). Selection was on a disjoint window, and the edge held on both sides of it.

**Rolling re-optimisation hurts.** WFO with 14 free session parameters: OOS PF 1.38, PBO 0.50.
Compact 5-parameter WFO: OOS PF 1.09, WF efficiency 0.10, with parameters thrashing between windows.
The edge is structural (Hull/Donchian reversal entry plus convex trailed exits), not parametric.
→ **Production runs frozen priors. WFO is a stress test, not a parameter picker.**

**Meta-labelling**: OOS AUC 0.65 (real discrimination: p≥0.5 lifts the win rate 35 % → 52 %), but it
lowers FastHull's economics (PF 1.61 → 1.40, DD 8 % → 20 %). It filters some low-probability,
high-payoff runners, and Kelly-on-p(win) amplifies size. → Off in production until retargeted.

### Crypto: no edge at M5 after futures costs

BTC: FastHull PF 0.80, others 0.36–0.47. ETH: FastHull PF 0.93, others 0.55–0.67. This matches
the crypto-bot's flat live record. The crypto configs are marked research-only.

### Live path

Paper replay through `LiveRunner` reproduces entries, broker-side protective stops, trail ratcheting
mirrored to the broker, and stop-outs. Replay surfaced, and the suite now guards, one bug: a TP
rung below the volume step produced a zero-lot close.

### Small-account constraint

At $10k and 0.5 % risk, positions are 0.01–0.04 lots, so the 6-rung ladder collapses to
"trail after TP1". The full ladder needs ≥0.21 lots (~$50k+ at 0.5 % risk). Results above
include this constraint.

## 8. Next work, in priority order

1. **Native XAUUSD validation**: open the IC Markets terminal, run `apex fetch --source mt5`, and
   repeat the frozen-prior and unseen-segment tests on broker data with real spreads and swaps.
   Then paper-trade on MT5 demo for 4–8 weeks and compare fills with the backtest.
2. **Retarget the meta-model** to expected R (regression or quantile), and use it only to
   *reduce* size, never to increase it.
3. **Timeframe study for crypto**: test H1/H4 variants, where costs are a much smaller fraction of R.
4. Portfolio layer once a second validated sleeve exists.

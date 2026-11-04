# APEX — Master Plan v4 (2026-10-31)

Fourth pass. Every trading project on the machine has now been opened and, where it left any trace
of results or trained models, **tested on data it never saw**. First sleeve to pass every gate: the
multi-asset trend book. Supersedes v2 and `BLUEPRINT.md` §6.

**Definition of "best":** a sleeve passes every gate in `research.py::GATES` / `portfolio.PORTFOLIO_GATES`
on out-of-sample data, with every trial counted. Nothing else counts.

## 1. Estate audit — what each project actually is, and what its evidence says

| Project | What is really in it | Evidence (all tested this session) | Verdict / what APEX keeps |
|---|---|---|---|
| **crypto-bot LSTM** (crypto-bot, -NEW, -binance, unified platform; checkpoint `trading_lstm_20250701_233903.pth`) | 3-layer LSTM + temporal attention, 7 multi-TF features (RSI/MACD/BB/ADX normalised), predicts ~20-min direction. **Feature build has a look-ahead leak**: higher-TF bars forward-filled with the full bar's High/Low | Checkpoint scored on BTC 1m, Jul 2025 → Sep 2026 (never seen), features rebuilt live-style: **IC 0.024, hit 51.8 %, +0.5 bp gross vs ~3 bp cost per trade → −2.5 bp net**. In-sample (leaky) IC 0.028, +1.4 bp. Polarity is correct (positive = bull) | **The model learned a real, stable signal; it is too small to pay retail costs at a 20-min horizon.** Explains the live PF 0.79. Keep only as a timing input for zero-fee maker execution; never standalone |
| **Gemini bot** (trading_research, PLUGOS engine, export_trading_bot) | Gemini 2.0 Flash reads 30 candles + indicators → entry/target/stop/confidence | All 30 logged BUY/SELL calls (14–19 Oct 2025) scored vs real hourly prices: **11 targets, 19 stops, −0.22 R/call, −6.6 R total**. Stops 2–5× closer than targets (inside noise); each batch was one same-direction bet (≈3 independent bets) | No edge. Keep LLMs for explanation/UI text and event blackouts, not for signals |
| **polymarket-bot** | Haiku news scorer, quarter-Kelly risk | Bankroll $19.19 → $6.65 (−65 %) | LLM-as-signal: no. Risk module pattern already in `risk/governor.py` |
| **ai-trading-robot** | 470 files, but DQN, transformer, GNN, hedging, VaR and most strategies are **0-line placeholders**. Real code: LSTM predictor (713 lines), Kelly calculator (611), TWAP (490), strategy selector, volume/volatility analysers. Second model family `sr_inspired_universal` (Keras, 60 features, 10-step price regression) | Its learning log: **3 predictions, 2 micro-trainings, empty prediction history**. No saved validation metrics | Nothing to validate; superseded by the crypto-bot LSTM (its descendant) and APEX risk/execution |
| QuantumTraderPro "godmode", OKX_AI_trading | ~75–100-line Keras LSTMs, tanh direction output | No trained artefacts or results | Same class as above |
| the_plug | strategies / signals / ai_trader | **All 12 files empty** | — |
| oraculus_ai | Astrology / Human Design app | — | Not trading |
| **Unified platform engine** (`platform-workspace/unified-platform`) | ~95 live toggles, operator controls, throne 5-level circuit breaker, decision traces | — | **Ported to APEX** as `live/control.py` (below) |
| PLUG X INTA | TWAP engine, MM quoting with inventory/vol kill switches, copy trading, kill-switch control plane | — | MM kill-switch design ported into `micro/mm.py`; TWAP is the reference for future execution algos |
| QUANT-DASH | VisualHFT: live L2, VPIN, LOB imbalance, resilience | — | Same features now in `micro/features.py`, fed by `apex record` |
| plug_os_v2 | strategy/arb/SOR stubs (10–16 lines) | — | SOR mode taxonomy noted |
| MT5 EAs | v1.3 FastHull, FRAMA-V3 (ported), `algo_2025.ex5`, `algo_v3.0.ex5` (compiled only) | fast_hull WFO PF 1.38 / 1.09 (fragile); FRAMA PF 0.68 | Retest on native XAUUSD |
| **Native broker data** | IC Markets XAUUSD 2021–2026 in MT5 `bases/` | — | **Needs terminal login to export** |

## 1b. v4 headline — the multi-sleeve book (`apex book`)

Five more sleeves were **pre-registered** in `apex/factors.py` (one literature parameter set each, written
down before any was run): cross-sectional momentum, value (5-yr reversal), short-term reversal, long-only
risk-premia (inverse-vol), turn-of-month. Results, 2007–2026, same 30-market universe:

| Sleeve | Sharpe | Corr. to trend | Verdict |
|---|---|---|---|
| trend (book) | 0.66 | — | keep |
| xs_mom | 0.51 | 0.30 | keep |
| risk_prem | 0.83 | 0.02 | keep (beta, the classic partner of trend) |
| value | −0.36 | 0.04 | killed |
| reversal | −0.26 | −0.30 | killed (costs) |
| tom | 0.15 | 0.03 | killed |

**Core book = trend + xs_mom + risk_prem**, causal risk parity across sleeves, vol-targeted, now **net of
financing** (positions pay T-bills on net notional + a venue spread on gross; capital earns T-bills):

| Venue (spread over T-bills) | Vol | CAGR | Sharpe | Max DD | MC95 DD | DSR | Gates |
|---|---|---|---|---|---|---|---|
| Futures (0 %) | 4 % | 5.9 % | 1.13 | 7.2 % | 12.4 % | 0.996 | **PASS** |
| Futures (0 %) | 6 % | 7.7 % | 1.00 | 11.4 % | 19.5 % | 0.977 | **PASS** |
| Futures (0 %) | 10 % | 11.4 % | 0.90 | 19.4 % | 32.4 % | 0.937 | DD gate fails |
| Futures (0 %) | 20 % | 19.9 % | 0.86 | 34.1 % | 54.4 % | 0.905 | DD gate fails |
| 0.5 % | 6 % | 6.4 % | 0.84 | — | 21.7 % | 0.892 | DSR just fails |
| IBKR-margin-like 1 % | 6 % | 5.2 % | 0.68 | — | 24.3 % | 0.686 | fails |
| **CFD (2.5 %)** | 6 % | 1.4 % | 0.22 | 22.4 % | 40.4 % | 0.038 | **fails badly** |

Sharpe 0.89 in 2008–16 and 1.07 in 2017–26 (futures, 6 %); 2022 positive. DSR uses clustered trials:
6 clusters (the 41 trend variants are one cluster; each new sleeve is one), variance of their per-day Sharpe.
Including all five new sleeves without selection gives Sharpe 0.60 and fails DSR — the selection is
paid for in the clustered DSR, but it is still a selection, and paper trading must confirm it.

**Consequences.** (1) The venue decides everything: a slow book holding ~2.1× gross notional (p95 4.4×)
cannot pay CFD swaps. **This book belongs on futures (e.g. CME micros via Interactive Brokers)**, not MT5
CFDs. `configs/trend_book_icm.yaml` is now marked as failing. (2) Contract granularity: with ~25 markets
at ~8 % notional each, micro futures need roughly **$250k+** to hold every market; smaller accounts must
drop markets (less breadth) — to be quantified. (3) The gate-passing vol is 4–6 %; higher vol is a
choice to accept larger drawdowns, which the frontier in `apex book` shows explicitly.

## 1c. House-desk edge sweep on crypto perps (external venues only; `apex/edges.py`, `apex/carry.py`)

Venues (owner, 2026-10-31): Binance, OKX/Bybit, Hyperliquid. Never MT5 / IBKR; never inside INTAFACED code.
Seven perp edges pre-registered and run on 30 Binance USD-M perps, hourly, 2022-01 → 2026-09, net of taker
fees + slippage (7 bp) and funding:

| Edge | Gross/yr | Net Sharpe | What it tells us |
|---|---|---|---|
| xs_carry (weekly, short high-funding / long low) | +2.3 % | 0.69 | real; Sharpe 1.1–1.7 in 2024–26 |
| xs_mom (28-day, weekly) | +2.6 % | 0.54 | real but weak; 2026 negative |
| ts_trend (20/60/120 d, net of funding) | +8.3 % | 0.62 | trend survives paying perp funding |
| funding_clock (around 00/08/16 UTC) | +2.7 % | −2.15 | effect exists, 49× daily turnover kills it |
| cascade_fade | −9.8 % | −1.68 | cascades CONTINUE; fading them is wrong |
| weekend_fade | +0.8 % | −0.92 | nothing |
| btc_lead (alts lag BTC by an hour) | +2.2 % | −6.26 | real lead-lag, only harvestable at maker/latency cost → an MM input, not a taker trade |

Crypto book (xs_carry + xs_mom + ts_trend, pairwise corr ≤ 0.11, risk parity) at 10 % vol: CAGR 10.3 %,
Sharpe 0.98, max DD 14.3 %, MC95 DD 22.2 %, PSR 0.983; yearly Sharpe 2022 −0.7, 2023 1.8, 2024 1.6, 2025 1.4,
2026 0.5. With the ETF book (corr 0.08), 2022–26 at 6 % vol: Sharpe 0.72, MC95 17.8 %.
**DSR fails (≈0) under full trial accounting** (15 clusters; the cost-killed high-turnover edges blow up the
cross-trial Sharpe variance). So: promising, not proven — it goes to live paper trading to earn fresh evidence.

Funding carry (cross-venue HL vs Binance, and spot-perp harvest): ~+9–10 %/yr per slot in 2024, ~+2 % in
2025, ~0 in 2026 on the majors; the HL–Binance gap shrank from 3–14 bp/day to ~1–1.6 bp/day ≈ taker cost.
All 30 coins, capital-constrained (30 slots): cross-venue 2024 +7.9 %, 2025 +3.0 %, 2026 +0.8 %; harvest
2024 +10.9 %, 2025 +1.1 %, 2026 0. Alts keep wider gaps (WIF/AAVE/NEAR/TIA ~3.5–5 bp/day) but not enough.
Basis risk between legs is not modelled. Verdict: a small optional overlay, not a sleeve.

## 1d. Edge-case round 2 (2026-10-31): positioning data, maker fees, survivorship, listings

**Positioning edges** (`apex/positioning.py`, Binance metrics archive: open interest, long/short ratios,
taker flow; pre-registered before download; metrics lagged one extra bar). All fail:
oi_crowd −0.72, ls_contra −0.45, top_follow −1.53, taker_mom −1.34, flush_follow −1.53 (net Sharpe).
No sign-flip rescues any of them (each one's gross is smaller than its cost).

**Maker-fee re-test** of funding_clock / btc_lead: still negative at 2 bp maker (Sharpe −0.36 / −1.64);
only positive at 0 bp or rebates, before adverse selection on maker fills. Dead for an external desk.

**Survivorship-free re-test** (`apex/broad.py`): every Binance USDT perp ever listed (858 with data, incl.
delisted), daily, universe = top-N by trailing 30-day volume, rank-tiered slippage (2/5/10 bp).

| Universe | xs_carry | xs_mom | ts_trend | Book Sharpe | @10 % vol CAGR / max DD |
|---|---|---|---|---|---|
| top 30 | 0.97 | 0.33 | 0.35 | 0.95 | 11.6 % / 13.4 % |
| **top 50 (pre-registered primary)** | 0.76 | 0.20 | 0.34 | **0.77** | 8.8 % / 15.2 % |
| top 100 | 1.01 | −0.17 | 0.33 | 0.68 | 7.7 % / 13.9 % |

Reading: xs_carry is robust to universe choice (most of it is funding received from crowded longs);
ts_trend is stable but modest; xs_mom is fragile — it fades as the universe widens and is negative in 2026.
The curated-30 Sharpe 0.98 was mildly flattered; the honest expectation is ~0.7–0.8.

**New-listing short** (529 listings): gross +8 %/yr, but shorts pay 3.3 %/yr funding (crowded) and 2.3 %
costs → Sharpe 0.10; lost in 2023–24, won in 2025–26. Killed; counted.

Trial count for the crypto book is now 21 clusters. Live evidence is the only remaining way to clear DSR:
`apex crypto-paper` (Hyperliquid data, paper account, hourly, control plane attached) started 2026-10-31.

## 2. Strategy evidence (costs on, trials counted)

| Sleeve | Test | Result | Status |
|---|---|---|---|
| **Multi-asset trend book** (`trend_vt`, 21/63/252, stop 3 / trail 4 ATR, 28 ETFs + BTC + ETH, risk parity) | Fixed literature params 2007–2026, 4 pre-registered variants, DSR over 41 trials (cross-variant SR variance) | **At 6 % vol: CAGR 4.8 %, Sharpe 0.62, max DD 11.9 %, MC95 DD 23.7 %, PF 1.22 over 4 550 trades, PSR 0.999, DSR 0.989.** 2007–16 Sharpe 0.53, 2017–26 0.68. Variants: Sharpe 0.47–0.66. Leave-one-class-out: 0.50–0.71 | **PASSES ALL GATES** (proxy universe) |
| same at 10 % vol | — | CAGR 7.7 %, Sharpe 0.63, max DD 19 %, MC95 DD 36 % | Fails the DD gate → run at ≤ 6–7 % vol |
| BTC + ETH trend only | WFO fixed params | PF 1.22, Sharpe 0.34, PSR 0.79 | Fails: two correlated markets are not breadth |
| fast_hull (gold M5) | WFO | PF 1.38 → 1.09 compact; PBO 0.47–0.50 | Fragile |
| frama / smc / confluence, all M5 crypto | WFO | PF 0.36–0.93 | Killed |
| asia_breakout (gold M5) | 5 variants on PAXG | PF 0.60–0.83 | Killed on PAXG; native retest only |
| crypto-bot LSTM | OOS Jul 2025–Sep 2026 | −2.5 bp/trade net | Not a standalone strategy |
| Market making BTCUSDT spot | live L2 | 1-tick spread vs ~10 bp maker fee | Not at retail fee tiers |

### What the evidence says
1. **Breadth beats cleverness.** The same simple trend rule that was marginal on 1–2 markets is
   statistically solid across 30 uncorrelated ones. This matches how institutional CTAs make money.
2. Short-horizon prediction (the LSTM, the M5 rules, LLM calls) can contain real information but
   loses to costs at retail fee tiers. Edge per trade must clear about 3 bp; the LSTM makes 0.5 bp.
3. Leverage is the honest constraint: 6 % vol on the book needs about 2× gross notional, so it
   must be run through futures or CFDs, or unlevered at about 3 % vol.

## 3. External research that shapes the plan (Oct 2026)
- Trend following: SG Trend +4.26 % in Sept 2026, TTU +20 % over 12 m. TSMOM is an autocorrelation effect at 1–3 month spans.
- OFI: mixed out-of-sample evidence in 2026, and AR(1) is often as good → `apex mm` benchmarks it.
- Funding-aware Avellaneda-Stoikov (arXiv 2605.06405): better inventory control in simulation; no published live results.
- Hyperliquid lags Binance by about 0.7–0.8 s; Binance is fastest from AWS Tokyo. Capturing that needs co-location plus fee tier.
- Broker stale-quote latency arbitrage breaches broker terms and gets profits voided. **Not pursued.**
- BTC funding carry is about 5 %/yr (roughly cash rate). Not worth building now.

## 4. What is built
- **Alphas:** `trend_vt` (vol-targeted TSMOM, re-arming entries), `asia_breakout`, plus the ported fast_hull / FRAMA / SMC.
- **Breadth + portfolio:** `universe.py` (pre-registered 28-ETF + crypto universe, per-class costs),
  `portfolio.py` (causal risk parity, vol targeting, block-bootstrap DD, cross-variant DSR, gates),
  `apex breadth` and `apex portfolio` commands. Sizing bug found and fixed (a 50-lot cap was clipping ETF sleeves).
- **Operator control plane** `live/control.py` (port of the unified platform's controls + throne breaker):
  command inbox and token-protected localhost HTTP; pause/resume, per-symbol and per-strategy disable,
  flatten symbol/all, kill, whitelisted bounded live risk edits (persisted across restarts),
  size multiplier, and a 5-level circuit breaker (×0.75 / ×0.5 / ×0.25 / no entries / flatten + halt).
  Wired into `live/runner.py`; every command and blocked entry is journaled.
- **Multi-market live book:** a `book:` list in config runs many symbols in one runner;
  `configs/trend_book_icm.yaml` maps the validated universe to IC Markets CFDs.
- **Microstructure:** `apex record` (Binance L2 + trades → parquet), `micro/features.py` (OFI, microprice,
  imbalance, markouts, VPIN, OFI-vs-AR(1)), `micro/mm.py` (Avellaneda-Stoikov with funding term, kill
  switches, trade-through simulator), `apex mm`.
- **Data:** `load_binance_archive` (monthly bulk archives, 3 s per month of 1m bars versus hours through the REST API).
- Tests: 49 passing, including a two-market live replay driven by operator commands.

## 5. Next steps, in order (venues: Binance, OKX/Bybit, Hyperliquid only)
1. **Run the crypto paper book continuously** (`apex crypto-paper --port 8799`; journal in
   `state/crypto_book/journal.jsonl`). Weekly: reconcile paper P&L against a backtest of the same weeks
   (`apex.live.crypto_book.target_weights` on the same panel); flag drift > 1 sigma of expected.
   Needs an always-on host (Windows Task Scheduler or a small VPS); this session's process is temporary.
2. **Gate to live:** >= 12 weeks paper with live Sharpe consistent with 0.7 and no reconciliation breaks,
   then a small Hyperliquid/Binance sub-account at <= 5 % vol, with `live.live: true` + APEX_LIVE_CONFIRM.
   Live order routing (Hyperliquid signed orders / Binance REST) is not built yet; build it only then.
3. **Universe — DECIDED 2026-11-01 (after 5 paper cycles, i.e. before any meaningful paper result):**
   keep the fixed 30 coins for the whole 12-week paper run. The list was frozen before the paper period,
   so forward results carry no survivorship bias; switching would restart the clock on untested code.
   The paper benchmark is the survivorship-free Sharpe **0.77**, not the 30-coin 0.98. A coin delisted on
   Hyperliquid is closed and dropped, never replaced. The top-50 rule is re-decided only at the live gate.
   Hourly runs: `scripts/paper_tick.py` via Task Scheduler (`scripts/install_paper_task.ps1`), log in
   `logs/paper_tick.log`.
4. **ETF/futures book:** no approved futures venue (MT5 and IBKR are ruled out). Parked unless the owner
   approves a futures venue; the research and gates stay in `apex book`.
5. **Microstructure / MM track** only through INTAFACED's own ruling (house desk external-only) and only
   if a zero/rebate maker tier is available: `apex record` then `apex mm`.
6. **OKX / Bybit data** when reachable from the run host (their APIs did not answer from this machine).

### 5a. Pyramiding test (2026-11-01, `apex/pyramid.py`, trial cluster 22, `reports/pyramid_sweep.csv`)
Owner's idea: precise hourly entry in the ts_trend direction, add equal-risk layers every k x A in profit
(max 4), close all when the newest layer loses profit. 8 variants + 2 no-layer controls, 30 Binance perps
2022-01..2026-09, 7 bp per fill + funding. Results (book Sharpe): ts_trend plain 0.60; timed entry, no
layers 0.53-0.56; layered with buffer stops -0.17..0.01; layered with the literal rule -1.10..-0.59
(27-33 fills/day). Zero-cost diagnostic: literal rule 0.58 gross -> all of its loss is costs (churn);
buffer rule 0.38 gross vs 0.62 for no layers -> tightening the stop to the newest layer cuts the big trend
legs. **Killed.** Timed entries add nothing over the plain daily sleeve either.

### 5b. Volume-confirmed layering (2026-11-01, `apex/volume_layer.py`, trial cluster 23, `reports/volume_layer_sweep.csv`)
Enter at any hour when direction (ts_trend) + 24 h breakout + up-close + volume >= 2x/3x its 30-day median
all line up; layer on each repeat confirmation while the newest layer is in profit; exit fast (newest layer
under water or a counter-hour on volume) or slow (back through the 24 h EMA). 8 variants: Sharpe -1.32 to
-0.02, all below the plain sleeve's 0.60; fast exits worst (13-28 fills/day). Volume-surge breakouts on
hourly bars carry no edge here. **Killed.** Owner asked next for minute-level entries (not yet run).

### 5c. Minute-level "perfect moment" + layering (2026-11-01, `apex/scalp1m.py`, trial cluster 24, `reports/scalp1m_sweep.json`)
1-minute Binance perps with taker-buy volume, 10 coins, 2024-01..2026-09. Moment = trend direction + 60-min
breakout + up minute + volume >= 3x/5x 24 h median + taker share >= 60 %. Taker vs maker (retest limit)
entries, literal vs buffer exits, plus a quarterly walk-forward meta-label model: 16 variants, best OOS
Sharpe 0.19 (m3 taker buffer; full span -0.13), literal exits -8 to -29 (250 fills/day, 2-minute holds).
Event study: after the moment the signed move is -1.3..+1.8 bp for the first hour on every coin (hit
rate 44-48 %) vs a 13 bp round trip; the only drift is +13..21 bp at 24 h, which is the daily trend
filter, not the minute. The meta model learns to skip ~99 % of moments and still finds nothing.
Maker retests are adversely selected (worse than taker). **Killed.** Minute timing has value only as
*execution* of the daily book (see 5d).

### 5c-bis. Open minute-level search (2026-11-01, `apex/m1search.py`, trial cluster 25, `reports/m1search_dev*.json`)
No hand rules: gradient boosting on every 5th minute of 10 coins (2.9 M rows, 30 causal features: returns,
volume, taker flow, trade size, range position, EMAs, vol regime, time, trend, BTC), horizons 15/60/240 min,
quarterly walk-forward 2024-10..2025-12. Naive read-out looked good (top 0.1 % calls +39..60 bp gross), but
that cutoff used the test quarter itself. With a causal cutoff, one position per coin and 13 bp costs:
mean net -13..+3 bp per trade, daily Sharpe -2.9..+0.13, the positive cells carried by <= 5 days (share of
P&L from the top 5 days 0.9..4.8), quarters flip sign. **Fails development; the 2026 holdout stays
locked (unused), available for a future hypothesis such as the owner's own trade pattern.**

### 5c-ter. ICT/SMC setups + confluence engine (2026-11-01, `apex/smc.py` cluster 26, `apex/smc_confluence.py` cluster 27)
Liquidity grab -> displacement FVG -> limit at the FVG midpoint, stop beyond the grab, 2R/3R, on 5 m / 15 m,
filters none / HTF bias / swept-outside-value; grab-only and FVG-only. 10 coins, 1-minute fills, dev
2024-01..2025-12: all 16 variants negative (Sharpe -1.25 to -32.6; best S1 15 m 3R + HTF, avg -0.07 R).
Confluence engine: ~57 k setups tagged with 33 features (Asian-range / PDH-PDL / equal-highs sweeps,
CHoCH, order block, OTE, premium/discount, POC/VAH/VAL, VWAP, grab volume, taker flow, CVD divergence,
SMT vs BTC/ETH, sessions, trend, volatility); walk-forward model keeps its best calls: 2R Sharpe -1.38,
3R -1.91, both years negative. No feature moves the mean R above zero in any tercile; the largest
spread is stop size (wider stop = smaller cost share), i.e. a cost effect, not a signal.
**Random-entry control** (random time and side, same stop sizes, 2R): win rate 34.5 % vs SMC 34.4 %.
The setups' direction carries no information on these coins; the remaining gap is maker vs taker fees.
Holdout still locked.

### 5c-quater. Online neural pattern model (2026-11-01, `apex/deep1m.py`, cluster 28, `reports/deep1m_dev.json`)
Dilated CNN on the raw last 240 minutes (returns, range, close position, volume, taker flow, trade count,
BTC), trained 2024-H1 then predict-then-fine-tune every month 2024-07..2025-12 (never sees a month before
predicting it). IC 15 m 0.018 (positive in 14 of 18 months), 60 m 0.014, 240 m 0.002: a real but tiny
short-horizon signal, the same size as the estate LSTM. Trading its top calls at 13 bp: Sharpe -2.7..+0.03;
at a 3 bp best case: -0.9..+0.39; every cell positive in 2024 and negative in 2025. Gating the SMC setups by
the net's direction: agree -0.167 R vs disagree -0.133 R (no help). **Fails.** The weak 15-minute signal is
only usable where trading happens anyway, i.e. timing the trend book's own rebalances (5d a).
Live call logger for the owner's discretionary calls: `scripts/call_logger.py` (http://127.0.0.1:8800,
log in state/calls.jsonl, scored at 15/60/240 min and at the owner's exit, 13 bp deducted).

### 5d. Proposed next (not started): minute-level execution for the daily book; the owner's own trades
(a) Work the paper book's hourly rebalances with patient minute-level orders instead of instant taker
fills; measure saved bp per unit turnover against the taker benchmark. (b) Reverse-engineer the owner's
manual trades from an exchange export (data/manual/) against the 1-minute data.

## 6. Kill list
Standalone LSTM/Transformer/DQN direction trading; pyramiding with stop-at-newest-layer (5a); LLM-as-signal (Gemini recommender, Haiku news scorer);
M5 FRAMA/SMC/confluence; M5 crypto; retail-tier market making on top pairs; broker stale-quote
arbitrage; empty placeholder modules (the_plug, ai-trading-robot stubs); the duplicate crypto-bot folders
(archive after a diff).

### 5a-bis. Layering with a wide shared stop (cluster 29, 2026-11-02) — fails the gate
`python -m apex.pyramid wide` -> reports/pyramid_wide.csv. Same entries as 5a, whole stack shares a 2 A stop
(turtle: reset to newest entry - 2 A on adds; trail: also trailed at closes). Best: pull_k1_L4_turtle Sharpe 0.44
(halves 0.51 / 0.36), break_k1_L4_turtle 0.42. Positive but below the no-layer control (0.55-0.56) and plain
ts_trend (0.60). Trailing at closes is worse (0.10-0.16). Layering lowers Sharpe in every pairing: it adds size
late in a move, so pullbacks cost more. Not adopted. 29 trial clusters.

### 5e. Paper book hardening (2026-11-02)
Task "APEX crypto paper book" installed (hourly HH:01:30). Guards in apex/live/crypto_book.py + scripts/paper_tick.py:
run lock (stale after 25 min), bad-mid rejection (> 20 % from last closed bar), no trading when the newest bar is
> 3 h old or < 80 % of coins are priced, refuse to save non-finite/<= 0 equity, daily state backups (30 kept),
health.json (last ok / errors), log rotation at 5 MB. `python scripts/paper_status.py`: return vs the backtest's
expected range, drawdown alarm, silent-runner alarm. Tests in tests/test_crypto_book.py.

## 5d. Throne audit and agent desk (2026-11-04)
Cluster 30: seven Throne technical strategies plus one disclosed breakout repair, default parameters, 15-minute bars, 2024-25, 13 bp round trip. None passes; momentum is closest (net -0.001 R, gross +0.067 R, control -0.087 R). The 2026 holdout stays locked. Agent desk built in `apex/desk`: LLM Analyst is advisory and scored as cluster 31 (no data yet); Risk Officer and Executioner are deterministic; venues are paper or Hyperliquid testnet only. Full results and defects: `docs/THRONE_AUDIT.md`. 31 clusters.

## 5e. Unified system and combination test (2026-11-04)
Cluster 32 (`apex/combine_test.py`): Throne strategy agreement, APEX trend, CNN and ML-search filters, and Throne's documented partial exits; 14 variants over 2024-10..2025-12 at 13 bp. None passes (momentum baseline -0.014 R; best filtered cell 184 trades, t 0.34). Registry (`apex/registry.py`) puts every estate part in one place with evidence and capital; the crypto book is the only funded part. Shadow book (`apex/desk/shadow.py`) scores every Throne strategy forward from 2026-11-04. System map and lessons: `docs/SYSTEM.md`. 32 clusters.

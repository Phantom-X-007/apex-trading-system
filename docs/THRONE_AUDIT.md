# Throne OS audit and agent desk (2026-11-04)

Source: `HQ/01_INTAFACED/Platform/Workspace_Versions/platform-workspace/unified-platform/backend/engine/trading/throne`, read only. Seven technical strategies,
`types`, `base_strategy`, `indicators` and `regime_detector` are vendored in `apex/throne/` with import paths rewritten;
strategy logic and defaults are unchanged. Read in part: scheduler, execution router, risk manager, decision trace, backtest
engine, plus the strategy interface and types. Not read: most strategy bodies (they were run, not reviewed), smart exit manager,
order manager, LSTM stack, optimizer. Defects below come from the parts read, so this is not a complete code review.

## What Throne's run history shows

The only logs on disk (`engine/trading/logs`, 3 days in Mar–Apr 2026) come from the older `strategy_` MT5 bot loop on an
IC Markets demo account, not from Throne's scheduler. They hold 115 close events, summing to about -$59, while the balance
fell about $2,750 on the first day alone, so the logs do not account for all P&L. Throne's own trades would be in its
database, which was not available. Treat Throne as having no verified track record, good or bad, before this test.

## Trial cluster 30: the strategies (`python -m apex.throne_test`)

Rules were fixed before results were seen; see the module docstring. 15-minute bars, 10 coins, 2024-01-01..2025-12-31, default
parameters, next-bar-open fills, stop before target, 13 bp round trip, random-direction control. The 2026 holdout is refused in code.

| Strategy | Trades | Win | Gross R | Net R | t | 2024 / 2025 net R x 0.5 % | Control net R | Verdict |
|---|---|---|---|---|---|---|---|---|
| liquidity_sweep | 8,823 | 38.8 % | -0.031 | -0.179 | -13.8 | -382 % / -408 % | -0.137 | fail |
| trend_continuation | 7,325 | 39.9 % | -0.001 | -0.201 | -14.0 | -309 % / -427 % | -0.192 | fail |
| breakout (default) | 0 | | | | | | | cannot trade, see below |
| breakout_rr125 (repair) | 10,079 | 45.0 % | +0.013 | -0.136 | -12.2 | -348 % / -336 % | -0.143 | fail |
| momentum | 6,788 | 42.7 % | +0.067 | -0.001 | -0.05 | +14 % / -17 % | -0.087 | fail, closest |
| mean_reversion | 59 | 25.4 % | -0.352 | -0.496 | -3.4 | -13 % / -2 % | -0.147 | fail |
| scalping | 24,702 | 51.5 % | +0.031 | -0.130 | -20.3 | -725 % / -881 % | -0.162 | fail |
| sr_fibo | 17,239 | 36.6 % | -0.030 | -0.316 | -30.8 | -1278 % / -1444 % | -0.314 | fail |

The yearly column is a plain sum of daily returns, so it can pass -100 %. It shows scale, not an attainable account path.

Reading: none passes. Costs are the main driver: with median stops of 50–100 bp, 13 bp is 0.13–0.25 R per trade. Only momentum clears
its control by a real margin, and that margin is what costs consume; net it is flat, positive in 2024 and negative in 2025, with a
50 % drawdown at 0.5 % risk per trade. It is the only candidate worth another look, and any further look is a new counted trial.

Limits of this test: one fixed stop and target (Throne's own backtester also models only this; partial exits and the smart exit manager
are untested). Crypto 15-minute only: forex and gold, which Throne also targets, were not run. Each coin had its own strategy instance,
so loss streaks were not shared across coins as they would be live. LSTM (checkpoint scored separately in MASTER_PLAN s1), HFT and
crypto_bot strategies were not run.

## Defects found

1. **Breakout can barely trade.** With no detected range, stop and first target are both 2 ATR: reward:risk 1.0 against its own 1.2 gate
   (`breakout_strategy.py`, around line 982). Zero trades in two years on all 10 coins.
2. **Strategies read the wall clock** for daily limits and session filters, so any Throne backtest sees one endless "today" and the session
   at the moment it was run. `throne_test.SimClock` handles this here; Throne's own backtester does not.
3. **Router position limits only query MT5** (`execution_router.py`, `if self._mt5:`), so a CCXT-only setup skips them. The caps themselves
   are 156 total and 26 per symbol.
4. **Router risk gate uses a fixed 50 % win rate** ("should come from health monitor").
5. **Backtest Sharpe multiplies per-bar returns by sqrt(252)**, which is wrong on 15-minute bars, so stored backtest Sharpes are not comparable.
6. **Old bot defaults:** README shows a 12 % daily loss limit above a 10 % drawdown kill, with 3 % risk per trade.
7. **"Grok" means Groq.** `xai_grok_client.py` and `grok_client.py` call `api.groq.com` running Llama. No backend code calls xAI.
8. **MiroFish (Cluster 5)** exists in `THRONE_PILLAR_UPGRADE_SPEC.md` and in comments only. It was never built.

## What APEX takes from Throne

The architecture holds up better than the strategies. Single execution entry point -> `desk/execution.py`. One risk gate above everything,
with a reason for every block -> `desk/risk.py`. Decision traces -> `desk/trace.py`, now hash-chained. Circuit breaker and operator controls
-> `live/control.py`, reused by the desk. Regime detector -> vendored.

## The agent desk (`apex/desk`)

| Role | Is | Authority |
|---|---|---|
| Strategist | code | mirrors the paper book's actual holdings, read only |
| Analyst | LLM: Grok by default | writes calls to a log; has no route to orders; sees public market numbers only |
| Risk Officer | code | the only producer of `RiskDecision` |
| Executioner | code | acts only on an approved `RiskDecision`; paper or Hyperliquid testnet |

There is no mainnet venue in the code. Tests cover: the Executioner refusing anything else, identical orders with and without an adversarial
Analyst, the testnet check before every order, and the paper book's files staying unchanged.

Trial cluster 31 (Analyst scorecard) is pre-registered in `desk/scorecard.py` and has no data yet. EARNED needs 300 directional calls over 60
batches, batch-level t >= 2, net of 13 bp, above a random control. EARNED changes nothing by itself.

## Setup needed from the owner

- **Grok:** set `XAI_API_KEY` as a user environment variable. The request format comes from xAI's docs and is unit tested, but has not been run against the real API.
- **Testnet:** create a Hyperliquid testnet API wallet, then set `HL_TESTNET_ADDRESS`, `HL_TESTNET_KEY` and `APEX_DESK_VENUE=hl_testnet`. Public testnet endpoints were
  reached; signed orders have not been sent. 9 of the 29 coins (XRP, LINK, LTC, DOT, SEI, UNI, ENA, TRX, BCH) were not listed there on 2026-11-04 and are skipped.
- **Always-on host:** the paper run has covered 3 of 47 hourly cycles since Nov 2. Windows logged an unexpected shutdown; the PC was down until Nov 4 11:02.

- **Hourly task:** the fund has replaced the desk's tick; see `docs/SYSTEM.md`. Run `scripts/install_fund_task.ps1` yourself to start it.

Commands: `python scripts/desk_status.py`, `python scripts/paper_status.py`, `python -m apex.throne_test`.

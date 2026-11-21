# DRAFT registration: `index_rebalance_xyz` — S&P 500 / Nasdaq-100 Inclusion Flow on HIP-3 `xyz:` Stock Perps

Status: **DRAFT registration only (Rank #1 of 530 ideas in `docs/IDEA_TRIAGE.md`, score 21/30). Not merged into `docs/HL_EDGE.md`, trial count unchanged (310), not run on real data.**

## Mechanism & Counterparty
- Forced counterparty: $10T+ passive S&P 500 and Nasdaq-100 trackers legally mandated to buy additions and sell deletions on the effective close date.
- Execution edge: HIP-3 `xyz:` single-stock perps trade 24/7 with zero short-borrow fees and allow instant dollar-neutral hedging against `xyz:SP500` / `xyz:XYZ100`.
- Causal rule: enter on the first hourly close >= `announce_utc + 15 min` (long additions, short deletions, hedged `-w` in index perp, capped at 5% per stock), exit strictly 1 hour before `effective_close_utc`.

## Rules, Controls & Pass Bar
- Engine: `apex/strategies/index_rebalance_xyz.py`.
- Data required: dated S&P 500 & Nasdaq-100 official press-release announcement/effective-date ledger paired with `data/hl/xyz` hourly/4h bars and funding (forward-only for events on listed `xyz:` perps; historical equity backtest requires separate stock-underlying panel).
- Costs: conservative **standard** builder taker fee 9.0 bp + 3.0 bp slippage + hourly xyz funding (also report growth-mode 0.9 bp separately, never as primary pass bar).
- Controls: 200 random `xyz:` stock-vs-index pairs over identical holding windows.
- Pass bar: >= 20 live/recorded events, mean net/event > 0 with t >= 2.0, positive at double cost, above control + 2 sd, max DD < 10%.
- One cluster, one trial when registered.

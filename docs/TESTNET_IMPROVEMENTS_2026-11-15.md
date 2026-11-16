# Testnet execution and profitability improvements

## Scope and design

The owner requested better performance and profitability following the November
15 testnet review. Three approaches were considered: tune signals from recent
losses, increase trading cadence, or first correct execution and measurement.
The third was implemented. Signal tuning on this short, changing record would
confound strategy selection with testnet liquidity and account changes. Faster
checks do not by themselves improve the hourly strategy's return.

Acceptance: reject invalid margin readings for new geared exposure, preserve
reductions, count only confirmed positive fills as successes, retain ambiguous
order ownership without resubmission, and provide reproducible offline close
accounting with explicit missing-fee and history limits.

## Implemented

- `StackTestnetVenue.submit` blocks openings on nonfinite or negative margin
  readings, preserving the existing 80% limit and reduction path.
- Exchange responses need finite positive filled quantity and average price to
  count as confirmed fills. Partial fills retain their actual quantity. Ambiguous
  responses retain owned client IDs and do not trigger an in-function retry.
- `python -m apex.live.testnet_profitability --out reports/testnet_profitability_20261115.json`
  reads the three successive runners' actual testnet fill logs offline. It uses
  average entry cost, apportions opening and closing fees across partial closes
  and reversals, and provides per-coin diagnostics. It does not read research
  holdouts, contact an exchange, or modify runner state.
- Deduplication prefers exchange order IDs. Conflicting duplicate records and
  detectable missing-entry reductions invalidate that coin's close statistics.
  Unknown fees prevent a complete net return/win-rate claim.

## Observations, not strategy validation

The saved report covers 257 successful actual fill records through
2026-11-15 10:20:31 UTC. There are 112 closing fills: 39 profitable, 69 losing,
3 breakeven and 1 with unknown fees. The 111 known-fee closes have estimated net
P&L of -25.4393 and a profitable-close share of 35.1351%. Gross P&L across all
112 closes is -26.6178. Partial reductions count separately.

The earlier conversational estimate (36.6%, -29.30) incorrectly deduplicated
reused client IDs and treated missing fees as zero. Fifteen client IDs occur on
distinct exchange orders. The new report supersedes that calculation, but still
assumes an initially flat account and lacks liquidation/external-trade/funding
reconciliation. The existing journal equity combines exchange equity with
simulated shadow P&L; it is not pure account equity.

Recent hourly passes took about 23-34 seconds. Main checks run at minute 20;
the risk watcher runs every five minutes. Fresh tape writes were observed within
seconds. No measured evidence supports reducing these intervals as a profit fix.

## Strategy decision path

Before selecting or resizing a strategy, reconcile exchange fills, liquidation
events, funding, transfers and opening inventory to actual account equity.
Keep simulated spot/shadow returns separate. Compare the existing frozen paper
book over the identical interval with actual costs and tracking residuals.

If the reconciled result supports a new execution or signal hypothesis, register
its rules, cost assumptions, trial count, checkpoint and kill criterion before
reading its forward outcomes. Evaluate net expectancy and drawdown as well as
win rate; do not select coins from this report's short per-coin rankings. Existing
research checkpoints and risk limits remain in force. No new strategy is promoted
and no profitability improvement is claimed from unit tests.

## Verification and operations

Six new execution cases failed before the fix; the invalid-infinite-margin and
partial-fill cases already passed. Final targeted command:

```
python -m pytest -q tests/test_testnet_profitability.py tests/test_testnet_gear.py tests/test_testnet_tracking.py tests/test_testnet_min_order.py tests/test_testnet_gap.py tests/test_execution_audit.py tests/test_fast_watch.py --tb=short -p no:cacheprovider -p no:faulthandler
```

Result: **98 passed in 2.78 seconds**. One intermediate attempt encountered
fixture setup errors; an isolated retry and subsequent full targeted runs passed.
The full repository suite was not run. The report CLI completed without network.

No orders, funds, gear, cadence, strategy weights, restart flags or operational
deployments were changed. Active long-lived runners have not been restarted to
load the local execution patch. Deployment requires specific operational approval.

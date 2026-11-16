# Optimizer correctness pass

The owner asked to continue optimizing for better signals and profit. Inspection
found defects in the existing research evaluator that could favor misleading
results. Fixing those is necessary before trusting another optimization run.
This pass uses synthetic fixtures only, not registered holdouts or forward P&L.

## Changes and demonstrated effects

| Defect | Before | After |
|---|---|---|
| Monte Carlo omitted initial equity from its peak | One trade losing 10% reported zero drawdown | Reports 10% drawdown |
| Negative capital compounded normally | Two losses each exceeding capital could produce positive equity again | Exhausted capital remains zero; drawdown is 100% |
| Drawdown multiplied a negative signal score by a fraction | A losing signal with more drawdown got a higher score | Larger drawdown lowers both positive and negative scores |
| Signal score omitted initial equity | A series already down 50% at its first observation escaped that penalty | Starting capital is included in the peak |
| All optimization scores invalid | Returned trial zero as best | Raises an explicit no-valid-candidate error |
| Malformed simulation inputs | NaNs or accidental fallback to default trade count | Invalid inputs rejected explicitly |

The score retains its original positive-score penalty and 90% penalty cap.
For negative scores the same penalty is applied by division, so it cannot improve
the score. Invalid or nonpositive equity is unselectable. Monte Carlo still uses
the same seeded bootstrap sampling and output fields. Zero risk and empty trade
histories retain their prior supported behavior. Insolvency is a limited-capital
stress model, not an estimate of liability beyond account capital.

No strategy weights, signals, gates, live risk limits, research checkpoint dates
or execution cadence changed. Existing research results were not rescored. Any
new study must record this evaluator version; results produced under the old
version must not be silently overwritten or treated as directly comparable.

## Verification

Twelve regression cases failed on the original behavior across two test runs.
Final verification:

```
python -m pytest -q tests/test_research_integrity.py tests/test_core.py --tb=short -p no:cacheprovider -p no:faulthandler
```

**55 passed in 1.44 seconds.** This covers original core tests plus initial loss,
ruin, explicit seeded-path comparison, invalid inputs, candidate selection,
drawdown ordering, empty histories and zero risk. A sandboxed attempt hit Windows
permission errors on pytest's temporary directory; the permitted elevated rerun
passed. No full-repository run was performed. Git diff whitespace check passed.

## Remaining profitability work

The current testnet book is not validated by these tests. Its real account P&L
still needs reconciliation against fills, liquidation events, fees, funding and
transfers; simulated shadow P&L must be reported separately. Recent per-coin
winners are not a basis for choosing new signals. After reconciliation, a new
candidate needs a registered hypothesis and an untouched evaluation window with
realistic costs and the existing promotion gates. No operational restart or
deployment was performed in this pass.

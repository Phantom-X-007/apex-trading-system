# Execution, OMS and risk audit — 2026-11-21

Scope: source review and offline fixture simulation. No exchange call, account operation, runner restart, key read, or registered study/holdout run. Baseline commit: ce2f50a1ba23c7ffa4f683e73180abf78edb7069. Historical seed statistics are prior evidence, not a new run.

## E01: outage stress hides accrued funding and terminal market loss

High; risk measurement; blocks reliance on outage stress for mainnet. Before-fix source: `apex/stress_committee.py:348` skips the entire step when `shock.up[t]` is false. Pending price returns are applied only on reopening; funding for those steps is discarded. A horizon that ends before reopening reports no market loss.

Specification before implementation: positions are signed marked notionals relative to starting equity. For every scenario step, mark `n_new = n_old * (1 + r)` and `E_new = E_old + n_old * r - n_new * funding`. An unavailable venue forbids executions, liquidation processing and PC actions; it does not erase economic exposure or scenario-specified funding. Reopening remains a gap for stop fill checks, and must not book earlier price moves twice. Funding inputs are scenario assumptions: zero is appropriate if the scenario assumes settlements suspended. This does not assert what a real halted venue settles.

Failure modes covered: outage through terminal horizon; funding payable and receivable; reopening after multiple moves; a return path that recovers before reopening must still retain its adverse economic low; no orders/stops execute during outage. Offline-only source fix and regression evidence follow below. No live behavior changes.

# Cross-AI Wave 3 quantitative, security and execution audit

**Audited snapshot** `cab5bbb51a39732bb3326d5e27b3a2fa1a479ceb`

**Date** 2026-11-22 · **Scope** 27 Wave 2 closure IDs and 10 Wave 3 modules

**Result.** Wave 2 has **24 clean closures in the verified scope and 3 residual IDs**. All original remediation suite cases passed. Wave 3 has **13 confirmed findings** across the 10 modules: **0 CRITICAL, 8 HIGH, 5 MEDIUM, 0 LOW**. The strongest pre-live blockers are false-feasible allocations, a journal fork during ordinary checkpoint recovery, and forward earnings reported as realized trading PnL. HIGH denotes a materially wrong risk, attestation, or evidence decision if the output is consumed as documented. Severity reflects the dry-run and advisory exposure at this commit.

## Wave 2 closure verification summary

Verified the three merge commits in the audited first-parent history. PR #90 is `64fd1e6d`, #94 is `0d7ec18c`, and #96 is `cea27d18`. Reviewed the [original audit](CODEX_GPT62_WAVE2_AUDIT_2026-11-22.md), inspected the remediation paths and ran all three suites together with networking disabled. The evidence column identifies the regression at the audited commit. Residual cases extend the original fixture and are reproduced below.

| ID | Status | Verification |
|---|---|---|
| W2-01 | **Residual** | Empty listings and unknown client-ID misses preserve the opening gate, with reductions still available. A native lookup miss for a known venue ID can nevertheless clear the journal despite partial-fill evidence. [Cases](../../tests/test_wave2_oms_mm_audit_fixes.py#L18), [residual](#w2-01-and-w2-02). |
| W2-02 | **Residual** | Trade-only observations preserve partial fills across restart, deduplicate pages and require full wire quantity to mark filled. The conflicting native miss can still terminalize a partial order as `not_found`. [Cases](../../tests/test_wave2_oms_mm_audit_fixes.py#L56), [residual](#w2-01-and-w2-02). |
| W2-03 | Closed | Reduce-only IOC path checks residual positions and open orders. Incomplete fills and unavailable verification reads fail to certify flatten. [Cases](../../tests/test_wave2_oms_mm_audit_fixes.py#L140). |
| W2-04 | Closed | Both buy and sell wire prices preserve the caller's bound. [Case](../../tests/test_wave2_oms_mm_audit_fixes.py#L194). |
| W2-05 | Closed | Missing exchange time remains unverified and fails clock readiness. [Case](../../tests/test_wave2_oms_mm_audit_fixes.py#L204). |
| W2-06 | Closed | Option delta uses signed underlying units and the underlying mark. Option premiums stay out of spot valuation marks. [Case](../../tests/test_wave2_oms_mm_audit_fixes.py#L228). |
| W2-07 | Closed | Spot enters consolidated exposure once, with gross preserved across opposing exposures. [Cases](../../tests/test_wave2_oms_mm_audit_fixes.py#L244). |
| W2-08 | Closed | BTC beta hedge uses inventory projected after direct reductions. [Case](../../tests/test_wave2_oms_mm_audit_fixes.py#L280). |
| W2-09 | Closed | A held symbol without an executable mark appears explicitly as an unresolved close. [Case](../../tests/test_wave2_oms_mm_audit_fixes.py#L298). |
| W2-10 | Closed | Ladder budgets reserve gross and net headroom across quote sides and pending hedges. [Cases](../../tests/test_wave2_oms_mm_audit_fixes.py#L312). |
| W2-11 | Closed | HALT projects in the reduction-only region with portfolio and venue limits. [Case](../../tests/test_wave2_stack_risk_tca_fixes.py#L52). |
| W2-12 | Closed | Holding venues survive multi-venue reduction planning. Unknown venue yields an unresolved, nonactionable ticket. [Case](../../tests/test_wave2_stack_risk_tca_fixes.py#L121). |
| W2-13 | Closed | Flip opening is deferred and carries an explicit close dependency. [Case](../../tests/test_wave2_stack_risk_tca_fixes.py#L211). |
| W2-14 | Closed | Effective drawdown FLATTEN forces IOC even for a post-only sleeve. [Case](../../tests/test_wave2_stack_risk_tca_fixes.py#L262). |
| W2-15 | Closed | Adjacent confidence levels survive with distinct lossless keys. [Case](../../tests/test_wave2_stack_risk_tca_fixes.py#L319). |
| W2-16 | Closed | Matched delta-neutral positions preserve zero common-factor PnL. Basis and funding remain separate exposures. [Case](../../tests/test_wave2_stack_risk_tca_fixes.py#L339). |
| W2-17 | **Residual** | A completely absent venue map now creates a constrained scalar bucket or rejects a cap mapping. With a partial map, unmapped assets can still receive the full portfolio cap while the audit says caps are respected. [Case](../../tests/test_wave2_stack_risk_tca_fixes.py#L375), [residual](#w2-17). |
| W2-18 | Closed | Uncovered gross is surfaced and below-threshold portfolio VaR is flagged as non-decision-grade. [Case](../../tests/test_wave2_stack_risk_tca_fixes.py#L422). |
| W2-19 | Closed | TCA rejects inconsistent price, quantity and reported fill notional. [Case](../../tests/test_wave2_stack_risk_tca_fixes.py#L473). |
| W2-20 | Closed | Crossed-through passive quotes mint zero fills on zero trade volume. [Case](../../tests/test_wave2_stack_risk_tca_fixes.py#L519). |
| W2-21 | Closed | Single-venue execution simulators reject mixed-venue frame sequences. [Case](../../tests/test_wave2_stack_risk_tca_fixes.py#L585). |
| W2-22 | Closed | Matched open orders break on conflicting side, instrument, price, quantity or order identity, and on missing required exchange terms. [Cases](../../tests/test_wave2_reconcile_treasury_admin_fixes.py#L51). |
| W2-23 | Closed | Matched fills break on instrument and available order-association conflicts. [Cases](../../tests/test_wave2_reconcile_treasury_admin_fixes.py#L205). |
| W2-24 | Closed | Canonical chain/address deduplication preserves one authoritative snapshot, NAV and planner conservation. [Cases](../../tests/test_wave2_reconcile_treasury_admin_fixes.py#L308). |
| W2-25 | Closed | Rejected redemptions leave fees, time and events untouched. Neighboring failed transactions also leave zero mutations. [Cases](../../tests/test_wave2_reconcile_treasury_admin_fixes.py#L412). |
| W2-26 | Closed | Return marking immediately recomputes management and performance fees. [Cases](../../tests/test_wave2_reconcile_treasury_admin_fixes.py#L475). |
| W2-27 | Closed | Historical statements replay through the requested cutoff or reject unavailable history. Later subscriptions and fees stay outside the earlier statement. [Cases](../../tests/test_wave2_reconcile_treasury_admin_fixes.py#L527). |

## Wave 3 severity table

Line references and probe results are pinned to the audited snapshot. Each finding has a standalone [offline probe](#wave-3-offline-probes).

| ID | Severity | Code | Confirmed consequence |
|---|---|---|---|
| W3-01 | MEDIUM | `apex/strategies/flashloan_master_engine.py:2417–2433` | Loop eligibility tests absolute leveraged carry and NPV. A 2× loop at 10% collateral yield and 15% debt APR passes with **−500 bp** incremental annual carry, booking **$1,197.48** modeled 90-day value versus **$2,465.75** on the same unlevered equity. This is positive absolute carry and a negative leverage upgrade. |
| W3-02 | HIGH | `apex/strategies/flashloan_safety_verifier.py:418–420,454–459,1507–1536,1560–1564` | Gate 5 enforces mandatory profit only at the sampled stresses at or below the required multiple. A valid 2×/10× schedule produces `WARN` on a margin that is negative at the required 5× scenario. The default grid correctly returns `BLOCK`. The warning can claim 5× profitability without having evaluated it. |
| W3-03 | HIGH | `apex/strategies/legacy_upgrade_synergies.py:1492–1528,1539–1545`, `docs/GROUND_TRUTH.md:88–105` | The weekend extractor applies open-labelled candle closes and volumes at the entry label. Changing the Sunday 20:00 4h candle's eventual close changes the same Sunday 20:00 signal from flat to +10%, though the close arrives Monday 00:00. Label inputs by availability and test open-labelled ingestion. |
| W3-04 | HIGH | `apex/fund/multi_sleeve_paper_runner.py:688–713,817–836,1684–1744,1847–1860` | A crash or failed checkpoint after the journal append leaves disk state behind the hash chain. Startup accepts the stale checkpoint and the next tick appends a duplicate sequence. The offline fixture sees two journal entries versus a one-tick checkpoint, then appends sequence 2 again and fails chain verification. |
| W3-05 | MEDIUM | `apex/fund/multi_sleeve_paper_runner.py:182–191,1325–1333,1376–1392,1434–1441` | A missing snapshot time is deemed zero seconds old. A supplied age also takes precedence over the timestamp, and non-finite numeric age uses the helper's zero default. The probe reports fresh for unknown age and stale for an explicitly hour-old timestamp. Untimestamped inputs can earn misleading freshness evidence. |
| W3-06 | MEDIUM | `apex/ops_failover_manager.py:509–524,651–655,677–679` | The constructor's configured default TTL is shadowed by the method's static default argument. A store configured for 800 ms grants 30,000 ms when the caller omits the per-call TTL, delaying expiry by 29.2 seconds versus configuration. |
| W3-07 | HIGH | `apex/risk/counterparty_credit_monitor.py:1194–1197,1249–1253,1441–1444,1488–1499,1743–1748` | Missing critical stablecoin data becomes nominal. A symbol-only USDC record receives **100/PRIME** with reserve coverage displayed as 1.0 and status `ok`. A stalled or incomplete feed can leave venue contagion caps at their ordinary levels. |
| W3-08 | HIGH | `apex/fund/zk_solvency_attestor.py:1369–1394,1600–1626,1723–1726` | Identical reserve observations are summed twice at issuance and in verifier arithmetic. Importing the same $60 reserve row twice commits $120 against $100 of liabilities. The Merkle and certificate digests bind the supplied list, leaving source uniqueness and ownership to independent evidence. |
| W3-09 | MEDIUM | `apex/fund/dynamic_rebalance_qp.py:1405–1423,1449–1468,1487–1496` | The backtest settles funding into returns but excludes it from the equity denominator when computing drift and turnover. With flat prices and a 5 bp funding debit to equity, the capped Markowitz target reports **zero** second-bar turnover. Correct drift requires `0.0000500250` turnover in portfolio-weight units before execution costs. |
| W3-10 | HIGH | `apex/micro/hawkes_contagion_engine.py:1433–1441,1451–1473,1529–1541` | Default dimensionality is inferred from the complete input stream before causal windowing. A new flow dimension first appearing at t=11 changes the fitted state at t=10 from 1D to 2D, despite the correct t=10 event slice. The early output changes even with deterministic refits. |
| W3-11 | HIGH | `apex/fund/pareto_capital_allocator.py:748–760,794–807,1522–1553` | A bounded projection can drop a **feasible 75% gross minimum** with overlapping venue/category caps. The probe produces a **60%** portfolio and the optimizer's frontier audit returns `all_feasible=True`. The audit omits gross lower-bound residuals. A feasible comparison portfolio is `[0, .375, .375]`. |
| W3-12 | HIGH | `apex/strategies/flashloan_master_engine.py:2214–2242,3459–3478,3511–3520` | Replay books the entire 90-day refinance NPV as realized on the execution tick and accounts for all one-off costs as gas. One event realizes **$5,464.98** and annualizes at **1,994.72%** versus **22.16%** in the horizon-aware offer, a **90×** annualization difference. |
| W3-13 | MEDIUM | `apex/strategies/legacy_upgrade_synergies.py:1492–1495,1526–1530,1673–1679` | "Daily" volume sums a fixed 24 bars. A constant-flow synthetic feed has **$2.4M** trailing volume on hourly input and **$9.6M** on 4h input. This changes the liquidity gate and inferred depth for the same underlying activity. |

### Module coverage

| Module | CRITICAL | HIGH | MEDIUM | LOW | IDs |
|---|---:|---:|---:|---:|---|
| `flashloan_master_engine.py` | 0 | 1 | 1 | 0 | W3-01, W3-12 |
| `flashloan_safety_verifier.py` | 0 | 1 | 0 | 0 | W3-02 |
| `legacy_upgrade_synergies.py` | 0 | 1 | 1 | 0 | W3-03, W3-13 |
| `multi_sleeve_paper_runner.py` | 0 | 1 | 1 | 0 | W3-04, W3-05 |
| `ops_failover_manager.py` | 0 | 0 | 1 | 0 | W3-06 |
| `counterparty_credit_monitor.py` | 0 | 1 | 0 | 0 | W3-07 |
| `zk_solvency_attestor.py` | 0 | 1 | 0 | 0 | W3-08 |
| `dynamic_rebalance_qp.py` | 0 | 0 | 1 | 0 | W3-09 |
| `hawkes_contagion_engine.py` | 0 | 1 | 0 | 0 | W3-10 |
| `pareto_capital_allocator.py` | 0 | 1 | 0 | 0 | W3-11 |
| **Total** | **0** | **8** | **5** | **0** | **13** |

## Highest-ROI pre-live and profit-integrity work

1. **Preserve OMS uncertainty and make recovery authoritative.** Keep a partial order unresolved when native absence conflicts with fills unless authoritative history establishes its terminal state. Reject incomplete venue attribution for hard caps. On paper startup, verify the checkpoint against the journal before accepting a tick. Recover from the last valid record or stop with a repair diagnostic. Regression-test each persistence failure boundary.
2. **Separate transaction PnL from modeled carry and price the actual increment.** Settle only execution cash flows on entry. Track funding and refinancing savings over time, along with reserved capital, financing costs and a like-for-like unlevered benchmark. Pin the required gas-stress multiple in every scenario grid and evaluate it against that bundle's cost and profit floor.
3. **Make freshness and causal inputs part of the schema.** Require explicit, valid event and arrival times for decision-grade paper quotes and credit telemetry. Translate open-labelled candles to availability time and compute volume over 24 elapsed hours. Register Hawkes dimensions before replay so new categories cannot change prior fits. Rebuild any affected forward or backtest comparison from these corrected inputs.
4. **Enforce independently verifiable capital inputs and constraints.** Canonicalize and deduplicate reserve sources on both issuer and verifier paths. Tie a coherent as-of reserve set to independent balances and proof of control. Treat the certificate digest as integrity evidence for the supplied data. Solve the allocator's lower-gross and upper-cap intersection explicitly, include a lower-bound residual in its audit, and stop on an unsatisfied mandatory floor.
5. **Validate funded integration separately.** Exercise failover against a single authoritative lease store with atomic acquisition and fencing at the order boundary, and measure effective TTL with production-like clock skew. Replay the dynamic-QP strategies with funding-adjusted equity and execution costs. Register refreshed comparison outputs before using them for promotion.

## Verification evidence

- **Wave 3, hard offline isolation:** `205 passed, 0 failed, 0 skipped` in **96.98 s**, exit 0. Used the already-local `apex-hl:latest` image (short ID `2228e796e5c4`), Docker `--pull never --network none --read-only`, the repo mounted read-only at `/audit`, and a writable temporary filesystem at `/tmp`. Ran `python -m pytest -q -p no:cacheprovider --basetemp=/tmp/pt-w3audit` with the ten suites below.
- **Wave 3, Windows path:** `205 passed, 0 failed, 0 skipped` in **70.57 s**, exit 0. Ran the same pytest args through `runpy.run_module("pytest", run_name="__main__", alter_sys=True)` on Windows with `--basetemp=C:\Users\User\AppData\Local\Temp\pt-w3audit`. The launcher registered an audit hook denying Python socket operations and child-process launches before importing pytest. The Docker pass gives an independent OS-level network boundary.
- **Wave 2, hard offline isolation:** `55 passed, 0 failed, 0 skipped` in **6.13 s**, exit 0, using the same Docker restrictions with `--basetemp=/tmp/pt-w2audit`.
- **Independent probes:** All 13 Wave 3 probes and both Wave 2 residual probes ran under Docker `--network none`. Their assertions capture the observed defective behavior at `cab5bbb5` for reproducibility. Verification used synthetic inputs, fake adapters and temporary runner state.

```text
tests/test_counterparty_credit_monitor.py
tests/test_dynamic_rebalance_qp.py
tests/test_flashloan_master_engine.py
tests/test_flashloan_safety_verifier.py
tests/test_hawkes_contagion_engine.py
tests/test_legacy_upgrade_synergies.py
tests/test_multi_sleeve_paper_runner.py
tests/test_ops_failover_manager.py
tests/test_pareto_capital_allocator.py
tests/test_zk_solvency_attestor.py

tests/test_wave2_oms_mm_audit_fixes.py
tests/test_wave2_stack_risk_tca_fixes.py
tests/test_wave2_reconcile_treasury_admin_fixes.py
```

The offline result covers deterministic model and state transitions. Venue settlement quality, live deployment wiring, independently held assets, reserve liabilities' real-world completeness, and out-of-sample alpha remain outside the evidence.

## Wave 2 residual probes

Run each Python block from the audited repo root with the test dependencies installed and networking disabled. The order fixture uses `FakeCcxtExchange` only.

### W2-01 and W2-02

`apex/desk/ccxt_universe.py:1648–1662,1680–1727` sets terminal `not_found` for a known-ID native miss after collecting evidence of a partial quantity. The two reads can disagree during a transient exchange or replica failure. Observed output was `partially_filled_unknown not_found 0.1 0`. The authoritative terminal criteria should account for prior partial fills and still-open residuals.

```python
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from apex.desk import ccxt_universe as ccxt

class OrderNotFound(Exception):
    pass

with TemporaryDirectory() as d:
    exchange = ccxt.FakeCcxtExchange(has_overrides={
        "fetchOrder": False, "fetchOpenOrders": False, "fetchClosedOrders": False})
    journal = ccxt.UniversalSentJournal(Path(d) / "orders.jsonl")
    adapter = ccxt.UniversalCcxtAdapter(exchange, journal)
    exchange.set_market_depth("BTC", .01)
    exchange.inject_timeout_after_accept()
    adapter.submit_order("audit", "BTC", "buy", 1, 70_000)
    partial, = adapter.reconcile_unknown()
    exchange.has["fetchOrder"] = True
    restarted = ccxt.UniversalCcxtAdapter(exchange, journal)
    with patch.object(exchange, "fetch_order", side_effect=OrderNotFound("transient read miss")):
        resolved, = restarted.reconcile_unknown()
    print(partial.status, resolved.status, resolved.filled_qty, len(journal.pending_unknown()))
    assert partial.status == "partially_filled_unknown"
    assert resolved.status == "not_found" and resolved.filled_qty == .1
    assert not journal.pending_unknown()
```

### W2-17

`apex/risk/stress_engine.py:1765–1781,1789–1803` routes missing assignments to `default` and uses the portfolio gross cap for that bucket when the cap mapping omits it. The probe allocates 25% to B and says caps are respected despite B having no venue attribution. A 2% cap for A's venue cannot be relied on when B may also route there. Require complete attribution or an explicitly capped and conservatively treated unresolved bucket.

```python
from apex.risk.stress_engine import allocate_fractional_kelly
out = allocate_fractional_kelly([0., .10], [[.10, 0.], [0., .10]],
    asset_names=["A", "B"], venue_map={"A": "venue-a"}, max_venue_gross={"venue-a": .02},
    gross_cap=.5, net_cap=.5, max_abs_weight=.5)
print(out["weights"], out["caps_respected"], out["venue_gross_exposure"])
assert out["caps_respected"] and out["weights"]["B"] > .02
```

## Wave 3 offline probes

Copy each block into `python -B -` with stdin, or run it in an offline Python REPL. The probes use test fixtures only. No credentials, network calls or live data are required.

### W3-01 Incremental loop economics

```python
from apex.strategies.flashloan_master_engine import evaluate_atomic_refi_and_loop
r = evaluate_atomic_refi_and_loop(operation="leverage_loop_construct",
    equity_usd=100_000, target_leverage=2, collateral_yield_apr=.10,
    target_borrow_apr=.15, cost_of_capital_apr=0)
unlevered_npv = 100_000 * .10 * r.holding_horizon_days / 365
print(r.executable, r.annual_savings_bp, r.holding_horizon_npv_usd, unlevered_npv)
assert r.executable and 0 < r.holding_horizon_npv_usd < unlevered_npv
```

### W3-02 Gas-stress grid coverage

```python
from apex.strategies.flashloan_safety_verifier import FlashloanBundleSpec, VerifierPolicy, gate_5_gas_and_blob_stress
spec = FlashloanBundleSpec("research", "ethereum", "arb", "balancer_v3",
    "USDC", 10_000, "private_bundle", expected_end_notional_usd=10_040,
    base_gas_usd=10)
sparse = gate_5_gas_and_blob_stress(spec, VerifierPolicy(gas_stress_multipliers=(2., 10.)))
dense = gate_5_gas_and_blob_stress(spec)
print(sparse.status, dense.status)
assert sparse.status != "BLOCK" and dense.status == "BLOCK"
```

### W3-03 Open-labelled candle leakage

```python
import pandas as pd
from apex.strategies.legacy_upgrade_synergies import extract_weekend_fade_events_causal
idx = pd.date_range("2026-01-01", "2026-01-05 04:00", freq="4h")
df = pd.DataFrame({"close": 100., "volume": 1_000.}, index=idx)
a = extract_weekend_fade_events_causal({"X": df}).iloc[0]
df.loc[a.entry_time, "close"] = 110.  # open-labelled candle closes four hours after entry
b = extract_weekend_fade_events_causal({"X": df}).iloc[0]
print(a.weekend_move, b.weekend_move)
assert a.weekend_move == 0 and b.weekend_move > .09
```

### W3-04 Paper checkpoint failure and retry

```python
from tempfile import TemporaryDirectory
from unittest.mock import patch
from apex.fund import multi_sleeve_paper_runner as paper
with TemporaryDirectory() as d:
    r = paper.MultiSleevePaperRunner(d)
    r.run_tick("2026-01-01T00:00:00Z", {"BTC": 100}, {})
    with patch.object(paper.fsutil, "write_durable", side_effect=OSError("injected persistence error")):
        try:
            r.run_tick("2026-01-01T01:00:00Z", {"BTC": 100}, {})
        except OSError:
            pass
        else:
            raise AssertionError("expected failed checkpoint")
    restored = paper.MultiSleevePaperRunner(d)
    before = restored.verify_journal_chain()
    replay = restored.run_tick("2026-01-01T01:00:00Z", {"BTC": 100}, {})
    after = restored.verify_journal_chain()
    print(before["entries"], before["state_head_matches"], replay.seq, after["valid"])
    assert before["entries"] == 2 and not before["state_head_matches"]
    assert replay.seq == 2 and not after["valid"]
```

### W3-05 Unknown quote age

```python
from tempfile import TemporaryDirectory
from apex.fund.multi_sleeve_paper_runner import MultiSleevePaperRunner
with TemporaryDirectory() as d:
    r = MultiSleevePaperRunner(d)
    unknown = r.run_tick("2026-01-01T00:00:00Z", {"BTC": 100}, {})
    stale = r.run_tick("2026-01-01T01:00:00Z", {"BTC": 100}, {},
        market_data_ts_utc="2026-01-01T00:00:00Z")
    print(unknown.freshness_ok, stale.freshness_ok)
    assert unknown.freshness_ok and not stale.freshness_ok
```

### W3-06 Configured lease default TTL

```python
from apex.ops_failover_manager import LeaderLeaseStore
store = LeaderLeaseStore(clock_skew_guard_ms=50, default_ttl_ms=800)
ok, lease, _ = store.acquire_or_renew("primary", 100)
print(ok, lease.lease_ttl_ms, lease.expires_at_ms)
assert ok and lease.expires_at_ms != 900
```

### W3-07 Incomplete reserve telemetry

```python
from apex.risk.counterparty_credit_monitor import score_stablecoin_health
absent = score_stablecoin_health({"symbol": "USDC"})
observed = score_stablecoin_health({"symbol": "USDC", "reserve_backing_ratio": 1.0})
print(absent.score, absent.tier, absent.signal_breakdown["reserve_backing_ratio"])
assert absent.score == observed.score == 100 and not absent.telemetry_corrupt
```

### W3-08 Duplicate reserve accounting

```python
from decimal import Decimal
from apex.fund.zk_solvency_attestor import AccountLiability, AssetReserveAttestation, issue_solvency_certificate
liabilities = [AccountLiability("client-example", Decimal(100))]
snapshot = AssetReserveAttestation("fixture-custodian", "reserve-account", Decimal(60))
single = issue_solvency_certificate(liabilities, [snapshot], "2026-01-01", salt_seed=b"audit")
duplicate = issue_solvency_certificate(liabilities, [snapshot, snapshot], "2026-01-01", salt_seed=b"audit")
print(single.total_assets, duplicate.total_assets)
assert (single.total_assets, duplicate.total_assets) == (Decimal(60), Decimal(120))
```

### W3-09 Funding-adjusted weights

```python
import numpy as np
from apex.fund.dynamic_rebalance_qp import AlphaPredictorSpec, simulate_gp_vs_naive_causal
r = simulate_gp_vs_naive_causal(np.zeros((5, 2)),
    np.tile([.02, -.02], (5, 1)), [AlphaPredictorSpec("carry", 10.)],
    cov_matrix=np.eye(2) * .001, funding_rates=np.tile([.01, 0.], (5, 1)))
w_before = np.asarray(r.naive_weights_history[0])
w_target = np.asarray(r.naive_weights_history[1])
reference = float(np.abs(w_target - w_before / (1 + r.naive_gross_returns[1])).sum())
print(r.naive_gross_returns[1], r.naive_turnovers[1], reference)
assert r.naive_turnovers[1] == 0 and reference > 0
```

### W3-10 Hawkes fit prefix invariance

```python
from apex.micro.hawkes_contagion_engine import PointEvent, evaluate_contagion_stream_causal
past = [PointEvent(float(t), 0) for t in (0, 1, 2, 4, 6, 8)]
kwargs = dict(window_s=20, min_events=4, eval_timestamps=[10], beta_init=1.)
a, _ = evaluate_contagion_stream_causal(past, **kwargs)
b, _ = evaluate_contagion_stream_causal(past + [PointEvent(11., 1)], **kwargs)
dims = [s[0].to_dict()["params"]["n_dims"] for s in (a, b)]
print(dims)
assert dims == [1, 2]
```

### W3-11 Pareto gross-floor feasibility

```python
from apex.fund.pareto_capital_allocator import ParetoConfig, SleeveSpec, optimize_pareto_frontier, project_feasible_weights
sleeves = [SleeveSpec("A", "x", "one"), SleeveSpec("B", "x", "two"),
           SleeveSpec("C", "y", "one")]
cfg = ParetoConfig(population_size=4, n_generations=1, min_gross_weight=.75,
                   category_caps={"x": .4}, venue_caps={"one": .4})
w = project_feasible_weights([.35, .35, .35], sleeves, cfg)
reference = [0., .375, .375]
assert sum(reference) >= .75 and max(reference) <= cfg.max_sleeve_weight
assert reference[0] + reference[1] <= .4 and reference[0] + reference[2] <= .4
returns = [[.01, .02, -.01], [-.02, .01, .03], [.03, -.01, .01], [.01, .01, -.02]]
out = optimize_pareto_frontier(returns, sleeves, cfg)
gross = [x.gross_weight for x in out.pareto_front]
print(w.sum(), gross, out.constraint_audit["all_feasible"])
assert w.sum() < .75 and min(gross) < .75 and out.constraint_audit["all_feasible"]
```

### W3-12 Refinance replay settlement

```python
import math
from apex.strategies.flashloan_master_engine import (
    FlashloanStreamEvent, evaluate_atomic_refi_and_loop, simulate_flashloan_stream_causal)
offer = evaluate_atomic_refi_and_loop(holding_horizon_days=90)
r = simulate_flashloan_stream_causal([FlashloanStreamEvent(1_000, offer)])
e = r["events"][0]
print(offer.holding_horizon_days, e["realized_net_pnl_usd"],
      r["summary"]["realized_annualized_romc"], offer.annualized_romc)
assert e["status"] == "FILLED" and offer.holding_horizon_npv_usd > 0
assert math.isclose(e["realized_net_pnl_usd"], offer.holding_horizon_npv_usd)
assert math.isclose(r["summary"]["realized_annualized_romc"], 90 * offer.annualized_romc)
```

### W3-13 Daily-volume time units

```python
import pandas as pd
from apex.strategies.legacy_upgrade_synergies import extract_weekend_fade_events_causal
values = []
for freq in ("1h", "4h"):
    idx = pd.date_range("2026-01-01", "2026-01-05 04:00", freq=freq)
    hours = int(freq[:-1])
    df = pd.DataFrame({"close": 100., "volume": 1_000. * hours}, index=idx)
    values.append(extract_weekend_fade_events_causal({"X": df}).iloc[0].daily_volume_usd)
print(values)
assert values == [2_400_000., 9_600_000.]
```

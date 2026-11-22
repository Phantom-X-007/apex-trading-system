# APEX Wave 2 independent quant, risk, and OMS audit

Audited source commit `c9bcfc4fabd9477b8d138b5e5cc0e46cc696eb07` on 2026-11-22. Scope covers the eight modules below and the venue journal contract they depend on. All counterexamples use synthetic data, in-process exchange fixtures, or pure functions. Severity reflects the impact if the affected interface feeds order execution, live risk decisions, or official reporting. The findings establish behavior at the cited interfaces. The stack emits tickets, the MM path is a simulator, and the treasury planner emits unsigned dry runs on this revision.

| Severity | Findings |
| --- | ---: |
| CRITICAL | 0 |
| HIGH | 20 |
| MEDIUM | 6 |
| LOW | 1 |
| **Total** | **27** |

## Five highest-ROI pre-live fixes

1. **Keep uncertain CCXT orders unresolved until authoritative evidence arrives.** Distinguish an empty listing, a partial fill, and a terminal order. Retain symbol and venue order ID across restarts. Reconcile by identity and cumulative fill and block further exposure while the outcome remains ambiguous. See W2-01 and W2-02.
2. **Make flatten verifiable and venue-specific.** Route each close to the holding venue and account, use an executable reduce-only close, report missing marks and remaining exposure, and declare completion only after a fresh position and order check. See W2-03, W2-09, W2-12, and W2-14.
3. **Enforce caps on the actual transition and worst-case fills.** Recheck constraints after HALT, reserve portfolio headroom across the whole MM quote batch, and defer sign-flip opens until the close is confirmed. See W2-10, W2-11, and W2-13.
4. **Normalize investment exposure before using it in risk.** Mark options from underlying delta units, include spot in portfolio totals, reject or flag material VaR coverage gaps, and require a venue map when applying venue-specific Kelly caps. See W2-06, W2-07, W2-17, and W2-18.
5. **Reconcile economic attributes as well as identifiers.** Compare instrument, direction, open quantity, and limit on working orders. Validate the market and order association of each fill. Treat a matched ID with conflicting exposure as a break. See W2-22 and W2-23.

## Universal CCXT adapter and wallet aggregation

| ID | Severity | Location and defect | Offline evidence and expected invariant |
| --- | --- | --- | --- |
| W2-01 | HIGH | `apex/desk/ccxt_universe.py:1622–1675,1899–1905` and `apex/desk/venue_spine.py:261–269`. A miss in a listing or trade history becomes terminal `not_found`. Those reads can omit an accepted order while it is propagating or outside the returned page. The journal clears the uncertain outcome and readiness can subsequently see a clean journal. | `timeout`. The fixture accepted one resting order, then raised a timeout. During a transient empty open-order listing, reconciliation recorded `not_found` and left zero unresolved entries despite one actual open order. Only an authoritative absence should clear an uncertain submit. |
| W2-02 | HIGH | `apex/desk/ccxt_universe.py:1646–1665`. A match in trade history unconditionally yields terminal `filled`. The code neither compares filled quantity with the sent quantity nor preserves uncertainty about the remaining leg. | `partial_trade`. The trade-only lookup reports `filled` for 0.1 contracts while 0.9 remain open. A trade establishes a fill, and only a final order state establishes that the residual is gone. |
| W2-03 | HIGH | `apex/desk/ccxt_universe.py:1803–1817,1897,1923–1963`. The emergency close uses the regular limit submission without IOC. An accepted open order counts as a completed close. Unsupported position enumeration also falls through to success with zero evidence. | `flatten`. FLATTEN returns `flattened=True` with status `open`, 0.1 filled, and 0.9 contracts still held. Completion must be based on verified residual positions and working orders. |
| W2-04 | HIGH | `apex/desk/ccxt_universe.py:1718–1735,1779–1781,1816–1817`. Nearest-tick exchange precision can round a buy limit up or a sell limit down. The adapter validates the rounded price's format but does not preserve the caller's price bound. | `rounding`. Buy limit $65,012.96 rounds to the $65,013.00 ask and fills at that price. A limit that was passive becomes marketable and pays above the caller's bound. Use side-conservative rounding or reject an incompatible bound. |
| W2-05 | MEDIUM | `apex/desk/ccxt_universe.py:1976–1985,2628–2640`. The adapter substitutes receipt time for a missing exchange timestamp. Preflight interprets the invented equality as a verified clock and a fresh exchange observation. | `timestamp`. A valid BBO with no exchange timestamp passes the freshness and clock check with age and skew both zero. An unverified exchange clock must be surfaced separately from receipt freshness. |
| W2-06 | HIGH | `apex/desk/ccxt_universe.py:2026–2034,2181–2189`. Delta is applied to the option's own premium notional, which can differ dramatically from underlying notional. The raw wallet reader also admits option marks into the base-asset mark table, so an option premium can become a fallback asset valuation. | `exposures`. One call on 1 BTC with 0.5 delta, a $60,000 underlying, and a $2,000 premium notional reports $1,000 of option delta. The first-order exposure is $30,000. Normalize option delta to signed underlying units and source the underlying mark explicitly. |
| W2-07 | HIGH | `apex/desk/ccxt_universe.py:2167–2171,2193–2195,2262–2273`. Spot inventory is included in the vertical breakout but excluded from consolidated gross, net, asset, and risk-book positions. | `wallet_spot`. An otherwise unhedged 1 BTC spot balance reports $60,000 spot net and $0 portfolio net. Consolidated directional exposure should include every exposure bucket once. |

## Intafaced market-making engine

| ID | Severity | Location and defect | Offline evidence and expected invariant |
| --- | --- | --- | --- |
| W2-08 | HIGH | `apex/desk/intafaced_mm_engine.py:942–958,997–1043`. The BTC beta hedge is sized from the original portfolio. Direct inventory hedges then remove the same factor exposure without updating the BTC hedge. | `hedge`. With beta 1 and a zero beta band, the desk starts at +$50,000 BTC-equivalent, sells $50,000 BTC and $20,000 ETH, and projects to −$20,000 beta. Size direct reductions first or solve both together against projected positions. |
| W2-09 | HIGH | `apex/desk/intafaced_mm_engine.py:927–930,962–990,1095–1104,1145–1170`. Emergency closes iterate through symbols with positive marks. Held symbols with a missing or invalid market snapshot silently disappear from the FLATTEN signal. | `mm_flatten`. Drawdown trips with 2 ETH held and only a BTC snapshot. The batch enters `FLATTEN` with an empty close list. Enumerate held positions independently of quotes and explicitly mark unresolved closes. |
| W2-10 | HIGH | `apex/desk/intafaced_mm_engine.py:1145–1169,1361–1408`. Gross and net limits test current inventory only. Each ladder allocates its own asset headroom and does not reserve the portfolio budget across orders. | `mm_caps`. Starting flat at a $25,000 gross and net cap, the normal BTC bid ladder totals $44,962.97. A one-sided fill sequence can breach both caps from a single generated batch. Budget for the worst side of the outstanding quotes and pending hedges. |

The reservation-price sign follows `anchor − gamma × tau × covariance × inventory` when sigma is an absolute price volatility and positions are in base units, as fed by `quote_all` at `apex/desk/intafaced_mm_engine.py:862–905,1095–1112`. The ladder has explicit post-rounding touch checks at `apex/desk/intafaced_mm_engine.py:1379–1382,1421–1425` and a final self-cross check at `apex/desk/intafaced_mm_engine.py:1443–1448`. The demonstrated hedge defect is sequencing and residual exposure.

## Central-book orchestration

| ID | Severity | Location and defect | Offline evidence and expected invariant |
| --- | --- | --- | --- |
| W2-11 | HIGH | `apex/fund/strategy_stack_orchestrator.py:879–914,932–954`. HALT clips each side after the cap projections and can remove a proposed offset while preserving the other side. It returns the modified target without rechecking net and concentration. | `stack_halt`. Net cap is zero. A +5% A and −5% B target is balanced. Holding only A, HALT removes the B opening and returns +5% net even though it could reduce A to zero. Project inside the reduction-only feasible region. |
| W2-12 | HIGH | `apex/fund/strategy_stack_orchestrator.py:698–718,975–988,1065–1070,1169–1170`. The held-state interface has no venue dimension. For a held symbol with no sleeve target or external override, the close defaults to Hyperliquid. One symbol-level route cannot represent positions held on multiple venues. | `stack_venue`. Supply the symbol-only current book for a BTC position held at OKX and request FLATTEN with no active sleeve. The only reduction ticket is for Hyperliquid. Preserve per-venue positions through ticket building and refuse to guess the venue of a close. |
| W2-13 | HIGH | `apex/fund/strategy_stack_orchestrator.py:990–1041`. A sign flip emits its close and fresh open in the same batch with no execution dependency. Sorting puts the reduction first but does not make venue acceptance, fill, or flatness a prerequisite. Both legs can be passive. | `stack_flip`. A +3% to −4% BTC flip returns passive reduce-only sell $7,500 and independently actionable passive sell $10,000. If the close rests or rejects, an executor that consumes both tickets in order can submit the opening leg against the old inventory. Defer that leg until a fresh residual check confirms the close. |
| W2-14 | HIGH | `apex/fund/strategy_stack_orchestrator.py:763–775,721–735,985–988,1029`. A drawdown hard stop selects a flat target, but IOC is forced only if the explicit `flatten_active` flag is set. An MM sleeve's post-only close can rest during a risk stop. | `drawdown_ticket`. At the 10% hard stop, a held BTC position produces a reduce-only zero-target ticket with `POST_ONLY_ALO`. Propagate the effective flatten state to the close order policy. |

Netting uses `long + short − abs(long − short) = 2 × matched` before caps at `apex/fund/strategy_stack_orchestrator.py:1112–1152`. That identity holds for the canonical-symbol arithmetic. A venue-aware execution inventory is still needed to turn the resulting target into verifiable reductions.

## Stress and allocation

| ID | Severity | Location and defect | Offline evidence and expected invariant |
| --- | --- | --- | --- |
| W2-15 | LOW | `apex/risk/stress_engine.py:265–267,521–527,575–600,624–628`. The six-significant-digit confidence key can merge distinct valid probability levels even though both are reported in `alphas`. | `var_keys`. Request 0.9900001 and 0.9900002. The historical results retain only `"0.99"` for the latter. Use round-trip-safe labels or indexed records. |
| W2-16 | MEDIUM | `apex/risk/stress_engine.py:1986–2014`. All-zero **matched** position weights trigger the same equal-weight proxy used for missing coverage, replacing the modeled price return of a flat or delta-neutral book with a long book. | `var_hedged`. Equal and opposite $1,000 BTC exposures with a common return series produce $100 historical CVaR at 99%. The modeled common-factor PnL is zero before basis and venue effects. |
| W2-17 | HIGH | `apex/risk/stress_engine.py:1687–1698,1758–1774,1881–1899`. Supplying a venue cap without a map silently disables the cap. The reported `caps_respected` passes vacuously on the empty constraint list. | `kelly`. A one-asset allocation with a requested 2% venue limit returns 25% and `caps_respected=True`. Require explicit venue assignments or apply the scalar cap to an explicit default bucket. |
| W2-18 | HIGH | `apex/risk/stress_engine.py:1986–2014`. A single nonzero match is enough to use a portfolio return series. Material held assets with no return column are silently excluded without a coverage warning. | `blind_stress`. With $1 BTC, $1,000 ETH, and BTC history only, 99% historical CVaR is $0.01 and `notes` is empty. Report missing gross and reject decision-grade portfolio VaR below the coverage threshold. |

The documented historical VaR uses the linear sample quantile and fractional upper-tail mass for CVaR at `apex/risk/stress_engine.py:364–385`. HRP's infeasible sum is clamped to the number of assets times their cap at `apex/risk/stress_engine.py:1401–1434`. The probes above isolate defects in input coverage, configuration, and output keys.

## Execution simulation and TCA

| ID | Severity | Location and defect | Offline evidence and expected invariant |
| --- | --- | --- | --- |
| W2-19 | MEDIUM | `apex/execution/tca_and_algos.py:1730–1744,1870–1883,1896–1922`. Actual shortfall trusts the provided fill notional, while attribution uses quantity times price. Inconsistent units produce a numerical report that violates the advertised additive identity. | `tca_identity`. A one-unit fill at $100 carrying $150 gross notional gives $50 IS, 0 bp of arrival slippage, and a 5,000 bp residual. Normalize quantity and multiplier into common units or reject the fill before computing either result. |
| W2-20 | MEDIUM | `apex/execution/tca_and_algos.py:1081–1121`. A crossed-through passive simulation assumes the full remaining size if there was zero reported traded volume, irrespective of displayed depth. | `maker`. A buy resting for 10 at $100 sees a next snapshot at $99 ask, 0.1 displayed, and no trades. It reports a 10-unit maker fill at $100. A book movement alone cannot establish full queue execution. |
| W2-21 | MEDIUM | `apex/execution/tca_and_algos.py:1139–1148,1193–1198,1227–1242`. A single-venue passive order can be evaluated on the next frame from a different venue and booked at that second venue. | `maker_venue`. A quote at venue `a` fills at $100 on `b` when only venue `b` updates. Partition timelines by venue or reject mixed-venue inputs at the single-venue simulator boundary. |

## Three-way reconciliation and attribution

| ID | Severity | Location and defect | Offline evidence and expected invariant |
| --- | --- | --- | --- |
| W2-22 | HIGH | `apex/ops_reconcile.py:983–999,1010–1028,1059–1060`. An open order matches by identifier and nonterminal status alone. The internal index discards the fields needed to catch side, price, quantity, or instrument drift. | `recon`. The same cloid internally buys 1 BTC at $100 and externally sells 100 BTC at $200. The report is `OK` with one match and zero breaks. Treat incompatible working-order economic attributes as a reconciliation break. |
| W2-23 | HIGH | `apex/ops_reconcile.py:1062–1082,1191–1230`. Fill pairing uses venue and fill ID, then compares quantity, price, and side but not instrument or available order identity. A misbooked fill can pass even if cash totals agree. | `fill_symbol`. A BTC fill on the internal side matches an ETH fill on the exchange side with the same venue, fill ID, qty, side, and price. The report is `OK` with zero breaks. Require consistent fill instrument and compare order association when both sources supply it. |

The PnL waterfall subtracts external flows and uses signed component sums in Decimal at `apex/ops_reconcile.py:1836–1897`. Its cash identity cannot substitute for order and fill identity checks.

## Watch-only treasury

| ID | Severity | Location and defect | Offline evidence and expected invariant |
| --- | --- | --- | --- |
| W2-24 | HIGH | `apex/desk/treasury_router.py:995–1017,1220,1276–1312,1934–1938,1955–1975,2254–2257`. Repeated observations of the same canonical chain/address are summed as distinct collateral. The planner separately collapses the balances by wallet ID while creating independent withdrawal budgets from each row. | `treasury`. Duplicate one synthetic Ethereum wallet with $100 USDC. Treasury NAV is $200, and a dry-run plan with no transfers reports a $100 conservation delta. Resolve duplicates by canonical chain/address and authoritative snapshot before valuing collateral or allocating source balances. |

## Fund administration

| ID | Severity | Location and defect | Offline evidence and expected invariant |
| --- | --- | --- | --- |
| W2-25 | HIGH | `apex/fund/fund_admin_accounting.py:580–602,824–838,929–936`. An oversized redemption mutates fee accrual and the series accrual date before rejecting the request. The ledger's event date does not advance, leaving inconsistent date guards. | `failed_redeem`. A denied $20,000 redemption from a $10,000 LP on February 1 adds $16.986301369863 of fees without an event, then a January 15 fee close fails because the series already advanced to February. Stage accrual and commit it only with an accepted transaction. |
| W2-26 | HIGH | `apex/fund/fund_admin_accounting.py:595–604,689–715,956–964`. A return event publishes the new valuation date but carries forward old fee accrual except for a limited-liability clamp. A marked LP statement can be wrong until a separate accrual event runs. | `stale_fee`. With no management fee, $10,000 rises 25% and accrues $500 performance fee, then drops 20% back to the HWM. The dated statement shows $9,500 LP net capital until same-day fee re-marking restores $10,000. Re-mark within valuation or explicitly flag unaccrued statements as provisional. |
| W2-27 | MEDIUM | `apex/fund/fund_admin_accounting.py:956–981,991–1013`. An explicit historical `as_of` labels the current capital state. The output can include later subscriptions, balances, and fee state. | `statements`. After $10,000 subscriptions on January 1 and February 1, a January 15 statement includes both LPs and $20,000 gross NAV. Replay to the requested cutoff or reject dates without a valid snapshot. |

The accrual probe uses the module's own hard-hurdle and HWM contract. The tax-lot review covered causal acquisition eligibility, lot selection, fee allocation, and basis conservation at `apex/fund/fund_admin_accounting.py:1236–1385`. The confirmed accounting findings are in the valuation and redemption paths.

## Authorization review scope

Direct withdrawal and transfer denial are covered by the offline adapter suite. The relevant trust boundaries are permission attestation at `apex/desk/ccxt_universe.py:1441–1493,2546–2596` and promotion evidence at `apex/fund/strategy_stack_orchestrator.py:1302–1312,1324–1378`. Treat configuration and upstream attestations as inputs to verify at the actual signer and venue credential boundary. A telemetry mode or preflight result provides no independent signer authorization. Authorization validation here is defensive and limited to existing denial tests and source inspection.

## Verification

- Targeted suite for the eight modules passed **215 tests**, using Python 3.13.2, temporary fixtures, and the repository's network guard.
- The 27 synthetic counterexamples ran against the audited revision. The appendix can be run from the repository root by piping the Python block to `python -B -`. Each function name matches the evidence column. The expected output is the observed defective behavior described in the corresponding row.
- Order, venue, and reporting impacts are limited to the audited interfaces and their stated contracts. Actual venue adapter integrations and deployed signer behavior require separate evidence.

## Reproduction appendix

```python
import socket
from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace
from apex.desk import ccxt_universe as c, venue_spine as v, intafaced_mm_engine as m, treasury_router as t
from apex.fund import strategy_stack_orchestrator as s, fund_admin_accounting as a
from apex.risk import stress_engine as r
from apex.execution import tca_and_algos as e
from apex import ops_reconcile as o

def deny_network(*args, **kwargs):
    raise AssertionError("network disabled")

socket.socket.connect = socket.socket.connect_ex = socket.getaddrinfo = deny_network

def probe(name, fn):
    try:
        print(name, fn())
    except Exception as exc:
        print(name, "ERROR", type(exc).__name__, str(exc))

def adapter(ex):
    j = c.UniversalSentJournal(root / f"{id(ex)}.jsonl")
    return c.UniversalCcxtAdapter(ex, j)

def timeout():
    ex = c.FakeCcxtExchange(has_overrides={"fetchOrder": False})
    ad = adapter(ex)
    # Timeout after a resting order is accepted, before any listing shows it.
    ex.inject_timeout_after_accept()
    sent = ad.submit_order("timeout", "BTC", "buy", 1, 60_000)
    real_open = ex.fetch_open_orders()
    from unittest.mock import patch
    with patch.object(ex, "fetch_open_orders", return_value=[]):
        reconciled, = ad.reconcile_unknown()
    return sent[1], len(real_open), reconciled.status, len(ad.journal.pending_unknown(ad.venue_name))

def partial_trade():
    ex = c.FakeCcxtExchange(has_overrides={"fetchOrder": False, "fetchOpenOrders": False,
                                          "fetchClosedOrders": False})
    ad = adapter(ex)
    sym = ad._resolve_symbol("BTC")
    ex.set_market_depth(sym, 0.01)
    ex.inject_timeout_after_accept()
    sent = ad.submit_order("partial", "BTC", "buy", 1, 70_000)
    rec, = ad.reconcile_unknown()
    return sent[1], [(x["status"], x["remaining"]) for x in ex.fetch_open_orders()], rec.status, rec.filled_qty

def flatten():
    ex = c.FakeCcxtExchange(positions={"BTC": {"contracts": 1}})
    ad = adapter(ex)
    ex.set_market_depth("BTC", 0.01)
    p = ad.flatten("audit")
    return p["flattened"], p["closed"], ex.fetch_positions()[0]["contracts"]

def rounding():
    ex = c.FakeCcxtExchange()
    ad = adapter(ex)
    raw_ask = ad.fetch_l2_book("BTC")["best_ask"]
    res = ad.submit_order("round", "BTC", "buy", 1, raw_ask - 0.04)
    return raw_ask, raw_ask - 0.04, res[1], res[2].avg_px

def timestamp():
    class NoTimestamp(c.FakeCcxtExchange):
        def fetch_l2_order_book(self, *args, **kwargs):
            book = super().fetch_l2_order_book(*args, **kwargs)
            book["timestamp"] = None
            return book
    ad = adapter(NoTimestamp(api_key_permissions={"withdraw": False, "ipRestricted": True}))
    p = c.evaluate_live_readiness(ad)
    return p.checks["l2_freshness_and_clock"], p.blockers

def exposures():
    data = {"venue": "deribit", "health": v.VenueHealth.UP,
            "balance": {"total": {"BTC": 1, "USDC": 100}}, "marks": {"BTC": 60000},
            "positions": [{"symbol": "BTC/USD:USD-261225-60000-C", "vertical": "option",
                           "side": "long", "contracts": 1, "contractSize": 1,
                           "markPrice": 2000, "notional": 2000, "delta": 0.5}]}
    p = c.MultiVenueWalletAggregator().aggregate_wallets([SimpleNamespace(read_wallet_raw=lambda: data)])
    return p["exposure_by_vertical_usd"], p["net_exposure_by_asset_usd"], p["total_gross_exposure_usd"]

def hedge():
    q = m.MultiAssetQuoter(m.MarketMakerConfig(beta_matrix={"BTC": {"ETH": 1.0}, "ETH": {"BTC": 1.0}},
                                               portfolio_beta_hedge_band_usd=0))
    p = q.compute_beta_hedge_signal({"BTC": 50000, "ETH": 2000}, {"BTC": 100, "ETH": 4}, {"ETH": 25})
    return p.portfolio_beta_delta_usd, [(x.symbol, x.side, x.notional_usd) for x in p.orders]

def mm_flatten():
    q = m.MultiAssetQuoter(m.MarketMakerConfig())
    p = q.quote_all({"BTC": {"mid": 50000}}, {"ETH": 2}, current_equity_usd=200000,
                    update_shield=False)
    return p.kill_mode.value, p.hedge_signal.orders

def mm_caps():
    q = m.MultiAssetQuoter(m.MarketMakerConfig(max_portfolio_gross_usd=25_000,
                                               max_portfolio_net_delta_usd=25_000))
    p = q.quote_all({"BTC": {"mid": 50000, "best_bid": 49999, "best_ask": 50001}},
                    {}, update_shield=False)
    return p.kill_mode.value, [x.notional_usd for x in p.ladders["BTC"].bids]

def stack_halt():
    # The existing long stays on HALT. The new short is removed by HALT.
    p = s.CentralBookNetter.net_sleeves({"s": {"A": 0.05, "B": -0.05}}, {"s": 1}, {"A": 0.05},
                                      s.StackRiskLimits(max_net=0, halt_active=True))
    return p.target_book, p.net_exposure

def stack_venue():
    p = s.StrategyStackOrchestrator().run_cycle({}, {"BTC": 0.04},
          limits=s.StackRiskLimits(flatten_active=True), cycle_at="2026-11-22")
    return [(x["venue"], x["symbol"], x["reduce_only"]) for x in p["tickets"]]

def stack_flip():
    p = s.CentralBookNetter.net_sleeves({"s": {"BTC": -0.04}}, {"s": 1}, {"BTC": 0.03},
                                      sleeve_order_types={"s": "POST_ONLY_ALO"})
    return [x.to_dict() for x in p.tickets]

def var_keys():
    p = r.compute_var_cvar([0.02, -0.01, -0.08, 0.03], alphas=(0.9900001, 0.9900002), n_mc=100)
    return p["alphas"], p["methods"]["historical"]

def var_hedged():
    ps = [{"coin": "BTC", "venue": "binance", "notional_usd": 1000},
          {"coin": "BTC", "venue": "okx", "notional_usd": -1000}]
    p = r.portfolio_risk_dashboard({"BTC": [0.04, -0.1, 0.02, -0.06]}, ps, 1000, n_mc=100)
    return p["var_cvar_usd"]["historical"]

def kelly():
    p = r.allocate_fractional_kelly({"A": 0.1}, [[0.1]], max_abs_weight=0.5, max_venue_gross=0.02)
    return p["weights"], p["caps_respected"]

def tca_identity():
    p = e.tca_report([{"qty": 1, "price": 100, "notional_usd": 150}],
                     100, 100, {}, "buy", 1, end_mid=100)
    return p["total_implementation_shortfall_usd"], p["arrival_slippage_bp"], p["is_identity_residual_bp"]

def maker():
    f0 = e.BookFrame(0, ((100, 10),), ((101, 10),), lot_size=1)
    f1 = e.BookFrame(1000, ((98, 10),), ((99, 0.1),), trade_volume_base=0, lot_size=1)
    p = e.simulate_adaptive_maker([f0, f1], "buy", 10, fallback_ioc_last_slice=False)
    return p.filled_qty, p.fills[0].price

def recon():
    internal = {"venue": "okx", "cloid": "abc", "symbol": "BTC", "side": "buy",
                "remaining_qty": 1, "price": 100, "status": "open"}
    external = dict(internal, side="sell", remaining_qty=100, price=200)
    p = o.reconcile_orders_and_fills([internal], [external], [], [])
    return p.status, p.metrics["matched_open_orders"], p.break_count

def treasury():
    w = t.WalletSnapshot("ethereum", "0x" + "12" * 20, {"USDC": 100})
    p = t.aggregate_treasury([w, w], [], {"USDC": 1})
    return p["total_nav_usd"], t.plan_collateral_rebalance(p)["summary"]["equity_conservation_delta_usd"]

def failed_redeem():
    d = a.FundAdminLedger()
    d.subscribe("LP", 10000, "2026-01-01")
    try:
        d.redeem("LP", 20000, "2026-02-01")
    except ValueError:
        pass
    after = (str(d.last_event_date), str(d.total_accrued_fees))
    try:
        d.accrue_and_crystallize_fees("2026-01-15")
    except ValueError as exc:
        return after, str(exc)
    return after

def stale_fee():
    d = a.FundAdminLedger(a.ShareClassTerms(mgmt_fee_ann=0))
    d.subscribe("LP", 10000, "2026-01-01")
    d.apply_gross_return("0.25", "2026-01-02")
    d.accrue_and_crystallize_fees("2026-01-02", crystallize=False)
    d.apply_gross_return("-0.20", "2026-01-03")
    stale = d.lp_statements()["fund_summary"]["total_lp_net_capital_usd"]
    d.accrue_and_crystallize_fees("2026-01-03", crystallize=False)
    return stale, d.lp_statements()["fund_summary"]["total_lp_net_capital_usd"]

def wallet_spot():
    data = {"venue": "binance", "health": v.VenueHealth.UP,
            "balance": {"total": {"BTC": 1}}, "marks": {"BTC": 60000}, "positions": []}
    p = c.MultiVenueWalletAggregator().aggregate_wallets([SimpleNamespace(read_wallet_raw=lambda: data)])
    return p["total_net_exposure_usd"], p["exposure_by_vertical_usd"]["spot"]["net_usd"]

def blind_stress():
    ps = [{"coin": "BTC", "notional_usd": 1}, {"coin": "ETH", "notional_usd": 1000}]
    p = r.portfolio_risk_dashboard({"BTC": [0.01, -0.01]}, ps, 1000, n_mc=100)
    return p["var_cvar_usd"]["historical"]["0.99"]["cvar_usd"], p["notes"]

def maker_venue():
    a0 = e.BookFrame(0, ((100, 100),), ((101, 100),), venue="a")
    b1 = e.BookFrame(1000, ((98, 100),), ((99, 100),), trade_volume_base=100, venue="b")
    p = e.simulate_adaptive_maker([a0, b1], "buy", 1, fallback_ioc_last_slice=False)
    return [(x.venue, x.price, x.qty) for x in p.fills]

def statements():
    d = a.FundAdminLedger()
    d.subscribe("LP", 10000, "2026-01-01")
    d.subscribe("LP2", 10000, "2026-02-01")
    p = d.lp_statements(as_of="2026-01-15")
    return p["as_of"], p["fund_summary"]["gross_fund_nav_usd"], sorted(p["investors"])

def fill_symbol():
    f = {"venue": "okx", "fill_id": "f1", "symbol": "BTC", "side": "buy", "qty": 1, "price": 100,
         "fee_usd": 0}
    p = o.reconcile_orders_and_fills([], [], [f], [dict(f, symbol="ETH")])
    return p.status, p.metrics["matched_fills"], p.break_count

def drawdown_ticket():
    p = s.CentralBookNetter.net_sleeves({"s": {"BTC": 0.04}}, {"s": 1}, {"BTC": 0.03},
                                      s.StackRiskLimits(drawdown_pct=0.10),
                                      sleeve_order_types={"s": "POST_ONLY_ALO"})
    return [(x.order_type,x.reduce_only,x.target_weight) for x in p.tickets]

with TemporaryDirectory() as temp:
    root = Path(temp)
    for fn in (timeout, partial_trade, flatten, rounding, timestamp, exposures, hedge, mm_flatten,
               mm_caps, stack_halt, stack_venue, stack_flip, var_keys, var_hedged, kelly,
               tca_identity, maker, recon, treasury, failed_redeem, stale_fee, wallet_spot, blind_stress, maker_venue,
               statements, fill_symbol, drawdown_ticket):
        probe(fn.__name__, fn)
```

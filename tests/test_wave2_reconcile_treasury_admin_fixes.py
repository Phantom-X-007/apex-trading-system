"""Regression & invariant test suite for Wave 2 audit findings W2-22 through W2-27.

Covers:
- W2-22 (apex/ops_reconcile.py): Working-order economic attribute reconciliation
  (symbol, side, remaining_qty/qty, limit price, order_id) on matched cloid/oid.
- W2-23 (apex/ops_reconcile.py): Fill instrument (canonical symbol) and order
  association (cloid / oid) verification on matched (venue, fill_id).
- W2-24 (apex/desk/treasury_router.py): Canonical (chain, address) wallet snapshot
  deduplication with timestamp authority, tie-breaking, structured audit warnings,
  and exact $0.0 equity conservation delta.
- W2-25 (apex/fund/fund_admin_accounting.py): Strictly atomic ledger mutations
  (redeem, subscribe, apply_gross_return, accrue_and_crystallize_fees) with zero
  side effects on ValueError/TypeError.
- W2-26 (apex/fund/fund_admin_accounting.py): Immediate fee re-marking inside
  apply_gross_return so dated LP statements never report stale accrued fees.
- W2-27 (apex/fund/fund_admin_accounting.py): Causal historical replay for
  lp_statements(as_of=...) and export_statements_csv(as_of=...) preventing future
  subscription/event leakage.
"""
from __future__ import annotations

import csv
from datetime import date
from decimal import Decimal
import io
import json
import math

import pytest

from apex import ops_reconcile as o
from apex.desk import treasury_router as t
from apex.fund import fund_admin_accounting as a


EVM_ADDR_1 = "0x1212121212121212121212121212121212121212"
EVM_ADDR_2 = "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed"
SOL_ADDR_1 = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
BTC_BECH32 = "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4"


def _assert_strict_json(payload: object) -> None:
    encoded = json.dumps(payload, allow_nan=False, sort_keys=True)
    assert json.loads(encoded) == payload


# ===========================================================================
# W2-22: Working Order Economic Attribute Verification (apex/ops_reconcile.py)
# ===========================================================================
class TestW222WorkingOrderTermsVerification:
    def test_w222_audit_probe_recon_emits_critical_break(self) -> None:
        """Exact Wave 2 `recon` probe: internal buy 1 BTC @ 100 vs external sell 100 BTC @ 200."""
        internal = {
            "venue": "okx",
            "cloid": "abc",
            "symbol": "BTC",
            "side": "buy",
            "remaining_qty": 1,
            "price": 100,
            "status": "open",
        }
        external = dict(internal, side="sell", remaining_qty=100, price=200)
        rep = o.reconcile_orders_and_fills([internal], [external], [], [])

        assert rep.status == o.SEVERITY_CRITICAL
        assert rep.halt_recommended is True
        assert rep.is_clean is False
        assert rep.metrics["matched_open_orders"] == 0
        assert rep.metrics["open_order_mismatch_count"] == 1
        assert rep.break_count == 1

        brk = rep.breaks[0]
        assert brk.code == o.BREAK_OPEN_ORDER_TERMS_MISMATCH
        assert brk.code == "OPEN_ORDER_TERMS_MISMATCH"
        assert brk.severity == o.SEVERITY_CRITICAL
        assert brk.venue == "okx"
        assert brk.symbol == "BTC"
        assert brk.client_order_id == "abc"
        assert set(brk.details["mismatched_fields"]) == {"side", "remaining_qty", "price"}
        assert brk.details["side_mismatch"] is True
        assert brk.details["qty_mismatch"] is True
        assert brk.details["price_mismatch"] is True
        assert brk.details["symbol_mismatch"] is False
        _assert_strict_json(rep.to_dict())

    def test_w222_symbol_side_price_qty_oid_individual_mismatches(self) -> None:
        base = {
            "venue": "hyperliquid",
            "cloid": "0xorder1",
            "oid": "9001",
            "symbol": "BTC",
            "side": "buy",
            "remaining_qty": 2.0,
            "price": 50_000.0,
            "status": "open",
        }

        # 1. Symbol mismatch alone -> CRITICAL
        rep_sym = o.reconcile_orders_and_fills([base], [dict(base, symbol="ETH")], [], [])
        assert rep_sym.status == o.SEVERITY_CRITICAL
        assert rep_sym.metrics["matched_open_orders"] == 0
        assert rep_sym.breaks[0].code == o.BREAK_OPEN_ORDER_TERMS_MISMATCH
        assert rep_sym.breaks[0].details["mismatched_fields"] == ["symbol"]

        # 2. Side mismatch alone -> CRITICAL
        rep_side = o.reconcile_orders_and_fills([base], [dict(base, side="A")], [], [])
        assert rep_side.status == o.SEVERITY_CRITICAL
        assert rep_side.metrics["matched_open_orders"] == 0
        assert rep_side.breaks[0].details["mismatched_fields"] == ["side"]

        # 3. Price mismatch alone (even on small notional) -> CRITICAL
        small = dict(base, remaining_qty=0.001, price=100.0)
        rep_px = o.reconcile_orders_and_fills([small], [dict(small, price=101.0)], [], [])
        assert rep_px.status == o.SEVERITY_CRITICAL
        assert rep_px.metrics["matched_open_orders"] == 0
        assert rep_px.breaks[0].details["mismatched_fields"] == ["price"]

        # 4. Exchange quantity larger than internal (untracked exposure) -> CRITICAL
        rep_qty_over = o.reconcile_orders_and_fills([small], [dict(small, remaining_qty=0.5)], [], [])
        assert rep_qty_over.status == o.SEVERITY_CRITICAL
        assert rep_qty_over.metrics["matched_open_orders"] == 0
        assert rep_qty_over.breaks[0].details["mismatched_fields"] == ["remaining_qty"]

        # 5. Small exchange quantity reduction within critical USD tol -> non-OK WARN break
        small_qty = dict(base, remaining_qty=1.0, price=100.0)
        rep_qty_under = o.reconcile_orders_and_fills(
            [small_qty], [dict(small_qty, remaining_qty=0.5)], [], [], critical_orphan_order_usd=500.0
        )
        assert rep_qty_under.status == o.SEVERITY_WARN
        assert rep_qty_under.metrics["matched_open_orders"] == 0
        assert rep_qty_under.break_count == 1
        assert rep_qty_under.breaks[0].code == o.BREAK_OPEN_ORDER_TERMS_MISMATCH

        # 6. Conflicting exchange order_id on matched cloid -> CRITICAL
        rep_oid = o.reconcile_orders_and_fills([base], [dict(base, oid="9999")], [], [])
        assert rep_oid.status == o.SEVERITY_CRITICAL
        assert rep_oid.metrics["matched_open_orders"] == 0
        assert rep_oid.breaks[0].details["mismatched_fields"] == ["order_id"]

    def test_w222_clean_match_with_normalization_tolerances_and_oid_fallback(self) -> None:
        """Canonical symbol case, side aliases (B vs buy), qty/price tolerances, and filled_qty deduction match cleanly."""
        internal = [
            {
                "venue": "hyperliquid",
                "cloid": "0xAbCd",
                "symbol": "btc",
                "side": "B",
                "qty": 10.0,
                "filled_qty": 4.0,  # open remaining = 6.0
                "limit_px": 90_000.0,
                "status": "open",
            },
            {
                "venue": "okx",
                "oid": "okx-77",
                "symbol": "xyz:NVDA",
                "side": "sell",
                "remaining_qty": 5.0,
                "price": 140.0,
                "status": "open",
            },
        ]
        external = [
            {
                "venue": "hyperliquid",
                "cloid": "0xabcd",
                "oid": "hl-1",
                "coin": "BTC",
                "side": "buy",
                "remaining_qty": 6.0000004,  # within default 1e-6 qty_tol
                "price": 90_000.0,
            },
            {
                "venue": "okx",
                "order_id": "okx-77",
                "symbol": "XYZ:NVDA",
                "side": "A",
                "leaves_qty": 5.0,
                "limit_price": 140.0,
            },
        ]
        rep = o.reconcile_orders_and_fills(internal, external, [], [])
        assert rep.status == o.SEVERITY_OK
        assert rep.is_clean is True
        assert rep.break_count == 0
        assert rep.metrics["matched_open_orders"] == 2
        assert rep.metrics["open_order_mismatch_count"] == 0
        _assert_strict_json(rep.to_dict())

    def test_w222_missing_exchange_terms_rejected_when_internal_specifies_them(self) -> None:
        internal = [
            {"venue": "okx", "cloid": "c1", "symbol": "BTC", "side": "buy", "remaining_qty": 1.0, "price": 100.0}
        ]
        external = [{"venue": "okx", "cloid": "c1", "symbol": "BTC"}]
        rep = o.reconcile_orders_and_fills(internal, external, [], [])
        assert rep.status == o.SEVERITY_CRITICAL
        assert rep.metrics["matched_open_orders"] == 0
        assert set(rep.breaks[0].details["mismatched_fields"]) == {"side", "remaining_qty", "price"}


# ===========================================================================
# W2-23: Fill Instrument & Order Association Verification (apex/ops_reconcile.py)
# ===========================================================================
class TestW223FillSymbolAndOrderAssociation:
    def test_w223_audit_probe_fill_symbol_emits_critical_break(self) -> None:
        """Exact Wave 2 `fill_symbol` probe: BTC internal fill vs ETH exchange fill on same fill_id."""
        f = {
            "venue": "okx",
            "fill_id": "f1",
            "symbol": "BTC",
            "side": "buy",
            "qty": 1,
            "price": 100,
            "fee_usd": 0,
        }
        rep = o.reconcile_orders_and_fills([], [], [f], [dict(f, symbol="ETH")])

        assert rep.status == o.SEVERITY_CRITICAL
        assert rep.halt_recommended is True
        assert rep.is_clean is False
        assert rep.metrics["matched_fills"] == 0
        assert rep.metrics["fill_symbol_mismatch_count"] == 1
        assert rep.metrics["fill_mismatch_count"] == 1
        assert rep.break_count == 1

        brk = rep.breaks[0]
        assert brk.code == o.BREAK_FILL_SYMBOL_MISMATCH
        assert brk.code == "FILL_SYMBOL_MISMATCH"
        assert brk.severity == o.SEVERITY_CRITICAL
        assert brk.fill_id == "f1"
        assert brk.details["internal_symbol"] == "BTC"
        assert brk.details["exchange_symbol"] == "ETH"
        assert math.isclose(brk.usd_diff or 0.0, 200.0, abs_tol=1e-9)
        _assert_strict_json(rep.to_dict())

    def test_w223_fill_cloid_and_oid_mismatch_detection(self) -> None:
        base = {
            "venue": "binance",
            "fill_id": "t-100",
            "symbol": "ETH",
            "side": "sell",
            "qty": 2.0,
            "price": 3_000.0,
            "cloid": "0xaaaa",
            "oid": "ex-500",
            "fee_usd": 1.2,
        }

        # 1. Conflicting cloid when both supply cloid -> FILL_ORDER_ID_MISMATCH
        rep_cloid = o.reconcile_orders_and_fills([], [], [base], [dict(base, cloid="0xbbbb")])
        assert rep_cloid.status == o.SEVERITY_CRITICAL
        assert rep_cloid.metrics["matched_fills"] == 0
        assert rep_cloid.metrics["fill_order_id_mismatch_count"] == 1
        assert rep_cloid.breaks[0].code == o.BREAK_FILL_ORDER_ID_MISMATCH
        assert rep_cloid.breaks[0].code == "FILL_ORDER_ID_MISMATCH"
        assert rep_cloid.breaks[0].details["cloid_mismatch"] is True
        assert rep_cloid.breaks[0].details["oid_mismatch"] is False

        # 2. Conflicting oid when both supply oid -> FILL_ORDER_ID_MISMATCH
        rep_oid = o.reconcile_orders_and_fills([], [], [base], [dict(base, oid="ex-999")])
        assert rep_oid.status == o.SEVERITY_CRITICAL
        assert rep_oid.metrics["matched_fills"] == 0
        assert rep_oid.breaks[0].code == o.BREAK_FILL_ORDER_ID_MISMATCH
        assert rep_oid.breaks[0].details["oid_mismatch"] is True

        # 3. Only one side supplies cloid/oid -> clean match (no false alarm)
        ex_partial_id = {k: v for k, v in base.items() if k not in ("cloid", "oid")}
        rep_ok = o.reconcile_orders_and_fills([], [], [base], [ex_partial_id])
        assert rep_ok.status == o.SEVERITY_OK
        assert rep_ok.metrics["matched_fills"] == 1
        assert rep_ok.break_count == 0

        # 4. Canonical symbol case normalization + matching cloid case normalization -> clean match
        rep_norm = o.reconcile_orders_and_fills(
            [], [], [dict(base, symbol="eth", cloid="0xAAAA")], [base]
        )
        assert rep_norm.status == o.SEVERITY_OK
        assert rep_norm.metrics["matched_fills"] == 1
        assert rep_norm.break_count == 0
        _assert_strict_json(rep_cloid.to_dict())

    def test_w223_combined_symbol_and_order_id_mismatch_emits_both_breaks(self) -> None:
        int_f = {
            "venue": "okx",
            "fill_id": "f9",
            "symbol": "BTC",
            "side": "buy",
            "qty": 1.0,
            "price": 100.0,
            "cloid": "c1",
            "oid": "o1",
        }
        ex_f = dict(int_f, symbol="SOL", cloid="c2", oid="o2")
        rep = o.reconcile_orders_and_fills([], [], [int_f], [ex_f])
        assert rep.status == o.SEVERITY_CRITICAL
        assert rep.metrics["matched_fills"] == 0
        assert rep.metrics["fill_mismatch_count"] == 1
        assert {b.code for b in rep.breaks} == {
            o.BREAK_FILL_SYMBOL_MISMATCH,
            o.BREAK_FILL_ORDER_ID_MISMATCH,
        }


# ===========================================================================
# W2-24: Duplicate Canonical Wallet Snapshot Deduplication (treasury_router.py)
# ===========================================================================
class TestW224TreasuryDuplicateWalletDeduplication:
    def test_w224_audit_probe_duplicate_wallet_exact_nav_and_zero_conservation_delta(self) -> None:
        """Exact Wave 2 `treasury` probe: [w, w] yields $100 NAV and $0.0 conservation delta."""
        w = t.WalletSnapshot("ethereum", EVM_ADDR_1, {"USDC": 100})
        snap = t.aggregate_treasury([w, w], [], {"USDC": 1})
        plan = t.plan_collateral_rebalance(snap)

        assert snap["total_nav_usd"] == pytest.approx(100.0, abs=1e-9)
        assert snap["total_effective_collateral_usd"] == pytest.approx(100.0, abs=1e-9)
        assert snap["wallet_idle_usdc_usd"] == pytest.approx(100.0, abs=1e-9)
        assert len(snap["wallets"]) == 1
        assert plan["summary"]["pre_total_nav_usd"] == pytest.approx(100.0, abs=1e-9)
        assert plan["summary"]["post_total_nav_usd"] == pytest.approx(100.0, abs=1e-9)
        assert plan["summary"]["equity_conservation_delta_usd"] == 0.0

        # Structured duplicate-snapshot warning recorded in audit_notes, warnings, and alerts
        assert len(snap["audit_notes"]) == 1
        note = snap["audit_notes"][0]
        assert note["code"] == "DUPLICATE_WALLET_SNAPSHOT"
        assert note["observations"] == 2
        assert note["dropped_count"] == 1
        assert any(a["code"] == "DUPLICATE_WALLET_SNAPSHOT" for a in snap["alerts"])
        assert any("duplicate wallet snapshots" in msg for msg in snap["warnings"])
        assert any("duplicate wallet snapshots" in msg for msg in plan["warnings"])
        _assert_strict_json(snap)
        _assert_strict_json(plan)

    def test_w224_timestamp_authority_alias_normalization_and_tie_break(self) -> None:
        """Newer timestamp wins even if earlier in list; aliases & case variants deduplicate; ties take latest."""
        w_newer = t.WalletSnapshot(
            "ethereum",
            EVM_ADDR_2,
            {"USDC": 250.0},
            wallet_id="eth-new",
            as_of_utc="2026-11-22T02:00:00Z",
        )
        w_older = t.WalletSnapshot(
            "eth",  # chain alias -> ethereum
            EVM_ADDR_2.lower(),  # lowercase variant -> same canonical address
            {"USDC": 100.0},
            wallet_id="eth-old",
            as_of_utc="2026-11-22T01:00:00Z",
        )
        w_untimestamped = t.WalletSnapshot(
            "ethereum_mainnet",
            "0x" + EVM_ADDR_2[2:].upper(),
            {"USDC": 999.0},
            wallet_id="eth-none",
            as_of_utc=None,
        )
        snap = t.aggregate_treasury([w_newer, w_older, w_untimestamped], [], {"USDC": 1.0})
        assert snap["total_nav_usd"] == pytest.approx(250.0, abs=1e-9)
        assert len(snap["wallets"]) == 1
        assert snap["wallets"][0]["wallet_id"] == "eth-new"
        assert snap["audit_notes"][0]["observations"] == 3
        assert snap["audit_notes"][0]["dropped_count"] == 2

        # Tie on timestamp -> latest observation wins
        w_tie_1 = t.WalletSnapshot("arbitrum", EVM_ADDR_2, {"USDC": 300.0}, as_of_utc="2026-11-22T03:00:00Z")
        w_tie_2 = t.WalletSnapshot("arb", EVM_ADDR_2.lower(), {"USDC": 350.0}, as_of_utc="2026-11-22T03:00:00+00:00")
        snap_tie = t.aggregate_treasury([w_tie_1, w_tie_2], [], {"USDC": 1.0})
        assert snap_tie["total_nav_usd"] == pytest.approx(350.0, abs=1e-9)
        assert len(snap_tie["wallets"]) == 1

    def test_w224_same_evm_address_on_distinct_chains_preserved_and_budget_not_doubled(self) -> None:
        """Same 0x address on Ethereum vs Arbitrum are distinct wallets; duplicate on one chain cannot double withdrawal budget."""
        w_eth_1 = t.WalletSnapshot("ethereum", EVM_ADDR_2, {"USDC": 10_000.0}, wallet_id="shared-id")
        w_eth_dup = t.WalletSnapshot("ethereum", EVM_ADDR_2, {"USDC": 10_000.0}, wallet_id="shared-id-2")
        w_arb = t.WalletSnapshot("arbitrum", EVM_ADDR_2, {"USDC": 15_000.0}, wallet_id="shared-id")
        hl = t.VenueBalance(venue="hyperliquid", balances={"USDC": 10_000.0}, margin_used_usd=9_000.0)
        # Deficit on HL = 9000/0.45 - 10000 = 10000; true wallet idle = 10k eth + 15k arb = 25k (NOT 35k!)
        snap = t.aggregate_treasury([w_eth_1, w_eth_dup, w_arb], [hl], {"USDC": 1.0})
        assert snap["total_nav_usd"] == pytest.approx(35_000.0, abs=1e-9)
        assert len(snap["wallets"]) == 2

        plan = t.plan_collateral_rebalance(
            snap,
            allowlisted_destinations=["hyperliquid"],
            max_single_transfer_usd=50_000.0,
            max_daily_transfer_usd=50_000.0,
        )
        assert plan["summary"]["equity_conservation_delta_usd"] == 0.0
        assert plan["summary"]["total_gross_transferred_usd"] <= 10_005.0

        # Defensive planner check: raw hand-crafted snapshot with duplicate wallet rows still conserves equity
        raw_dup_snap = dict(snap, wallets=[snap["wallets"][0], snap["wallets"][0]], total_nav_usd=30_000.0, total_effective_collateral_usd=30_000.0)
        raw_plan = t.plan_collateral_rebalance(raw_dup_snap, allowlisted_destinations=["hyperliquid"])
        assert raw_plan["summary"]["equity_conservation_delta_usd"] == 0.0
        assert any("duplicate wallet rows" in w for w in raw_plan["warnings"])

    def test_w224_solana_and_bitcoin_bech32_dedup(self) -> None:
        w_sol = t.WalletSnapshot("solana", SOL_ADDR_1, {"USDC": 500.0})
        w_btc_lo = t.WalletSnapshot("bitcoin", BTC_BECH32, {"BTC": 1.0})
        w_btc_hi = t.WalletSnapshot("btc", BTC_BECH32.upper(), {"BTC": 1.0})
        snap = t.aggregate_treasury([w_sol, w_sol, w_btc_lo, w_btc_hi], [], {"USDC": 1.0, "BTC": 50_000.0})
        assert len(snap["wallets"]) == 2
        assert snap["total_nav_usd"] == pytest.approx(50_500.0, abs=1e-9)
        assert len(snap["audit_notes"]) == 2
        assert t.plan_collateral_rebalance(snap)["summary"]["equity_conservation_delta_usd"] == 0.0


# ===========================================================================
# W2-25: Atomic Ledger Mutations / Failed Redemption Rollback
# ===========================================================================
class TestW225AtomicFundAdminMutations:
    def test_w225_audit_probe_failed_redeem_zero_side_effects(self) -> None:
        """Exact Wave 2 `failed_redeem` probe: denied $20k redeem on $10k LP leaves zero fee or date mutation."""
        d = a.FundAdminLedger()
        d.subscribe("LP", 10_000, "2026-01-01")
        lp_series = d.investors["LP"].active_series[0]
        events_before = list(d.events)

        with pytest.raises(ValueError, match="exceeds"):
            d.redeem("LP", 20_000, "2026-02-01")

        # Zero mutation on ledger AND on live series reference!
        assert d.last_event_date == date(2026, 1, 1)
        assert d.total_accrued_fees == Decimal("0")
        assert d.total_accrued_mgmt_fees == Decimal("0")
        assert d.total_accrued_perf_fees == Decimal("0")
        assert d.gross_fund_nav == Decimal("10000")
        assert d.conservation_diff == Decimal("0")
        assert lp_series.last_mgmt_accrual_date == date(2026, 1, 1)
        assert lp_series.accrued_mgmt_fee == Decimal("0")
        assert lp_series.accrued_perf_fee == Decimal("0")
        assert d.events == events_before

        # Subsequent earlier-date accrual (2026-01-15) MUST succeed cleanly!
        ev = d.accrue_and_crystallize_fees("2026-01-15")
        assert ev["date"] == "2026-01-15"
        assert d.last_event_date == date(2026, 1, 15)
        assert d.conservation_diff == Decimal("0")
        _assert_strict_json(ev)

    def test_w225_failed_subscribe_return_and_accrual_leave_zero_mutations(self) -> None:
        d = a.FundAdminLedger(a.ShareClassTerms(min_subscription_usd=Decimal("10000")))
        d.subscribe("LP1", Decimal("10000"), date(2026, 1, 10), name="Original Name")
        snap_before = d.lp_statements()

        # Failed subscribe on existing LP with new name must NOT alter name or sequence
        with pytest.raises(ValueError, match="below minimum"):
            d.subscribe("LP1", Decimal("500"), date(2026, 1, 11), name="Corrupted Name")
        assert d.investors["LP1"].name == "Original Name"
        assert len(d.investors["LP1"].series) == 1
        assert d.lp_statements() == snap_before

        # Failed subscribe with backdated date must NOT insert new LP
        with pytest.raises(ValueError, match="non-monotonic"):
            d.subscribe("LP_NEW", Decimal("10000"), date(2026, 1, 5))
        assert "LP_NEW" not in d.investors

        # Failed gross return (< -100%) must NOT mutate capital or fees
        with pytest.raises(ValueError, match="-100%"):
            d.apply_gross_return(Decimal("-1.5"), date(2026, 1, 12))
        assert d.lp_statements() == snap_before

        # Failed accrue_and_crystallize_fees (bad type / backdate) must NOT mutate state
        with pytest.raises(TypeError):
            d.accrue_and_crystallize_fees(date(2026, 1, 12), crystallize="yes")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="non-monotonic"):
            d.accrue_and_crystallize_fees(date(2026, 1, 1))
        assert d.lp_statements() == snap_before


# ===========================================================================
# W2-26: Immediate Fee Re-Marking on apply_gross_return
# ===========================================================================
class TestW226StaleFeeRemarkingOnGrossReturn:
    def test_w226_audit_probe_stale_fee_immediate_remark(self) -> None:
        """Exact Wave 2 `stale_fee` probe: +25% then -20% back to HWM immediately reports $10,000 net."""
        d = a.FundAdminLedger(a.ShareClassTerms(mgmt_fee_ann=0))
        d.subscribe("LP", 10_000, "2026-01-01")
        d.apply_gross_return("0.25", "2026-01-02")
        d.accrue_and_crystallize_fees("2026-01-02", crystallize=False)
        assert Decimal(d.lp_statements()["fund_summary"]["total_accrued_perf_fees_usd"]) == Decimal("500.00")

        d.apply_gross_return("-0.20", "2026-01-03")
        immediately_after = d.lp_statements()["fund_summary"]["total_lp_net_capital_usd"]
        assert immediately_after == "10000.00"
        assert d.total_accrued_perf_fees == Decimal("0")
        assert d.conservation_diff == Decimal("0")

        d.accrue_and_crystallize_fees("2026-01-03", crystallize=False)
        after_accrue = d.lp_statements()["fund_summary"]["total_lp_net_capital_usd"]
        assert immediately_after == after_accrue == "10000.00"
        _assert_strict_json(d.lp_statements())

    def test_w226_positive_mgmt_fee_and_perf_fee_marked_immediately_on_return(self) -> None:
        """With non-zero mgmt_fee_ann, apply_gross_return matches same-day accrue_and_crystallize_fees identically."""
        d = a.FundAdminLedger(
            a.ShareClassTerms(
                mgmt_fee_ann=Decimal("0.02"),
                perf_fee_pct=Decimal("0.20"),
                hurdle_ann=Decimal("0.00"),
                min_subscription_usd=Decimal("10000"),
            )
        )
        d.subscribe("LP", Decimal("100000"), date(2026, 1, 1))
        d.apply_gross_return(Decimal("0.20"), date(2027, 1, 1))
        stmt_before = d.lp_statements()
        assert Decimal(stmt_before["fund_summary"]["total_accrued_mgmt_fees_usd"]) == Decimal("2400.00")
        assert Decimal(stmt_before["fund_summary"]["total_accrued_perf_fees_usd"]) == Decimal("3520.00")
        assert Decimal(stmt_before["fund_summary"]["total_lp_net_capital_usd"]) == Decimal("114080.00")

        # Same-day accrue_and_crystallize_fees is strictly idempotent
        d.accrue_and_crystallize_fees(date(2027, 1, 1), crystallize=False)
        assert d.lp_statements() == stmt_before

        # Pullback back below HWM immediately clears accrued perf fee without needing extra call
        d.apply_gross_return(Decimal("-0.25"), date(2027, 1, 2))
        stmt_drop = d.lp_statements()
        assert Decimal(stmt_drop["fund_summary"]["total_accrued_perf_fees_usd"]) == Decimal("0.00")
        assert stmt_drop["fund_summary"]["conservation_ok"] is True
        assert d.conservation_diff == Decimal("0")


# ===========================================================================
# W2-27: Historical `as_of` Statement Replay Without Future Leakage
# ===========================================================================
class TestW227HistoricalAsOfStatementReplay:
    def test_w227_audit_probe_statements_no_future_leakage(self) -> None:
        """Exact Wave 2 `statements` probe: historical as_of=2026-01-15 excludes 2026-02-01 LP2."""
        d = a.FundAdminLedger()
        d.subscribe("LP", 10_000, "2026-01-01")
        snap_before_lp2 = d.lp_statements(as_of="2026-01-15")

        d.subscribe("LP2", 10_000, "2026-02-01")
        p = d.lp_statements(as_of="2026-01-15")

        assert p["as_of"] == "2026-01-15"
        assert p["fund_summary"]["gross_fund_nav_usd"] == "10000.00"
        assert sorted(p["investors"]) == ["LP"]
        assert len(p["statements"]) == 1
        assert p["fund_summary"]["active_lp_count"] == 1
        assert p["fund_summary"]["conservation_ok"] is True
        # Causal invariance: statement as of 2026-01-15 is identical before & after Feb 1 event!
        assert p == snap_before_lp2

        # Current ledger state was NOT mutated by historical replay
        curr = d.lp_statements()
        assert curr["as_of"] == "2026-02-01"
        assert curr["fund_summary"]["gross_fund_nav_usd"] == "20000.00"
        assert sorted(curr["investors"]) == ["LP", "LP2"]
        _assert_strict_json(p)

    def test_w227_historical_replay_across_returns_crystallization_redemptions_and_csv(self) -> None:
        """Multi-event causal replay across returns, crystallization, partial redeem, pre-inception, and CSV."""
        terms = a.ShareClassTerms(
            mgmt_fee_ann=Decimal("0.02"),
            perf_fee_pct=Decimal("0.20"),
            hurdle_ann=Decimal("0.04"),
            min_subscription_usd=Decimal("10000"),
        )
        d = a.FundAdminLedger(terms=terms, fund_name="APEX Causal Replay Fund")

        d.subscribe("LP_A", Decimal("50000"), date(2026, 1, 1), name="Alpha Capital")
        snap_jan05 = d.lp_statements(as_of=date(2026, 1, 5))

        d.apply_gross_return(Decimal("0.12"), date(2026, 1, 10))
        d.accrue_and_crystallize_fees(date(2026, 1, 10), crystallize=True)
        snap_jan15 = d.lp_statements(as_of=date(2026, 1, 15))

        d.redeem("LP_A", Decimal("10000"), date(2026, 1, 20))
        snap_jan25 = d.lp_statements(as_of=date(2026, 1, 25))

        d.subscribe("LP_B", Decimal("75000"), date(2026, 2, 1), name="Beta Endowment")
        d.apply_gross_return(Decimal("-0.05"), date(2026, 2, 15))

        # Every historical cutoff reproduces the EXACT contemporaneous state bit-for-bit!
        assert d.lp_statements(as_of=date(2026, 1, 5)) == snap_jan05
        assert d.lp_statements(as_of=date(2026, 1, 15)) == snap_jan15
        assert d.lp_statements(as_of=date(2026, 1, 25)) == snap_jan25

        # Pre-inception as_of returns clean empty fund with $0 NAV
        pre = d.lp_statements(as_of=date(2025, 12, 31))
        assert pre["as_of"] == "2025-12-31"
        assert pre["fund_summary"]["gross_fund_nav_usd"] == "0.00"
        assert pre["investors"] == {}
        assert pre["statements"] == []
        assert pre["fund_summary"]["conservation_ok"] is True

        # CSV export with historical as_of excludes future LP_B
        csv_text = d.export_statements_csv(as_of=date(2026, 1, 15))
        rows = list(csv.reader(io.StringIO(csv_text)))
        assert len(rows) == 2  # header + LP_A only
        assert rows[1][0] == "LP_A"
        assert rows[1][1] == "Alpha Capital"

    def test_w227_rejects_historical_as_of_without_replayable_history(self) -> None:
        """If ledger state lacks replayable history, historical as_of fails closed with ValueError."""
        d = a.FundAdminLedger()
        d.subscribe("LP", 10_000, "2026-02-01")
        d._replay_log.clear()  # simulate non-replayable snapshot/deserialized state
        with pytest.raises(ValueError, match="without replayable event history"):
            d.lp_statements(as_of="2026-01-15")

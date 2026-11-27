"""Comprehensive offline tests for apex/redstone_atom_oev_sim.py (Wave 12-T6, Lane A)."""

from __future__ import annotations

import ast
import copy
import json
import re
import subprocess
import sys
from decimal import Decimal as D, localcontext
from pathlib import Path

import pytest

from apex import redstone_atom_oev_sim as oev
from apex import replay_harness as replay


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "apex" / "redstone_atom_oev_sim.py"
NOW = oev.SAMPLE_NOW_MS


def _opp(**overrides) -> oev.OevAuctionOpportunity:
    base = dict(
        auction_id="auc-morpho-001",
        protocol="morpho",
        collateral_asset="HYPE",
        debt_asset="USDC",
        seize_value_usd=D("10741"),
        repay_value_usd=D("10000"),
        liquidation_bonus_bps=D("741"),
        swap_slippage_bps=D("30"),
        flash_fee_bps=D("0"),
        gas_cost_usd=D("1.50"),
        oracle_price_stale_risk_bps=D("15"),
        competitor_count=6,
        protocol_oev_share_floor_pct=D("35"),
        timestamp_ms=NOW - 200,
    )
    base.update(overrides)
    return oev.OevAuctionOpportunity(**base)


# ---------------------------------------------------------------------------
# 1. Lane A purity, AST import isolation & module invariants
# ---------------------------------------------------------------------------


def test_lane_a_flags_and_schema_constants():
    assert oev.PAPER_SHADOW_ONLY is True
    assert oev.LIVE_ORDER_CAPABLE is False
    assert oev.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert oev.SCHEMA == "apex.redstone_atom_oev.v1"
    assert oev.THREE_PLANE_ISOLATED is True


def test_ast_zero_live_money_or_network_imports():
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"), filename=str(MODULE_PATH))
    forbidden_prefixes = (
        "apex.live",
        "apex.desk.execution",
        "apex.fund.ledger",
        "apex.ratelimit",
        "apex.risk_guardrails",
        "urllib",
        "http",
        "socket",
        "requests",
        "httpx",
        "aiohttp",
        "websockets",
        "web3",
        "ccxt",
        "eth_account",
        "time",
    )
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    for mod in imported:
        for bad in forbidden_prefixes:
            assert mod != bad and not mod.startswith(bad + "."), f"forbidden import: {mod}"


def test_module_source_contains_no_raw_addresses_or_hex64_literals():
    src = MODULE_PATH.read_text(encoding="utf-8")
    assert re.search(r"0x[0-9a-fA-F]{40}", src) is None
    assert re.search(r"0x[0-9a-fA-F]{64}", src) is None


# ---------------------------------------------------------------------------
# 2. Exact Decimal EV decomposition & Morpho 0bp vs HyperLend 4bp advantage
# ---------------------------------------------------------------------------


def test_exact_decimal_ev_decomposition_morpho():
    dec = oev.price_oev_liquidation_bid(_opp(), now_ms=NOW)
    assert dec.action == oev.ACTION_BID
    assert dec.should_bid is True
    assert dec.telemetry_valid is True
    assert dec.gross_extractable_value_usd == D("741")
    assert dec.swap_cost_usd == D("10741") * D("30") / D("10000")
    assert dec.flash_fee_usd == D("0")
    assert dec.adverse_move_buffer_usd == D("10741") * D("15") / D("10000")
    expected_exec = dec.swap_cost_usd + dec.flash_fee_usd + D("1.50") + dec.adverse_move_buffer_usd
    assert dec.execution_cost_usd == expected_exec
    assert dec.net_ev_before_bid_usd == D("741") - expected_exec
    assert dec.total_bidders == 7
    with localcontext(oev._CTX):
        assert dec.raw_shaded_share == D("6") / D("7")
    assert dec.bid_limited_by == "EQUILIBRIUM_SHADING"


def test_localcontext_60_digit_isolation_from_low_precision_caller():
    baseline = oev.price_oev_liquidation_bid(_opp(), now_ms=NOW)
    with localcontext() as ctx:
        ctx.prec = 8
        under_low_prec = oev.price_oev_liquidation_bid(_opp(), now_ms=NOW)
    assert under_low_prec == baseline


def test_morpho_zero_bp_vs_hyperlend_four_bp_flash_fee_advantage():
    common = dict(
        seize_value_usd=D("52500"),
        repay_value_usd=D("50000"),
        liquidation_bonus_bps=D("500"),
        swap_slippage_bps=D("25"),
        gas_cost_usd=D("1.50"),
        oracle_price_stale_risk_bps=D("10"),
        competitor_count=5,
        protocol_oev_share_floor_pct=D("35"),
    )
    morpho = oev.price_oev_liquidation_bid(
        _opp(auction_id="cmp-m", protocol="morpho", flash_fee_bps=D("0"), **common),
        now_ms=NOW,
    )
    hyperlend = oev.price_oev_liquidation_bid(
        _opp(auction_id="cmp-h", protocol="hyperlend", flash_fee_bps=D("4"), **common),
        now_ms=NOW,
    )
    assert morpho.flash_fee_usd == D("0")
    assert hyperlend.flash_fee_usd == D("20")  # 50_000 * 4 / 10_000
    assert morpho.net_ev_before_bid_usd - hyperlend.net_ev_before_bid_usd == D("20")
    assert morpho.profit_if_won_usd > hyperlend.profit_if_won_usd
    assert morpho.expected_net_profit_usd > hyperlend.expected_net_profit_usd


def test_morpho_survives_marginal_auction_where_hyperlend_4bp_flips_to_no_bid():
    # Net EV before flash fee = 7.50 > min_profit (5.00), but HyperLend 4bp on 10_000 = 4.00 -> net 3.50 <= 5.00!
    base = dict(
        seize_value_usd=D("10010"),
        repay_value_usd=D("10000"),
        liquidation_bonus_bps=D("10"),
        swap_slippage_bps=D("0"),
        gas_cost_usd=D("2.50"),
        oracle_price_stale_risk_bps=D("0"),
        competitor_count=0,
        protocol_oev_share_floor_pct=D("10"),
    )
    morpho = oev.price_oev_liquidation_bid(
        _opp(auction_id="edge-m", protocol="morpho", flash_fee_bps=D("0"), **base),
        now_ms=NOW,
    )
    hyperlend = oev.price_oev_liquidation_bid(
        _opp(auction_id="edge-h", protocol="hyperlend", flash_fee_bps=D("4"), **base),
        now_ms=NOW,
    )
    assert morpho.should_bid is True
    assert hyperlend.should_bid is False
    assert "NET_EV_AT_OR_BELOW_MIN_PROFIT" in hyperlend.rejection_reasons


def test_implied_bonus_bps_reflects_collateral_capped_liquidation():
    # Nominal bonus 500 bps, but borrower only had $10,300 collateral for $10,000 debt (300 bps actual)
    dec = oev.price_oev_liquidation_bid(
        _opp(seize_value_usd=D("10300"), repay_value_usd=D("10000"), liquidation_bonus_bps=D("500")),
        now_ms=NOW,
    )
    assert dec.gross_extractable_value_usd == D("300")
    assert dec.implied_bonus_bps == D("300")
    assert dec.should_bid is True


def test_mapping_input_produces_identical_result_to_dataclass():
    opp = _opp()
    as_dict = {
        "auction_id": opp.auction_id,
        "protocol": opp.protocol,
        "collateral_asset": opp.collateral_asset,
        "debt_asset": opp.debt_asset,
        "seize_value_usd": str(opp.seize_value_usd),
        "repay_value_usd": str(opp.repay_value_usd),
        "liquidation_bonus_bps": str(opp.liquidation_bonus_bps),
        "swap_slippage_bps": str(opp.swap_slippage_bps),
        "flash_fee_bps": str(opp.flash_fee_bps),
        "gas_cost_usd": str(opp.gas_cost_usd),
        "oracle_price_stale_risk_bps": str(opp.oracle_price_stale_risk_bps),
        "competitor_count": opp.competitor_count,
        "protocol_oev_share_floor_pct": str(opp.protocol_oev_share_floor_pct),
        "timestamp_ms": opp.timestamp_ms,
    }
    assert oev.price_oev_liquidation_bid(opp, now_ms=NOW) == oev.price_oev_liquidation_bid(as_dict, now_ms=NOW)


# ---------------------------------------------------------------------------
# 3. Game-theoretic (n-1)/n shading, clamping & winner's-curse protection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("competitors", "expected_n", "num", "den"),
    [
        (0, 1, 0, 1),
        (1, 2, 1, 2),
        (2, 3, 2, 3),
        (3, 4, 3, 4),
        (7, 8, 7, 8),
    ],
)
def test_equilibrium_shading_ratio_matches_n_minus_1_over_n(competitors, expected_n, num, den):
    cfg = oev.OevBiddingConfig(min_profit_usd=D("1"), max_bid_share_cap=D("0.95"))
    dec = oev.price_oev_liquidation_bid(
        _opp(competitor_count=competitors, protocol_oev_share_floor_pct=D("0")),
        now_ms=NOW,
        config=cfg,
    )
    assert dec.total_bidders == expected_n
    with localcontext(oev._CTX):
        assert dec.raw_shaded_share == D(num) / D(den)
    assert dec.should_bid is True


def test_uncontested_auction_clamps_up_to_protocol_floor_and_wins_with_prob_one():
    dec = oev.price_oev_liquidation_bid(
        _opp(competitor_count=0, protocol_oev_share_floor_pct=D("35")),
        now_ms=NOW,
    )
    assert dec.should_bid is True
    assert dec.raw_shaded_share == D("0")
    assert dec.clamped_target_share == D("0.35")
    assert dec.bid_limited_by == "PROTOCOL_FLOOR"
    assert dec.expected_win_prob == D("1")
    assert dec.expected_net_profit_usd == dec.profit_if_won_usd


def test_crowded_auction_clamps_down_to_max_bid_share_cap():
    cfg = oev.OevBiddingConfig(max_bid_share_cap=D("0.88"), min_profit_usd=D("5"))
    dec = oev.price_oev_liquidation_bid(
        _opp(competitor_count=25, protocol_oev_share_floor_pct=D("35")),
        now_ms=NOW,
        config=cfg,
    )
    assert dec.should_bid is True
    assert dec.raw_shaded_share > D("0.88")
    assert dec.clamped_target_share == D("0.88")
    assert dec.applied_bid_share <= D("0.88")
    assert dec.bid_limited_by == "MAX_BID_SHARE_CAP"
    assert dec.profit_if_won_usd >= cfg.min_profit_usd


def test_symmetric_equilibrium_win_probability_is_exactly_one_over_n():
    cfg = oev.OevBiddingConfig(min_profit_usd=D("1"), max_bid_share_cap=D("0.95"))
    for k in (1, 2, 3, 5, 7):
        # Choose clean exact net EV = 1000 so bid = 1000 * k/(k+1) has no quantization drift when k+1 divides 1000
        # Use seize=1100, repay=100, gas=0, slip=0, flash=0, stale=0 -> net_ev = 1000
        dec = oev.price_oev_liquidation_bid(
            _opp(
                seize_value_usd=D("1100"),
                repay_value_usd=D("100"),
                swap_slippage_bps=D("0"),
                flash_fee_bps=D("0"),
                gas_cost_usd=D("0"),
                oracle_price_stale_risk_bps=D("0"),
                competitor_count=k,
                protocol_oev_share_floor_pct=D("0"),
            ),
            now_ms=NOW,
            config=cfg,
        )
        expected = D("1") / D(k + 1)
        assert abs(dec.expected_win_prob - expected) < D("1e-14")


def test_overbidding_above_equilibrium_strictly_reduces_expected_profit_winners_curse():
    """Verify (n-1)/n is the unique maximizer of expected profit: bidding higher loses EV."""
    for k in (2, 4, 7):
        n = k + 1
        s_eq = D(k) / D(n)
        ev_eq = oev._win_probability(s_eq, s_eq, k) * (D("1") - s_eq)
        for delta in (D("0.02"), D("0.05"), D("0.10")):
            s_over = min(s_eq + delta, D("0.99"))
            ev_over = oev._win_probability(s_over, s_eq, k) * (D("1") - s_over)
            assert ev_over < ev_eq
            s_under = max(s_eq - delta, D("0.01"))
            ev_under = oev._win_probability(s_under, s_eq, k) * (D("1") - s_under)
            assert ev_under < ev_eq


def test_higher_oracle_stale_risk_strictly_lowers_bid_and_protects_margin():
    calm = oev.price_oev_liquidation_bid(_opp(oracle_price_stale_risk_bps=D("5")), now_ms=NOW)
    volatile = oev.price_oev_liquidation_bid(_opp(oracle_price_stale_risk_bps=D("120")), now_ms=NOW)
    assert calm.should_bid is True and volatile.should_bid is True
    assert volatile.adverse_move_buffer_usd > calm.adverse_move_buffer_usd
    assert volatile.net_ev_before_bid_usd < calm.net_ev_before_bid_usd
    assert volatile.bid_usd < calm.bid_usd


def test_min_profit_invariant_holds_across_broad_parameter_sweep():
    """Prove bid_usd + min_profit_usd <= net_ev_before_bid_usd ALWAYS holds."""
    cfg = oev.OevBiddingConfig(min_profit_usd=D("5"), max_bid_share_cap=D("0.88"))
    for seize in (D("10005"), D("10012"), D("10020"), D("10080"), D("10500"), D("250000")):
        for competitors in (0, 1, 3, 6, 15, 50):
            for floor_pct in (D("0"), D("20"), D("35"), D("70"), D("85")):
                dec = oev.price_oev_liquidation_bid(
                    _opp(
                        seize_value_usd=seize,
                        repay_value_usd=D("10000"),
                        swap_slippage_bps=D("0"),
                        flash_fee_bps=D("0"),
                        gas_cost_usd=D("0"),
                        oracle_price_stale_risk_bps=D("0"),
                        competitor_count=competitors,
                        protocol_oev_share_floor_pct=floor_pct,
                    ),
                    now_ms=NOW,
                    config=cfg,
                )
                if dec.should_bid:
                    assert dec.bid_usd + cfg.min_profit_usd <= dec.net_ev_before_bid_usd
                    assert dec.profit_if_won_usd >= cfg.min_profit_usd
                    assert dec.profit_if_won_usd > D("0")
                    assert dec.on_chain_min_profit_usd == dec.bid_usd + cfg.min_profit_usd
                    assert dec.on_chain_min_profit_usd <= dec.net_ev_before_bid_usd
                else:
                    assert dec.bid_usd == D("0")


def test_min_profit_cap_clamps_bid_down_when_thin_but_above_floor():
    # net_ev = 12, min_profit = 5 -> max allowed bid = 7; floor 35% = 4.20 <= 7; raw 6/7 = 10.28 > 7
    cfg = oev.OevBiddingConfig(min_profit_usd=D("5"), max_bid_share_cap=D("0.88"))
    dec = oev.price_oev_liquidation_bid(
        _opp(
            seize_value_usd=D("10012"),
            repay_value_usd=D("10000"),
            swap_slippage_bps=D("0"),
            flash_fee_bps=D("0"),
            gas_cost_usd=D("0"),
            oracle_price_stale_risk_bps=D("0"),
            competitor_count=6,
            protocol_oev_share_floor_pct=D("35"),
        ),
        now_ms=NOW,
        config=cfg,
    )
    assert dec.should_bid is True
    assert dec.bid_limited_by == "MIN_PROFIT_FLOOR"
    assert dec.bid_usd == D("7")
    assert dec.profit_if_won_usd == D("5")
    assert dec.bid_usd + cfg.min_profit_usd == dec.net_ev_before_bid_usd


def test_per_tx_bid_cap_limits_bid_when_configured():
    cfg = oev.OevBiddingConfig(min_profit_usd=D("5"), max_bid_share_cap=D("0.88"), max_bid_usd_cap=D("250"))
    dec = oev.price_oev_liquidation_bid(
        _opp(protocol_oev_share_floor_pct=D("10")),
        now_ms=NOW,
        config=cfg,
    )
    assert dec.should_bid is True
    assert dec.bid_usd == D("250")
    assert dec.bid_limited_by == "PER_TX_BID_CAP"
    assert dec.bid_usd + cfg.min_profit_usd <= dec.net_ev_before_bid_usd


# ---------------------------------------------------------------------------
# 4. Fail-closed NO_BID on thin, unprofitable, floor-conflicting, stale & corrupt inputs
# ---------------------------------------------------------------------------


def test_no_bid_when_net_ev_equals_min_profit():
    cfg = oev.OevBiddingConfig(min_profit_usd=D("5"))
    dec = oev.price_oev_liquidation_bid(
        _opp(
            seize_value_usd=D("10005"),
            repay_value_usd=D("10000"),
            swap_slippage_bps=D("0"),
            flash_fee_bps=D("0"),
            gas_cost_usd=D("0"),
            oracle_price_stale_risk_bps=D("0"),
        ),
        now_ms=NOW,
        config=cfg,
    )
    assert dec.action == oev.ACTION_NO_BID
    assert dec.should_bid is False
    assert dec.bid_usd == D("0")
    assert "NET_EV_AT_OR_BELOW_MIN_PROFIT" in dec.rejection_reasons


def test_no_bid_when_underwater_seize_below_repay():
    dec = oev.price_oev_liquidation_bid(
        _opp(seize_value_usd=D("9500"), repay_value_usd=D("10000")),
        now_ms=NOW,
    )
    assert dec.should_bid is False
    assert dec.telemetry_valid is True
    assert dec.gross_extractable_value_usd == D("-500")
    assert "NET_EV_AT_OR_BELOW_MIN_PROFIT" in dec.rejection_reasons


def test_no_bid_when_protocol_floor_exceeds_max_bid_share_cap():
    cfg = oev.OevBiddingConfig(max_bid_share_cap=D("0.80"))
    dec = oev.price_oev_liquidation_bid(_opp(protocol_oev_share_floor_pct=D("85")), now_ms=NOW, config=cfg)
    assert dec.should_bid is False
    assert "FLOOR_EXCEEDS_MAX_BID_CAP" in dec.rejection_reasons


def test_no_bid_when_protocol_floor_breaches_min_profit():
    # net_ev = 7, min_profit = 5 -> max allowed bid = 2; floor 35% of 7 = 2.45 > 2 -> NO_BID
    cfg = oev.OevBiddingConfig(min_profit_usd=D("5"))
    dec = oev.price_oev_liquidation_bid(
        _opp(
            seize_value_usd=D("10007"),
            repay_value_usd=D("10000"),
            swap_slippage_bps=D("0"),
            flash_fee_bps=D("0"),
            gas_cost_usd=D("0"),
            oracle_price_stale_risk_bps=D("0"),
            protocol_oev_share_floor_pct=D("35"),
        ),
        now_ms=NOW,
        config=cfg,
    )
    assert dec.should_bid is False
    assert "FLOOR_BREACHES_MIN_PROFIT" in dec.rejection_reasons


def test_no_bid_when_protocol_floor_exceeds_per_tx_bid_cap():
    cfg = oev.OevBiddingConfig(max_bid_usd_cap=D("100"))
    dec = oev.price_oev_liquidation_bid(
        _opp(protocol_oev_share_floor_pct=D("35")),  # 35% of ~691 = ~242 > 100
        now_ms=NOW,
        config=cfg,
    )
    assert dec.should_bid is False
    assert "FLOOR_EXCEEDS_PER_TX_CAP" in dec.rejection_reasons


def test_no_bid_when_loser_revert_gas_makes_expected_ev_non_positive():
    cfg = oev.OevBiddingConfig(loser_revert_gas_usd=D("500"))
    dec = oev.price_oev_liquidation_bid(_opp(competitor_count=6), now_ms=NOW, config=cfg)
    assert dec.should_bid is False
    assert "NON_POSITIVE_EXPECTED_NET_PROFIT" in dec.rejection_reasons


def test_no_bid_on_stale_telemetry():
    cfg = oev.OevBiddingConfig(max_opportunity_age_ms=2_000)
    dec = oev.price_oev_liquidation_bid(_opp(timestamp_ms=NOW - 2_001), now_ms=NOW, config=cfg)
    assert dec.should_bid is False
    assert dec.telemetry_valid is False
    assert dec.age_ms == 2_001
    assert "STALE_TELEMETRY" in dec.rejection_reasons


def test_exact_max_age_boundary_is_accepted():
    cfg = oev.OevBiddingConfig(max_opportunity_age_ms=2_000)
    dec = oev.price_oev_liquidation_bid(_opp(timestamp_ms=NOW - 2_000), now_ms=NOW, config=cfg)
    assert dec.telemetry_valid is True
    assert dec.should_bid is True


def test_no_bid_on_future_timestamp():
    dec = oev.price_oev_liquidation_bid(_opp(timestamp_ms=NOW + 1), now_ms=NOW)
    assert dec.should_bid is False
    assert dec.telemetry_valid is False
    assert dec.age_ms == -1
    assert "FUTURE_TIMESTAMP" in dec.rejection_reasons


def test_no_bid_on_excessive_oracle_stale_risk():
    cfg = oev.OevBiddingConfig(max_oracle_stale_risk_bps=D("500"))
    dec = oev.price_oev_liquidation_bid(_opp(oracle_price_stale_risk_bps=D("501")), now_ms=NOW, config=cfg)
    assert dec.should_bid is False
    assert dec.telemetry_valid is False
    assert "EXCESSIVE_ORACLE_STALE_RISK" in dec.rejection_reasons


@pytest.mark.parametrize(
    ("field_name", "bad_value"),
    [
        ("seize_value_usd", D("NaN")),
        ("seize_value_usd", D("Infinity")),
        ("seize_value_usd", D("-100")),
        ("seize_value_usd", 10741.0),  # float refused
        ("repay_value_usd", D("0")),
        ("repay_value_usd", True),  # bool refused
        ("swap_slippage_bps", D("-1")),
        ("swap_slippage_bps", D("10000")),
        ("flash_fee_bps", D("-0.5")),
        ("gas_cost_usd", D("-1")),
        ("oracle_price_stale_risk_bps", D("NaN")),
        ("competitor_count", -1),
        ("competitor_count", True),
        ("protocol_oev_share_floor_pct", D("101")),
        ("protocol_oev_share_floor_pct", D("-1")),
        ("protocol", "unknown_dex"),
        ("auction_id", "   "),
        ("timestamp_ms", -5),
        ("timestamp_ms", False),
    ],
)
def test_corrupt_telemetry_fails_closed_no_bid(field_name, bad_value):
    raw = {
        "auction_id": "corrupt-001",
        "protocol": "morpho",
        "collateral_asset": "HYPE",
        "debt_asset": "USDC",
        "seize_value_usd": D("10741"),
        "repay_value_usd": D("10000"),
        "liquidation_bonus_bps": D("741"),
        "swap_slippage_bps": D("30"),
        "flash_fee_bps": D("0"),
        "gas_cost_usd": D("1.50"),
        "oracle_price_stale_risk_bps": D("15"),
        "competitor_count": 6,
        "protocol_oev_share_floor_pct": D("35"),
        "timestamp_ms": NOW - 100,
    }
    raw[field_name] = bad_value
    dec = oev.price_oev_liquidation_bid(raw, now_ms=NOW)
    assert dec.action == oev.ACTION_NO_BID
    assert dec.should_bid is False
    assert dec.telemetry_valid is False
    assert dec.bid_usd == D("0")
    assert len(dec.rejection_reasons) == 1


def test_missing_and_unexpected_dict_fields_fail_closed():
    incomplete = {"auction_id": "missing-001", "protocol": "morpho"}
    dec1 = oev.price_oev_liquidation_bid(incomplete, now_ms=NOW)
    assert dec1.should_bid is False
    assert dec1.telemetry_valid is False
    assert "MISSING_OPPORTUNITY_FIELDS" in dec1.rejection_reasons

    extra = {
        "auction_id": "extra-001",
        "protocol": "morpho",
        "collateral_asset": "HYPE",
        "debt_asset": "USDC",
        "seize_value_usd": D("10741"),
        "repay_value_usd": D("10000"),
        "liquidation_bonus_bps": D("741"),
        "swap_slippage_bps": D("30"),
        "flash_fee_bps": D("0"),
        "gas_cost_usd": D("1.50"),
        "oracle_price_stale_risk_bps": D("15"),
        "competitor_count": 6,
        "protocol_oev_share_floor_pct": D("35"),
        "timestamp_ms": NOW - 100,
        "unknown_field": "abc",
    }
    dec2 = oev.price_oev_liquidation_bid(extra, now_ms=NOW)
    assert dec2.should_bid is False
    assert dec2.telemetry_valid is False
    assert "UNEXPECTED_OPPORTUNITY_FIELDS" in dec2.rejection_reasons


def test_invalid_now_ms_and_config_raise_value_error():
    with pytest.raises(ValueError, match="now_ms"):
        oev.price_oev_liquidation_bid(_opp(), now_ms=-1)
    with pytest.raises(ValueError, match="now_ms"):
        oev.price_oev_liquidation_bid(_opp(), now_ms=True)
    with pytest.raises(ValueError, match="min_profit_usd"):
        oev.OevBiddingConfig(min_profit_usd=D("0"))
    with pytest.raises(ValueError, match="max_bid_share_cap"):
        oev.OevBiddingConfig(max_bid_share_cap=D("1"))
    with pytest.raises(ValueError, match="max_bid_share_cap"):
        oev.OevBiddingConfig(max_bid_share_cap=0.85)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 5. Multi-block volatility regime forecaster (simulate_oev_session)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("regime", oev.DEFAULT_REGIMES)
def test_simulate_oev_session_conservation_identities(regime):
    fc = oev.simulate_oev_session(regime=regime, days=20, now_ms=NOW, seed=777)
    assert fc.regime == regime
    assert fc.days == 20
    assert fc.competitor_bid_share_min == D("0.32")
    assert fc.competitor_bid_share_max == D("0.90")
    assert len(fc.daily_atom_profits_usd) == 20
    assert len(fc.daily_public_profits_usd) == 20

    for path in (fc.redstone_atom_solver, fc.public_mempool_keeper):
        assert path.bids_submitted + path.no_bid_count == path.auctions_accessible
        assert path.auctions_won + path.auctions_lost == path.bids_submitted
        assert path.total_net_ev_before_bid_usd == (
            path.total_gross_ev_captured_usd - path.total_execution_cost_usd
        )
        assert path.total_net_profit_usd == (
            path.total_net_ev_before_bid_usd
            - path.total_bids_paid_usd
            - path.total_revert_gas_burned_usd
        )
        assert D("0") <= path.capture_rate <= D("1")
        assert D("0") <= path.bid_win_rate <= D("1")
        assert path.daily_profit_min_usd <= path.daily_profit_p50_usd <= path.daily_profit_p95_usd <= path.daily_profit_max_usd
        assert path.max_drawdown_gas_usd >= D("0")

    # Daily profit sums equal exact total_net_profit_usd
    assert sum(fc.daily_atom_profits_usd, D("0")) == fc.redstone_atom_solver.total_net_profit_usd
    assert sum(fc.daily_public_profits_usd, D("0")) == fc.public_mempool_keeper.total_net_profit_usd

    # Per-protocol breakdown sums exactly to Atom totals
    assert sum(b.auctions_seen for b in fc.protocol_breakdown) == fc.redstone_atom_solver.auctions_seen
    assert sum(b.auctions_won for b in fc.protocol_breakdown) == fc.redstone_atom_solver.auctions_won
    assert (
        sum((b.total_net_profit_usd for b in fc.protocol_breakdown), D("0"))
        == fc.redstone_atom_solver.total_net_profit_usd
    )


def test_simulate_oev_session_atom_beats_public_keeper_across_crash_regimes():
    normal = oev.simulate_oev_session(regime=oev.REGIME_NORMAL, days=30, now_ms=NOW, seed=2026)
    crash10 = oev.simulate_oev_session(regime=oev.REGIME_CRASH_10PCT, days=30, now_ms=NOW, seed=2026)
    crash20 = oev.simulate_oev_session(regime=oev.REGIME_CRASH_20PCT, days=30, now_ms=NOW, seed=2026)

    for fc in (normal, crash10, crash20):
        # Atom has 0 revert gas burn and 0 gas drawdown
        assert fc.redstone_atom_solver.total_revert_gas_burned_usd == D("0")
        assert fc.redstone_atom_solver.max_drawdown_gas_usd == D("0")
        # Atom dominates public keeper on capture rate & net profit
        assert fc.redstone_atom_solver.capture_rate > fc.public_mempool_keeper.capture_rate
        assert fc.redstone_atom_solver.total_net_profit_usd > fc.public_mempool_keeper.total_net_profit_usd
        assert fc.atom_vs_public_profit_advantage_usd > D("0")

    # Crash severity scales liquidation profit monotonically: -20% > -10% > normal
    assert crash20.redstone_atom_solver.daily_profit_mean_usd > crash10.redstone_atom_solver.daily_profit_mean_usd
    assert crash10.redstone_atom_solver.daily_profit_mean_usd > normal.redstone_atom_solver.daily_profit_mean_usd
    # Public keeper suffers positive revert gas drawdown in crash regimes
    assert crash20.public_mempool_keeper.total_revert_gas_burned_usd > D("0")
    assert crash20.public_mempool_keeper.max_drawdown_gas_usd > D("0")
    assert crash20.revert_gas_saved_usd > D("0")


def test_simulate_oev_session_is_deterministic_and_sensitive_to_seed():
    a = oev.simulate_oev_session(regime=oev.REGIME_CRASH_10PCT, days=15, now_ms=NOW, seed=42)
    b = oev.simulate_oev_session(regime=oev.REGIME_CRASH_10PCT, days=15, now_ms=NOW, seed=42)
    c = oev.simulate_oev_session(regime=oev.REGIME_CRASH_10PCT, days=15, now_ms=NOW, seed=43)
    assert a == b
    assert a.redstone_atom_solver.total_net_profit_usd != c.redstone_atom_solver.total_net_profit_usd


def test_simulate_oev_session_morpho_flash_fee_is_zero_hyperlend_positive():
    fc = oev.simulate_oev_session(regime=oev.REGIME_CRASH_20PCT, days=15, now_ms=NOW, seed=99)
    by_proto = {b.protocol: b for b in fc.protocol_breakdown}
    assert by_proto["morpho"].flash_fee_bps == D("0")
    assert by_proto["morpho"].total_flash_fee_usd == D("0")
    assert by_proto["hyperlend"].flash_fee_bps == D("4")
    assert by_proto["hyperlend"].auctions_won > 0
    assert by_proto["hyperlend"].total_flash_fee_usd > D("0")


def test_simulate_oev_session_rejects_invalid_args():
    with pytest.raises(ValueError, match="unsupported regime"):
        oev.simulate_oev_session(regime="moon", days=5, now_ms=NOW)
    with pytest.raises(ValueError, match="days"):
        oev.simulate_oev_session(regime=oev.REGIME_NORMAL, days=0, now_ms=NOW)
    with pytest.raises(ValueError, match="competitor bid share"):
        oev.simulate_oev_session(
            regime=oev.REGIME_NORMAL,
            days=5,
            now_ms=NOW,
            competitor_bid_share_min=D("0.95"),
            competitor_bid_share_max=D("0.50"),
        )


# ---------------------------------------------------------------------------
# 6. 0x address masking & forbidden secret / PII key refusal
# ---------------------------------------------------------------------------


def test_eth_address_masking_in_auction_id_and_snapshot():
    raw_addr = "0xf2314753fa7f6cdcc4d27cc6755077a68a6e2fe9"
    opp = _opp(auction_id=f"atom-{raw_addr}-01")
    dec = oev.price_oev_liquidation_bid(opp, now_ms=NOW)
    assert raw_addr not in dec.auction_id
    assert "[redacted]-" in dec.auction_id

    snap = oev.build_redstone_atom_snapshot([opp], now_ms=NOW, regimes=(oev.REGIME_NORMAL,), simulation_days=5)
    serialized = json.dumps(snap)
    assert raw_addr not in serialized
    assert re.search(r"0x[0-9a-fA-F]{40}", serialized) is None
    assert oev.verify_redstone_atom_snapshot(snap) is True


def test_hex64_secret_like_string_in_id_is_masked():
    fake_hex64 = "0x" + ("ab" * 32)
    dec = oev.price_oev_liquidation_bid(_opp(auction_id=f"tx-{fake_hex64}"), now_ms=NOW)
    assert fake_hex64 not in dec.auction_id
    assert "[redacted64]-" in dec.auction_id


@pytest.mark.parametrize(
    "forbidden_key",
    [
        "private_key",
        "OEV_REDSTONE_API_KEY",
        "solver_key",
        "secret",
        "mnemonic",
        "customer_id",
        "customer_wallet",
        "email",
        "kyc_data",
        "bearer_token",
    ],
)
def test_forbidden_keys_raise_three_plane_isolation_error(forbidden_key):
    payload = {
        "auction_id": "bad-sec-001",
        "protocol": "morpho",
        "collateral_asset": "HYPE",
        "debt_asset": "USDC",
        "seize_value_usd": D("10741"),
        "repay_value_usd": D("10000"),
        "liquidation_bonus_bps": D("741"),
        "swap_slippage_bps": D("30"),
        "flash_fee_bps": D("0"),
        "gas_cost_usd": D("1.50"),
        "oracle_price_stale_risk_bps": D("15"),
        "competitor_count": 6,
        "protocol_oev_share_floor_pct": D("35"),
        "timestamp_ms": NOW - 100,
        forbidden_key: "redacted-test-value",
    }
    with pytest.raises(oev.ThreePlaneIsolationError):
        oev.price_oev_liquidation_bid(payload, now_ms=NOW)


# ---------------------------------------------------------------------------
# 7. Tamper-evident snapshot & SHA-256 verification
# ---------------------------------------------------------------------------


def test_snapshot_round_trip_and_verification():
    snap = oev.build_redstone_atom_snapshot(
        oev.sample_oev_opportunities(NOW),
        now_ms=NOW,
        simulation_days=10,
    )
    assert oev.verify_redstone_atom_snapshot(snap) is True
    assert snap["schema"] == oev.SCHEMA
    assert snap["paper_shadow_only"] is True
    assert snap["live_order_capable"] is False
    assert snap["three_plane_isolated"] is True
    assert snap["summary"]["opportunities_evaluated"] == 5
    assert snap["summary"]["bids_recommended"] == 3
    assert snap["summary"]["no_bid_count"] == 2
    assert set(snap["regime_forecasts"].keys()) == set(oev.DEFAULT_REGIMES)


@pytest.mark.parametrize(
    "tamper_fn",
    [
        lambda s: s.__setitem__("now_ms", s["now_ms"] + 1),
        lambda s: s.__setitem__("live_order_capable", True),
        lambda s: s.__setitem__("paper_shadow_only", False),
        lambda s: s.__setitem__("three_plane_isolated", False),
        lambda s: s.__setitem__("schema", "apex.other.v1"),
        lambda s: s["summary"].__setitem__("bids_recommended", 99),
        lambda s: s["bid_decisions"][0].__setitem__("bid_usd", "999999"),
        lambda s: s["bid_decisions"][0].__setitem__("dry_run_only", False),
        lambda s: s.__setitem__("content_sha256", "0" * 64),
        lambda s: s.__setitem__("extra_injected_key", "evil"),
    ],
)
def test_snapshot_tamper_detection_fails_verification(tamper_fn):
    snap = oev.build_redstone_atom_snapshot(
        oev.sample_oev_opportunities(NOW),
        now_ms=NOW,
        regimes=(oev.REGIME_NORMAL,),
        simulation_days=5,
    )
    assert oev.verify_redstone_atom_snapshot(snap) is True
    mutated = copy.deepcopy(snap)
    tamper_fn(mutated)
    assert oev.verify_redstone_atom_snapshot(mutated) is False


def test_verify_rejects_snapshot_with_rehashed_unmasked_address_or_violated_bid():
    snap = oev.build_redstone_atom_snapshot(
        [_opp()],
        now_ms=NOW,
        regimes=(oev.REGIME_NORMAL,),
        simulation_days=3,
    )
    # Tamper auction_id to raw 0x address AND recompute SHA-256 -> must still fail!
    bad_addr = copy.deepcopy(snap)
    bad_addr["bid_decisions"][0]["auction_id"] = "0xf2314753fa7f6cdcc4d27cc6755077a68a6e2fe9"
    body = {k: v for k, v in bad_addr.items() if k != "content_sha256"}
    bad_addr["content_sha256"] = oev._sha256(body)
    assert oev.verify_redstone_atom_snapshot(bad_addr) is False

    # Tamper bid_usd above net_ev - min_profit AND recompute SHA-256 -> must still fail!
    bad_bid = copy.deepcopy(snap)
    bad_bid["bid_decisions"][0]["bid_usd"] = bad_bid["bid_decisions"][0]["net_ev_before_bid_usd"]
    body2 = {k: v for k, v in bad_bid.items() if k != "content_sha256"}
    bad_bid["content_sha256"] = oev._sha256(body2)
    assert oev.verify_redstone_atom_snapshot(bad_bid) is False


# ---------------------------------------------------------------------------
# 8. Causal replay proof (prove_causality) + future-competitor lookahead negative control
# ---------------------------------------------------------------------------


def _sample_frames(n: int = 8) -> list[dict]:
    frames = []
    for i in range(n):
        t = NOW + i * 5_000
        opp = {
            "auction_id": f"frame-{i}-morpho",
            "protocol": "morpho",
            "collateral_asset": "HYPE",
            "debt_asset": "USDC",
            "seize_value_usd": D(10_700 + i * 150),
            "repay_value_usd": D(10_000 + i * 100),
            "liquidation_bonus_bps": D("700"),
            "swap_slippage_bps": D("25"),
            "flash_fee_bps": D("0"),
            "gas_cost_usd": D("1.50"),
            "oracle_price_stale_risk_bps": D("12"),
            "competitor_count": 5 + (i % 3),
            "protocol_oev_share_floor_pct": D("35"),
            "timestamp_ms": t - 150,
        }
        frames.append({
            "now_ms": t,
            "opportunities": [opp],
            "observed_competitor_bid_share": D("0.55") + D(i) * D("0.03"),
        })
    return frames


def test_oev_solver_digest_series_passes_prove_causality():
    frames = _sample_frames(8)
    proof = replay.prove_causality(oev.oev_solver_digest_series, frames, cuts=[2, 4, 6], seed=17)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert set(proof["prefix_sha256"]) == {2, 4, 6}
    assert all(len(h) == 64 for h in proof["prefix_sha256"].values())
    assert proof == replay.prove_causality(oev.oev_solver_digest_series, frames, cuts=[2, 4, 6], seed=17)


def test_lookahead_future_competitor_bid_negative_control_is_caught():
    """Negative control: peeking at future competitor bid shares fails prove_causality."""
    frames = _sample_frames(8)

    def leaky_future_competitor_digest_series(seq):
        out = []
        for idx, frame in enumerate(seq):
            # Deliberate lookahead bug: peek at next frame's observed_competitor_bid_share!
            future_share = None
            if idx + 1 < len(seq) and isinstance(seq[idx + 1], dict):
                future_share = seq[idx + 1].get("observed_competitor_bid_share")
            base_digest = oev.oev_solver_digest_series([frame])[0]
            leaked = oev._sha256({
                "base": str(base_digest),
                "future_competitor_share": str(future_share),
            })
            out.append(int(leaked, 16))
        return out

    proof = replay.prove_causality(leaky_future_competitor_digest_series, frames, cuts=[3, 5], seed=17)
    assert proof["passed"] is False
    assert proof["offending_index"] == 2  # frame index 2 leaked frame index 3!


def test_digest_series_handles_non_monotonic_and_malformed_frames_without_crashing():
    frames = _sample_frames(4)
    bad = [
        frames[0],
        {"now_ms": frames[0]["now_ms"], "opportunities": frames[0]["opportunities"]},  # non-advancing
        {"bad": "frame"},  # malformed
        frames[2],
    ]
    digests = oev.oev_solver_digest_series(bad)
    assert len(digests) == 4
    assert digests[1] == digests[2]  # both unavailable
    assert digests[0] != digests[1]
    assert digests[3] != digests[1]


# ---------------------------------------------------------------------------
# 9. Atomic CLI execution
# ---------------------------------------------------------------------------


def test_atomic_cli_writes_verified_snapshot(tmp_path):
    out_file = tmp_path / "nested" / "redstone_atom_oev.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "specialize=0",
            "-m",
            "apex.redstone_atom_oev_sim",
            "--offline-sample",
            "--out",
            str(out_file),
            "--days",
            "10",
            "--seed",
            "12345",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert out_file.is_file()
    # Ensure no leftover temp files remain in destination directory
    assert [p.name for p in out_file.parent.iterdir()] == ["redstone_atom_oev.json"]

    stdout_json = json.loads(proc.stdout.strip())
    snapshot = json.loads(out_file.read_text(encoding="utf-8"))
    assert oev.verify_redstone_atom_snapshot(snapshot) is True
    assert stdout_json["content_sha256"] == snapshot["content_sha256"]
    assert stdout_json["schema"] == oev.SCHEMA
    assert snapshot["summary"]["simulation_days"] == 10
    assert re.search(r"0x[0-9a-fA-F]{40}", out_file.read_text(encoding="utf-8")) is None

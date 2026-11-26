"""Offline tests for the paper-only OEV oracle radar (apex/oev_oracle_engine.py). Zero network."""
import ast
import json
from decimal import Context, Decimal, localcontext
from pathlib import Path

import pytest

from apex import oev_oracle_engine as oev
from apex import replay_harness as replay

D = Decimal
NOW = oev.SAMPLE_NOW_MS
CTX = Context(prec=40)
SOURCE = Path(oev.__file__).read_text(encoding="utf-8")


def q(source, price, age=0, *, asset="HYPE", conf="0"):
    return {"asset": asset, "source": source, "price": price, "ts_ms": NOW - age, "confidence_bp": conf}


def pos(pid="syn-1", protocol="morpho", *, qty="100", debt="3000", lltv="0.8", bonus="500", cf="1", asset="HYPE"):
    return {"position_id": pid, "protocol": protocol, "collateral_asset": asset, "debt_asset": "USDC",
            "collateral_qty": qty, "debt_usd": debt, "lltv": lltv, "liquidation_bonus_bp": bonus, "close_factor": cf}


def quorum(quotes, cfg=None, asset="HYPE"):
    return oev.evaluate_oracle_quorum(asset, quotes, now_ms=NOW, cfg=cfg)


def rejected(row):
    return {(item["source"], item["reason"]) for item in row["rejections"]}


def exact(expression):
    with localcontext(CTX):
        return expression()


def boom(*args, **kwargs):
    raise AssertionError("network or clock touched")


# --- module safety -----------------------------------------------------------------------------


def test_module_is_paper_only_stdlib_only_and_never_imports_live_code():
    assert oev.PAPER_SHADOW_ONLY is True and oev.LIVE_ORDER_CAPABLE is False
    assert oev.SCHEMA == "apex.oev_oracle.v1"
    tree = ast.parse(SOURCE)
    allowed = {"__future__", "argparse", "hashlib", "json", "math", "os", "re", "tempfile", "time",
               "collections.abc", "dataclasses", "decimal", "pathlib"}
    top = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            top.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            top.add(node.module)
    assert top <= allowed, top - allowed
    nested = [node for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))]
    modules = {alias.name for node in nested if isinstance(node, ast.Import) for alias in node.names}
    modules |= {node.module for node in nested if isinstance(node, ast.ImportFrom)}
    assert not any(m.startswith(("apex", "mev_bot", "requests", "web3")) for m in modules if m)
    post = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_post")
    urllib_users = [node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module == "urllib.request"]
    assert len(urllib_users) == 1 and urllib_users[0] in list(ast.walk(post))
    names = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert not {"environ", "getenv"} & names
    assert "LIVE_ORDER_CAPABLE = True" not in SOURCE


# --- component 1: quorum -----------------------------------------------------------------------


def test_odd_quorum_median_exact_deviation_and_ok_severity():
    row = quorum([q("hyperliquid_oracle", "100.00", 1_000), q("cex_binance", "100.10", 200),
                  q("pyth_hermes", "99.95", 400)])
    assert row["status"] == "QUORUM" and row["severity"] == "OK" and row["severity_reasons"] == []
    assert row["quorum_mid_px"] == D("100.00") == row["consensus_px"] and row["trimmed"] is False
    deviations = {item["source"]: item["deviation_bp"] for item in row["sources"]}
    assert deviations == {"cex_binance": D("10"), "hyperliquid_oracle": D("0"), "pyth_hermes": D("-5")}
    assert row["dispersion_bp"] == D("15") and row["max_age_ms"] == 1_000
    assert row["oracle_lag_ms"] == 1_000 - 200
    assert row["drift_bp"]["oracle_vs_cex"] == exact(lambda: (D("100.00") - D("100.10")) / D("100.10") * 10000)
    assert row["fresh_quotes"] == 3 and row["rejected_quotes"] == 0


def test_even_quorum_median_is_mean_of_middle_pair():
    row = quorum([q("cex_binance", "100"), q("cex_bybit", "100.2"), q("cex_okx", "100.1"), q("pyth_hermes", "99.9")])
    assert row["quorum_mid_px"] == D("100.05")
    top = next(item for item in row["sources"] if item["source"] == "cex_bybit")
    assert top["deviation_bp"] == exact(lambda: (D("100.2") - D("100.05")) / D("100.05") * 10000)


def test_lagging_push_oracle_is_trimmed_outlier_with_oracle_lag_crit():
    row = quorum([item for item in oev.sample_quotes() if item["asset"] == "HYPE"])
    assert row["quorum_mid_px"] == D("38.005") and row["consensus_px"] == D("38.00")
    assert row["trimmed"] is True and row["outliers"] == ["redstone_ref"]
    assert row["oracle_lag_ms"] == 11_000 - 200 and row["max_age_ms"] == 11_000
    assert row["severity"] == "CRIT"
    assert set(row["severity_reasons"]) == {"dispersion_crit", "oracle_lag", "outlier_sources"}
    assert row["dispersion_bp"] == exact(lambda: (D("38.45") - D("37.98")) / D("38.005") * 10000)
    assert row["onchain_mid_px"] == D("38.225")
    assert row["drift_bp"]["pull_vs_onchain"] == exact(lambda: (D("37.98") - D("38.225")) / D("38.225") * 10000)


def test_two_feed_split_cannot_be_trimmed_and_is_crit():
    row = quorum([q("cex_binance", "100"), q("cex_bybit", "101")])
    assert row["outliers"] == ["cex_binance", "cex_bybit"] and row["trimmed"] is False
    assert row["consensus_px"] == D("100.5") == row["quorum_mid_px"]
    assert row["severity"] == "CRIT" and "dispersion_crit" in row["severity_reasons"]


@pytest.mark.parametrize("low, high, severity, reason", [
    ("99.87505", "100.12495", "OK", None),
    ("99.875", "100.125", "WARN", "dispersion_warn"),
    ("99.625", "100.375", "CRIT", "dispersion_crit"),
])
def test_dispersion_thresholds_are_inclusive_at_25_and_75_bp(low, high, severity, reason):
    row = quorum([q("cex_binance", low), q("cex_bybit", high)])
    assert row["quorum_mid_px"] == D("100")
    assert row["severity"] == severity
    assert (reason in row["severity_reasons"]) if reason else row["severity_reasons"] == []


def test_freshness_boundary_single_stale_feed_warns_stale_oracle_crits():
    base = [q("cex_binance", "100", 100), q("cex_bybit", "100", 100)]
    edge = quorum(base + [q("cex_okx", "100", 15_000)])
    assert edge["fresh_quotes"] == 3 and edge["severity"] == "OK"
    one = quorum(base + [q("cex_okx", "100", 15_001)])
    assert rejected(one) == {("cex_okx", "stale_quote")} and one["severity"] == "WARN"
    assert one["severity_reasons"] == ["stale_feed"] and one["rejected_quotes"] == 1
    oracle = quorum(base + [q("redstone_ref", "100", 20_000)])
    assert oracle["severity"] == "CRIT" and "oracle_stale" in oracle["severity_reasons"]
    two = quorum(base + [q("cex_okx", "100", 16_000), q("pyth_hermes", "100", 99_000)])
    assert two["severity"] == "CRIT" and "multi_feed_stale" in two["severity_reasons"]


def test_future_dated_quote_is_refused_and_flags_clock_skew():
    row = quorum([q("cex_binance", "100"), q("cex_bybit", "100"), q("pyth_hermes", "100", -1)])
    assert rejected(row) == {("pyth_hermes", "future_quote")}
    assert row["fresh_quotes"] == 2 and row["severity"] == "WARN" and row["severity_reasons"] == ["future_quote"]


def test_no_quorum_fails_closed_and_min_quorum_is_configurable():
    lone = quorum([q("cex_binance", "100"), q("cex_bybit", "100", 60_000)])
    assert lone["status"] == "NO_QUORUM" and lone["severity"] == "CRIT"
    assert lone["consensus_px"] is None and lone["dispersion_bp"] is None and "no_quorum" in lone["severity_reasons"]
    strict = quorum([q("cex_binance", "100"), q("cex_bybit", "100")], cfg=oev.OEVConfig(min_quorum=3))
    assert strict["status"] == "NO_QUORUM"
    snap = oev.build_oev_snapshot([q("cex_binance", "100")], [pos(debt="99999")], NOW)
    assert snap["oev_opportunities"] == [] and snap["summary"]["positions_monitored"] == 0
    assert {"source": "position", "reason": "no_oracle_quorum", "ref": "syn-1"} in snap["errors"]


@pytest.mark.parametrize("price, reason", [
    ("NaN", "non_finite_number"), (D("NaN"), "non_finite_number"), (D("Infinity"), "non_finite_number"),
    ("-Infinity", "non_finite_number"), (D("sNaN"), "non_finite_number"), (float("nan"), "non_finite_number"),
    (float("inf"), "non_finite_number"), (1.5, "inexact_float"), (True, "bool_not_number"),
    (None, "malformed_number"), ("abc", "malformed_number"), ("0", "non_positive_price"),
    ("-1", "non_positive_price"), ("1e16", "price_out_of_range"), ("1e-30", "price_out_of_range"),
])
def test_bad_prices_are_rejected_not_coerced(price, reason):
    row = quorum([q("cex_binance", "100"), q("cex_bybit", "100"), q("pyth_hermes", price)])
    assert rejected(row) == {("pyth_hermes", reason)} and row["fresh_quotes"] == 2
    assert row["severity"] == "WARN" and "malformed_quote" in row["severity_reasons"]


@pytest.mark.parametrize("patch, reason", [
    ({"ts_ms": True}, "malformed_timestamp"), ({"ts_ms": -1}, "negative_timestamp"),
    ({"ts_ms": 1.0}, "malformed_timestamp"), ({"ts_ms": "123"}, "malformed_timestamp"),
    ({"confidence_bp": "51"}, "wide_confidence"), ({"confidence_bp": "-1"}, "invalid_confidence"),
    ({"confidence_bp": True}, "bool_not_number"), ({"asset": "BTC"}, "asset_mismatch"),
])
def test_bad_quote_fields_are_rejected(patch, reason):
    bad = {**q("pyth_hermes", "100"), **patch}
    row = quorum([q("cex_binance", "100"), q("cex_bybit", "100"), bad])
    assert rejected(row) == {("pyth_hermes", reason)}


def test_unknown_or_malformed_sources_are_refused():
    row = quorum([q("cex_binance", "100"), q("cex_bybit", "100"), q("binance", "100"), q(7, "100"),
                  {"asset": "HYPE", "price": "100", "ts_ms": NOW}, "junk"])
    assert rejected(row) == {("binance", "unknown_source"), ("<invalid>", "malformed_source"),
                             ("<invalid>", "missing_source"), ("<invalid>", "malformed_record")}
    assert oev.source_kind("cex_okx") == oev.CEX and oev.source_kind("redstone_ref") == oev.ONCHAIN_ORACLE


def test_duplicate_sources_keep_newest_and_refuse_conflicts():
    row = quorum([q("cex_binance", "100", 500), q("cex_binance", "100.4", 100), q("cex_bybit", "100.4"),
                  q("cex_okx", "100", 50), q("cex_okx", "101", 50), q("pyth_hermes", "100.4", 10),
                  q("pyth_hermes", "100.4", 10)])
    assert sorted(row["rejections"], key=lambda r: (r["source"], r["reason"])) == [
        {"source": "cex_binance", "reason": "superseded_quote"},
        {"source": "cex_okx", "reason": "conflicting_duplicate"},
        {"source": "cex_okx", "reason": "conflicting_duplicate"},
        {"source": "pyth_hermes", "reason": "superseded_quote"},
    ]
    assert {item["source"]: item["price"] for item in row["sources"]} == {
        "cex_binance": D("100.4"), "cex_bybit": D("100.4"), "pyth_hermes": D("100.4")}


def test_oracle_quote_dataclass_inputs_and_grouping():
    quotes = [oev.OracleQuote("BTC", "cex_binance", D("97000"), NOW), oev.OracleQuote("BTC", "pyth_hermes", D("97010"), NOW),
              {"asset": 5, "source": "cex_binance", "price": "1", "ts_ms": NOW}, ["not", "a", "quote"]]
    result = oev.evaluate_all_quorums(quotes, now_ms=NOW)
    assert list(result["assets"]) == ["BTC"] and result["assets"]["BTC"]["quorum_mid_px"] == D("97005")
    assert sorted(item["reason"] for item in result["errors"]) == ["malformed_asset", "malformed_record"]


@pytest.mark.parametrize("now", [True, -1, 1.0, None, "1"])
def test_now_ms_must_be_an_explicit_non_negative_int(now):
    with pytest.raises(ValueError):
        oev.evaluate_oracle_quorum("HYPE", [], now_ms=now)
    with pytest.raises(ValueError):
        oev.build_oev_snapshot([], [], now)
    with pytest.raises(ValueError):
        oev.evaluate_oracle_quorum("bad asset!", [], now_ms=NOW)


@pytest.mark.parametrize("kwargs", [
    {"max_bid_share": D("0.51")}, {"win_prob": D("1.01")}, {"competitor_bid_share": "2"}, {"gas_usd": 2.0},
    {"gas_usd": True}, {"gas_usd": D("NaN")}, {"gas_usd": "-1"}, {"min_quorum": 0}, {"max_quote_age_ms": True},
    {"max_quote_age_ms": 1.5}, {"shock_grid": ("0.05",)}, {"shock_grid": ("-1",)}, {"shock_grid": "-0.1"},
    {"warn_dispersion_bp": "80"}, {"slippage_bp": "10000"}, {"max_repay_usd": "0"},
])
def test_config_fails_closed_on_invalid_assumptions(kwargs):
    with pytest.raises(ValueError):
        oev.OEVConfig(**kwargs)


def test_config_normalizes_decimals_and_shock_grid():
    cfg = oev.OEVConfig(gas_usd="3", shock_grid=("-0.10", "0", "-0.02", D("-0.10")))
    assert cfg.gas_usd == D("3") and cfg.shock_grid == (D("0"), D("-0.02"), D("-0.10"))
    assert oev.OEVConfig().shock_grid == (D("0"),) + oev.DEFAULT_SHOCKS
    assert oev.OEVConfig().as_dict()["shock_grid"] == ["0", "-0.02", "-0.05", "-0.10", "-0.15", "-0.20", "-0.30"]


# --- component 2: liquidation cliffs -----------------------------------------------------------


def test_health_factor_liq_price_and_strict_hf_below_one_trigger():
    at_one = oev.simulate_liquidation_cliffs([pos(qty="1000", debt="30000", lltv="0.8")], {"HYPE": "37.5"})
    row = at_one["positions"][0]
    assert row["health_factor"] == D("1") and row["liquidatable_now"] is False
    assert row["liq_price"] == D("37.5") and row["distance_to_liq_bp"] == D("0")
    below = oev.simulate_liquidation_cliffs([pos(qty="1000", debt="30000", lltv="0.8")], {"HYPE": "37.49"})
    assert below["positions"][0]["liquidatable_now"] is True
    assert below["positions"][0]["health_factor"] == exact(lambda: D("37490") * D("0.8") / D("30000"))
    healthy = oev.simulate_liquidation_cliffs([pos(qty="1000", debt="30000", lltv="0.8")], {"HYPE": "40"})
    assert healthy["positions"][0]["distance_to_liq_bp"] == D("-625")
    no_debt = oev.simulate_liquidation_cliffs([pos(debt="0")], {"HYPE": "40"})["positions"][0]
    assert no_debt["health_factor"] is None and no_debt["liq_price"] is None and no_debt["liquidatable_now"] is False


def ladder_fixture():
    positions = [
        pos("syn-a", "morpho", qty="100", debt="3000", lltv="0.8", bonus="500", cf="1"),
        pos("syn-b", "hyperlend", qty="100", debt="3500", lltv="0.9", bonus="400", cf="0.5"),
        pos("syn-c", "felix", qty="10", debt="500", lltv="0.9", bonus="500", cf="1"),
    ]
    return oev.simulate_liquidation_cliffs(positions, {"HYPE": "40"})


def test_shock_ladder_counts_and_exact_per_protocol_accounting():
    result = ladder_fixture()
    ladder = result["ladder"]
    assert [row["shock"] for row in ladder] == [D("0"), *oev.DEFAULT_SHOCKS]
    assert [row["cumulative_count"] for row in ladder] == [1, 1, 2, 3, 3, 3, 3]
    assert [row["new_count"] for row in ladder] == [1, 0, 1, 1, 0, 0, 0]
    first = {row["position_id"]: row["first_liquidating_shock"] for row in result["positions"]}
    assert first == {"syn-a": D("-0.10"), "syn-b": D("-0.05"), "syn-c": D("0")}

    now = ladder[0]
    repay_c = exact(lambda: D("400") / D("1.05"))  # collateral-capped: 400 < 500 * (1 + 5%)
    assert now["liquidatable_debt_usd"] == repay_c and now["debt_at_risk_usd"] == D("500")
    assert now["gross_bonus_usd"] == exact(lambda: repay_c * D("500") / 10000)
    assert now["seizable_collateral_usd"] == exact(lambda: repay_c + repay_c * D("500") / 10000)

    ten = ladder[3]
    assert ten["shock"] == D("-0.10")
    repay_c10 = exact(lambda: D("360") / D("1.05"))
    assert ten["by_protocol"]["morpho"]["liquidatable_debt_usd"] == D("3000")
    assert ten["by_protocol"]["morpho"]["gross_bonus_usd"] == D("150")
    assert ten["by_protocol"]["hyperlend"]["liquidatable_debt_usd"] == D("1750")
    assert ten["by_protocol"]["hyperlend"]["gross_bonus_usd"] == D("70")
    assert ten["by_protocol"]["felix"]["gross_bonus_usd"] == exact(lambda: repay_c10 * D("500") / 10000)
    assert ten["gross_bonus_usd"] == exact(lambda: D("150") + D("70") + repay_c10 * D("500") / 10000)
    assert ten["debt_at_risk_usd"] == D("7000")
    assert ten["by_protocol"]["hyperlend"]["new_count"] == 0 and ten["by_protocol"]["morpho"]["new_count"] == 1
    for row in ladder:
        parts = row["by_protocol"].values()
        assert row["cumulative_count"] == sum(item["cumulative_count"] for item in parts)
        total = exact(lambda: sum((item["gross_bonus_usd"] for item in parts), D(0)))
        assert abs(row["gross_bonus_usd"] - total) < D("1e-30")


def test_zero_collateral_debt_is_liquidatable_with_nothing_to_seize():
    row = oev.simulate_liquidation_cliffs([pos(qty="0", debt="100")], {"HYPE": "40"})
    assert row["positions"][0]["health_factor"] == D("0") and row["positions"][0]["liq_price"] is None
    assert row["ladder"][0]["cumulative_count"] == 1 and row["ladder"][0]["gross_bonus_usd"] == D("0")


@pytest.mark.parametrize("patch, reason", [
    ({"lltv": "0"}, "invalid_lltv"), ({"lltv": "1.01"}, "invalid_lltv"), ({"lltv": "NaN"}, "non_finite_number"),
    ({"collateral_qty": True}, "bool_not_number"), ({"collateral_qty": 1.5}, "inexact_float"),
    ({"debt_usd": "-1"}, "negative_debt"), ({"debt_usd": "1e20"}, "debt_out_of_range"),
    ({"protocol": "aave"}, "unknown_protocol"), ({"liquidation_bonus_bp": "10000"}, "invalid_liquidation_bonus"),
    ({"close_factor": "0"}, "invalid_close_factor"), ({"collateral_asset": "bad asset"}, "malformed_asset"),
    ({"position_id": "0x" + "ab" * 20}, "identity_like_position_id"), ({"position_id": "a@b.c"}, "malformed_position_id"),
])
def test_invalid_positions_fail_closed(patch, reason):
    result = oev.simulate_liquidation_cliffs([{**pos(), **patch}], {"HYPE": "40"})
    assert [item["reason"] for item in result["rejections"]] == [reason]
    assert result["positions"] == [] and result["ladder"][-1]["cumulative_count"] == 0


def test_duplicate_ids_and_missing_or_invalid_prices_are_rejected():
    result = oev.simulate_liquidation_cliffs(
        [pos("dup"), pos("dup"), pos("ok-btc", asset="BTC"), pos("ok-eth", asset="ETH")],
        {"BTC": "NaN", "ETH": "3000"})
    assert sorted((item["position_id"], item["reason"]) for item in result["rejections"]) == [
        ("dup", "duplicate_position_id"), ("dup", "duplicate_position_id"), ("ok-btc", "invalid_oracle_price")]
    assert [row["position_id"] for row in result["positions"]] == ["ok-eth"]
    missing = oev.simulate_liquidation_cliffs([pos()], {})
    assert missing["rejections"] == [{"position_id": "syn-1", "reason": "no_oracle_quorum"}]


def test_morpho_liquidation_incentive_matches_protocol_formula():
    assert oev.morpho_liquidation_incentive_bp("0.86") == exact(lambda: (1 / (D("0.3") * D("0.86") + D("0.7")) - 1) * 10000)
    assert str(oev.morpho_liquidation_incentive_bp("0.625"))[:9] == "1267.6056"
    assert oev.morpho_liquidation_incentive_bp("0.3") == D("1500")  # capped at LIF 1.15
    for bad in ("0", "1.5", True, 0.8):
        with pytest.raises(ValueError):
            oev.morpho_liquidation_incentive_bp(bad)


# --- component 2: OEV auction economics --------------------------------------------------------


def sample_position(pid):
    return next(item for item in oev.sample_positions() if item["position_id"] == pid)


def test_oev_economics_exact_with_per_tx_bid_cap():
    row = oev.score_oev_auction(sample_position("syn-morpho-hype-001"), D("38.00"), oracle_lag_ms=10_800)
    assert row["liquidatable"] is True and row["repay_usd"] == D("250000")  # max_repay binds
    assert row["gross_bonus_usd"] == D("18528.465")
    assert row["flash_fee_usd"] == D("125") and row["dex_slippage_usd"] == D("750") and row["gas_usd"] == D("2")
    assert row["pre_bid_net_usd"] == D("17651.465")
    assert row["max_bid_usd"] == D("250") == row["priority_bid_usd"] and row["bid_limited_by"] == "per_tx_cap"
    assert row["net_profit_after_bid_usd"] == D("17401.465")
    assert row["expected_ev_usd"] == D("4348.86625") and row["viable"] is True
    assert row["competitor_bid_usd"] == exact(lambda: D("18528.465") * D("0.80"))
    assert row["outbid_by_competitors"] is True
    assert row["oev_window_ms"] == 10_800 and row["redstone_vs_apex_latency_edge_ms"] == 300


def small():
    return pos("syn-small", qty="100", debt="3000", lltv="0.77", bonus="741.1386", cf="1")


def test_share_rule_binds_below_cap_and_daily_cap_limits_or_exhausts():
    row = oev.score_oev_auction(small(), "38")
    pre = exact(lambda: D("3000") * D("741.1386") / 10000 - D("1.5") - D("9") - D("2"))
    assert row["pre_bid_net_usd"] == pre and row["bid_limited_by"] == "share"
    assert row["priority_bid_usd"] == exact(lambda: pre * D("0.30"))
    assert row["expected_ev_usd"] == exact(lambda: D("0.25") * (pre - pre * D("0.30")) - D("0.75") * 2)
    partial = oev.score_oev_auction(small(), "38", daily_bid_remaining_usd="10")
    assert partial["priority_bid_usd"] == D("10") and partial["bid_limited_by"] == "daily_cap" and partial["viable"]
    spent = oev.score_oev_auction(small(), "38", daily_bid_remaining_usd="0")
    assert spent["priority_bid_usd"] == D("0") and spent["viable"] is False
    assert spent["not_viable_reasons"] == ["daily_bid_cap_exhausted"]


def test_negative_net_and_negative_ev_are_rejected():
    dust = oev.score_oev_auction(pos("syn-dust", qty="1", debt="20", lltv="0.5"), "38")
    assert dust["liquidatable"] is True and dust["pre_bid_net_usd"] < 0
    assert dust["priority_bid_usd"] == D("0") and dust["bid_limited_by"] == "no_net"
    assert dust["not_viable_reasons"] == ["ev_at_or_below_min_profit", "non_positive_pre_bid_net"]
    risky = oev.score_oev_auction(small(), "38", cfg=oev.OEVConfig(win_prob="0.01", revert_gas_usd="50"))
    assert risky["pre_bid_net_usd"] > 0 and risky["expected_ev_usd"] < 0
    assert risky["viable"] is False and risky["not_viable_reasons"] == ["ev_at_or_below_min_profit"]


def test_healthy_position_is_not_viable_until_a_shock_triggers_it():
    healthy = pos("syn-h", qty="100", debt="3000", lltv="0.8")
    assert oev.score_oev_auction(healthy, "40")["not_viable_reasons"] == ["not_liquidatable"]
    shocked = oev.score_oev_auction(healthy, "40", shock="-0.10")
    assert shocked["oracle_px"] == D("36.0") and shocked["liquidatable"] is True and shocked["viable"] is True


@pytest.mark.parametrize("kwargs, reason", [
    ({"oracle_px": "NaN"}, "non_finite_number"), ({"oracle_px": True}, "bool_not_number"),
    ({"oracle_px": "0"}, "non_positive_price"), ({"shock": "-1"}, "invalid_shock"),
    ({"shock": 0.1}, "inexact_float"), ({"daily_bid_remaining_usd": D("Infinity")}, "non_finite_number"),
    ({"oracle_lag_ms": True}, "malformed_oracle_lag"), ({"position": {**small(), "lltv": "2"}}, "invalid_lltv"),
])
def test_malformed_auction_inputs_return_fail_closed_rows(kwargs, reason):
    call = {"position": small(), "oracle_px": "38", **kwargs}
    row = oev.score_oev_auction(call.pop("position"), call.pop("oracle_px"), **call)
    assert row["viable"] is False and row["not_viable_reasons"] == [reason]
    assert row["expected_ev_usd"] is None and row["priority_bid_usd"] is None


# --- component 3: snapshot ---------------------------------------------------------------------


def sample_snapshot(**kwargs):
    return oev.build_oev_snapshot(oev.sample_quotes(), oev.sample_positions(), NOW, **kwargs)


def test_snapshot_is_canonical_deterministic_and_tamper_evident():
    first, second = sample_snapshot(), sample_snapshot()
    assert first == second and oev.verify_snapshot(first)
    assert first["schema"] == oev.SCHEMA and first["paper_shadow_only"] is True and first["live_order_capable"] is False
    body = {key: value for key, value in first.items() if key != "snapshot_sha256"}
    assert oev.hashlib.sha256(oev._canonical(body).encode()).hexdigest() == first["snapshot_sha256"]
    tampered = json.loads(json.dumps(first))
    tampered["summary"]["top_oev_ev_usd"] = "999999"
    assert not oev.verify_snapshot(tampered) and not oev.verify_snapshot({"schema": oev.SCHEMA})
    moved = oev.build_oev_snapshot(oev.sample_quotes(NOW + 1), oev.sample_positions(), NOW + 1)
    assert moved["snapshot_sha256"] != first["snapshot_sha256"]
    text = json.dumps(first, allow_nan=False)
    assert "NaN" not in text.replace('"reason":"non_finite_number"', "") and "Infinity" not in text


def test_snapshot_summary_ranking_and_cycle_bid_budget():
    snap = sample_snapshot()
    summary = snap["summary"]
    assert summary["status"] == "CRIT" and summary["crit_assets"] == ["HYPE", "SOL"]
    assert summary["warn_assets"] == ["ETH"] and summary["assets_monitored"] == 5
    assert summary["positions_monitored"] == 6 and summary["viable_opportunities"] == 1
    assert D(summary["top_oev_ev_usd"]) == D("4348.86625")
    assert D(summary["liquidatable_now_usd"]) == D("330500") and D(summary["debt_at_risk_now_usd"]) == D("361000")
    assert D(summary["daily_bid_spent_usd"]) == D("250") == D(summary["daily_bid_cap_usd"])
    assert summary["oev_unlock_positions"] == 1
    cliff = next(row for row in snap["liquidation_cliffs"]["ladder"] if row["shock"] == "-0.20")
    assert summary["cliff_20pct_bonus_usd"] == cliff["gross_bonus_usd"] and cliff["cumulative_count"] == 5
    ranked = snap["oev_opportunities"]
    assert [row["position_id"] for row in ranked] == ["syn-morpho-hype-001", "syn-hyperlend-hype-002"]
    assert [D(row["expected_ev_usd"]) for row in ranked] == sorted((D(row["expected_ev_usd"]) for row in ranked), reverse=True)
    assert ranked[0]["viable"] is True and ranked[1]["not_viable_reasons"] == ["daily_bid_cap_exhausted"]
    unlock = {row["position_id"]: row["oev_unlock"] for row in snap["liquidation_cliffs"]["positions"]}
    assert unlock["syn-hyperlend-hype-002"] is True and unlock["syn-morpho-hype-001"] is False
    assert {"source": "position", "reason": "no_oracle_quorum", "ref": "syn-morpho-khype-006"} in snap["errors"]
    sol = next(row for row in snap["oracle_quorum"] if row["asset"] == "SOL")
    assert sol["status"] == "NO_QUORUM" and set(sol["severity_reasons"]) >= {"no_quorum", "future_quote"}


def test_spent_daily_budget_carried_in_blocks_new_bids():
    snap = sample_snapshot(daily_bid_spent_usd=D("250"))
    assert snap["summary"]["viable_opportunities"] == 0 and snap["summary"]["top_oev_ev_usd"] == "0"
    assert all(row["not_viable_reasons"] == ["daily_bid_cap_exhausted"] for row in snap["oev_opportunities"])
    for bad in (D("NaN"), "-1", True, 1.0):
        with pytest.raises(ValueError):
            sample_snapshot(daily_bid_spent_usd=bad)


def test_snapshot_isolates_input_errors_and_caller_fetch_errors():
    snap = oev.build_oev_snapshot(
        [{"asset": None, "source": "cex_binance", "price": "1", "ts_ms": NOW}], [{"position_id": "x"}, 42], NOW,
        errors=[{"source": "hip3:xyz", "reason": "URLError", "ref": "xyz"}, {"oops": 1}])
    assert snap["summary"]["status"] == "CRIT" and snap["summary"]["assets_monitored"] == 0
    assert snap["errors"] == sorted(snap["errors"], key=lambda e: (e["source"], e["reason"], e.get("ref", "")))
    assert {(e["source"], e["reason"]) for e in snap["errors"]} == {
        ("quote", "malformed_asset"), ("position", "missing_protocol"), ("position", "malformed_record"),
        ("hip3:xyz", "URLError"), ("errors", "malformed_error_record")}
    assert oev.verify_snapshot(snap)


# --- causality ---------------------------------------------------------------------------------


def make_frame(now, hype):
    return {
        "now_ms": now,
        "quotes": [
            {"asset": "HYPE", "source": "hyperliquid_oracle", "price": hype, "ts_ms": now - 1_500},
            {"asset": "HYPE", "source": "redstone_ref", "price": D("38.45"), "ts_ms": now - 9_000},
            {"asset": "HYPE", "source": "pyth_hermes", "price": hype - D("0.02"), "ts_ms": now - 300},
            {"asset": "HYPE", "source": "cex_binance", "price": hype + D("0.01"), "ts_ms": now - 200},
        ],
        "positions": [
            {**pos("syn-a", qty="1000", debt="30000", lltv="0.8"), "collateral_qty": D("1000")},
            {**pos("syn-b", "hyperlend", qty="500", debt="14700", lltv="0.77", cf="0.5"), "debt_usd": D("14700")},
        ],
    }


def series_frames(n=6, step=60_000):
    return [make_frame(NOW + index * step, D("38.00") - D("0.25") * index) for index in range(n)]


def test_digest_series_has_zero_lookahead_under_replay_harness_counterfactuals():
    frames = series_frames()
    proof = replay.prove_causality(oev.oev_digest_series, frames, seed=11)
    assert proof["passed"] is True and proof["offending_index"] is None
    assert set(proof["prefix_sha256"]) == set(range(1, len(frames)))
    assert proof == replay.prove_causality(oev.oev_digest_series, frames, seed=11)
    snaps = oev.evaluate_oev_series(frames)
    assert any(row["viable"] for snap in snaps for row in snap["oev_opportunities"])


def test_replay_harness_catches_a_deliberately_leaky_digest():
    def leaky(rows):
        digests = oev.oev_digest_series(rows)
        return [digest ^ len(rows) for digest in digests]

    assert replay.prove_causality(leaky, series_frames(), cuts=[3])["passed"] is False


def test_series_carries_daily_bid_budget_and_resets_at_utc_day():
    frames = series_frames(3)
    snaps = oev.evaluate_oev_series(frames)
    spent = [D(snap["summary"]["daily_bid_spent_usd"]) for snap in snaps]
    assert spent[0] > 0 and spent == sorted(spent) and spent[-1] <= D("250")
    assert spent[1] < spent[2] == D("250")  # the third cycle gets only what the day has left
    tomorrow = make_frame(NOW + oev.DAY_MS, D("37.50"))
    rolled = oev.evaluate_oev_series(frames[:2] + [tomorrow])
    fresh = oev.build_oev_snapshot(tomorrow["quotes"], tomorrow["positions"], tomorrow["now_ms"])
    carried = oev.build_oev_snapshot(tomorrow["quotes"], tomorrow["positions"], tomorrow["now_ms"],
                                     daily_bid_spent_usd=spent[1])
    assert rolled[-1] == fresh != carried and fresh["summary"]["viable_opportunities"] >= 1


def test_series_refuses_replays_and_malformed_frames_without_raising():
    frames = series_frames(2)
    snaps = oev.evaluate_oev_series([frames[1], frames[0], frames[1], "junk", {"now_ms": True},
                                     {"now_ms": NOW + 10**9, "quotes": "x"}])
    assert snaps[0]["schema"] == oev.SCHEMA and "summary" in snaps[0]
    assert [snap.get("refused") for snap in snaps[1:]] == [
        "non_monotonic_frame", "non_monotonic_frame", "malformed_frame", "malformed_frame_clock", "malformed_frame"]
    assert all(oev.verify_snapshot(snap) for snap in snaps)
    assert len(oev.oev_digest_series([frames[0], "junk"])) == 2


# --- CLI ---------------------------------------------------------------------------------------


def test_cli_offline_sample_writes_atomically_and_deterministically(tmp_path, capsys):
    out = tmp_path / "state" / "oev_oracle.json"
    assert oev.main(["--offline-sample", "--out", str(out)], post=boom, clock=boom) == 0
    printed = json.loads(capsys.readouterr().out)
    snap = json.loads(out.read_text(encoding="utf-8"))
    assert oev.verify_snapshot(snap) and printed["snapshot_sha256"] == snap["snapshot_sha256"]
    assert printed["summary"] == snap["summary"] and snap == sample_snapshot()
    first = out.read_bytes()
    assert oev.main(["--offline-sample", "--out", str(out)], post=boom, clock=boom) == 0
    assert out.read_bytes() == first
    assert [p.name for p in out.parent.iterdir()] == ["oev_oracle.json"]


def test_cli_atomic_write_failure_keeps_previous_file(tmp_path, monkeypatch):
    out = tmp_path / "oev_oracle.json"
    out.write_text("previous", encoding="utf-8")

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(oev.os, "replace", fail)
    with pytest.raises(OSError):
        oev.main(["--offline-sample", "--out", str(out)], post=boom, clock=boom)
    assert out.read_text(encoding="utf-8") == "previous" and [p.name for p in tmp_path.iterdir()] == ["oev_oracle.json"]


def hl_reply(names, oracle, mark, oi="100"):
    return [{"universe": [{"name": name} for name in names] + [{"name": "DEAD", "isDelisted": True}]},
            [{"oraclePx": o, "markPx": m, "openInterest": oi} for o, m in zip(oracle, mark)] + [{"oraclePx": "1"}]]


def test_cli_live_mode_reads_public_hl_feeds_and_isolates_http_errors(tmp_path, capsys):
    calls, ticks = [], iter(range(NOW, NOW + 100))

    def post(url, *, payload, timeout):
        calls.append(payload)
        assert url == oev.HL_INFO and timeout == oev.TIMEOUT_SECONDS
        if payload.get("dex") == "bad":
            raise RuntimeError("HTTP 502")
        if payload.get("dex") == "xyz":
            return [{"universe": [{"name": "xyz:ABC"}, {"name": "xyz:ZERO"}]},
                    [{"oraclePx": "21000", "markPx": "21010", "openInterest": "7"},
                     {"oraclePx": "5", "markPx": "5", "openInterest": "0"}]]
        return hl_reply(["BTC", "HYPE", "DOGE"], ["97000", "38.0", "0.1"], ["97010", "38.02", "0.1"])

    positions = tmp_path / "positions.json"
    positions.write_text(json.dumps([pos(qty="100", debt="3000", lltv="0.77"), pos("syn-nan", lltv="NaN")]), encoding="utf-8")
    positions.write_text(positions.read_text().replace('"NaN"', "NaN"), encoding="utf-8")
    out = tmp_path / "oev.json"
    assert oev.main(["--out", str(out), "--assets", "BTC,HYPE", "--hip3-dexes", "xyz,bad",
                     "--positions-json", str(positions)], post=post, clock=lambda: next(ticks)) == 0
    snap = json.loads(out.read_text(encoding="utf-8"))
    assert oev.verify_snapshot(snap) and [call.get("dex") for call in calls] == [None, "xyz", "bad"]
    assert [row["asset"] for row in snap["oracle_quorum"]] == ["BTC", "HYPE", "xyz:ABC"]
    assert {(e["source"], e["reason"]) for e in snap["errors"]} == {
        ("hip3:bad", "RuntimeError"), ("position", "non_finite_number")}
    assert all(row["status"] == "QUORUM" for row in snap["oracle_quorum"])
    assert snap["generated_ms"] == NOW + 2 and snap["summary"]["positions_monitored"] == 1
    assert json.loads(capsys.readouterr().out)["out"] == str(out)


def test_cli_rejects_now_override_in_live_mode_and_isolates_bad_positions_file(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        oev.main(["--now-ms", "5"], post=boom, clock=boom)
    assert exc.value.code == 2
    bad = tmp_path / "positions.json"
    bad.write_text("{not json", encoding="utf-8")
    assert oev.main(["--offline-sample", "--positions-json", str(bad)], post=boom, clock=boom) == 0
    summary = json.loads(capsys.readouterr().out)["summary"]
    assert summary["positions_monitored"] == 0
    assert oev.load_positions_json(tmp_path / "missing.json") == ([], [{"source": "positions_json", "reason": "FileNotFoundError"}])
    bad.write_text('{"positions": 3}', encoding="utf-8")
    assert oev.load_positions_json(bad)[1] == [{"source": "positions_json", "reason": "expected_list_of_positions"}]

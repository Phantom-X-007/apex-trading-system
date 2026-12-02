"""Wave 38-D: universal multi-venue go-live connector (paper/shadow only, network-free tests)."""

import ast
import base64
import hashlib
import hmac
import json
import os
import re
import socket
import ssl
import subprocess
import sys
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

from apex import multi_venue_golive_connector as M

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "apex/multi_venue_golive_connector.py"
CLI = ROOT / "scripts/run_multi_venue_preflight.py"
NOW = 1_796_011_000_000
URL_TO_ENDPOINT = {url: endpoint for endpoint, (_, _, url, _) in M.HTTP_PROBES.items()}
VALID_RPC = {
    "arbitrum": "0xa4b1", "base": "0x2105", "optimism": "0xa", "ethereum": "0x1", "solana": 475_625_556,
    "sui": {"epoch": "1327", "protocolVersion": "142", "chainIdentifier": "35834a8a"}, "hyperevm": "0x3e7",
}


def ticket(venue, index=0, **overrides):
    return M._sample_ticket(venue, M.VENUES[venue]["samples"][index], **overrides)


def check(t, live=False):
    return M.validate_multi_venue_order_ticket(t, live=live)


def http_for(overrides=None, calls=None):
    def transport(method, url, body, timeout):
        if calls is not None:
            calls.append((method, url, body, timeout))
        endpoint = URL_TO_ENDPOINT[url]
        value = (overrides or {}).get(endpoint, M._FIXTURES[endpoint][0])
        if isinstance(value, BaseException):
            raise value
        return value
    return transport


def rpc_for(overrides=None):
    def transport(network, request, timeout):
        value = (overrides or {}).get(network, VALID_RPC[network])
        if isinstance(value, BaseException):
            raise value
        return {"jsonrpc": "2.0", "id": request["id"], "result": value}
    return transport


def snapshot(**kwargs):
    kwargs.setdefault("now_ms", NOW)
    kwargs.setdefault("env", {})
    return M.build_multi_venue_golive_snapshot(**kwargs)


def probed(**kwargs):
    return snapshot(probe_public_apis=True, http_transport=kwargs.pop("http", http_for()),
                    rpc_transport=kwargs.pop("rpc", rpc_for()), local_connect=kwargs.pop("local", lambda p, t: False),
                    **kwargs)


def row(snap, venue):
    return next(r for r in snap["venues"] if r["venue_id"] == venue)


# --------------------------------------------------------------------------- module contract


def test_module_is_paper_shadow_only_and_never_imports_live_code():
    assert M.PAPER_SHADOW_ONLY is True and M.LIVE_ORDER_CAPABLE is False
    assert M.EXECUTION_MODE == "PAPER_SHADOW_ONLY" and M.SCHEMA == "apex.multi_venue_golive_connector.v1"
    for path in (MODULE, CLI):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else (
                [node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
            assert not any(n == "apex.live" or n.startswith("apex.live.") for n in names), path


def test_registry_has_14_active_venues_in_rollout_order_plus_two_guards():
    assert M.ACTIVE_VENUES == (
        "evm_flash_mev", "solana_jito_kamino", "sui_atomic_ptb", "hyperevm_atomic",
        "bybit_v5", "okx_v5", "hyperliquid", "binance_usdm", "coinbase_adv",
        "deribit", "ibkr", "upbit", "polymarket_kalshi", "defi_yield_rails",
    )
    assert [M.VENUES[v]["rollout_order"] for v in M.ACTIVE_VENUES] == list(range(1, 15))
    assert [M.VENUES[v]["tier"] for v in M.ACTIVE_VENUES] == [1] * 4 + [2] * 5 + [3] * 5
    assert M.VENUES["drift"]["status"] == M.HARD_BLOCKED and M.VENUES["icmarkets_mt5"]["status"] == M.LIVE_AUTHORIZED_DISARMED
    assert M.MARGIN_CAP == Decimal("0.80")


# --------------------------------------------------------------------------- offline snapshot


def test_offline_snapshot_is_100pct_engineering_ready_with_no_account_connected():
    snap = snapshot()
    s = snap["summary"]
    assert (
        s["active_venues_count"],
        s["blocked_venues_count"],
        s["demo_only_venues_count"],
        s["live_authorized_disarmed_venues_count"],
        s["total_venue_rows"],
    ) == (14, 1, 0, 1, 16)
    assert s["avg_engineering_readiness_pct"] == "100.00" and s["venues_100pct_engineering_ready"] == 14
    assert s["venues_account_connected"] == 0 and s["only_real_account_connection_remaining"] is True
    assert s["guards_verified"] == 2 and s["three_plane_isolation_verified"] is True
    assert (s["public_api_probes_requested"], s["public_api_probes_passed"], s["public_api_probes_total"]) == (False, 0, 13)
    assert s["public_api_endpoints_total"] == 16
    for r in snap["venues"]:
        assert r["engineering_readiness_pct"] == "100.00" and all(r["engineering_checks"].values()), r["venue_id"]
        assert r["account_connected"] is False and r["account_connection_verified"] is False
        assert r["public_api_probe"] == "NOT_REQUESTED" and r["required_env_vars"]
        assert r["enabled_strategies"] and r["connection_instructions"] and r["margin_cap"] == "0.80"
    assert [g["venue_id"] for g in snap["guards"]] == ["drift", "icmarkets_mt5"]
    assert snap["guards"][0]["public_api_probe"] == "REFUSED_HARD_BLOCKED"
    assert M.verify_snapshot(snap) and M.is_viewer_safe(snap)


def test_snapshot_seal_is_deterministic_and_tamper_evident():
    a, b = snapshot(), snapshot()
    assert a["snapshot_sha256"] == b["snapshot_sha256"]
    assert snapshot(now_ms=NOW + 1)["snapshot_sha256"] != a["snapshot_sha256"]
    body = {k: v for k, v in a.items() if k != "snapshot_sha256"}
    assert a["snapshot_sha256"] == hashlib.sha256(M.canonical_json(body).encode()).hexdigest()
    edited = json.loads(json.dumps(a))
    edited["summary"]["venues_account_connected"] = 14
    assert not M.verify_snapshot(edited)
    claimed = json.loads(json.dumps(a))
    claimed["venues"][0]["account_connection_verified"] = True
    claimed["snapshot_sha256"] = hashlib.sha256(
        M.canonical_json({k: v for k, v in claimed.items() if k != "snapshot_sha256"}).encode()).hexdigest()
    assert not M.verify_snapshot(claimed)  # validly resealed, but claims an authenticated connection


def test_env_presence_is_boolean_only_and_values_never_reach_the_snapshot():
    secret = "S3cretValueThatMustNeverLeak987"
    env = {"BYBIT_API_KEY": secret, "BYBIT_API_SECRET": secret + "x", "KALSHI_API_KEY_ID": secret + "k",
           "KALSHI_RSA_KEY_CONFIGURED": "1", "OKX_API_KEY": secret, "OKX_API_SECRET": "   "}
    snap = snapshot(env=env)
    text = json.dumps(snap)
    assert secret not in text
    assert row(snap, "bybit_v5")["account_connected"] is True
    assert row(snap, "bybit_v5")["env_vars_present"] == {"BYBIT_API_KEY": True, "BYBIT_API_SECRET": True}
    okx = row(snap, "okx_v5")
    assert okx["account_connected"] is False and okx["env_vars_present"]["OKX_API_SECRET"] is False
    pk = row(snap, "polymarket_kalshi")
    assert pk["account_connected"] is True and pk["sub_venue_connected"] == {"polymarket": False, "kalshi": True}
    assert snap["summary"]["venues_account_connected"] == 2
    assert all(r["account_connection_verified"] is False for r in snap["venues"])


def test_tier1_env_names_match_the_4chain_harness():
    assert M.VENUES["evm_flash_mev"]["env"][:4] == ("EVM_RPC_ARB", "EVM_RPC_BASE", "EVM_RPC_OP", "EVM_RPC_ETH")
    harness = (ROOT / "apex/zero_cap_4chain_deployment_harness.py").read_text(encoding="utf-8")
    for venue in ("evm_flash_mev", "solana_jito_kamino", "sui_atomic_ptb", "hyperevm_atomic"):
        for name in M.VENUES[venue]["env"]:
            assert f'"{name}"' in harness, name


# --------------------------------------------------------------------------- the 100 % is not vacuous


def test_broken_signing_pin_drops_only_that_venue(monkeypatch):
    monkeypatch.setitem(M._PINNED, "BYBIT_V5", "0" * 64)
    snap = snapshot()
    assert row(snap, "bybit_v5")["engineering_checks"]["signing_path_verified"] is False
    assert row(snap, "bybit_v5")["engineering_readiness_pct"] == "83.33"
    assert snap["summary"]["venues_100pct_engineering_ready"] == 13
    assert snap["summary"]["avg_engineering_readiness_pct"] == "98.80"
    assert snap["summary"]["only_real_account_connection_remaining"] is False


def test_wrong_fee_constant_fails_the_fee_model(monkeypatch):
    monkeypatch.setitem(M.VENUES["bybit_v5"]["classes"]["perp"], "taker_bp", "5.6")
    assert row(snapshot(), "bybit_v5")["engineering_checks"]["fee_model_verified"] is False


def test_missing_delegated_signer_files_fail_the_signing_path(tmp_path):
    snap = snapshot(root=tmp_path)
    for venue in M.ACTIVE_VENUES:
        expected = M.VENUES[venue]["signing"]["mode"] != "DELEGATED_SIGNER"
        assert row(snap, venue)["engineering_checks"]["signing_path_verified"] is expected, venue


def test_broken_validator_fails_the_safety_envelope(monkeypatch):
    monkeypatch.setattr(M, "MARGIN_CAP", Decimal("1000000000000"))
    snap = snapshot()
    assert not any(r["engineering_checks"]["safety_envelope_verified"] for r in snap["venues"]
                   if r["venue_kind"] != "onchain_atomic")


# --------------------------------------------------------------------------- hard lines


@pytest.mark.parametrize("intent", M.INTENTS)
@pytest.mark.parametrize("live", (False, True))
def test_drift_is_refused_for_every_intent_including_reductions(intent, live):
    t = {"venue": "Drift", "instrument": "SOL-PERP", "instrument_class": "perp", "side": "sell", "quantity": "1",
         "price": "150", "tick_size": "0.01", "lot_size": "0.01", "cycle_id": "c", "leg": "l", "intent": intent,
         "reduce_only": intent in M.REDUCING_INTENTS}
    with pytest.raises(PermissionError) as error:
        check(t, live=live)
    assert error.value.code == M.DRIFT_PERMANENTLY_HARD_BLOCKED


@pytest.mark.parametrize("field,value", [("protocols", ["orca", "DRIFT"]), ("route", "drift-perp"),
                                         ("flash_lender", "DRIFT"), ("instrument", "DRIFT-USDC")])
def test_any_route_through_drift_is_refused_on_every_venue(field, value):
    for venue in M.ACTIVE_VENUES:
        with pytest.raises(M.HardLineRefusal) as error:
            check(ticket(venue, **{field: value}))
        assert error.value.code == M.DRIFT_PERMANENTLY_HARD_BLOCKED


def test_drift_probe_and_allocation_are_refused():
    with pytest.raises(M.HardLineRefusal):
        M.public_probe_plan("drift")
    with pytest.raises(M.HardLineRefusal) as error:
        M.validate_venue_allocation({"hyperliquid": "0.5", "drift": "0.01"})
    assert error.value.code == M.DRIFT_PERMANENTLY_HARD_BLOCKED


@pytest.mark.parametrize("intent", M.INTENTS)
def test_mt5_live_is_refused_and_demo_is_shadow_only(intent):
    t = ticket("icmarkets_mt5", intent=intent, reduce_only=intent in M.REDUCING_INTENTS)
    with pytest.raises(M.HardLineRefusal) as error:
        check(t, live=True)
    assert error.value.code == M.LIVE_REFUSED_PAPER_SHADOW_ONLY
    paper = check(ticket("icmarkets_mt5"))
    assert paper["accepted"] and paper["mode"] == "SHADOW" and paper["fee_amount"] == "0.35"
    assert paper["notional"] == "11000" and len(paper["cloid"]) == 31
    alloc = M.validate_venue_allocation({"icmarkets_mt5": "0.1"})
    assert alloc["allocations"]["icmarkets_mt5"] == "0.1"


@pytest.mark.parametrize("venue", M.ACTIVE_VENUES)
def test_live_true_is_always_refused(venue):
    with pytest.raises(PermissionError) as error:
        check(ticket(venue), live=True)
    assert error.value.code == M.LIVE_REFUSED_PAPER_SHADOW_ONLY
    with pytest.raises(PermissionError):
        check(ticket(venue, intent="FLATTEN", reduce_only=True, side="sell"), live=True)


@pytest.mark.parametrize("override,code", [
    ({"account_plane": "INTAFACED_CUSTOMER"}, M.THREE_PLANE_ISOLATION_REFUSED),
    ({"account_plane": "INTAFACED_BUILDER_FEE"}, M.THREE_PLANE_ISOLATION_REFUSED),
    ({"builder_fee_bp": "0.1"}, M.BUILDER_FEE_REFUSED),
    ({"builder_address": "set"}, M.BUILDER_FEE_REFUSED),
])
def test_three_plane_isolation_refusals(override, code):
    with pytest.raises(M.HardLineRefusal) as error:
        check(ticket("hyperliquid", **override))
    assert error.value.code == code
    assert check(ticket("hyperliquid", builder_fee_bp="0", account_plane="APEX_PROPRIETARY"))["accepted"]


def test_three_plane_block_in_snapshot():
    iso = snapshot()["three_plane_isolation"]
    assert iso["verified"] is True and iso["apex_pays_builder_fee"] is False
    assert iso["reads_customer_orders"] is False and iso["holds_customer_funds"] is False
    assert iso["shares_intafaced_builder_fee_address"] is False and iso["no_apex_live_imports"] is True


# --------------------------------------------------------------------------- exact numbers


@pytest.mark.parametrize("bad", ["NaN", "nan", "Infinity", "-Infinity", "-1", "-0", "-0.0", True, False, 1.5,
                                 float("nan"), Decimal("NaN"), Decimal("Infinity"), Decimal("-1"), "1e-19", "abc",
                                 [], None, "1e16"])
@pytest.mark.parametrize("field", ["quantity", "price", "tick_size", "lot_size"])
def test_non_finite_bool_float_negative_inputs_fail_closed(field, bad):
    with pytest.raises(ValueError):
        check(ticket("bybit_v5", **{field: bad}))


@pytest.mark.parametrize("field", ["account_equity", "used_margin", "leverage", "min_notional"])
def test_money_fields_fail_closed(field):
    for bad in ("NaN", "Infinity", True, "-5", 2.0):
        with pytest.raises(ValueError):
            check(ticket("bybit_v5", **{field: bad}))


def test_flags_and_enums_are_strict():
    for override in ({"reduce_only": "yes"}, {"entries_paused": 1}, {"side": "BUY"}, {"intent": "open"},
                     {"order_type": "stop"}, {"instrument_class": "perpetual"}, {"fee_tier": "vip3"},
                     {"cycle_id": ""}, {"leg": "x" * 65}, {"venue": "nasdaq"}, {"reduce_only": True}):
        with pytest.raises(ValueError):
            check({**ticket("bybit_v5"), **override})
    with pytest.raises(ValueError):
        check(ticket("hyperliquid", 1, growth_mode=None))
    with pytest.raises(ValueError):
        M.validate_multi_venue_order_ticket(ticket("bybit_v5"), live="false")


def test_quantization_never_makes_an_order_bigger_or_more_aggressive():
    buy = check(ticket("hyperliquid", quantity="0.0100099", price="97000.9"))
    assert (buy["quantity"], buy["price"], buy["quantization_adjusted"]) == ("0.01", "97000", True)
    sell = check(ticket("hyperliquid", side="sell", intent="REDUCE", reduce_only=True, price="97000.1"))
    assert sell["price"] == "97001" and sell["accepted"]
    on_grid = check(ticket("hyperliquid"))
    assert on_grid["quantization_adjusted"] is False and on_grid["requested_quantity"] == "0.01"
    tiny = check(ticket("hyperliquid", quantity="0.000009"))
    assert not tiny["accepted"] and "QUANTITY_BELOW_LOT" in tiny["refusal_reasons"]


# --------------------------------------------------------------------------- per-venue margin and reductions


def test_margin_cap_is_exactly_80pct_of_this_venues_own_equity():
    assert check(ticket("hyperliquid", account_equity="1212.5"))["accepted"]  # 970 / 1212.5 = 0.80
    over = check(ticket("hyperliquid", account_equity="1212.49"))
    assert over["refusal_code"] == "MARGIN_CAP_EXCEEDED" and over["post_trade_margin_ratio"] == "0.800007"
    assert check(ticket("hyperliquid", account_equity="2000", used_margin="630"))["accepted"]
    assert not check(ticket("hyperliquid", account_equity="2000", used_margin="630.01"))["accepted"]
    levered = check(ticket("hyperliquid", leverage="2", account_equity="606.25"))
    assert levered["accepted"] and levered["margin_required"] == "485"
    assert check(ticket("hyperliquid", account_equity=None))["refusal_code"] == "VENUE_EQUITY_UNKNOWN"
    assert check(ticket("hyperliquid", account_equity="0"))["refusal_code"] == "VENUE_EQUITY_ZERO"


def test_collateral_from_another_venue_is_refused():
    result = check(ticket("bybit_v5", collateral_venue="okx_v5"))
    assert not result["accepted"] and result["refusal_code"] == "CROSS_VENUE_MARGIN_REFUSED"
    assert check(ticket("bybit_v5", collateral_venue="BYBIT_V5"))["accepted"]


def test_allocation_is_exact_and_capped():
    out = M.validate_venue_allocation({"hyperliquid": "0.4", "deribit": Decimal("0.35"), "ibkr": 0})
    assert out == {"allocations": {"hyperliquid": "0.4", "deribit": "0.35", "ibkr": "0"}, "total": "0.75",
                   "per_venue_margin_cap": "0.80", "cross_venue_margin": False}
    for bad in ({"hyperliquid": "0.6", "deribit": "0.5"}, {"hyperliquid": 0.5}, {"hyperliquid": "NaN"},
                {"hyperliquid": True}, {"nowhere": "0.1"}, {}):
        with pytest.raises(ValueError):
            M.validate_venue_allocation(bad)


@pytest.mark.parametrize("venue", M.ACTIVE_VENUES)
@pytest.mark.parametrize("intent", ["REDUCE", "CLOSE", "HALT", "FLATTEN"])
def test_reductions_are_never_blocked_by_margin_leverage_pause_or_size(venue, intent):
    for index, sample in enumerate(M.VENUES[venue]["samples"]):
        cap = Decimal(M.VENUES[venue]["classes"][sample["instrument_class"]]["leverage_cap"])
        hostile = {"entries_paused": True, "account_equity": "0.000000001", "used_margin": "999999",
                   "min_notional": "999999999", "expected_gross_profit": "0"}
        if sample["instrument_class"] != "atomic":
            hostile["leverage"] = str(cap + 5)
        opened = check(ticket(venue, index, **hostile))
        assert not opened["accepted"]
        reduced = check(ticket(venue, index, **hostile, intent=intent, reduce_only=True, side="sell"))
        assert reduced["accepted"] and reduced["risk_reducing"] and reduced["reduce_only"], (venue, index)
    forced = check(ticket(venue, intent=intent, side="sell"))
    assert forced["reduce_only"] is True


def test_entry_pause_and_leverage_cap_block_opens_only():
    assert check(ticket("bybit_v5", entries_paused=True))["refusal_code"] == "ENTRIES_PAUSED"
    assert check(ticket("bybit_v5", leverage="3"))["refusal_code"] == "LEVERAGE_ABOVE_VENUE_CAP"
    assert check(ticket("coinbase_adv", side="sell"))["refusal_code"] == "SPOT_SHORT_REFUSED"
    assert check(ticket("hyperliquid", quantity="0.0001"))["refusal_code"] == "BELOW_MIN_NOTIONAL"


# --------------------------------------------------------------------------- client ids


def test_cloids_are_deterministic_and_fit_each_venue_format():
    from apex.venue_profiles import PROFILES
    a, b = check(ticket("hyperliquid")), check(ticket("hyperliquid"))
    assert a["cloid"] == b["cloid"] and re.fullmatch(r"0x[0-9a-f]{32}", a["cloid"])
    assert check(ticket("hyperliquid", leg="leg-2"))["cloid"] != a["cloid"]
    assert check(ticket("hyperliquid", cycle_id="cycle-2"))["cloid"] != a["cloid"]
    assert check(ticket("hyperliquid", quantity="0.02"))["cloid"] == a["cloid"]  # size is not identity
    expected = hashlib.sha256(M.canonical_json(
        ["hyperliquid", "", "BTC", "buy", "OPEN", "selftest-cycle", "selftest-leg"]).encode()).hexdigest()
    assert a["cloid"] == "0x" + expected[:32]
    pairs = {"hyperliquid": ("hyperliquid", 0), "binance": ("binance_usdm", 0), "okx": ("okx_v5", 0),
             "bybit": ("bybit_v5", 0), "deribit": ("deribit", 0), "kalshi": ("polymarket_kalshi", 1)}
    for profile, (venue, index) in pairs.items():
        cloid = check(ticket(venue, index))["cloid"]
        assert re.fullmatch(PROFILES[profile].cloid_alphabet, cloid), (profile, cloid)
    uuid = check(ticket("coinbase_adv"))["cloid"]
    assert re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-8[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", uuid)
    salt = check(ticket("polymarket_kalshi"))["cloid"]
    assert salt.isdigit() and 0 < int(salt) < 2 ** 63


# --------------------------------------------------------------------------- fees


def fee(venue, index=0, **overrides):
    return Decimal(check(ticket(venue, index, **overrides))["fee_amount"])


def test_hyperliquid_and_hip3_fees():
    assert fee("hyperliquid") == Decimal("0.4365")                     # 970 x 4.5 bp
    assert fee("hyperliquid", order_type="post_only") == Decimal("0.1455")
    assert fee("hyperliquid", 1) == Decimal("0.0405")                  # 450 x 0.9 bp (growth)
    assert fee("hyperliquid", 1, order_type="post_only") == Decimal("0.0135")  # 0.3 bp
    assert fee("hyperliquid", 1, growth_mode=False) == Decimal("0.405")       # 9 bp standard
    assert fee("hyperliquid", 2) == Decimal("0.021")                   # spot 7 bp
    table = snapshot()["venues"][6]["fee_schedule"]["hip3_perp"]
    assert (table["growth_taker_bp"], table["growth_maker_bp"]) == ("0.9", "0.3")
    assert (table["standard_taker_bp"], table["standard_maker_bp"]) == ("9", "3")


def test_cex_fees_match_venue_profiles():
    from apex.venue_profiles import PROFILES
    for venue, profile in (("bybit_v5", "bybit"), ("okx_v5", "okx"), ("binance_usdm", "binance"),
                           ("deribit", "deribit")):
        perp = M.VENUES[venue]["classes"]["perp"]
        assert Decimal(perp["taker_bp"]) == Decimal(str(PROFILES[profile].taker_bp))
        assert Decimal(perp["maker_bp"]) == Decimal(str(PROFILES[profile].maker_bp))
    assert fee("okx_v5") == Decimal("0.485")                            # 1 contract x 0.01 x 97000 x 5 bp
    with pytest.raises(ValueError):
        check(ticket("okx_v5", contract_multiplier=None))


def test_deribit_option_fee_is_capped_at_12_5pct_of_premium():
    assert fee("deribit") == Decimal("0.0003")                          # 3 bp of underlying binds
    assert fee("deribit", price="0.0020") == Decimal("0.00025")         # 12.5 % of premium binds
    american = check(ticket("deribit", option_style="american"))
    assert american["refusal_code"] == "AMERICAN_OR_UNKNOWN_OPTION_STYLE_REFUSED"
    inverse = check(ticket("deribit", 2))
    assert inverse["notional"] == "100" and inverse["fee_amount"] == "0.035"
    assert inverse["fee_amount_coin"] == "0.000000360825"


def test_kalshi_fee_rounds_up_to_the_cent_and_polymarket_is_bps():
    assert fee("polymarket_kalshi", 1) == Decimal("0.11")               # ceil(0.07 x 7 x 0.33 x 0.67)
    assert fee("polymarket_kalshi", 1, order_type="post_only") == Decimal("0.03")
    assert fee("polymarket_kalshi", 1, price="0.50", quantity="100") == Decimal("1.75")
    assert fee("polymarket_kalshi") == Decimal("0.055")                 # 55 x 10 bp
    assert check(ticket("polymarket_kalshi", price="0.999", tick_size="0.001"))["accepted"]
    with pytest.raises(ValueError):
        check(ticket("polymarket_kalshi", sub_venue="predictit"))


def test_ibkr_and_upbit_fees_need_the_accounts_own_schedule():
    assert fee("ibkr") == Decimal("1.00")                               # per-share minimum binds
    assert fee("ibkr", quantity="1000") == Decimal("5")
    assert fee("ibkr", quantity="1", price="50.00") == Decimal("0.5")   # 1 % of trade value caps it
    assert fee("ibkr", 1) == Decimal("2.25")
    assert fee("upbit") == Decimal("70")
    for venue, field in (("ibkr", "commission_per_share"), ("upbit", "schedule_fee_bp")):
        t = ticket(venue)
        del t[field]
        with pytest.raises(ValueError):
            check(t)
    assert check(ticket("upbit", schedule_fee_bp="250"))["refusal_code"] == "SCHEDULE_FEE_ABOVE_SANITY_CAP"


def test_flash_lender_table_matches_the_flash_loan_engine():
    from apex.atomic_flash_loan_engine import LENDERS
    for name, row_ in M.FLASH_LENDERS.items():
        engine = LENDERS[name]
        assert (None if row_["fee_bp"] is None else int(row_["fee_bp"])) == engine["fee_bps"], name
        assert tuple(c.upper() for c in row_["chains"]) == tuple(engine["chains"]), name


def test_atomic_routes():
    assert fee("evm_flash_mev", flash_lender="AAVE_V3") == Decimal("17.5")
    assert fee("hyperevm_atomic") == Decimal("1.2")
    assert fee("solana_jito_kamino") == Decimal("0.75")
    ok = check(ticket("evm_flash_mev"))
    assert ok["accepted"] and ok["atomic_net_profit"] == "24.5" and ok["margin_required"] == "0"
    loss = check(ticket("evm_flash_mev", expected_gross_profit="0.5"))
    assert loss["refusal_code"] == "ATOMIC_ROUTE_NOT_PROFITABLE" and loss["atomic_net_profit"] == "0"
    assert check(ticket("hyperevm_atomic", uses_corewriter=True))["refusal_code"] == "COREWRITER_ASYNC_NOT_ATOMIC"
    for bad in ("0", "1.01"):
        result = check(ticket("solana_jito_kamino", observed_flash_fee_bps=bad))
        assert result["refusal_code"] == "KAMINO_FLASH_FEE_OUTSIDE_VERIFIED_BOUNDS"
    with pytest.raises(ValueError):
        check(ticket("evm_flash_mev", flash_lender="HYPERLEND"))
    with pytest.raises(ValueError):
        check(ticket("evm_flash_mev", chain="optimism", flash_lender="MORPHO_BLUE"))
    assert fee("defi_yield_rails", protocol="PENDLE_PT", schedule_fee_bp="3") == Decimal("3")


# --------------------------------------------------------------------------- signing


def test_binance_signature_matches_the_venues_published_example():
    assert M.sign_binance(M._BINANCE_DOC_SECRET, M._BINANCE_DOC_PARAMS) == \
        "c8db56825ae71d6d79447849e617115f4a920fa2acdcab2b053c4b2838bd6b71"


def test_signing_preimages_rebuilt_by_hand():
    secret = b"apex-dry-run-secret-not-a-credential"
    hexmac = lambda m: hmac.new(secret, m.encode(), hashlib.sha256).hexdigest()
    b64u = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    values = M._signing_values()
    assert values["BYBIT_V5"] == hexmac("1796011000000apex-dry-run-key5000category=linear&symbol=BTCUSDT")
    assert values["OKX_V5"] == base64.b64encode(hmac.new(
        secret, b"2026-11-30T00:00:00.000ZGET/api/v5/account/balance?ccy=USDT", hashlib.sha256).digest()).decode()
    assert values["DERIBIT"] == hexmac(
        "1796011000000\napexdryrunnonce1\nGET\n/api/v2/private/get_account_summary?currency=BTC\n\n")
    query_hash = hashlib.sha512(b"market=KRW-BTC").hexdigest()
    signing_input = b64u(b'{"alg":"HS256","typ":"JWT"}') + "." + b64u((
        '{"access_key":"apex-dry-run-key","nonce":"00000000-0000-4000-8000-000000000000",'
        f'"query_hash":"{query_hash}","query_hash_alg":"SHA512"}}').encode())
    assert values["UPBIT_JWT"] == b64u(hmac.new(secret, signing_input.encode(), hashlib.sha256).digest())
    assert values["POLYMARKET_L2"] == base64.urlsafe_b64encode(
        hmac.new(secret, b"1796011000GET/data/orders", hashlib.sha256).digest()).decode()
    assert values["KALSHI_RSA_PSS"] == hashlib.sha256(b"1796011000000GET/trade-api/v2/portfolio/balance").hexdigest()
    assert M.kalshi_signing_message(1, "get", "/a/b?x=1") == "1GET/a/b"
    assert all(M._signing_kats().values())
    for scheme, pinned in M._PINNED.items():
        assert values[scheme] == pinned, scheme


# --------------------------------------------------------------------------- public probes


def test_probes_all_pass_with_documented_replies_and_only_allowlisted_urls():
    calls = []
    snap = probed(http=http_for(calls=calls))
    s = snap["summary"]
    assert (s["public_api_probes_passed"], s["public_api_probes_total"]) == (13, 13)
    assert (s["public_api_endpoints_passed"], s["public_api_endpoints_total"]) == (16, 16)
    assert {url for _, url, _, _ in calls} == set(URL_TO_ENDPOINT)
    assert all(M._probe_url_allowed(url) for _, url, _, _ in calls)
    assert row(snap, "ibkr")["public_api_probe"] == "GATEWAY_NOT_RUNNING"
    assert snap["probe"]["http_mirrors_or_alternate_hosts"] is False and M.verify_snapshot(snap)
    assert snap["probe"]["rpc_probe_source"] == "WAVE_38A_HARNESS_PRIMARY_THEN_ONE_FIXED_PUBLIC_FALLBACK"
    gateway = probed(local=lambda port, timeout: port == 4002)
    assert row(gateway, "ibkr")["public_api_probe"] == "GATEWAY_LISTENING"


def test_network_failures_are_reported_and_do_not_count_against_engineering():
    failures = {
        "bybit_linear_ticker": HTTPError("u", 403, "Forbidden", {}, BytesIO(b"")),
        "okx_swap_ticker": URLError(ssl.SSLCertVerificationError("filtered")),
        "upbit_krw_btc_ticker": socket.timeout("slow"),
        "kalshi_markets": b"<html>blocked</html>",
        "binance_spot_ticker": URLError(ConnectionRefusedError()),
    }
    snap = probed(http=http_for(failures), rpc=rpc_for({"solana": ConnectionError("down")}))
    assert snap["probe"]["http_endpoints"]["bybit_linear_ticker"] == "HTTP_403"
    assert snap["probe"]["http_endpoints"]["okx_swap_ticker"] == "TLS_ERROR"
    assert snap["probe"]["http_endpoints"]["upbit_krw_btc_ticker"] == "TIMEOUT"
    assert snap["probe"]["http_endpoints"]["kalshi_markets"] == "NON_JSON_RESPONSE"
    assert snap["probe"]["http_endpoints"]["binance_spot_ticker"] == "UNAVAILABLE"
    assert row(snap, "polymarket_kalshi")["public_api_probe"] == "PARTIAL"
    assert row(snap, "solana_jito_kamino")["public_api_probe"] == "UNAVAILABLE"
    assert snap["summary"]["public_api_probes_passed"] == 7
    assert snap["summary"]["avg_engineering_readiness_pct"] == "100.00"
    assert snap["summary"]["only_real_account_connection_remaining"] is True


def test_a_reply_the_parser_rejects_counts_against_engineering():
    snap = probed(http=http_for({"okx_swap_ticker": M._FIXTURES["okx_swap_ticker"][1]}),
                  rpc=rpc_for({"sui": {"epoch": "1", "protocolVersion": "1", "chainIdentifier": "deadbeef"}}))
    assert row(snap, "okx_v5")["public_api_probe"] == "INVALID_RESPONSE"
    assert row(snap, "okx_v5")["engineering_checks"]["public_probe_contract_verified"] is False
    assert row(snap, "sui_atomic_ptb")["engineering_readiness_pct"] == "83.33"
    assert snap["summary"]["only_real_account_connection_remaining"] is False


def test_https_fetch_refuses_unlisted_urls_and_sends_the_preflight_user_agent(monkeypatch):
    for url in ("https://evil.example.com/v5/market/tickers", "http://api.bybit.com/v5/market/tickers?category=linear&symbol=BTCUSDT",
                "https://api.bybit.com:8443/v5/market/tickers?category=linear&symbol=BTCUSDT",
                "https://user@api.bybit.com/v5/market/tickers?category=linear&symbol=BTCUSDT"):
        with pytest.raises(M._ProbeError):
            M.https_fetch("GET", url, None, 1.0)
    seen = {}

    class Opener:
        def open(self, request, timeout):
            seen.update(ua=request.get_header("User-agent"), method=request.get_method(), timeout=timeout,
                        data=request.data)
            return BytesIO(b'{"BTC":"1"}')

    handlers = []
    monkeypatch.setattr(M, "build_opener", lambda *h: handlers.extend(h) or Opener())
    url = M.HTTP_PROBES["hyperliquid_all_mids"][2]
    assert M.https_fetch("POST", url, {"type": "allMids"}, 2.0) == b'{"BTC":"1"}'
    assert seen == {"ua": "apex-preflight/1.0", "method": "POST", "timeout": 2.0, "data": b'{"type":"allMids"}'}
    assert any(isinstance(h, M.ProxyHandler) and h.proxies == {} for h in handlers)
    assert any(isinstance(h, M._NoRedirect) for h in handlers)
    assert M._NoRedirect().redirect_request(None, None, 302, "", {}, "https://elsewhere.example") is None


def test_probe_rejects_oversized_and_non_finite_replies():
    huge = b'{"BTC":"1","pad":"' + b"x" * (M._PROBE_BYTES_LIMIT + 1) + b'"}'
    assert M._probe_http_endpoint("hyperliquid_all_mids", http_for({"hyperliquid_all_mids": huge})) == "RESPONSE_TOO_LARGE"
    assert M._probe_http_endpoint("hyperliquid_all_mids", http_for({"hyperliquid_all_mids": b'{"BTC":NaN}'})) \
        == "NON_JSON_RESPONSE"
    assert M._probe_http_endpoint("hyperliquid_all_mids", http_for({"hyperliquid_all_mids": b'{"BTC":"0"}'})) \
        == "INVALID_RESPONSE"


# --------------------------------------------------------------------------- viewer safety, write, CLI


def test_snapshot_holds_no_url_path_or_address():
    text = json.dumps(probed())
    assert "://" not in text and not re.search(r"0x[0-9a-fA-F]{40}", text)
    assert not M.is_viewer_safe({"x": "https://api.bybit.com"})
    assert not M.is_viewer_safe({"x": "0x" + "ab" * 20})
    assert not M.is_viewer_safe({"x": "C:\\Users\\someone"})
    assert not M.is_viewer_safe({"x": 1.5})


def test_write_snapshot_is_atomic_and_refuses_unverified_input(tmp_path):
    snap = snapshot()
    path = M.write_snapshot(tmp_path, snap)
    assert path == tmp_path.resolve() / "state/multi_venue_golive_connector.json"
    assert M.verify_snapshot(json.loads(path.read_text(encoding="utf-8")))
    bad = dict(snap, live_order_capable=True)
    with pytest.raises(ValueError):
        M.write_snapshot(tmp_path, bad)


def test_cli_prints_a_verified_snapshot_offline():
    keep = ("PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "HOME",
            "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PYTHONMALLOC", "PYTHONPATH")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    done = subprocess.run([sys.executable, "-X", "specialize=0", str(CLI), "--json"], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    snap = json.loads(done.stdout)
    assert M.verify_snapshot(snap) and snap["summary"]["venues_account_connected"] == 0
    assert snap["summary"]["public_api_probes_requested"] is False

"""Wave 60 PR-A4: Stage 1-7 signal envelope bridge (apex/signal_envelope_bridge.py). Pure, offline, Decimal only.

The bridge never imports apex.live; this test file does, to pin every mirrored constant to its live source and to run assembled
batches through the real TopProfitLiveDispatcher (build_executable_batch only: it builds intents and sends nothing).
"""
from __future__ import annotations

import ast
import copy
import socket
from decimal import Decimal
from pathlib import Path

import pytest

from apex import signal_envelope_bridge as B
from apex.fund import benchmark_certifier as BC
from apex.live import defi_yield_clmm_exec as DEFI
from apex.live import flashloan_mev_coordinator as MEV
from apex.live import hl_universal_router as HLR
from apex.live import top_profit_live_dispatcher as D
from tests.test_live_reachability import compute_live_reachable

ROOT = Path(__file__).resolve().parents[1]
MODULE = "apex/signal_envelope_bridge.py"
NOW = 1_796_200_000_000                     # 2026-12-02T08:26:40Z
Q = NOW - 100                               # quote receive clock used by every opening


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("network access attempted in an offline test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


# ===================================================================================================== certificates
def cert(sid, **over):
    """A sealed benchmark certificate in CertificationReport.to_dict() shape (the seal is the certifier's own fingerprint)."""
    payload = {
        "schema_version": BC.CERTIFICATION_SCHEMA_VERSION, "strategy_id": sid, "display_name": sid,
        "archetype": "multi_sleeve", "execution_mode": "PAPER_SHADOW_ONLY", "certified_at_utc": "2026-11-30T00:00:00Z",
        "verdict": "CERTIFIED_PILOT", "grade": "A-", "composite_score": 80.5, "psr": 0.991, "dsr": 0.953, "pbo": 0.12,
        "hard_fail_reasons": [], "conditional_cap_reasons": [], "warnings": [],
        "pillar_scores": [
            {"pillar_id": "causal_integrity", "hard_fail": False,
             "metrics": {"lookahead_shuffle_passed": True, "future_perturbation_passed": True}},
            {"pillar_id": "dsr_pbo_discipline", "hard_fail": False, "metrics": {"purged_cv_embargo_verified": True}},
        ],
    }
    payload.update(over)
    payload.pop("certificate_sha256", None)
    payload["certificate_sha256"] = BC.compute_certificate_fingerprint(payload)
    return payload


# ===================================================================================================== candidates
GATES = {"safety_gates_passed": 8, "safety_gates_blocked": 0, "onchain_atomic_revert_check": True, "frontruns_user_tx": False,
         "pushes_oracle_source_price": False}


def s1(**over):
    c = {"bot": "mev_bot_v3", "chain": "hyperevm", "channel": "private_relay", **GATES,
         "legs": [{"leg": "arb", "symbol": "WHYPE/USDC", "side": "BUY", "notional_usd": "20"}],
         "gross_profit_usd": "6", "gas_usd": "1", "flash_fee_usd": "0", "builder_tip_usd": "1", "flash_lender": "morpho_blue",
         "quote_recv_ms": Q}
    c.update(over)
    return c


def s2(sleeve="stack_core", **over):
    legs = {
        "stack_core": [{"leg": "btc", "symbol": "BTC", "side": "BUY", "notional_usd": "20", "entry_price": "100000",
                        "stop_price": "95000", "limit_price": "100050"}],
        "hip3_xyz": [{"leg": "nvda", "symbol": "xyz:NVDA", "side": "BUY", "notional_usd": "20", "entry_price": "180",
                      "stop_price": "170"}],
        "carry_sameday": [{"leg": "eth", "symbol": "ETH", "side": "BUY", "notional_usd": "20", "entry_price": "3000",
                           "stop_price": "2900", "limit_price": "2999", "post_only": True}],
        "fade_forward": [{"leg": "spx", "symbol": "xyz:SPX", "side": "SELL", "notional_usd": "20", "entry_price": "6000",
                          "stop_price": "6100"}],
    }[sleeve]
    c = {"sleeve": sleeve, "legs": legs, "expected_net_edge_bps": "15", "quote_recv_ms": Q}
    if sleeve == "carry_sameday":
        c["max_hold_s"] = 86_400
    if sleeve == "fade_forward":
        c["book_capital_usd"] = "1000"
    c.update(over)
    return c


def s3(book="funding_dispersion", **over):
    legs = {
        "funding_dispersion": [
            {"leg": "hl", "venue": "hyperliquid", "symbol": "SOL", "side": "SELL", "notional_usd": "20", "entry_price": "200",
             "stop_price": "210"},
            {"leg": "cex", "venue": "bybit", "symbol": "SOLUSDT", "side": "BUY", "notional_usd": "20", "entry_price": "200",
             "stop_price": "190"}],
        "basis_arb": [
            {"leg": "spot", "venue": "binance", "symbol": "AVAXUSDT", "side": "BUY", "market_type": "SPOT", "notional_usd": "20",
             "entry_price": "40", "stop_price": "38"},
            {"leg": "perp", "venue": "hyperliquid", "symbol": "AVAX", "side": "SELL", "notional_usd": "20", "entry_price": "40",
             "stop_price": "42"}],
        "sor_hedge": [{"leg": "hedge", "venue": "okx", "symbol": "BTC-USDT-SWAP", "side": "SELL", "notional_usd": "20",
                       "entry_price": "100000", "stop_price": "105000"}],
    }[book]
    c = {"book": book, "legs": legs, "expected_net_edge_bps": "9", "quote_recv_ms": Q}
    c.update(over)
    return c


def s4(ea="SessionROC", **over):
    c = {"ea": ea, "symbol": "XAUUSD", "side": "BUY", "notional_usd": "20", "entry_price": "2650", "stop_loss": "2600",
         "take_profit": "2750", "expected_net_edge_bps": "11", "quote_recv_ms": Q}
    c.update(over)
    return c


def s5(structure="VRP_STRADDLE", **over):
    if structure == "TAIL_HEDGE":
        legs = [{"leg": "tp", "instrument": "BTC-26MAR27-70000-P", "side": "BUY", "contracts": "1", "notional_usd": "10",
                 "premium_usd": "10", "underlying_price_usd": "95000"}]
        c = {"structure": structure, "legs": legs, "realized_funding_usd": "100", "quote_recv_ms": Q}
    else:
        legs = [
            {"leg": "wp", "instrument": "BTC-26MAR27-80000-P", "side": "BUY", "contracts": "1", "notional_usd": "20"},
            {"leg": "sp", "instrument": "BTC-26MAR27-90000-P", "side": "SELL", "contracts": "1", "notional_usd": "20",
             "wing_leg": "wp"},
            {"leg": "sc", "instrument": "BTC-26MAR27-90000-C", "side": "SELL", "contracts": "1", "notional_usd": "20",
             "wing_leg": "wc"},
            {"leg": "wc", "instrument": "BTC-26MAR27-100000-C", "side": "BUY", "contracts": "1", "notional_usd": "20"}]
        c = {"structure": structure, "legs": legs, "expected_net_edge_bps": "20", "quote_recv_ms": Q}
    c.update(over)
    return c


def s6(structure="DUTCH_BOOK", **over):
    if structure == "DUTCH_BOOK":
        legs = [{"leg": "yes", "venue": "polymarket", "market": "fed-cut-dec", "outcome": "YES", "side": "BUY", "limit_price": "0.45",
                 "shares": "40", "fee_usd": "0"},
                {"leg": "no", "venue": "polymarket", "market": "fed-cut-dec", "outcome": "NO", "side": "BUY", "limit_price": "0.50",
                 "shares": "40", "fee_usd": "0"}]
        c = {"structure": structure, "legs": legs, "fee_buffer": "0.01"}
    else:
        legs = [{"leg": "wx", "venue": "kalshi", "market": "nyc-high-50f", "outcome": "YES", "side": "BUY", "limit_price": "0.30",
                 "shares": "50", "fee_usd": "0.10", "model_prob": "0.40"}]
        c = {"structure": structure, "legs": legs}
    c.update(brier_ece_calibrated=True, quote_recv_ms=Q)
    c.update(over)
    return c


def s7(strategy="YIELD", **over):
    if strategy == "CLMM_REBALANCE":
        c = {"strategy": strategy, "protocol": "hyperswap_v3", "chain": "hyperevm", "debt_free": True, "hedge_verified": True,
             "residual_delta_frac": "0.01", "range_lower": "20", "range_upper": "30", "pool_price": "25",
             "legs": [{"leg": "lp", "symbol": "HYPE/USDC.R1", "side": "BUY", "notional_usd": "20"}]}
    elif strategy == "HF_DELEVERAGE":
        c = {"strategy": strategy, "protocol": "aave_v3", "chain": "ethereum",
             "legs": [{"leg": "repay", "symbol": "WETH", "side": "SELL", "notional_usd": "50"}]}
        c.update(over)
        return c
    else:
        c = {"strategy": strategy, "protocol": "aave_v3" if strategy == "YIELD" else "morpho_blue", "chain": "ethereum",
             "debt_free": True, "legs": [{"leg": "supply", "symbol": f"USDC.{strategy}", "side": "BUY", "notional_usd": "20"}]}
    c.update(expected_net_edge_bps="6", quote_recv_ms=Q)
    c.update(over)
    return c


def certified(stage, cand, source, strategy_id=None):
    """Build with a certificate naming the stage's source strategy (or the dispatcher strategy id)."""
    return B.STAGE_BUILDERS[stage](cand, as_of_ms=NOW, certificate=cert(strategy_id or source))


def all_valid_openings():
    return [
        certified(1, s1(), "mev_bot_v3"),
        certified(2, s2("stack_core"), "stack_core"),
        certified(2, s2("hip3_xyz"), "hip3_xyz"),
        certified(2, s2("carry_sameday"), "carry_sameday"),
        certified(2, s2("fade_forward"), "fade_forward"),
        certified(3, s3("funding_dispersion"), "funding_dispersion"),
        certified(3, s3("basis_arb"), "basis_arb"),
        certified(3, s3("sor_hedge"), "sor_hedge"),
        certified(4, s4("SessionROC"), "SessionROC"),
        certified(4, s4("TripleSwap", symbol="EURUSD", side="SELL", entry_price="1.0850", stop_loss="1.0950",
                        take_profit="1.0700"), "TripleSwap"),
        certified(5, s5("VRP_STRADDLE"), "VRP_STRADDLE"),
        certified(5, s5("TAIL_HEDGE"), "TAIL_HEDGE"),
        certified(6, s6("DUTCH_BOOK"), "DUTCH_BOOK"),
        certified(6, s6("WEATHER_EDGE"), "WEATHER_EDGE"),
        certified(7, s7("YIELD"), "YIELD"),
        certified(7, s7("ERC4626", vault_standard="ERC4626"), "ERC4626"),
        certified(7, s7("CLMM_REBALANCE"), "CLMM_REBALANCE"),
    ]


def refused(code, stage, cand, **kw):
    with pytest.raises(B.EnvelopeRefusal) as exc:
        B.STAGE_BUILDERS[stage](cand, as_of_ms=NOW, **kw)
    assert exc.value.code == code, exc.value


# ===================================================================================================== boundaries
def test_module_flags_and_no_live_import():
    assert B.PAPER_SHADOW_ONLY is True and B.LIVE_ORDER_CAPABLE is False and B.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    tree = ast.parse((ROOT / MODULE).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
    assert not any(m == "apex.live" or m.startswith("apex.live.") for m in imported), imported
    assert not {"socket", "requests", "urllib.request", "subprocess", "os"} & imported
    assert MODULE not in compute_live_reachable(ROOT)


def test_no_float_literals_in_module():
    tree = ast.parse((ROOT / MODULE).read_text(encoding="utf-8"))
    floats = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, float)]
    assert floats == []


# ===================================================================================================== mirrors pinned to live sources
def test_mirrors_match_dispatcher_and_rail_modules():
    assert (B.RAIL_HL, B.RAIL_MEV, B.RAIL_CEX, B.RAIL_MT5, B.RAIL_DERIBIT, B.RAIL_PRED, B.RAIL_DEFI) == (
        D.RAIL_HL, D.RAIL_MEV, D.RAIL_CEX, D.RAIL_MT5, D.RAIL_DERIBIT, D.RAIL_PRED, D.RAIL_DEFI)
    assert dict(B.RAIL_VENUES) == dict(D.RAIL_VENUES)
    assert {k: frozenset(v) for k, v in B.CHAIN_CHANNELS.items()} == {k: frozenset(v) for k, v in MEV.CHAIN_CHANNELS.items()}
    assert {k: frozenset(v) for k, v in B.BOT_CHAINS.items()} == {k: frozenset(v) for k, v in MEV.BOT_CHAINS.items()}
    assert B.FLASHLOAN_VECTORS == MEV.FLASHLOAN_VECTORS and B.REQUIRED_SAFETY_GATES == MEV.REQUIRED_SAFETY_GATES
    assert B.CHANNEL_PUBLIC_MEMPOOL == MEV.CHANNEL_PUBLIC_MEMPOOL
    assert B.HIP3_DEXES == HLR.HIP3_DEXES and B.PRICE_BAND == HLR.PRICE_BAND and B.STOP_MAX_DIST == HLR.STOP_MAX_DIST
    assert B.MAX_QUOTE_AGE_MS == HLR.MAX_QUOTE_AGE_MS and B.MAX_CLOCK_SKEW_MS == HLR.MAX_CLOCK_SKEW_MS
    assert B.ALLOWED_PROTOCOLS == DEFI.ALLOWED_PROTOCOLS and B.CLMM_PROTOCOLS == DEFI.CLMM_PROTOCOLS
    assert B.MIN_POST_HF == DEFI.MIN_POST_HF and B.MAX_RESIDUAL_DELTA_FRAC == DEFI.MAX_RESIDUAL_DELTA_FRAC
    assert B.PERMANENTLY_RETIRED_LOSERS == D.PERMANENTLY_RETIRED_LOSERS
    assert B.FORBIDDEN_TACTIC_TAGS == D.FORBIDDEN_TACTIC_TAGS and B.KAMINO_IDENTIFIERS == D.KAMINO_IDENTIFIERS
    assert B.BLEEDER_BLOCK_USD == D.BLEEDER_BLOCK_USD and dict(B.STICKY_BLEEDER_SEED) == dict(D.STICKY_BLEEDER_SEED)
    assert B.MARKET_TYPES == D.MARKET_TYPES and B.MAX_LEGS == D.MAX_LEGS and B.MAX_EDGE_BPS == D.MAX_EDGE_BPS
    for name in ("WEEKEND_FADE_STEP1_CAP_FRAC", "TAIL_HEDGE_MAX_FUNDING_FRAC", "CARRY_MAX_HOLD_S", "PRED_MIN_PRICE",
                 "PRED_MAX_PRICE", "PRED_PRICE_MAX_DP", "PRED_SHARES_MAX_DP", "MAX_LEG_NOTIONAL_USD", "MAX_GROSS_PROFIT_USD",
                 "DEFAULT_MAX_SLIPPAGE_BPS", "NETWORK_MAINNET"):
        assert getattr(B, name) == getattr(D, name), name
    assert B.DISPATCHER_SCHEMA == D.SCHEMA


def test_target_catalog_rows_match_dispatcher_catalog():
    for key, (priority, family, linked, rails, kind) in B.TARGET_CATALOG.items():
        e = D.CATALOG[key]
        assert (e.priority, e.family, e.linked_families, e.rails, e.kind) == (priority, family, linked, rails, kind), key
    routed = set(B.STAGE1_BOT_ROUTES.values()) | set(B.STAGE2_SLEEVES.values()) | set(B.STAGE3_BOOKS.values()) | set(
        B.STAGE5_STRUCTURES.values()) | set(B.STAGE7_STRATEGIES.values()) | {
        "GOLD_PAXG_TREND_CARRY", "strategies.mt5_macro_fx_commodities_engine", "POLYMARKET_DUTCH_BOOK"}
    assert routed <= set(B.TARGET_CATALOG)


def test_retired_rule_matches_dispatcher_and_catches_goldsar():
    for name in list(D.PERMANENTLY_RETIRED_LOSERS) + ["apex.strategies.spot_perp_basis", "Throne", "strategies.hl_mm.paper"]:
        assert B.is_retired_loser(name) == D.is_retired_loser(name) is True, name
    for key in B.TARGET_CATALOG:
        assert not B.is_retired_loser(key) and not D.is_retired_loser(key), key
    assert B.is_retired_loser("GoldSAR") and not D.is_retired_loser("GoldSAR")      # the bridge is stricter on EA names
    for src in ("SessionROC", "TripleSwap", "stack_core", "carry_sameday", "fade_forward", "funding_dispersion", "basis_arb"):
        assert not B.is_retired_loser(src), src


# ===================================================================================================== valid builders
def test_every_stage_builds_a_certified_mainnet_envelope():
    envs = all_valid_openings()
    assert {e["stage"] for e in envs} == set(range(1, 8))
    for e in envs:
        assert e["schema"] == B.ENVELOPE_SCHEMA and e["network"] == e["market_tier"] == "MAINNET" and e["testnet"] is False
        assert e["proof_gate_passed"] is True and len(e["proof_certificate_sha256"]) == 64
        assert e["proof_receipt"]["walk_forward_verified"] is True
        assert e["envelope_sha256"] == B.envelope_digest(e) and e["signal_id"].startswith(f"s{e['stage']}-")
        assert e["paper_shadow_only"] is True and e["live_order_capable"] is False
        for lg in e["legs"]:
            assert isinstance(lg["notional_usd"], str) and Decimal(lg["notional_usd"]) > 0
            assert lg["rail_id"] in B.TARGET_CATALOG[e["strategy_id"]][3]
            if lg["rail_id"] in (B.RAIL_HL, B.RAIL_CEX, B.RAIL_MT5):
                assert "stop_price" in lg


def test_envelopes_are_deterministic_and_content_addressed():
    a = certified(2, s2(), "stack_core")
    b = certified(2, s2(), "stack_core")
    assert a == b
    c = certified(2, s2(expected_net_edge_bps="16"), "stack_core")
    assert c["signal_id"] != a["signal_id"] and c["envelope_sha256"] != a["envelope_sha256"]


def test_stage1_v3_felix_atom_route_as_hyperevm_mev_bot():
    for bot in ("mev_bot", "mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom"):
        e = certified(1, s1(bot=bot), bot)
        assert e["strategy_id"] == "mev_bot" and e["source_bot"] == bot and e["channel"] == "private_relay"
    e = certified(1, s1(), "mev_bot_v3")
    assert e["net_profit_usd"] == "4" and e["expected_net_edge_bps"] == "2000.0000"    # 4 / 20 x 1e4


def test_stage1_solana_jito_and_sui():
    e = certified(1, s1(bot="meme_jito_bot", chain="solana", channel="jito_bundle", flash_lender=None,
                        legs=[{"symbol": "BONK/SOL", "side": "BUY", "notional_usd": "15"}]), "meme_jito_bot")
    assert e["chain"] == "solana" and e["legs"][0]["venue"] == "solana"
    e = certified(1, s1(bot="sui_mev_bot", chain="sui", channel="atomic_ptb", flash_lender=None,
                        legs=[{"symbol": "SUI/USDC", "side": "BUY", "notional_usd": "15"}]), "sui_mev_bot")
    assert e["strategy_id"] == "sui_mev_bot"


def test_stage6_edges_are_exact_and_fee_adjusted():
    d = certified(6, s6("DUTCH_BOOK"), "DUTCH_BOOK")
    assert d["expected_net_edge_bps"] == "526.3158"            # (40 - 38) / 38 x 1e4
    assert [lg["notional_usd"] for lg in d["legs"]] == ["18.00", "20.00"]
    w = certified(6, s6("WEATHER_EDGE"), "WEATHER_EDGE")
    assert w["expected_net_edge_bps"] == "3245.0331"           # (0.40 x 50 - 15.10) / 15.10 x 1e4


def test_stage5_orders_wings_before_shorts():
    e = certified(5, s5(), "VRP_STRADDLE")
    sides = [lg["side"] for lg in e["legs"]]
    assert sides == ["BUY", "BUY", "SELL", "SELL"]
    assert {lg["leg"]: lg.get("wing_leg") for lg in e["legs"] if lg["side"] == "SELL"} == {"sp": "wp", "sc": "wc"}


# ===================================================================================================== adversarial builders
@pytest.mark.parametrize("cand", [
    s1(route=["jupiter", "drift_v2"]),
    s1(legs=[{"symbol": "DRIFT/USDC", "side": "BUY", "notional_usd": "20"}]),
    s1(flash_lender="drift_protocol"),
    s1(tactic_tags=["Drift-perp-liquidation"]),
])
def test_stage1_drift_is_permanently_refused(cand):
    refused("DRIFT_HARD_BLOCK", 1, cand, certificate=cert("mev_bot_v3"))
    refused("DRIFT_HARD_BLOCK", 1, dict(cand, action="FLATTEN"))


def test_drift_refused_on_every_stage():
    refused("DRIFT_HARD_BLOCK", 2, s2(venue_route="drift"))
    refused("DRIFT_HARD_BLOCK", 3, s3(note="hedge on DRIFT"))
    refused("DRIFT_HARD_BLOCK", 7, s7(protocol="drift_vaults"))


@pytest.mark.parametrize("over, code", [
    ({"channel": "public_mempool"}, "PUBLIC_MEMPOOL_REFUSED"),
    ({"channel": "jito_bundle"}, "PRIVATE_CHANNEL_REQUIRED"),
    ({"safety_gates_passed": 7}, "SAFETY_GATES_INCOMPLETE"),
    ({"safety_gates_blocked": 1}, "SAFETY_GATES_INCOMPLETE"),
    ({"onchain_atomic_revert_check": False}, "ATOMIC_REVERT_CHECK_REQUIRED"),
    ({"frontruns_user_tx": True}, "HARD_LINE_1_REFUSED"),
    ({"gross_profit_usd": "2"}, "NON_POSITIVE_NET_PROFIT"),
    ({"chain": "solana"}, "CHAIN_NOT_ALLOWED"),
    ({"bot": "pga_gas_optimizer"}, "ADVISORY_ONLY_BOT"),
    ({"bot": "mystery_bot"}, "UNKNOWN_STAGE1_BOT"),
    ({"flash_lender": "kamino"}, "KAMINO_ZERO_BP_UNVERIFIED"),
    ({"tactic_tags": ["sandwich attack"]}, "FORBIDDEN_TACTIC_REFUSED"),
])
def test_stage1_gates(over, code):
    refused(code, 1, s1(**over))


def test_stage3_customer_order_isolation():
    refused("CUSTOMER_ORDER_ISOLATION_BLOCK", 3, s3(customer_order_id="abc"))
    refused("CUSTOMER_ORDER_ISOLATION_BLOCK", 3, s3(end_user="u1"))
    bad = s3("sor_hedge")
    bad["legs"][0]["intafaced_order_id"] = "x1"
    refused("CUSTOMER_ORDER_ISOLATION_BLOCK", 3, bad)
    bad = s3("sor_hedge")
    bad["legs"][0]["user_id"] = 7
    refused("CUSTOMER_ORDER_ISOLATION_BLOCK", 3, bad)
    refused("CUSTOMER_ORDER_ISOLATION_BLOCK", 3, s3("sor_hedge", action="REDUCE", source_venue="intafaced"))
    e = certified(3, s3("sor_hedge"), "sor_hedge")
    assert e["intafaced_plane"] == "ISOLATED_NO_CUSTOMER_FIELDS"


def test_stage3_pair_shapes_and_coinbase():
    bad = s3()
    bad["legs"][1]["notional_usd"] = "21"
    refused("DELTA_NOT_BALANCED", 3, bad)
    bad = s3()
    bad["legs"][1]["symbol"] = "ETHUSDT"
    refused("PAIR_BASE_MISMATCH", 3, bad)
    bad = s3("basis_arb")
    bad["legs"][0]["market_type"] = "PERP"
    refused("PAIR_SHAPE_INVALID", 3, bad)
    bad = s3("sor_hedge")
    bad["legs"][0]["venue"] = "coinbase"
    refused("VENUE_NOT_DISPATCHABLE", 3, bad)
    bad = s3("sor_hedge")
    del bad["legs"][0]["stop_price"]
    refused("PROTECTIVE_STOP_REQUIRED", 3, bad)


@pytest.mark.parametrize("over, code", [
    ({"stop_loss": None}, "MT5_PROTECTIVE_SL_REQUIRED"),
    ({"stop_loss": "2700"}, "MT5_SL_TP_INVERTED"),
    ({"take_profit": "2600"}, "MT5_SL_TP_INVERTED"),
    ({"take_profit": None}, "MT5_TAKE_PROFIT_REQUIRED"),
    ({"side": "SELL"}, "MT5_SL_TP_INVERTED"),
    ({"stop_loss": "1000"}, "PROTECTIVE_STOP_TOO_FAR"),
    ({"symbol": "BTCUSD"}, "MT5_SYMBOL_NOT_ALLOWED"),
    ({"ea": "GoldSAR", "symbol": "EURUSD"}, "MT5_SYMBOL_NOT_ALLOWED"),
    ({"ea": "Martingale"}, "UNKNOWN_STAGE4_EA"),
])
def test_stage4_mt5_server_side_sl_tp(over, code):
    cand = s4(**over)
    for k in [k for k, v in over.items() if v is None]:
        del cand[k]
    refused(code, 4, cand)


def test_stage4_sell_ordering_valid():
    e = certified(4, s4("TripleSwap", symbol="EURUSD", side="SELL", entry_price="1.0850", stop_loss="1.0950",
                        take_profit="1.0700"), "TripleSwap")
    lg = e["legs"][0]
    assert Decimal(lg["take_profit"]) < Decimal(lg["entry_price"]) < Decimal(lg["stop_price"])
    assert e["strategy_id"] == "strategies.mt5_macro_fx_commodities_engine" and lg["venue"] == "icmarkets"


def test_stage5_naked_short_refused():
    bad = s5()
    del bad["legs"][1]["wing_leg"]
    refused("NAKED_SHORT_REFUSED", 5, bad)
    bad = s5()
    bad["legs"][0]["instrument"] = "BTC-26MAR27-95000-P"       # wing nearer the money than the short: not protection
    refused("NAKED_SHORT_REFUSED", 5, bad)
    bad = s5()
    bad["legs"][0]["instrument"] = "BTC-25JUN27-80000-P"       # wing of another expiry
    refused("NAKED_SHORT_REFUSED", 5, bad)
    bad = s5()
    bad["legs"][1]["contracts"] = "2"                          # short bigger than its wing
    refused("NAKED_SHORT_REFUSED", 5, bad)
    bad = s5("SKEW", legs=[{"leg": "s", "instrument": "ETH-26MAR27-3000-P", "side": "SELL", "contracts": "1",
                            "notional_usd": "20"}])
    refused("NAKED_SHORT_REFUSED", 5, bad)
    bad = s5()
    bad["legs"][2]["contracts"] = "2"
    bad["legs"][3]["contracts"] = "2"
    refused("STRADDLE_STRUCTURE_REQUIRED", 5, bad)
    refused("OPTION_EXPIRED", 5, s5(legs=[{"leg": "x", "instrument": "BTC-27NOV26-80000-P", "side": "BUY", "contracts": "1",
                                           "notional_usd": "5"}], structure="SKEW"))


def test_stage5_tail_hedge_rules():
    bad = s5("TAIL_HEDGE")
    bad["legs"][0]["instrument"] = "BTC-26MAR27-99000-P"
    refused("TAIL_PUT_NOT_OTM", 5, bad)
    refused("TAIL_HEDGE_BUDGET_EXCEEDED", 5, s5("TAIL_HEDGE", realized_funding_usd="20"))
    bad = s5("TAIL_HEDGE")
    bad["legs"][0]["side"] = "SELL"
    refused("TAIL_PUTS_BUY_ONLY", 5, bad)
    e = certified(5, s5("TAIL_HEDGE"), "TAIL_HEDGE")
    assert e["edge_waived"] is True and e["sub_mode"] == "TAIL_PUTS" and e["premium_budget_usd"] == "25.00"


def test_stage6_negative_edge_and_bounds():
    bad = s6()
    bad["legs"][1]["limit_price"] = "0.54"                    # 0.45 + 0.54 = 0.99 >= 1 - 0.01
    refused("PREDICTION_NO_EDGE", 6, bad)
    bad = s6("WEATHER_EDGE")
    bad["legs"][0]["fee_usd"] = "6"                            # 0.40 x 50 = 20 < 15 + 6
    refused("PREDICTION_NO_EDGE", 6, bad)
    for p in ("1", "0", "1.2"):
        bad = s6("WEATHER_EDGE")
        bad["legs"][0]["model_prob"] = p
        refused("PROBABILITY_OUT_OF_BOUNDS", 6, bad)
    bad = s6("WEATHER_EDGE")
    bad["legs"][0]["limit_price"] = "0.995"
    refused("PRED_PRICE_OUT_OF_RANGE", 6, bad)
    bad = s6()
    bad["legs"][0]["side"] = "SELL"
    refused("OPENING_SELL_REFUSED", 6, bad)
    refused("MODEL_NOT_CALIBRATED", 6, s6(brier_ece_calibrated=False))
    bad = s6()
    bad["legs"][1]["shares"] = "41"
    refused("DUTCH_BOOK_SHARES_UNEQUAL", 6, bad)


def test_stage7_opening_gates_and_unblockable_reduction():
    refused("PROTOCOL_NOT_DISPATCHABLE", 7, s7(protocol="uniswap_v4"))
    refused("HEALTH_FACTOR_BELOW_FLOOR", 7, s7(debt_free=False, post_health_factor="1.2"))
    refused("RESIDUAL_DELTA_TOO_HIGH", 7, s7("CLMM_REBALANCE", residual_delta_frac="0.2"))
    refused("CLMM_RANGE_INVALID", 7, s7("CLMM_REBALANCE", pool_price="31"))
    refused("HEDGE_NOT_VERIFIED", 7, s7("CLMM_REBALANCE", hedge_verified=False))
    # deleverage: no certificate, no quote clock, no edge, still an envelope (and it is a reduction)
    e = B.build_stage7_defi_envelope(s7("HF_DELEVERAGE"), as_of_ms=NOW)
    assert e["is_reduction"] is True and e["action"] == "REDUCE" and e["proof_gate_passed"] is False
    assert e["expected_net_edge_bps"] == "0" and e["quote_recv_ms"] is None
    # a Uniswap v4 range exit is a reduction too: the opening allowlist does not gate it
    e2 = B.build_stage7_defi_envelope(s7("CLMM_REBALANCE", protocol="uniswap_v4", action="FLATTEN", expected_net_edge_bps="-50"),
                                      as_of_ms=NOW)
    assert e2["is_reduction"] is True and e2["expected_net_edge_bps"] == "0"
    batch = B.assemble_stage1_7_batch([e, e2], as_of_ms=NOW, stage_caps_usd={7: "1"},
                                      family_net_pnl_usd={"strategies.peg_and_yield_arb": "-900"})
    assert [s["signal_id"] for s in batch["signals"]] == sorted([e["signal_id"], e2["signal_id"]])
    assert batch["rejections"] == [] and batch["counts"]["reductions"] == 2


# ===================================================================================================== proof gate
def test_uncertified_proof_gate_is_rejected():
    e = B.build_stage2_hl_envelope(s2(), as_of_ms=NOW)
    assert e["proof_gate_passed"] is False and e["proof_gate_reason"] == "CERT_MISSING"
    batch = B.assemble_stage1_7_batch([e], as_of_ms=NOW)
    assert batch["signals"] == [] and batch["rejections"][0]["code"] == "PROOF_GATE_UNCERTIFIED"
    refused("PROOF_GATE_UNCERTIFIED", 2, s2(proof_gate_passed=True))


@pytest.mark.parametrize("over, reason", [
    ({"dsr": 0.5}, "CERT_DSR_BELOW_GATE"),
    ({"psr": 0.9}, "CERT_PSR_BELOW_GATE"),
    ({"pbo": 0.4}, "CERT_PBO_ABOVE_GATE"),
    ({"pbo": None}, "CERT_PBO_MISSING"),
    ({"verdict": "CONDITIONAL"}, "CERT_VERDICT_NOT_CERTIFIED"),
    ({"hard_fail_reasons": ["lookahead"]}, "CERT_HARD_FAIL"),
    ({"certified_at_utc": "2026-12-03T00:00:00Z"}, "CERT_FROM_THE_FUTURE"),
    ({"strategy_id": "some_other_book"}, "CERT_STRATEGY_MISMATCH"),
    ({"schema_version": "V0"}, "CERT_SCHEMA_MISMATCH"),
    ({"pillar_scores": [{"pillar_id": "causal_integrity", "hard_fail": False,
                         "metrics": {"lookahead_shuffle_passed": True, "future_perturbation_passed": True}},
                        {"pillar_id": "dsr_pbo_discipline", "hard_fail": False,
                         "metrics": {"purged_cv_embargo_verified": False}}]}, "CERT_WALK_FORWARD_UNVERIFIED"),
    ({"pillar_scores": [{"pillar_id": "causal_integrity", "hard_fail": False,
                         "metrics": {"lookahead_shuffle_passed": None, "future_perturbation_passed": True}},
                        {"pillar_id": "dsr_pbo_discipline", "hard_fail": False,
                         "metrics": {"purged_cv_embargo_verified": True}}]}, "CERT_CAUSALITY_UNVERIFIED"),
])
def test_certificate_bars(over, reason):
    c = cert("stack_core", **over)
    e = B.build_stage2_hl_envelope(s2(), as_of_ms=NOW, certificate=c)
    assert e["proof_gate_passed"] is False and e["proof_gate_reason"] == reason and e["proof_certificate_sha256"] is None


def test_tampered_certificate_fails_its_seal():
    c = cert("stack_core")
    c["dsr"] = 0.99                                            # edited after sealing
    e = B.build_stage2_hl_envelope(s2(), as_of_ms=NOW, certificate=c)
    assert e["proof_gate_passed"] is False and e["proof_gate_reason"] == "CERT_SEAL_INVALID"


def test_real_certifier_report_seal_is_accepted_by_the_integrity_check():
    inp = BC.StrategyBenchmarkInput(strategy_id="stack_core", returns=tuple(((i % 7) - 3) / 1000 for i in range(400)))
    report = BC.certify_strategy_or_stack(inp, certified_at_utc="2026-11-30T00:00:00Z").to_dict()
    e = B.build_stage2_hl_envelope(s2(), as_of_ms=NOW, certificate=report)
    # a synthetic, unproven series never clears the bars, but it must fail on a bar, not on the seal
    assert e["proof_gate_reason"] not in ("CERT_SEAL_INVALID", "CERT_SCHEMA_MISMATCH", "CERT_STRATEGY_MISMATCH")
    assert e["proof_gate_passed"] is (report["verdict"] in B.CERT_PASS_VERDICTS and e["proof_gate_reason"] == "CERTIFIED")


# ===================================================================================================== numbers and network
@pytest.mark.parametrize("value", [20.0, "NaN", "Infinity", "-inf", Decimal("NaN"), Decimal("Infinity"), True, "1e40", "1_000",
                                   None, "0", "-5", "20.123456789"])
def test_float_nan_inf_and_bad_numbers_refused(value):
    cand = s2()
    cand["legs"][0]["notional_usd"] = value
    with pytest.raises(B.EnvelopeRefusal) as exc:
        B.build_stage2_hl_envelope(cand, as_of_ms=NOW)
    assert exc.value.code in ("INVALID_NUMBER", "NON_POSITIVE_VALUE")


def test_float_edge_and_price_refused():
    refused("INVALID_NUMBER", 2, s2(expected_net_edge_bps=15.0))
    refused("INVALID_NUMBER", 1, s1(gas_usd=1.0))
    bad = s6("WEATHER_EDGE")
    bad["legs"][0]["model_prob"] = 0.4
    refused("INVALID_NUMBER", 6, bad)
    refused("INVALID_TIMESTAMP", 2, s2(quote_recv_ms=float(Q)))


@pytest.mark.parametrize("over", [
    {"testnet": True}, {"network": "TESTNET"}, {"market_tier": "TESTNET"}, {"is_demo": "no"}, {"paper": True},
    {"rpc_url": "https://rpc.hyperliquid-testnet.xyz/evm"}, {"env": "sandbox"},
])
def test_testnet_markers_refused(over):
    refused("TESTNET_TARGET_REFUSED", 1, s1(**over))


def test_testnet_marker_inside_a_leg_refused():
    bad = s2()
    bad["legs"][0]["symbol"] = "BTC"
    bad["legs"][0]["network"] = "testnet"
    refused("TESTNET_TARGET_REFUSED", 2, bad)
    refused("TESTNET_TARGET_REFUSED", 2, s2(network="MAINNET", testnet=1))


def test_explicit_mainnet_markers_accepted():
    e = certified(2, s2(network="MAINNET", testnet=False, market_tier="MAINNET"), "stack_core")
    assert e["network"] == "MAINNET"


# ===================================================================================================== batch allocator
def test_batch_orders_reductions_first_then_priority_and_edge():
    opens = all_valid_openings()
    red = B.build_stage7_defi_envelope(s7("HF_DELEVERAGE"), as_of_ms=NOW)
    red2 = B.build_stage2_hl_envelope(dict(s2(), action="REDUCE", quote_recv_ms=None), as_of_ms=NOW)
    batch = B.assemble_stage1_7_batch(list(reversed(opens)) + [red, red2], as_of_ms=NOW,
                                      stage_caps_usd={s: "1000" for s in range(1, 8)})
    assert batch["rejections"] == [], batch["rejections"]
    sig = batch["signals"]
    assert [s["is_reduction"] for s in sig[:2]] == [True, True] and not any(s["is_reduction"] for s in sig[2:])
    keys = [(s["priority"], -Decimal(s["expected_net_edge_bps"]), s["signal_id"]) for s in sig[2:]]
    assert keys == sorted(keys)
    assert B.verify_batch_seal(batch) and batch["schema"] == B.BATCH_SCHEMA
    assert batch["counts"]["openings"] == len(opens) and batch["counts"]["reductions"] == 2


def test_batch_is_deterministic():
    envs = all_valid_openings()
    a = B.assemble_stage1_7_batch(envs, as_of_ms=NOW, stage_caps_usd={s: "1000" for s in range(1, 8)})
    b = B.assemble_stage1_7_batch(list(reversed(envs)), as_of_ms=NOW, stage_caps_usd={s: "1000" for s in range(1, 8)})
    assert a == b and a["batch_sha256"] == b["batch_sha256"]


def test_batch_seal_detects_tampering():
    batch = B.assemble_stage1_7_batch(all_valid_openings(), as_of_ms=NOW)
    t = copy.deepcopy(batch)
    t["signals"][0]["max_notional_usd"] = "999999"
    assert B.verify_batch_seal(batch) and not B.verify_batch_seal(t)


def test_batch_per_stage_notional_cap_keeps_the_best_edge():
    lo = certified(2, s2(expected_net_edge_bps="10"), "stack_core")
    hi = certified(2, s2("hip3_xyz", expected_net_edge_bps="30"), "hip3_xyz")
    batch = B.assemble_stage1_7_batch([lo, hi], as_of_ms=NOW, stage_caps_usd={2: "30"})
    assert [s["signal_id"] for s in batch["signals"]] == [hi["signal_id"]]
    assert batch["rejections"] == [{"signal_id": lo["signal_id"], "stage": 2, "code": "STAGE_NOTIONAL_CAP_EXCEEDED",
                                    "detail": "20 + 20 USD > stage cap 30"}]
    assert batch["stage_opening_notional_usd"]["2"] == "20"


def test_batch_filters_negative_ev_stale_future_retired_bleeder():
    neg = certified(2, s2(expected_net_edge_bps="-1"), "stack_core")
    stale = certified(3, s3("sor_hedge", quote_recv_ms=NOW - 10_000), "sor_hedge")
    future_q = certified(3, s3(quote_recv_ms=NOW + 5_000), "funding_dispersion")
    gold = certified(4, s4("GoldSAR"), "GoldSAR")
    bleed = certified(5, s5(), "VRP_STRADDLE")
    future_env = B.build_stage6_prediction_envelope(s6(quote_recv_ms=NOW + 50), as_of_ms=NOW + 60_000,
                                                    certificate=cert("DUTCH_BOOK"))
    gold_exit = B.build_stage4_mt5_envelope(s4("GoldSAR", action="FLATTEN"), as_of_ms=NOW)
    batch = B.assemble_stage1_7_batch([neg, stale, future_q, gold, bleed, future_env, gold_exit], as_of_ms=NOW,
                                      family_net_pnl_usd={"BVOL_VRP_SHORT_STRADDLE_HEDGED": "-200.01"})
    codes = {r["signal_id"]: r["code"] for r in batch["rejections"]}
    assert codes == {neg["signal_id"]: "NEGATIVE_EV_BLOCKED", stale["signal_id"]: "STALE_QUOTE",
                     future_q["signal_id"]: "FUTURE_QUOTE", gold["signal_id"]: "RETIRED_LOSER_BLOCKED",
                     bleed["signal_id"]: "BLEEDER_BLOCKED", future_env["signal_id"]: "ENVELOPE_FROM_THE_FUTURE"}
    assert [s["signal_id"] for s in batch["signals"]] == [gold_exit["signal_id"]]       # the retired EA can still exit


def test_batch_rejects_seal_mismatch_duplicates_and_sticky_bleeder():
    e = certified(2, s2(), "stack_core")
    forged = dict(e, proof_gate_passed=True, expected_net_edge_bps="999")
    forged_red = dict(B.build_stage7_defi_envelope(s7("HF_DELEVERAGE"), as_of_ms=NOW), testnet=True)
    batch = B.assemble_stage1_7_batch([e, e, forged, forged_red], as_of_ms=NOW)
    assert [r["code"] for r in batch["rejections"]] == ["DUPLICATE_SIGNAL_ID", "ENVELOPE_SEAL_MISMATCH", "ENVELOPE_SEAL_MISMATCH"]
    batch = B.assemble_stage1_7_batch([e], as_of_ms=NOW, family_net_pnl_usd={"STACK_OMNI_ALL_PILLARS": "not-a-number"})
    assert batch["rejections"][0]["code"] == "BLEEDER_BLOCKED"
    assert batch["auto_blocked_bleeders"]["liquidation_rebound"] == "-222.78"


def test_batch_drift_guard_on_resealed_envelope():
    e = certified(2, s2(), "stack_core")
    sneaky = dict(e, source_strategy="drift_basis")
    sneaky["envelope_sha256"] = B.envelope_digest(sneaky)
    batch = B.assemble_stage1_7_batch([sneaky], as_of_ms=NOW)
    assert batch["rejections"][0]["code"] == "DRIFT_HARD_BLOCK"


# ===================================================================================================== causality
def bars(n=40):
    out = []
    px = Decimal(100)
    for i in range(n):
        px = px + Decimal((i * 7) % 11 - 5) / Decimal(2)
        out.append({"close_ms": NOW - (n - i) * 3_600_000, "close": format(px, "f"), "volume": str(1000 + i)})
    return out


def _envelope_at(prefix, close):
    last = prefix[-1]
    entry = Decimal(close)
    return B.build_stage2_hl_envelope(
        {"sleeve": "stack_core", "expected_net_edge_bps": "12", "quote_recv_ms": last["close_ms"],
         "legs": [{"leg": "btc", "symbol": "BTC", "side": "BUY", "notional_usd": "20", "entry_price": format(entry, "f"),
                   "stop_price": format(entry * Decimal("0.95"), "f")}]},
        as_of_ms=last["close_ms"], certificate=cert("stack_core", certified_at_utc="2026-10-01T00:00:00Z"))


def momentum_step(prefix):
    """Causal 5-bar momentum: buy when the close is above the mean of the last five closes."""
    if len(prefix) < 5:
        return None
    closes = [Decimal(b["close"]) for b in prefix[-5:]]
    if closes[-1] > sum(closes) / 5:
        return _envelope_at(prefix, prefix[-1]["close"])
    return None


def leaky_signal(all_bars):
    """Peeks two bars ahead: the textbook lookahead bug."""
    out = []
    for i in range(len(all_bars)):
        ahead = all_bars[i + 2]["close"] if i + 2 < len(all_bars) else None
        out.append([_envelope_at(all_bars[: i + 1], all_bars[i]["close"])] if ahead and Decimal(ahead) > Decimal(
            all_bars[i]["close"]) else [])
    return out


def stamped_late(all_bars):
    out = []
    for i in range(len(all_bars)):
        env = _envelope_at(all_bars[: i + 1], all_bars[i]["close"]) if i % 4 == 0 else None
        out.append([dict(env, as_of_ms=all_bars[i]["close_ms"] + 1)] if env else [])
    return out


def test_causal_emitter_passes_prefix_invariance():
    data = bars()
    fn = B.causal_emitter(momentum_step)
    proof = B.verify_signal_causality(data, fn, 25)
    assert proof["causal"] is True and proof["verdict"] == "CAUSAL" and proof["envelopes_in_prefix"] > 0
    assert {t["mutation"] for t in proof["trials"]} == {"SUFFIX_SHUFFLE", "SUFFIX_RESCALE", "SUFFIX_DELETED"}
    assert all(t["prefix_sha256"] == proof["prefix_sha256"] for t in proof["trials"])
    assert proof == B.verify_signal_causality(data, fn, 25)                           # deterministic
    batch = B.assemble_stage1_7_batch([], as_of_ms=NOW, causal_proofs=[proof])
    assert batch["causal_proofs"] == [{"proof_sha256": proof["proof_sha256"], "causal": True}]


def test_lookahead_is_detected():
    data = bars()
    proof = B.verify_signal_causality(data, leaky_signal, 25)
    assert proof["causal"] is False and proof["verdict"] == "LOOKAHEAD_DETECTED"
    assert any(not t["identical"] for t in proof["trials"])
    ok = certified(2, s2(), "stack_core")
    batch = B.assemble_stage1_7_batch([ok], as_of_ms=NOW, causal_proofs=[proof])
    assert batch["signals"] == [] and batch["rejections"][0]["code"] == "LOOKAHEAD_PROOF_FAILED"


def test_future_stamped_envelopes_are_a_causality_violation():
    proof = B.verify_signal_causality(bars(), stamped_late, 20)
    assert proof["causal"] is False and proof["timestamp_violations"]


def test_forged_causality_proof_is_refused():
    proof = B.verify_signal_causality(bars(), B.causal_emitter(momentum_step), 10)
    forged = dict(proof, t=11)
    batch = B.assemble_stage1_7_batch([certified(2, s2(), "stack_core")], as_of_ms=NOW, causal_proofs=[forged])
    assert batch["rejections"][0]["code"] == "LOOKAHEAD_PROOF_FAILED"


def test_causality_input_validation():
    with pytest.raises(B.EnvelopeRefusal):
        B.verify_signal_causality(bars(), B.causal_emitter(momentum_step), 39)      # no future to mutate
    bad = bars()
    bad[3]["close"] = 101.5
    with pytest.raises(B.EnvelopeRefusal):
        B.verify_signal_causality(bad, B.causal_emitter(momentum_step), 10)


# ===================================================================================================== end to end with the dispatcher
def _quotes_for(signals):
    """Fresh MAINNET quotes around each leg's own reference price (entry, limit, or a neutral price)."""
    book = {}
    for s in signals:
        for lg in s["legs"]:
            key = f"{lg['venue']}:{lg['symbol']}"
            if lg.get("entry_price"):
                mid = Decimal(lg["entry_price"])
            elif lg.get("limit_price"):
                mid = Decimal(lg["limit_price"])
            else:
                mid = Decimal("100")
            half = mid * Decimal("0.0001")
            if lg["rail_id"] == B.RAIL_PRED:
                half = Decimal("0.005")
            book[key] = {"bid": format(mid - half, "f"), "ask": format(mid + half, "f"), "recv_ms": NOW - 100, "network": "MAINNET"}
    return book


def test_end_to_end_every_stage_through_the_real_dispatcher():
    opens = all_valid_openings()
    reds = [B.build_stage7_defi_envelope(s7("HF_DELEVERAGE"), as_of_ms=NOW),
            B.build_stage7_defi_envelope(s7("CLMM_REBALANCE", protocol="uniswap_v4", action="FLATTEN"), as_of_ms=NOW),
            B.build_stage5_deribit_envelope(s5(action="REDUCE"), as_of_ms=NOW),
            B.build_stage6_prediction_envelope(
                s6("WEATHER_EDGE", action="REDUCE", legs=[dict(s6("WEATHER_EDGE")["legs"][0], side="SELL")]), as_of_ms=NOW)]
    batch = B.assemble_stage1_7_batch(opens + reds, as_of_ms=NOW, stage_caps_usd={s: "1000" for s in range(1, 8)})
    assert batch["rejections"] == [] and batch["counts"]["signals"] == len(opens) + len(reds)
    market = {"network": "MAINNET", "quotes": _quotes_for(batch["signals"])}
    disp = D.TopProfitLiveDispatcher(mode=D.MODE_LIVE_MAINNET_SCALED)
    out = disp.build_executable_batch(batch["signals"], market, now_ms=NOW)
    assert [dict(r) for r in out.rejections] == [], [dict(r) for r in out.rejections]
    assert out.halt_requests == ()
    legs_in = sum(len(s["legs"]) for s in batch["signals"])
    assert len(out.executables) == legs_in
    by_signal = {}
    for ex in out.executables:
        by_signal.setdefault(ex.signal_id, []).append(ex)
    for s in batch["signals"]:
        rows = by_signal[s["signal_id"]]
        assert {r.intent.reduce_only for r in rows} == {s["is_reduction"]}
        assert {r.intent.strategy_id for r in rows} == {s["strategy_id"]}
        assert {r.intent.proof_gate_passed for r in rows} == {s["proof_gate_passed"]}
        if not s["is_reduction"]:
            assert sorted(r.intent.notional_usd for r in rows) == sorted(Decimal(lg["notional_usd"]) for lg in s["legs"])
    # every reduction intent is listed before every opening intent
    flags = [e.intent.reduce_only for e in out.executables]
    assert flags == sorted(flags, reverse=True)
    assert out.to_json()["batch_sha256"]


def test_end_to_end_canary_mode_clips_but_does_not_refuse():
    batch = B.assemble_stage1_7_batch(all_valid_openings(), as_of_ms=NOW, stage_caps_usd={s: "1000" for s in range(1, 8)})
    market = {"network": "MAINNET", "quotes": _quotes_for(batch["signals"])}
    out = D.TopProfitLiveDispatcher().build_executable_batch(batch["signals"], market, now_ms=NOW, micro_canary_cap_usd="25")
    assert [dict(r) for r in out.rejections] == []
    assert all(e.intent.notional_usd <= Decimal(25) for e in out.executables)


def test_end_to_end_dispatcher_agrees_on_uncertified_and_testnet():
    """The dispatcher's own gates refuse what the bridge refuses when someone hand-edits an envelope past the bridge."""
    e = certified(2, s2(), "stack_core")
    market = {"network": "MAINNET", "quotes": _quotes_for([e])}
    out = D.TopProfitLiveDispatcher(mode=D.MODE_LIVE_MAINNET_SCALED).build_executable_batch(
        [dict(e, network="TESTNET"), dict(e, signal_id="s2-x", legs=[dict(e["legs"][0], stop_price=None)])], market, now_ms=NOW)
    assert sorted(r["code"] for r in out.rejections) == ["PROTECTIVE_STOP_REQUIRED", "TESTNET_TARGET_REFUSED"]

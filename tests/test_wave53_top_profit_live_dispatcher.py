"""Wave 53-4 (Lane B): top-profit live intent dispatcher -> UniversalFleetLauncher. Mainnet only, Decimal only, zero network.

Every rail handler here is an in-memory fake; no test opens a socket (autouse guard) or touches a key, relay or venue.
"""
from __future__ import annotations

import ast
import socket
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from apex.live import flashloan_mev_coordinator as MEV
from apex.live import top_profit_live_dispatcher as D
from apex.live import universal_fleet_launcher as F
from tests.test_live_reachability import compute_live_reachable

ROOT = Path(__file__).resolve().parents[1]
MODULE = "apex/live/top_profit_live_dispatcher.py"
NOW = 1_796_200_000_000                                               # 2026-12-02T08:26:40Z, this PC's receive clock
CLOCK = lambda: datetime(2026, 12, 2, 8, 26, 40, tzinfo=timezone.utc)   # noqa: E731
ALL_CAPS = {r: 10 ** 9 for r in F.VENUE_RAILS}


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("network access attempted in an offline test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


# ===================================================================================================== builders
class Book:
    def __init__(self):
        self.quotes = {}

    def q(self, key, bid, ask, age_ms=100, **kw):
        self.quotes[key] = {"bid": str(bid), "ask": str(ask), "recv_ms": NOW - age_ms, "network": "MAINNET", **kw}

    def state(self, **extra):
        return {"network": "MAINNET", "quotes": dict(self.quotes), **extra}


def leg(book, rail, venue, symbol, side, notional="1000", *, tag, price="100", stop=True, market_type="PERP", **kw):
    p = Decimal(price)
    book.q(f"{venue}:{symbol}", p * Decimal("0.9995"), p * Decimal("1.0005"))
    out = {"leg": tag, "rail_id": rail, "venue": venue, "symbol": symbol, "side": side, "notional_usd": notional,
           "market_type": market_type}
    if stop:
        out["stop_price"] = str(p * (Decimal("0.95") if side == "BUY" else Decimal("1.05")))
    out.update(kw)
    return out


def opt(book, inst, side, tag, contracts="1", notional="1000", **kw):
    book.q(f"deribit:{inst}", "0.0100", "0.0110")
    return {"leg": tag, "rail_id": D.RAIL_DERIBIT, "venue": "deribit", "symbol": inst, "side": side, "notional_usd": notional,
            "contracts": contracts, "market_type": "OPTION", **kw}


def pred(book, sym, price, tag, shares="100", fee="0", venue="polymarket", side="BUY", **kw):
    p = Decimal(price)
    book.q(f"{venue}:{sym}", p - Decimal("0.01"), p + Decimal("0.01"))
    return {"leg": tag, "rail_id": D.RAIL_PRED, "venue": venue, "symbol": sym, "side": side, "limit_price": price,
            "shares": shares, "fee_usd": fee, "market_type": "OUTCOME", **kw}


def base(strategy, sid, legs, **kw):
    s = {"signal_id": sid, "strategy_id": strategy, "action": "OPEN", "network": "MAINNET", "cycle": 1796200000,
         "proof_gate_passed": True, "expected_net_edge_bps": "12.5", "legs": legs}
    s.update(kw)
    return s


MEV_OK = {"safety_gates_passed": 8, "safety_gates_blocked": 0, "onchain_atomic_revert_check": True, "frontruns_user_tx": False,
          "pushes_oracle_source_price": False, "gross_profit_usd": "60", "gas_usd": "4", "flash_fee_usd": "0",
          "builder_tip_usd": "6", "flash_lender": "morpho_blue"}


def make_signal(entry, i, book, sid=None):
    """One valid opening signal for a catalog entry (unique symbols per i, so no same-rail crosses in one batch)."""
    sid = sid or f"s{i:03d}"
    k, key = entry.kind, entry.key
    if k == D.K_MEV:
        chain = sorted(entry.chains)[0] if entry.chains else "hyperevm"
        legs = [leg(book, D.RAIL_MEV, chain, f"ARB{i}/USDC", "BUY", tag="arb", stop=False, market_type="BUNDLE")]
        extra = dict(MEV_OK, chain=chain, channel=sorted(MEV.CHAIN_CHANNELS[chain])[0])
        if entry.vectors:
            extra["vector"] = entry.vectors[0]
        return base(key, sid, legs, **extra)
    if k == D.K_CLMM:
        legs = [leg(book, D.RAIL_DEFI, "hyperevm", f"HYPE/USDC.P{i}", "BUY", tag="lp", stop=False, market_type="POOL"),
                leg(book, D.RAIL_HL, "hyperliquid", f"H{i}", "SELL", tag="hedge")]
        return base(key, sid, legs, vector="CLMM_ACTIVE_LP", protocol="hyperswap_v3", hedge_verified=True,
                    post_health_factor="1.80", residual_delta_frac="0.01")
    if k == D.K_DEFI:
        legs = [leg(book, D.RAIL_DEFI, "ethereum", f"USDC.D{i}", "BUY", tag="supply", stop=False, market_type="POOL")]
        return base(key, sid, legs, protocol="aave_v3", debt_free=True)
    if k == D.K_PAIR:
        if entry.rule == D.R_SPOT_CEX_LONG_HL_PERP_SHORT:
            legs = [leg(book, D.RAIL_CEX, "binance", f"P{i}USDT", "BUY", tag="spot", market_type="SPOT"),
                    leg(book, D.RAIL_HL, "hyperliquid", f"P{i}", "SELL", tag="perp")]
        elif entry.rule == D.R_HL_SPOT_LONG_HL_PERP_SHORT:
            legs = [leg(book, D.RAIL_HL, "hyperliquid", f"P{i}/USDC", "BUY", tag="spot", market_type="SPOT"),
                    leg(book, D.RAIL_HL, "hyperliquid", f"P{i}", "SELL", tag="perp")]
        else:
            legs = [leg(book, D.RAIL_HL, "hyperliquid", f"P{i}", "SELL", tag="hl"),
                    leg(book, D.RAIL_CEX, "bybit", f"P{i}USDT", "BUY", tag="cex")]
        return base(key, sid, legs)
    if k == D.K_CARRY_ALO:
        return base(key, sid, [leg(book, D.RAIL_HL, "hyperliquid", f"C{i}", "BUY", tag="maker", post_only=True,
                                   limit_price="99.95")], max_hold_s=86400)
    if k == D.K_DIRECTIONAL:
        if entry.rule == D.R_GOLD:
            legs = [leg(book, D.RAIL_HL, "hyperliquid", "PAXG", "BUY", tag="paxg", price="2650"),
                    leg(book, D.RAIL_MT5, "icmarkets", "XAUUSD", "BUY", tag="xau", price="2650")]
        elif entry.rule == D.R_HIP3_TRADFI:
            legs = [leg(book, D.RAIL_HL, "hyperliquid", f"xyz:M{i}", "BUY", tag="etf"),
                    leg(book, D.RAIL_MT5, "icmarkets", f"FX{i}", "BUY", tag="fx", price="1.08")]
        else:
            venue, sym = {D.RAIL_HL: ("hyperliquid", f"D{i}"), D.RAIL_CEX: ("okx", f"D{i}-USDT-SWAP"),
                          D.RAIL_MT5: ("icmarkets", f"MT{i}")}[entry.rails[0]]
            legs = [leg(book, entry.rails[0], venue, sym, "BUY", tag="dir")]
        return base(key, sid, legs)
    if k == D.K_WEEKEND:
        return base(key, sid, [leg(book, D.RAIL_HL, "hyperliquid", f"xyz:W{i}", "SELL", tag="fade")], book_capital_usd="10000")
    if k == D.K_OPTIONS:
        strike = 50000 + 1000 * i
        legs = [opt(book, f"BTC-25DEC26-{strike - 500}-P", "BUY", "wing_p"),
                opt(book, f"BTC-25DEC26-{strike}-P", "SELL", "short_p", wing_leg="wing_p")]
        if entry.rule == D.R_STRADDLE:
            legs += [opt(book, f"BTC-25DEC26-{strike + 500}-C", "BUY", "wing_c"),
                     opt(book, f"BTC-25DEC26-{strike}-C", "SELL", "short_c", wing_leg="wing_c")]
        return base(key, sid, legs)
    if k == D.K_BETA_HEDGED:
        legs = [leg(book, D.RAIL_HL, "hyperliquid", f"U{i}", "SELL", tag="short"),
                leg(book, D.RAIL_CEX, "binance", "BTCUSDT", "BUY", "500", tag="beta")]
        return base(key, sid, legs, beta="0.5")
    if k == D.K_PRED:
        if key == "POLYMARKET_DUTCH_BOOK":
            legs = [pred(book, f"MK{i}:YES", "0.45", "yes"), pred(book, f"MK{i}:NO", "0.50", "no")]
            return base(key, sid, legs, brier_ece_calibrated=True, fee_buffer="0.01")
        return base(key, sid, [pred(book, f"MK{i}:YES", "0.40", "yes", model_prob="0.55")], brier_ece_calibrated=True)
    if k == D.K_SHIZU:
        return base(key, sid, [leg(book, D.RAIL_HL, "hyperliquid", f"Z{i}", "BUY", tag="gem")], gem="WICK_CONT",
                    realized_profit_usd="100")
    if k == D.K_BUBLOO:
        lg = leg(book, D.RAIL_MEV, "solana", f"MEME{i}/SOL", "BUY", "100", tag="entry", stop=False, price="0.002")
        return base(key, sid, [lg], sub_mode="LAUNCH_TRANCHES", rug_shield_checked=True, channel="jito_bundle",
                    pool_liquidity_usd="10000")
    if k == D.K_MEME:
        lg = leg(book, D.RAIL_MEV, "solana", f"MM{i}/SOL", "BUY", "100", tag="meme", price="0.002")
        return base(key, sid, [lg], rug_shield_checked=True, channel="jito_bundle")
    raise AssertionError(k)


def build(signals, book=None, *, dispatcher=None, cap=None, state=None, now=NOW, **kw):
    disp = dispatcher or D.TopProfitLiveDispatcher(**kw)
    return disp.build_executable_batch(signals, state if state is not None else (book or Book()).state(),
                                       micro_canary_cap_usd=cap, now_ms=now)


def one(strategy, mutate=None, *, cap=None, dispatcher=None, i=7, **kw):
    """Build one valid signal for strategy, apply mutate(signal, book), return the batch."""
    book = Book()
    sig = make_signal(D.CATALOG[strategy], i, book)
    if mutate is not None:
        mutate(sig, book)
    return build([sig], book, cap=cap, dispatcher=dispatcher, **kw)


def code(batch):
    assert len(batch.rejections) == 1 and not batch.executables, batch.to_json()["intents"]
    return batch.rejections[0]["code"]


class Rail:
    def __init__(self):
        self.submitted, self.halts, self.flattens = [], [], []

    def submit(self, order):
        self.submitted.append(order)
        return {"ack": True}

    def halt(self, reason):
        self.halts.append(reason)

    def flatten(self, reason):
        self.flattens.append(reason)


def launcher(tmp_path, mode):
    env = {F.MASTER_ARM_ENV: "1", **{F.venue_arm_env(r): "1" for r in F.VENUE_RAILS}}
    fl = F.UniversalFleetLauncher(tmp_path, mode=mode, venue_caps_usd=ALL_CAPS, env=env, clock=CLOCK)
    rails = {r: Rail() for r in F.VENUE_RAILS}
    for r, h in rails.items():
        fl.register_rail(r, h)
    return fl, rails


BLEEDER_BLOCKED = {"LIQUIDATION_REBOUND", "alpha.liquidation_cascade_rebound"}      # the -222.78 USD sticky seed


def all_signals():
    book = Book()
    return [make_signal(e, i, book) for i, e in enumerate(D.ALL_ENTRIES)], book


def assert_only_bleeders_refused(batch):
    assert {(r["strategy_id"], r["code"]) for r in batch.rejections} == {(k, "BLEEDER_AUTO_BLOCKED") for k in BLEEDER_BLOCKED}
    assert len(batch.rejections) == len(BLEEDER_BLOCKED) and batch.halt_requests == ()
    assert {e.intent.strategy_id for e in batch.executables} == set(D.CATALOG) - BLEEDER_BLOCKED


# ===================================================================================================== constants and isolation
def test_constants_mainnet_only_and_not_live_capable():
    assert D.LIVE_ORDER_CAPABLE is False
    assert D.STRICT_MAINNET_ONLY is True
    assert D.TESTNET_ALLOWED is False
    with pytest.raises(ValueError, match="TESTNET_NOT_ALLOWED"):
        D.TopProfitLiveDispatcher(network="TESTNET")
    with pytest.raises(ValueError):
        D.TopProfitLiveDispatcher(mode="LIVE_TESTNET")


def test_ast_zero_lane_a_zero_network_zero_float_and_not_live_reachable():
    tree = ast.parse((ROOT / MODULE).read_text(encoding="utf-8"))
    stdlib_ok = {"__future__", "hashlib", "json", "re", "time", "dataclasses", "decimal", "types", "typing"}
    lane_b_ok = {"defi_yield_clmm_exec", "flashloan_mev_coordinator", "hl_universal_router", "universal_fleet_launcher"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert {a.name.split(".")[0] for a in node.names} <= stdlib_ok, ast.dump(node)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                assert node.level == 1 and node.module in lane_b_ok, ast.dump(node)     # apex/live/ siblings only (Lane B)
            else:
                assert node.module.split(".")[0] in stdlib_ok, ast.dump(node)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in ("__import__", "eval", "exec", "open"), node.func.id
        elif isinstance(node, ast.Constant):
            assert not isinstance(node.value, float), "float literal in a money module"
    top = {t.id: n.value.value for n in tree.body if isinstance(n, ast.Assign) for t in n.targets
           if isinstance(t, ast.Name) and isinstance(n.value, ast.Constant)}
    assert top["LIVE_ORDER_CAPABLE"] is False and top["STRICT_MAINNET_ONLY"] is True and top["TESTNET_ALLOWED"] is False
    assert MODULE not in compute_live_reachable(ROOT)
    assert "apex/live/" in MODULE                                                          # Lane B prefix


# ===================================================================================================== catalog
def test_catalog_counts_and_lane_b_alignment():
    groups = {}
    for e in D.ALL_ENTRIES:
        groups.setdefault(e.group, []).append(e)
    assert len(groups[D.G_TOP]) == 7 and len(groups[D.G_ENGINE]) == 12
    assert [e.key for e in groups[D.G_VECTOR]] == list(MEV.FLASHLOAN_VECTORS) and len(MEV.FLASHLOAN_VECTORS) == 6
    assert [e.key for e in groups[D.G_BOT]] == list(MEV.STANDALONE_BOTS) and len(MEV.STANDALONE_BOTS) == 11
    assert len(groups[D.G_FAMILY]) == 22 and len(groups[D.G_ACTIVE]) == len(D._ACTIVE_ROWS)
    assert {r for e in D.ALL_ENTRIES for r in e.rails} == set(F.VENUE_RAILS)
    assert {e.chains for e in groups[D.G_BOT]} and all(e.chains == MEV.BOT_CHAINS[e.key] for e in groups[D.G_BOT])
    assert all(set(e.vectors) <= set(MEV.FLASHLOAN_VECTORS) for e in D.ALL_ENTRIES)
    prio = {e.key: e.priority for e in D.ALL_ENTRIES}
    assert {prio[k] for k in ("SPOT_PERP_BASIS_CARRY_DN", "FUNDING_CARRY_BINANCE_RANKED_FUSED")} == {1}
    assert {prio[k] for k in ("XYZ_WEEKEND_GAP_FADE_FILTERED", "BVOL_VRP_SHORT_STRADDLE_HEDGED", "GOLD_PAXG_TREND_CARRY",
                              "MACRO_ETF_RISK_PARITY_TREND", "TOKEN_UNLOCK_CLIFF_SHORT_HEDGED")} == {2}
    assert [prio[e.key] for e in groups[D.G_ENGINE]] == [0] * 5 + [1] * 4 + [2] * 3
    assert {prio[e.key] for e in groups[D.G_VECTOR] + groups[D.G_BOT]} == {0}
    assert {prio[e.key] for e in groups[D.G_FAMILY] + groups[D.G_ACTIVE]} == {3}
    sr = {e.key: e.oos_sr for e in groups[D.G_TOP]}
    assert sr["SPOT_PERP_BASIS_CARRY_DN"] == "9.88" and sr["XYZ_WEEKEND_GAP_FADE_FILTERED"] == "2.61"
    assert sr["BVOL_VRP_SHORT_STRADDLE_HEDGED"] == "1.91" and sr["GOLD_PAXG_TREND_CARRY"] == "1.58"
    assert sr["MACRO_ETF_RISK_PARITY_TREND"] == "1.34" and sr["TOKEN_UNLOCK_CLIFF_SHORT_HEDGED"] == "0.81"
    assert not any(D.is_retired_loser(e.key) or D.is_retired_loser(e.family) for e in D.ALL_ENTRIES)


def test_catalog_pinned_to_lane_a_sources():
    """Tests may read Lane A; the live module may not. These pins keep the mirrors honest."""
    import apex.fund.live_rail_promotion_matrix as M
    import apex.fund.solana_jito_bubloo_extractor as B
    import apex.universal_strategy_infra_adapter as U
    from apex.registry import REGISTRY, RETIRED

    eng = {e.key: e for e in D.MASTER_ENGINES}
    assert [s.engine_id for s in M.MASTER_ENGINE_LIVE_RAIL_SPECS] == [e.key for e in D.MASTER_ENGINES]
    for s in M.MASTER_ENGINE_LIVE_RAIL_SPECS:
        e = eng[s.engine_id]
        assert e.rails[0] == s.target_live_rail_id and set(e.rails[1:]) == set(s.secondary_live_rail_ids), s.engine_id
        assert e.ref == f"ENGINE#{s.rank}"
    fam = {e.key: e for e in D.LIVE_FAMILY_ENTRIES}
    assert [s.family_id for s in M.FAMILY_LIVE_RAIL_SPECS] == [e.key for e in D.LIVE_FAMILY_ENTRIES]
    for s in M.FAMILY_LIVE_RAIL_SPECS:
        e = fam[s.family_id]
        assert e.rails[0] == s.target_live_rail_id and set(e.rails[1:]) == set(s.secondary_live_rail_ids), s.family_id
    sticky = {s.family_id for s in M.FAMILY_LIVE_RAIL_SPECS if s.sticky_bleeder_blocked}
    assert sticky == set(D.STICKY_BLEEDER_SEED)
    active = {e["strategy_id"]: e for e in U.build_universal_strategy_registry(ROOT) if e["lifecycle_status"] in U.ACTIVE_STATUSES}
    assert {e.key for e in D.ACTIVE_STRATEGY_ENTRIES} == set(active)
    for e in D.ACTIVE_STRATEGY_ENTRIES:
        assert e.rails == (active[e.key]["target_live_rail_id"],) and e.desk == active[e.key]["desk"], e.key
    assert len({e.desk for e in D.ACTIVE_STRATEGY_ENTRIES}) == len(U.DESK_IDS) == 10
    assert D.KAMINO_IDENTIFIERS == U.KAMINO_IDENTIFIERS and D.FORBIDDEN_TACTIC_TAGS == U.FORBIDDEN_TACTIC_TAGS
    assert D.BUBLOO_HARD_RISK_FLAGS == B._BUBLOO_HARD_RISK_FLAGS
    assert set(D.RETIRED_REGISTRY_MODULES) == set(U.CLOSED_STRATEGY_IDS)
    assert set(D.RADAR_CLOSED_FAILED_FAMILIES) == set(U.RADAR_CLOSED_FAILED_FAMILIES)
    estate = {p.name for p in REGISTRY if p.status == RETIRED and p.kind in M.ESTATE_RETIRED_KINDS}
    assert set(D.RETIRED_ESTATE_STRATEGIES) == estate and len(estate) == 31


def test_coverage_inventory_is_complete_and_deterministic():
    inv = D.coverage_inventory()
    assert inv["top_profit_cherry_picked"] == "7/7" and inv["master_engines"] == "12/12"
    assert inv["flashloan_vectors"] == "6/6" and inv["standalone_bots"] == "11/11" and inv["venue_rails"] == "7/7"
    assert inv["live_families"] == "22/22" and inv["desks"] == "10/10"
    assert inv["active_strategies"] == f"{len(D._ACTIVE_ROWS)}/{len(D._ACTIVE_ROWS)}"
    assert inv["testnet_allowed"] is False and inv["strict_mainnet_only"] is True and inv["retired_losers_blocked"] is True
    assert inv["live_order_capable"] is False and inv["auto_blocked_bleeders"] == {"liquidation_rebound": "-222.78"}
    assert inv["live_locked_rails"] == {"MT5_GOLD_FX_BRIDGE": "MT5_READ_ONLY_TESTER_DEMO_ONLY"}
    assert inv == D.coverage_inventory() and len(inv["inventory_sha256"]) == 64
    assert D.TopProfitLiveDispatcher().coverage_inventory() == inv
    assert sum(len(v) for v in inv["priorities"].values()) == len(D.ALL_ENTRIES) == inv["catalog_entries"]


# ===================================================================================================== end to end
def test_every_catalog_entry_builds_and_runs_through_the_real_launcher_in_shadow(tmp_path):
    signals, book = all_signals()
    batch = build(signals, book)
    assert_only_bleeders_refused(batch)
    assert {e.intent.rail_id for e in batch.executables} == set(F.VENUE_RAILS)
    assert all(isinstance(i, F.StrategyIntent) and i.notional_usd <= Decimal(25) for i in batch.intents)
    fl, rails = launcher(tmp_path, F.MODE_SHADOW_DRY_RUN)
    rep = fl.run_cycle(batch.intents)
    assert len(rep["decisions"]) == len(batch.intents) and rep["live_capital_at_risk_usd"] == "0"
    assert all(d["status"] == "SHADOW_EVALUATED" for d in rep["decisions"])
    assert all(h.submitted == [] for h in rails.values())
    for d in rep["decisions"]:
        if d["rail_id"] == D.RAIL_MT5:
            assert not d["would_dispatch_live"] and "RAIL_LIVE_LOCKED:MT5_READ_ONLY_TESTER_DEMO_ONLY" in d["live_block_reasons"]
        else:
            assert d["would_dispatch_live"], d
    assert rep["center_book"]["crossed_same_rail"] == []
    assert F.verify_fleet_journal(tmp_path / F.JOURNAL_NAME)["ok"]


def test_every_catalog_entry_dispatches_live_owner_armed_with_fake_rails(tmp_path):
    signals, book = all_signals()
    batch = build(signals, book)
    assert_only_bleeders_refused(batch)
    fl, rails = launcher(tmp_path, F.MODE_LIVE_OWNER_ARMED)
    out = D.TopProfitLiveDispatcher().dispatch_batch(fl, batch)
    rep = out["cycle"]
    assert out["halt_reports"] == []
    by_status = {}
    for d in rep["decisions"]:
        by_status.setdefault((d["rail_id"] == D.RAIL_MT5, d["status"]), []).append(d)
    assert set(by_status) == {(False, "DISPATCHED"), (True, "BLOCKED")}
    assert all("RAIL_LIVE_LOCKED:MT5_READ_ONLY_TESTER_DEMO_ONLY" in d["live_block_reasons"] for d in by_status[(True, "BLOCKED")])
    assert rails[D.RAIL_MT5].submitted == []
    for r in F.VENUE_RAILS:
        if r != D.RAIL_MT5:
            assert rails[r].submitted, r
    sent = {o["intent_id"]: o for h in rails.values() for o in h.submitted}
    assert len(sent) == len(by_status[(False, "DISPATCHED")])
    for e in batch.executables:
        if e.intent.rail_id != D.RAIL_MT5:
            o = sent[e.intent.intent_id]
            assert o["client_id"] == e.intent.client_id and o["notional_usd"] == e.intent.notional_usd
            assert isinstance(o["notional_usd"], Decimal) and o["reduce_only"] is False
    assert F.verify_fleet_journal(tmp_path / F.JOURNAL_NAME)["ok"]
    again = D.TopProfitLiveDispatcher().dispatch_batch(fl, build(signals, book))["cycle"]      # retries never double an order
    assert all("DUPLICATE_INTENT_ID_ALREADY_DISPATCHED" in d["live_block_reasons"] for d in again["decisions"]
               if d["rail_id"] != D.RAIL_MT5)
    assert len({o["intent_id"] for h in rails.values() for o in h.submitted}) == len(sent)


def test_proof_gate_is_passed_through_never_invented(tmp_path):
    batch = one("STACK_OMNI_ALL_PILLARS", lambda s, b: s.update(proof_gate_passed=False))
    assert batch.intents[0].proof_gate_passed is False
    fl, rails = launcher(tmp_path, F.MODE_LIVE_OWNER_ARMED)
    d = fl.run_cycle(batch.intents)["decisions"][0]
    assert d["status"] == "BLOCKED" and "PROOF_GATE_NOT_PASSED" in d["live_block_reasons"]
    assert code(one("STACK_OMNI_ALL_PILLARS", lambda s, b: s.update(proof_gate_passed="yes"))) == "MALFORMED_SIGNAL"


# ===================================================================================================== priority
def test_priority_order_p0_p1_p2_p3_then_edge_and_intent_id_prefix(tmp_path):
    book = Book()
    sigs = [make_signal(D.CATALOG["strategies.stat_arb_pca"], 1, book, "p3"),
            make_signal(D.CATALOG["STACK_OMNI_ALL_PILLARS"], 2, book, "p2"),
            make_signal(D.CATALOG["HLP_WHALE_TWAP_FLOW"], 3, book, "p1lo"),
            make_signal(D.CATALOG["NATIVE_CARRY_ALO_MAKER"], 4, book, "p1hi"),
            make_signal(D.CATALOG["V2_HYPERLEND_LIQ_KEEPER"], 5, book, "p0"),
            {"signal_id": "red", "strategy_id": "strategies.stat_arb_pca", "action": "REDUCE", "network": "MAINNET", "cycle": 9,
             "legs": [{"leg": "r", "rail_id": D.RAIL_HL, "venue": "hyperliquid", "symbol": "R9", "side": "SELL",
                       "notional_usd": "40"}]}]
    sigs[0]["expected_net_edge_bps"] = "900"
    sigs[1]["expected_net_edge_bps"] = "300"
    sigs[2]["expected_net_edge_bps"] = "5"
    sigs[3]["expected_net_edge_bps"] = "50"
    batch = build(sigs, book)
    assert [e.signal_id for e in batch.executables] == ["red", "p0", "p1hi", "p1lo", "p2", "p3"]
    assert [e.priority for e in batch.executables[1:]] == [0, 1, 1, 2, 3]
    assert [e.intent.intent_id[:5] for e in batch.executables] == ["tp3r-", "tp0o-", "tp1o-", "tp1o-", "tp2o-", "tp3o-"]
    fl, _ = launcher(tmp_path, F.MODE_SHADOW_DRY_RUN)
    hl = [d["intent_id"][:4] for d in fl.run_cycle(batch.intents)["decisions"] if d["rail_id"] == D.RAIL_HL]
    assert hl == sorted(hl)                                    # launcher admits a rail's intents in id order: P1 < P2 < P3


# ===================================================================================================== hard safety invariants
def _wing(sig, **kw):
    for lg in sig["legs"]:
        if lg["leg"] == "wing_p":
            lg.update(kw)


@pytest.mark.parametrize("mutate", [
    lambda s, b: [lg.pop("wing_leg") for lg in s["legs"] if lg["leg"] == "short_p"],
    lambda s, b: [lg.update(wing_leg="nope") for lg in s["legs"] if lg["leg"] == "short_p"],
    lambda s, b: s.update(legs=[lg for lg in s["legs"] if lg["leg"] != "wing_p"]),
    lambda s, b: _wing(s, side="SELL"),
    lambda s, b: _wing(s, contracts="0.5"),
    lambda s, b: (_wing(s, symbol="BTC-25DEC26-90000-P"), b.q("deribit:BTC-25DEC26-90000-P", "0.01", "0.011")),
    lambda s, b: (_wing(s, symbol="BTC-26DEC26-56500-P"), b.q("deribit:BTC-26DEC26-56500-P", "0.01", "0.011")),
    lambda s, b: (_wing(s, symbol="ETH-25DEC26-56500-P"), b.q("deribit:ETH-25DEC26-56500-P", "0.01", "0.011")),
])
def test_deribit_vrp_refuses_any_naked_short(mutate):
    assert code(one("BVOL_VRP_SHORT_STRADDLE_HEDGED", mutate)) == "NAKED_SHORT_REFUSED"


def test_deribit_wings_first_and_straddle_shape():
    batch = one("BVOL_VRP_SHORT_STRADDLE_HEDGED")
    tags = [e.metadata["leg_tag"] for e in batch.executables]
    assert tags[:2] == ["wing_p", "wing_c"] and set(tags[2:]) == {"short_p", "short_c"}
    sides = [e.intent.side for e in batch.executables]
    assert sides == ["BUY", "BUY", "SELL", "SELL"]
    meta = {e.metadata["leg_tag"]: e.metadata for e in batch.executables}
    assert meta["short_p"]["protective_wing"] == "wing_p" and meta["wing_c"]["protects"] == ["short_c"]
    assert meta["wing_p"]["option"] == {"currency": "BTC", "expiry": "25DEC26", "strike": "56500", "type": "P"}
    two_shorts_one_wing = lambda s, b: s["legs"].append(  # noqa: E731
        opt(b, "BTC-25DEC26-57100-P", "SELL", "short_p2", wing_leg="wing_p"))
    assert code(one("BVOL_VRP_SHORT_STRADDLE_HEDGED", two_shorts_one_wing)) == "NAKED_SHORT_REFUSED"
    no_call = lambda s, b: s.update(legs=[lg for lg in s["legs"] if not lg["leg"].endswith("_c")])  # noqa: E731
    assert code(one("BVOL_VRP_SHORT_STRADDLE_HEDGED", no_call)) == "STRADDLE_STRUCTURE_REQUIRED"


def test_paired_legs_net_to_zero_delta_before_and_after_the_cap():
    batch = one("SPOT_PERP_BASIS_CARRY_DN")
    assert [e.intent.rail_id for e in batch.executables] == [D.RAIL_CEX, D.RAIL_HL]
    assert [e.intent.side for e in batch.executables] == ["BUY", "SELL"]
    assert [e.intent.notional_usd for e in batch.executables] == [Decimal("25.00")] * 2
    m1, m2 = (e.metadata for e in batch.executables)
    assert m1["group"]["delta_usd"] == "0" and m1["pair_leg"] == 1 and m2["pair_leg"] == 2 and m2["compensates"] == "spot"
    assert m1["group"]["atomic_compensation"].startswith("IF_LEG2_FAILS") and m1["canary_clipped"] is True
    unbalanced = lambda s, b: s["legs"][1].update(notional_usd="999.99")  # noqa: E731
    assert code(one("SPOT_PERP_BASIS_CARRY_DN", unbalanced)) == "DELTA_NOT_BALANCED"
    assert code(one("XARB_DELTA_NEUTRAL", unbalanced)) == "DELTA_NOT_BALANCED"
    perp_on_cex = lambda s, b: s["legs"][0].update(market_type="PERP")  # noqa: E731
    assert code(one("SPOT_PERP_BASIS_CARRY_DN", perp_on_cex)) == "PAIR_SHAPE_INVALID"
    both_buy = lambda s, b: s["legs"][1].update(side="BUY", stop_price="95")  # noqa: E731
    assert code(one("SPOT_PERP_BASIS_CARRY_DN", both_buy)) == "PAIR_SIDES_MUST_OPPOSE"
    x = one("XARB_DELTA_NEUTRAL", cap="7.77")
    assert {e.intent.rail_id for e in x.executables} == {D.RAIL_HL, D.RAIL_CEX}
    buy = sum(e.intent.notional_usd for e in x.executables if e.intent.side == "BUY")
    sell = sum(e.intent.notional_usd for e in x.executables if e.intent.side == "SELL")
    assert buy == sell == Decimal("7.77")


def test_engine5_clmm_needs_verified_hedge_and_health_factor():
    assert one("V4_V5_CLMM_JIT_REFI").executables
    assert code(one("V4_V5_CLMM_JIT_REFI", lambda s, b: s.update(hedge_verified=False))) == "HEDGE_NOT_VERIFIED"
    assert code(one("V4_V5_CLMM_JIT_REFI", lambda s, b: s.pop("hedge_verified"))) == "HEDGE_NOT_VERIFIED"
    assert code(one("V4_V5_CLMM_JIT_REFI", lambda s, b: s.update(post_health_factor="1.49"))) == "HEALTH_FACTOR_BELOW_FLOOR"
    assert one("V4_V5_CLMM_JIT_REFI", lambda s, b: s.update(post_health_factor="1.50")).executables
    assert code(one("V4_V5_CLMM_JIT_REFI", lambda s, b: s.update(residual_delta_frac="0.06"))) == "RESIDUAL_DELTA_TOO_HIGH"
    no_hedge = lambda s, b: s.update(legs=s["legs"][:1])  # noqa: E731
    assert code(one("V4_V5_CLMM_JIT_REFI", no_hedge)) == "HEDGE_LEG_REQUIRED"
    jit = lambda ch: lambda s, b: s.update(vector="V5_JIT_LIQUIDITY", legs=s["legs"][:1], channel=ch)  # noqa: E731
    assert code(one("V4_V5_CLMM_JIT_REFI", jit("public_mempool"))) == "PUBLIC_MEMPOOL_REFUSED"
    ok = one("V4_V5_CLMM_JIT_REFI", jit("private_relay"))
    assert ok.executables[0].metadata["group"]["private_relay_only"] is True
    assert code(one("V4_V5_CLMM_JIT_REFI", lambda s, b: s.update(vector="V9"))) == "VECTOR_MISMATCH"
    assert code(one("strategies.peg_and_yield_arb", lambda s, b: s.pop("debt_free"))) == "INVALID_NUMBER"   # HF now required
    assert code(one("strategies.clmm_active_lp_engine", lambda s, b: s.update(protocol="hyperswap_v3"))) == "HEDGE_NOT_VERIFIED"


def test_mt5_and_hl_legs_need_a_protective_stop_on_the_losing_side():
    batch = one("GOLD_PAXG_TREND_CARRY")
    mt5 = [e for e in batch.executables if e.intent.rail_id == D.RAIL_MT5][0]
    assert mt5.metadata["stop_price"] is not None and mt5.metadata["rail_live_locked"] == "MT5_READ_ONLY_TESTER_DEMO_ONLY"
    no_sl = lambda s, b: s["legs"][1].pop("stop_price")  # noqa: E731
    assert code(one("GOLD_PAXG_TREND_CARRY", no_sl)) == "MT5_PROTECTIVE_SL_REQUIRED"
    wrong = lambda s, b: s["legs"][1].update(stop_price="2700")  # noqa: E731
    assert code(one("GOLD_PAXG_TREND_CARRY", wrong)) == "PROTECTIVE_STOP_WRONG_SIDE"
    assert code(one("GOLD_PAXG_TREND_CARRY", lambda s, b: s["legs"][0].pop("stop_price"))) == "PROTECTIVE_STOP_REQUIRED"
    assert code(one("GOLD_PAXG_TREND_CARRY", lambda s, b: s["legs"][0].update(stop_price="1000"))) == "PROTECTIVE_STOP_TOO_FAR"
    not_gold = lambda s, b: (s["legs"][1].update(symbol="EURUSD"), b.q("icmarkets:EURUSD", "2648", "2652"))  # noqa: E731
    assert code(one("GOLD_PAXG_TREND_CARRY", not_gold)) == "GOLD_SYMBOL_REQUIRED"
    not_xyz = lambda s, b: (s["legs"][0].update(symbol="BTC"), b.q("hyperliquid:BTC", "99.95", "100.05"))  # noqa: E731
    assert code(one("MACRO_ETF_RISK_PARITY_TREND", not_xyz)) == "HIP3_TRADFI_REQUIRED"
    assert code(one("MACRO_ETF_RISK_PARITY_TREND", lambda s, b: s["legs"][1].pop("stop_price"))) == "MT5_PROTECTIVE_SL_REQUIRED"


@pytest.mark.parametrize("flag", [{"rug_shield_veto": True}, {"honeypot": True}, {"bundled": True}, {"exit_required": "yes"},
                                  {"meme_shield_allowed": False}, {"risk_flags": ["mint_auth_active"]},
                                  {"risk_flags": ["HONEYPOT"]}, {"rug_shield_checked": False}, {"risk_flags": "HONEYPOT"}])
def test_bubloo_rug_shield_vetoes_every_flag(flag):
    assert code(one("BUBLOO_CLUSTER_AND_TAIL_PUTS", lambda s, b: s.update(flag))) in ("RUG_SHIELD_VETO", "RUG_SHIELD_UNCHECKED")
    assert code(one("meme_desk.sniper_engine", lambda s, b: s.update(flag))) in ("RUG_SHIELD_VETO", "RUG_SHIELD_UNCHECKED")


def test_bubloo_exact_three_tranche_ladder_and_pool_cap():
    batch = one("BUBLOO_CLUSTER_AND_TAIL_PUTS")
    e = batch.executables[0]
    g = e.metadata["group"]
    ask = Decimal("0.002") * Decimal("1.0005")
    assert g["entry_px"] == format(ask, "f") and Decimal(g["hard_stop_px"]) == (ask * Decimal("0.88")).quantize(Decimal("1E-10"))
    assert [(t["stage"], t["sell_frac"]) for t in g["tranches"]] == [
        ("TP1_QUICK_CASH", "0.40"), ("TP2_CORE_HARVEST", "0.35"), ("TP3_CHANDELIER_RUNNER", "0.25")]
    assert sum(Decimal(t["sell_frac"]) for t in g["tranches"]) == 1 and g["tranches"][2]["trail_from_peak_frac"] == "-0.08"
    assert Decimal(g["tranches"][0]["target_px"]) == (ask * Decimal("1.15")).quantize(Decimal("1E-10"))
    assert e.metadata["stop_price"] == g["hard_stop_px"] and g["private_relay_only"] is True
    assert code(one("BUBLOO_CLUSTER_AND_TAIL_PUTS", lambda s, b: s.update(pool_liquidity_usd="2499"))) == "BUBLOO_POOL_CAP_EXCEEDED"
    assert code(one("BUBLOO_CLUSTER_AND_TAIL_PUTS", lambda s, b: s.update(channel="public_mempool"))) == "PUBLIC_MEMPOOL_REFUSED"
    assert code(one("BUBLOO_CLUSTER_AND_TAIL_PUTS", lambda s, b: s.pop("sub_mode"))) == "BUBLOO_SUB_MODE_REQUIRED"


def _tail(funding="1000", premium="250", side="BUY", inst="BTC-25DEC26-60000-P", under="95000"):
    def mutate(s, b):
        s.update(sub_mode="TAIL_PUTS", realized_funding_usd=funding, expected_net_edge_bps="-40",
                 legs=[opt(b, inst, side, "put", underlying_price_usd=under, premium_usd=premium)])
    return mutate


def test_bubloo_tail_puts_funded_by_at_most_25pct_of_realized_funding():
    batch = one("BUBLOO_CLUSTER_AND_TAIL_PUTS", _tail(premium="250"))
    g = batch.executables[0].metadata["group"]
    assert g["premium_budget_usd"] == "250.00" and g["carry_drag_usd"] == "0" and batch.executables[0].intent.side == "BUY"
    assert batch.executables[0].intent.rail_id == D.RAIL_DERIBIT
    assert code(one("BUBLOO_CLUSTER_AND_TAIL_PUTS", _tail(premium="250.01"))) == "TAIL_HEDGE_BUDGET_EXCEEDED"
    assert code(one("BUBLOO_CLUSTER_AND_TAIL_PUTS", _tail(side="SELL"))) == "TAIL_PUTS_BUY_ONLY"
    assert code(one("BUBLOO_CLUSTER_AND_TAIL_PUTS", _tail(inst="BTC-25DEC26-60000-C"))) == "TAIL_PUTS_PUT_ONLY"
    assert code(one("BUBLOO_CLUSTER_AND_TAIL_PUTS", _tail(under="59000"))) == "TAIL_PUT_NOT_OTM"
    assert code(one("BUBLOO_CLUSTER_AND_TAIL_PUTS", _tail(funding="0"))) == "NON_POSITIVE_VALUE"


def test_micro_canary_clips_openings_never_reductions_halt_or_flatten():
    assert one("STACK_OMNI_ALL_PILLARS").intents[0].notional_usd == Decimal("25")
    assert one("STACK_OMNI_ALL_PILLARS", cap="50").intents[0].notional_usd == Decimal("50")
    for bad in ("50.01", "0", Decimal("50") * 2, 25.0, True, "NaN", "12.345"):
        with pytest.raises(ValueError):
            one("STACK_OMNI_ALL_PILLARS", cap=bad)
    ids = {one("STACK_OMNI_ALL_PILLARS", cap=c).intents[0].intent_id for c in ("5", "25", "50")}
    assert len(ids) == 1                                                       # the cap never changes the idempotent id
    scaled = D.TopProfitLiveDispatcher(mode=D.MODE_LIVE_MAINNET_SCALED)
    assert code(one("STACK_OMNI_ALL_PILLARS", dispatcher=scaled)) == "NOTIONAL_CAP_REQUIRED"
    big = one("STACK_OMNI_ALL_PILLARS", lambda s, b: s.update(max_notional_usd="400"), dispatcher=scaled)
    assert big.intents[0].notional_usd == Decimal("400.00") and big.executables[0].metadata["canary_clipped"] is True
    red = {"signal_id": "r1", "strategy_id": "STACK_OMNI_ALL_PILLARS", "action": "REDUCE", "network": "MAINNET", "cycle": 3,
           "legs": [{"leg": "x", "venue": "hyperliquid", "symbol": "BTC", "side": "SELL", "notional_usd": "5000"}]}
    flat = dict(red, signal_id="f1", action="FLATTEN")
    halt = {"action": "HALT", "strategy_id": "STACK_OMNI_ALL_PILLARS", "reason": "owner"}
    stale = Book()
    stale.q("hyperliquid:BTC", "100", "99", age_ms=10 ** 7)                    # crossed and stale: reductions never wait on it
    batch = build([red, flat, halt], state=stale.state(), cap="25")
    assert [i.notional_usd for i in batch.intents] == [Decimal("5000")] * 2 and all(i.reduce_only for i in batch.intents)
    assert batch.halt_requests[0]["action"] == "HALT" and batch.rejections == ()
    assert [e.metadata["action"] for e in batch.executables] == ["FLATTEN", "REDUCE"]           # tie: by signal id
    assert build([red], state={"network": "MAINNET"}).intents[0].notional_usd == Decimal("5000")   # no quote at all


@pytest.mark.parametrize("name", ["gold_sar.engine", "hl_mm_engine", "hl_mm.paper", "carry_maker24", "carry_maker_bounded",
                                  "strategies.carry_maker24", "strategies.stopgrid", "throne.strategies.breakout_strategy",
                                  "lead_lag", "funding_carry_harvest", "STOPGRID", "apex.strategies.spot_perp_basis"])
def test_retired_losers_blocked_on_open_never_on_reduce(name):
    book = Book()
    sig = base(name, "x1", [leg(book, D.RAIL_HL, "hyperliquid", "BTC", "BUY", tag="a")])
    assert code(build([sig], book)) == "RETIRED_LOSER_PERMANENTLY_BLOCKED"
    red = dict(sig, action="REDUCE", legs=[dict(sig["legs"][0], side="SELL", rail_id=D.RAIL_HL)])
    out = build([red], Book())
    assert out.rejections == () and out.intents[0].reduce_only is True
    assert out.executables[0].metadata["retired_loser_unwind"] is True


def test_every_retired_loser_name_is_blocked_and_family_override_cannot_launder():
    assert all(D.is_retired_loser(n) for n in D.PERMANENTLY_RETIRED_LOSERS) and len(D.PERMANENTLY_RETIRED_LOSERS) >= 80
    book = Book()
    sigs = [base(n, f"r{i}", [leg(book, D.RAIL_HL, "hyperliquid", f"R{i}", "BUY", tag="a")])
            for i, n in enumerate(sorted(D.PERMANENTLY_RETIRED_LOSERS))]
    batch = build(sigs, book)
    assert not batch.executables and {r["code"] for r in batch.rejections} == {"RETIRED_LOSER_PERMANENTLY_BLOCKED"}
    assert code(one("STACK_OMNI_ALL_PILLARS", lambda s, b: s.update(family="stopgrid"))) == "RETIRED_LOSER_PERMANENTLY_BLOCKED"


def test_bleeders_auto_blocked_sticky_and_fail_closed_never_on_reduce():
    assert code(one("alpha.liquidation_cascade_rebound")) == "BLEEDER_AUTO_BLOCKED"           # seeded -222.78
    assert code(one("LIQUIDATION_REBOUND")) == "BLEEDER_AUTO_BLOCKED"
    disp = D.TopProfitLiveDispatcher()

    def run(pnl, strategy="MOMENTUM_BREAKOUT", d=disp):
        book = Book()
        sig = make_signal(D.CATALOG[strategy], 3, book)
        return d.build_executable_batch([sig], book.state(family_net_pnl_usd={"MOMENTUM_BREAKOUT": pnl}), now_ms=NOW)

    assert run("-199.99").executables
    assert code(run("-200")) == "BLEEDER_AUTO_BLOCKED"
    assert code(run("500")) == "BLEEDER_AUTO_BLOCKED"                                          # sticky for the dispatcher's life
    assert disp.auto_blocked_bleeders["momentum_breakout"] == "-200"
    fresh = D.TopProfitLiveDispatcher()
    assert code(run(-200.0, d=fresh)) == "BLEEDER_AUTO_BLOCKED"                                # unreadable PnL fails closed
    assert fresh.auto_blocked_bleeders["momentum_breakout"] == "TELEMETRY_INVALID"
    red = {"signal_id": "r", "strategy_id": "alpha.liquidation_cascade_rebound", "action": "REDUCE", "network": "MAINNET",
           "cycle": 1, "legs": [{"leg": "x", "venue": "hyperliquid", "symbol": "ETH", "side": "SELL", "notional_usd": "75"}]}
    book = Book()
    opener = make_signal(D.CATALOG["STACK_OMNI_ALL_PILLARS"], 4, book)
    out = D.TopProfitLiveDispatcher().build_executable_batch([red, opener], book.state(family_net_pnl_usd=["bad"]), now_ms=NOW)
    assert [e.signal_id for e in out.executables] == ["r"] and out.executables[0].metadata["bleeder_unwind"] is True
    assert out.rejections[0]["code"] == "BLEEDER_TELEMETRY_INVALID"


@pytest.mark.parametrize("mutate,expect", [
    (lambda s, b: s.update(network="TESTNET"), "TESTNET_TARGET_REFUSED"),
    (lambda s, b: s.pop("network"), "TESTNET_TARGET_REFUSED"),
    (lambda s, b: s.update(network="mainnet"), "TESTNET_TARGET_REFUSED"),
    (lambda s, b: s.update(testnet=True), "TESTNET_TARGET_REFUSED"),
    (lambda s, b: s.update(demo="false"), "TESTNET_TARGET_REFUSED"),
    (lambda s, b: s.update(paper=1), "TESTNET_TARGET_REFUSED"),
    (lambda s, b: s["legs"][0].update(venue="hyperliquid_testnet"), "TESTNET_TARGET_REFUSED"),
    (lambda s, b: s["legs"][0].update(network="DEMO"), "TESTNET_TARGET_REFUSED"),
    (lambda s, b: b.quotes["hyperliquid:D7"].update(network="TESTNET"), "TESTNET_TARGET_REFUSED"),
    (lambda s, b: b.quotes["hyperliquid:D7"].update(testnet=True), "TESTNET_TARGET_REFUSED"),
])
def test_testnet_or_demo_target_always_refused(mutate, expect):
    assert code(one("STACK_OMNI_ALL_PILLARS", mutate)) == expect


def test_testnet_market_state_refuses_everything_but_halt():
    book = Book()
    sig = make_signal(D.CATALOG["STACK_OMNI_ALL_PILLARS"], 1, book)
    red = {"signal_id": "r", "strategy_id": "STACK_OMNI_ALL_PILLARS", "action": "REDUCE", "network": "MAINNET", "cycle": 1,
           "legs": [{"leg": "x", "venue": "hyperliquid", "symbol": "ETH", "side": "SELL", "notional_usd": "75"}]}
    halt = {"action": "HALT", "reason": "x"}
    for state in (dict(book.state(), network="TESTNET"), dict(book.state(), testnet=True), {"quotes": book.quotes}, "MAINNET"):
        batch = build([sig, red, halt], state=state)
        assert not batch.executables and len(batch.halt_requests) == 1 and len(batch.rejections) == 2
    assert not D.TopProfitLiveDispatcher().build_executable_batch(
        [sig], dict(book.state(), network="TESTNET", family_net_pnl_usd={"STACK_OMNI_ALL_PILLARS": "-999"}), now_ms=NOW).executables
    assert one("STACK_OMNI_ALL_PILLARS").executables                     # a testnet state never taught the bleeder book


@pytest.mark.parametrize("mutate,expect", [
    (lambda s, b: s["legs"][0].update(notional_usd=1000.0), "INVALID_NUMBER"),
    (lambda s, b: s["legs"][0].update(notional_usd=True), "INVALID_NUMBER"),
    (lambda s, b: s["legs"][0].update(notional_usd="NaN"), "INVALID_NUMBER"),
    (lambda s, b: s["legs"][0].update(notional_usd="Infinity"), "INVALID_NUMBER"),
    (lambda s, b: s["legs"][0].update(notional_usd=Decimal("-Infinity")), "INVALID_NUMBER"),
    (lambda s, b: s["legs"][0].update(notional_usd="-5"), "NON_POSITIVE_VALUE"),
    (lambda s, b: s["legs"][0].update(notional_usd="0"), "NON_POSITIVE_VALUE"),
    (lambda s, b: s["legs"][0].update(notional_usd="1.000000001"), "INVALID_NUMBER"),
    (lambda s, b: s["legs"][0].update(stop_price=95.0), "INVALID_NUMBER"),
    (lambda s, b: s["legs"][0].update(stop_price="0"), "NON_POSITIVE_VALUE"),
    (lambda s, b: s.update(expected_net_edge_bps=12.5), "INVALID_NUMBER"),
    (lambda s, b: s.update(expected_net_edge_bps="0"), "NON_POSITIVE_EXPECTED_EDGE"),
    (lambda s, b: s.update(expected_net_edge_bps="-3"), "NON_POSITIVE_EXPECTED_EDGE"),
    (lambda s, b: b.quotes["hyperliquid:D7"].update(bid=99.9), "INVALID_NUMBER"),
    (lambda s, b: b.quotes["hyperliquid:D7"].update(bid="-1"), "NON_POSITIVE_VALUE"),
    (lambda s, b: b.quotes["hyperliquid:D7"].update(recv_ms=NOW - 5_001), "STALE_QUOTE"),
    (lambda s, b: b.quotes["hyperliquid:D7"].update(recv_ms=NOW + 1_001), "FUTURE_QUOTE"),
    (lambda s, b: b.quotes["hyperliquid:D7"].update(recv_ms=float(NOW)), "INVALID_TIMESTAMP"),
    (lambda s, b: b.quotes["hyperliquid:D7"].update(bid="100.05", ask="100.05"), "CROSSED_OR_LOCKED_QUOTE"),
    (lambda s, b: b.quotes["hyperliquid:D7"].update(bid="100.10", ask="100.05"), "CROSSED_OR_LOCKED_QUOTE"),
    (lambda s, b: b.quotes.pop("hyperliquid:D7"), "MISSING_QUOTE"),
])
def test_floats_nan_inf_non_positive_and_bad_quotes_refused(mutate, expect):
    assert code(one("STACK_OMNI_ALL_PILLARS", mutate)) == expect


def test_quote_age_boundaries_and_bad_now():
    assert one("STACK_OMNI_ALL_PILLARS", lambda s, b: b.quotes["hyperliquid:D7"].update(recv_ms=NOW - 5_000)).executables
    assert one("STACK_OMNI_ALL_PILLARS", lambda s, b: b.quotes["hyperliquid:D7"].update(recv_ms=NOW + 1_000)).executables
    for bad in (float(NOW), True, 0, "1796200000000"):
        with pytest.raises(ValueError):
            build([], now=bad)
    with pytest.raises(TypeError):
        build({"signal_id": "x"})


def test_mev_private_relay_only_eight_of_eight_and_positive_net():
    batch = one("V2_HYPERLEND_LIQ_KEEPER")
    e = batch.executables[0]
    g = e.metadata["group"]
    assert g["net_profit_usd"] == "50" and g["private_relay_only"] is True and g["safety_gates"] == "8/8"
    assert e.expected_net_edge_bps == Decimal("500.0000")                                       # 50 / 1000 notional
    cases = [
        (lambda s, b: s.update(channel="public_mempool"), "PUBLIC_MEMPOOL_REFUSED"),
        (lambda s, b: s.update(channel="jito_bundle"), "PRIVATE_CHANNEL_REQUIRED"),
        (lambda s, b: s.pop("channel"), "PRIVATE_CHANNEL_REQUIRED"),
        (lambda s, b: s.update(safety_gates_passed=7), "SAFETY_GATES_INCOMPLETE"),
        (lambda s, b: s.update(safety_gates_passed=True), "SAFETY_GATES_INCOMPLETE"),
        (lambda s, b: s.update(safety_gates_blocked=1), "SAFETY_GATES_INCOMPLETE"),
        (lambda s, b: s.update(onchain_atomic_revert_check="true"), "ATOMIC_REVERT_CHECK_REQUIRED"),
        (lambda s, b: s.update(frontruns_user_tx=True), "HARD_LINE_1_REFUSED"),
        (lambda s, b: s.pop("pushes_oracle_source_price"), "HARD_LINE_1_REFUSED"),
        (lambda s, b: s.update(gross_profit_usd="10"), "NON_POSITIVE_NET_PROFIT"),
        (lambda s, b: s.update(min_net_profit_usd="50"), "NON_POSITIVE_NET_PROFIT"),
        (lambda s, b: s.update(gas_usd=4.0), "INVALID_NUMBER"),
        (lambda s, b: s.update(vector="V1_ATOMIC_DEX_ARB"), "VECTOR_MISMATCH"),
        (lambda s, b: s.update(chain="solana"), "CHAIN_NOT_ALLOWED"),
        (lambda s, b: s.update(tactic_tags=["Sandwich_Attack"]), "FORBIDDEN_TACTIC_REFUSED"),
        (lambda s, b: (s["legs"][0].update(venue="arbitrum"), b.q("arbitrum:ARB7/USDC", "99", "101")), "CHAIN_LEG_MISMATCH"),
    ]
    for mutate, expect in cases:
        assert code(one("V2_HYPERLEND_LIQ_KEEPER", mutate)) == expect, expect
    kamino = lambda s, b: s.update(flash_lender="kamino")  # noqa: E731
    assert code(one("V1_SOLANA_KAMINO_JITO_ARB", kamino)) == "KAMINO_ZERO_BP_UNVERIFIED"
    assert one("V1_SOLANA_KAMINO_JITO_ARB", lambda s, b: s.update(flash_lender="kamino", flash_fee_verified=True)).executables
    assert one("V1_SOLANA_KAMINO_JITO_ARB", lambda s, b: s.update(flash_lender="kamino", flash_fee_usd="0.5")).executables
    wrong_chain = lambda s, b: (s.update(chain="hyperevm", channel="private_relay"),  # noqa: E731
                                s["legs"][0].update(venue="hyperevm"), b.q("hyperevm:ARB7/USDC", "99", "101"))
    assert code(one("sol_jito_bot", wrong_chain)) == "CHAIN_NOT_ALLOWED"
    for bot in MEV.STANDALONE_BOTS:
        b = one(bot).executables[0]
        assert b.metadata["group"]["standalone_bot"] == bot and b.metadata["group"]["channel"] != "public_mempool"


def test_prediction_buy_only_calibrated_and_exact_dutch_book_edge():
    batch = one("POLYMARKET_DUTCH_BOOK")
    g = batch.executables[0].metadata["group"]
    assert g["structure"] == "DUTCH_BOOK_PARITY" and g["price_sum"] == "0.95" and g["brier_ece_calibrated"] is True
    assert batch.executables[0].expected_net_edge_bps == Decimal("526.3158")                  # (100 - 95) / 95
    assert [i.notional_usd for i in batch.intents] == [Decimal("22.5000"), Decimal("25.0000")]  # YES, NO: 50 shares each
    assert {e.metadata["qty"] for e in batch.executables} == {"50.00"}
    assert code(one("POLYMARKET_DUTCH_BOOK", lambda s, b: s.update(brier_ece_calibrated="yes"))) == "MODEL_NOT_CALIBRATED"
    assert code(one("POLYMARKET_DUTCH_BOOK", lambda s, b: s["legs"][0].update(side="SELL"))) == "OPENING_SELL_REFUSED"
    assert code(one("POLYMARKET_DUTCH_BOOK", lambda s, b: s.update(fee_buffer="0.05"))) == "DUTCH_BOOK_NO_EDGE"
    assert code(one("POLYMARKET_DUTCH_BOOK", lambda s, b: s["legs"][1].update(shares="99"))) == "DUTCH_BOOK_SHARES_UNEQUAL"
    assert code(one("POLYMARKET_DUTCH_BOOK", lambda s, b: s["legs"][1].update(limit_price="0.995"))) == "PRED_PRICE_OUT_OF_RANGE"
    assert code(one("POLYMARKET_DUTCH_BOOK", lambda s, b: s["legs"][1].update(fee_usd="6"))) == "PREDICTION_NO_EDGE"
    weak = lambda s, b: s["legs"][0].update(model_prob="0.40")  # noqa: E731
    assert code(one("strategies.prediction_market_arb", weak)) == "PREDICTION_NO_EDGE"
    red = {"signal_id": "r", "strategy_id": "POLYMARKET_DUTCH_BOOK", "action": "REDUCE", "network": "MAINNET", "cycle": 1,
           "legs": [{"leg": "x", "venue": "kalshi", "symbol": "RAIN:YES", "side": "BUY", "notional_usd": "10"}]}
    assert code(build([red])) == "REDUCE_MUST_BE_SELL"
    assert build([dict(red, legs=[dict(red["legs"][0], side="SELL")])]).intents[0].reduce_only is True


def test_carry_alo_weekend_beta_and_shizu_gates():
    assert one("FUNDING_CARRY_BINANCE_RANKED_FUSED").executables[0].metadata["group"]["time_in_force"] == "Alo"
    assert code(one("NATIVE_CARRY_ALO_MAKER", lambda s, b: s["legs"][0].update(post_only=False))) == "POST_ONLY_REQUIRED"
    assert code(one("NATIVE_CARRY_ALO_MAKER", lambda s, b: s["legs"][0].update(limit_price="100.05"))) == "POST_ONLY_WOULD_CROSS"
    assert code(one("NATIVE_CARRY_ALO_MAKER", lambda s, b: s.update(max_hold_s=86401))) == "CARRY_HOLD_UNBOUNDED"
    assert code(one("NATIVE_CARRY_ALO_MAKER", lambda s, b: s.pop("max_hold_s"))) == "CARRY_HOLD_UNBOUNDED"
    assert one("XYZ_WEEKEND_GAP_FADE_FILTERED", lambda s, b: s.update(book_capital_usd="4000")).executables     # 1000 = 25%
    assert code(one("XYZ_WEEKEND_GAP_FADE_FILTERED", lambda s, b: s.update(book_capital_usd="3999.99"))) \
        == "WEEKEND_FADE_STEP1_CAP_EXCEEDED"
    no_xyz = lambda s, b: (s["legs"][0].update(symbol="TSLA"), b.q("hyperliquid:TSLA", "99.95", "100.05"))  # noqa: E731
    assert code(one("XYZ_WEEKEND_GAP_FADE_FILTERED", no_xyz)) == "HIP3_XYZ_REQUIRED"
    bad_dex = lambda s, b: (s["legs"][0].update(symbol="abc:FOO"), b.q("hyperliquid:abc:FOO", "99.95", "100.05"))  # noqa: E731
    assert code(one("STACK_OMNI_ALL_PILLARS", bad_dex)) == "HIP3_DEX_NOT_ALLOWED"
    t = one("TOKEN_UNLOCK_CLIFF_SHORT_HEDGED")
    assert [(i.rail_id, i.side, i.notional_usd) for i in t.intents] == [(D.RAIL_HL, "SELL", Decimal("25.00")),
                                                                        (D.RAIL_CEX, "BUY", Decimal("12.50"))]
    assert code(one("TOKEN_UNLOCK_CLIFF_SHORT_HEDGED", lambda s, b: s.update(beta="0.6"))) == "BETA_HEDGE_UNBALANCED"
    sol = lambda s, b: (s["legs"][1].update(symbol="SOLUSDT"), b.q("binance:SOLUSDT", "99.95", "100.05"))  # noqa: E731
    assert code(one("TOKEN_UNLOCK_CLIFF_SHORT_HEDGED", sol)) == "BETA_HEDGE_SHAPE_INVALID"
    shizu = one("SHIZU_D1_SMART_EXTRACTOR").executables[0].metadata["group"]
    assert shizu["locked_profit_extraction"]["sweep_to_locked_vault_usd"] == "30.00" and shizu["gem_family"] == "SHIZU_D1_WICK_CONT"
    assert code(one("SHIZU_D1_SMART_EXTRACTOR", lambda s, b: s.update(gem="MOON"))) == "SHIZU_GEM_UNKNOWN"
    blocked = D.TopProfitLiveDispatcher()
    book = Book()
    sig = make_signal(D.CATALOG["SHIZU_D1_SMART_EXTRACTOR"], 2, book)
    out = blocked.build_executable_batch([sig], book.state(family_net_pnl_usd={"SHIZU_D1_WICK_CONT": "-300"}), now_ms=NOW)
    assert code(out) == "BLEEDER_AUTO_BLOCKED"                                     # the gem's own family is checked too


def test_catalog_and_format_refusals():
    book = Book()
    unknown = base("brand_new_idea", "u", [leg(book, D.RAIL_HL, "hyperliquid", "BTC", "BUY", tag="a")])
    assert code(build([unknown], book)) == "UNKNOWN_STRATEGY"
    wrong_rail = lambda s, b: (s["legs"][0].update(rail_id=D.RAIL_CEX, venue="binance", symbol="D7USDT"),  # noqa: E731
                               b.q("binance:D7USDT", "99.95", "100.05"))
    assert code(one("STACK_OMNI_ALL_PILLARS", wrong_rail)) == "RAIL_NOT_ALLOWED_FOR_STRATEGY"
    assert code(one("STACK_OMNI_ALL_PILLARS", lambda s, b: s["legs"][0].update(venue="binance"))) == "VENUE_NOT_ON_RAIL"
    assert code(one("STACK_OMNI_ALL_PILLARS", lambda s, b: s["legs"][0].update(side="buy"))) == "MALFORMED_SIGNAL"
    assert code(one("STACK_OMNI_ALL_PILLARS", lambda s, b: s.update(action="OPEN_BIG"))) == "MALFORMED_SIGNAL"
    assert code(one("STACK_OMNI_ALL_PILLARS", lambda s, b: s.update(legs=[]))) == "MALFORMED_SIGNAL"
    assert code(one("STACK_OMNI_ALL_PILLARS", lambda s, b: s.update(cycle=1.5))) == "MALFORMED_SIGNAL"
    s1 = make_signal(D.CATALOG["STACK_OMNI_ALL_PILLARS"], 1, book)
    batch = build([s1, dict(s1), "not a signal", None], book)
    assert [r["code"] for r in batch.rejections] == ["DUPLICATE_SIGNAL_ID", "MALFORMED_SIGNAL", "MALFORMED_SIGNAL"]
    assert len(batch.executables) == 1


def test_batch_is_deterministic_and_json_safe():
    signals, book = all_signals()
    a = build(signals, book).to_json()
    b = build(signals, book).to_json()
    assert a == b and len(a["batch_sha256"]) == 64 and a["counts"]["rejected_signals"] == len(BLEEDER_BLOCKED)
    assert a["testnet_allowed"] is False and a["live_order_capable"] is False
    assert sum(a["counts"]["by_priority"].values()) == len(a["intents"])
    ids = [i["intent_id"] for i in a["intents"]]
    assert len(ids) == len(set(ids))
    for row in a["intents"]:
        md = row["metadata"]
        assert md["network"] == "MAINNET" and md["notional_cap_usd"] == "25" and md["quote"]["fresh"] is True
        assert md["quote"]["age_ms"] <= md["quote"]["max_age_ms"] and row["intent_id"].startswith(f"tp{row['profit_priority']}o-")


def test_dispatch_batch_sends_halt_first_and_never_gates_it(tmp_path):
    book = Book()
    sig = make_signal(D.CATALOG["STACK_OMNI_ALL_PILLARS"], 1, book)
    batch = build([{"action": "HALT", "reason": "owner pressed HALT"}, sig], book)
    fl, rails = launcher(tmp_path, F.MODE_LIVE_OWNER_ARMED)
    out = D.TopProfitLiveDispatcher().dispatch_batch(fl, batch)
    assert len(out["halt_reports"]) == 1 and out["halt_reports"][0]["halt_latched"] is True
    assert (tmp_path / F.GLOBAL_HALT_NAME).exists() and fl.halted
    assert all(h.halts and h.flattens for h in rails.values())
    d = out["cycle"]["decisions"][0]
    assert d["status"] == "BLOCKED" and rails[D.RAIL_HL].submitted == []
    with pytest.raises(TypeError):
        D.TopProfitLiveDispatcher().dispatch_batch(object(), batch)

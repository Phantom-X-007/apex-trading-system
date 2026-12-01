"""Wave 26-G (Pure Lane B) tests:
  1. `hl_core_exec.select_alo_maker_limit` — exact-Decimal passive ALO BBO limit selector,
     fail-closed on crossed/locked/stale/non-finite books, and unconditional bypass on
     `reduce_only=True` / `HALT` / `FLATTEN`.
  2. `hl_core_exec.carry_sameday_gate_status` — fail-closed Phase-A readiness guard for
     `carry_sameday` (16:00/00:00 UTC slot coverage + coin overlap), read-only.
  3. `mainnet.pilot_cap_clipping_audit` — strictly read-only S01 pilot-shape diagnostic
     vs `pilot_twin`, surfaced in disarmed `--check`/`readiness` without changing `MAX_COIN`
     or blocking `HALT`/`FLATTEN`.
  4. `stack_testnet.testnet_carry_leverage_audit` — strictly read-only P1 diagnostic
     flagging `carry_mult > 2.0` (e.g. `CORE_CARRY_MULT = 5.0` = `3.33x` cited evidence)
     without mutating `CORE_CARRY_MULT` or risk limits.
"""
from __future__ import annotations

import ast
import copy
import json
from decimal import Decimal
from pathlib import Path

import pytest

from apex.desk.execution import Order
from apex.live import hl_core_exec as hx
from apex.live import mainnet as M
from apex.live import oms_switches as sw
from apex.live import stack_exec as se
from apex.live import stack_testnet as tn
from tests.test_mainnet import ADDR, NOW, FakeEx, fake_post, ready_cfg


# --------------------------------------------------------------------------- 1. ALO Maker-First Price Helper
def test_select_alo_maker_limit_passive_bbo_and_tick_alignment():
    # Exact on-tick passive BBO
    assert hx.select_alo_maker_limit(Decimal("100.00"), Decimal("100.05"), True, Decimal("0.01")) == Decimal("100.00")
    assert hx.select_alo_maker_limit(Decimal("100.00"), Decimal("100.05"), False, Decimal("0.01")) == Decimal("100.05")
    # Off-tick snaps strictly passive (floor for buy, ceil for sell) and never crosses opposing touch
    buy_px = hx.select_alo_maker_limit(Decimal("100.037"), Decimal("100.05"), True, Decimal("0.01"))
    sell_px = hx.select_alo_maker_limit(Decimal("100.00"), Decimal("100.012"), False, Decimal("0.01"))
    assert buy_px == Decimal("100.03") and isinstance(buy_px, Decimal)
    assert sell_px == Decimal("100.02") and isinstance(sell_px, Decimal)
    # Sub-tick spread: still strictly passive on tick grid
    assert hx.select_alo_maker_limit(Decimal("100.004"), Decimal("100.006"), True, Decimal("0.01")) == Decimal("100.00")
    assert hx.select_alo_maker_limit(Decimal("100.004"), Decimal("100.006"), False, Decimal("0.01")) == Decimal("100.01")
    # Accepts string / int / finite float and returns exact Decimal
    assert hx.select_alo_maker_limit("50.25", "50.50", True, "0.05") == Decimal("50.25")
    assert hx.select_alo_maker_limit(50.25, 50.50, False, 0.05) == Decimal("50.50")


def test_select_alo_maker_limit_repeating_decimal_precision_boundaries():
    # 0.8999...999 / 0.3 rounds to 3 in 28-digit Decimal division; post-condition guard keeps buy <= bid
    b = Decimal("0.8999999999999999999999999999")
    a = Decimal("1.0")
    px_buy = hx.select_alo_maker_limit(b, a, True, Decimal("0.3"))
    assert px_buy == Decimal("0.6") and px_buy <= b and px_buy < a
    # 0.9000...0001 / 0.3 rounds down to 3 in 28-digit Decimal division; post-condition guard keeps sell >= ask
    a2 = Decimal("0.9000000000000000000000000001")
    px_sell = hx.select_alo_maker_limit(Decimal("0.8"), a2, False, Decimal("0.3"))
    assert px_sell == Decimal("1.2") and px_sell >= a2 and px_sell > Decimal("0.8")


@pytest.mark.parametrize("is_buy", [True, False])
def test_select_alo_maker_limit_never_waits_passively_on_reduce_only_halt_or_flatten(is_buy):
    # CRITICAL INVARIANT: risk reductions and emergency states ALWAYS bypass passive ALO immediately
    assert hx.select_alo_maker_limit(Decimal("100.00"), Decimal("100.05"), is_buy, Decimal("0.01"), reduce_only=True) is None
    assert hx.select_alo_maker_limit(Decimal("100.00"), Decimal("100.05"), is_buy, Decimal("0.01"), halt=True) is None
    assert hx.select_alo_maker_limit(Decimal("100.00"), Decimal("100.05"), is_buy, Decimal("0.01"), flatten=True) is None
    # Even with broken/NaN book inputs, reduce_only/halt/flatten cleanly returns None without raising
    assert hx.select_alo_maker_limit(float("nan"), None, is_buy, Decimal("0"), reduce_only=True) is None
    assert hx.select_alo_maker_limit("bad", "bad", is_buy, "bad", flatten=True) is None


@pytest.mark.parametrize(
    "bid,ask,is_buy,tick,kw",
    [
        (Decimal("100.05"), Decimal("100.00"), True, Decimal("0.01"), {}),              # crossed book
        (Decimal("100.00"), Decimal("100.00"), True, Decimal("0.01"), {}),              # locked book
        (Decimal("100.00"), Decimal("100.00"), False, Decimal("0.01"), {}),             # locked book sell
        (Decimal("0"), Decimal("100.00"), True, Decimal("0.01"), {}),                   # zero bid
        (Decimal("-1"), Decimal("100.00"), True, Decimal("0.01"), {}),                  # negative bid
        (Decimal("100.00"), Decimal("100.05"), True, Decimal("0"), {}),                 # zero tick
        (Decimal("100.00"), Decimal("100.05"), True, Decimal("-0.01"), {}),             # negative tick
        (Decimal("0.005"), Decimal("0.01"), True, Decimal("0.01"), {}),                 # buy floors to 0
        (Decimal("NaN"), Decimal("100.05"), True, Decimal("0.01"), {}),                 # Decimal NaN
        (Decimal("sNaN"), Decimal("100.05"), True, Decimal("0.01"), {}),                # signaling NaN
        (Decimal("100.00"), Decimal("Infinity"), False, Decimal("0.01"), {}),           # Inf ask
        (float("nan"), 100.05, True, 0.01, {}),                                         # float NaN
        (100.00, float("inf"), False, 0.01, {}),                                        # float Inf
        (True, Decimal("100.05"), True, Decimal("0.01"), {}),                           # bool bid
        (Decimal("100.00"), Decimal("100.05"), 1, Decimal("0.01"), {}),                 # non-bool is_buy
        (Decimal("100.00"), Decimal("100.05"), None, Decimal("0.01"), {}),              # None is_buy
        (None, Decimal("100.05"), True, Decimal("0.01"), {}),                           # missing bid
        ("bad", Decimal("100.05"), True, Decimal("0.01"), {}),                          # malformed string
        (Decimal("1e20"), Decimal("1e20") + Decimal("1"), True, Decimal("0.01"), {}),   # overflow guard
        (Decimal("100.00"), Decimal("100.05"), True, Decimal("1e-20"), {}),             # huge tick ratio
        (Decimal("100.00"), Decimal("100.05"), True, Decimal("0.01"), {"book_age_s": Decimal("5.01")}),    # stale book
        (Decimal("100.00"), Decimal("100.05"), True, Decimal("0.01"), {"book_age_s": Decimal("-0.1")}),    # negative age
        (Decimal("100.00"), Decimal("100.05"), True, Decimal("0.01"), {"book_age_s": float("nan")}),       # NaN age
        (Decimal("100.00"), Decimal("100.05"), True, Decimal("0.01"), {"max_book_age_s": Decimal("2")}),   # missing age when cap set
    ],
)
def test_select_alo_maker_limit_fails_closed(bid, ask, is_buy, tick, kw):
    assert hx.select_alo_maker_limit(bid, ask, is_buy, tick, **kw) is None


def test_select_alo_maker_limit_fresh_book_and_idempotency():
    r1 = hx.select_alo_maker_limit(Decimal("100.00"), Decimal("100.05"), True, Decimal("0.01"), book_age_s=Decimal("5.0"))
    r2 = hx.select_alo_maker_limit(Decimal("100.00"), Decimal("100.05"), True, Decimal("0.01"), book_age_s=Decimal("5.0"))
    assert r1 == Decimal("100.00") and r1 == r2


# --------------------------------------------------------------------------- 2. carry_sameday Phase-A Coverage Gate
def test_carry_sameday_gate_status_home_pc_blocked_and_tokyo_ready():
    # Home PC scalar 37% coverage -> BLOCKED
    home = hx.carry_sameday_gate_status(Decimal("0.37"), 0)
    assert home["status"] == "BLOCKED" and home["ready"] is False and home["owner_go_required"] is True
    assert home["effective_coverage"] == Decimal("0.37") and home["coin_overlap"] == 0
    assert len(home["reasons"]) == 2

    # Home PC slot mapping: 08:00 awake, 16:00 & 00:00 asleep -> BLOCKED even with overlap >= 10
    home_slots = hx.carry_sameday_gate_status(
        {"00:00": Decimal("0.00"), "08:00": Decimal("0.98"), "16:00": Decimal("0.00")},
        coin_overlap=25,
    )
    assert home_slots["status"] == "BLOCKED" and home_slots["ready"] is False
    assert home_slots["effective_coverage"] == Decimal("0.00")
    assert any("00:00" in r and "16:00" in r for r in home_slots["reasons"])

    # Tokyo VPS at exact threshold -> READY (still requires explicit owner go)
    tokyo_exact = hx.carry_sameday_gate_status(Decimal("0.90"), 10)
    assert tokyo_exact["status"] == "READY" and tokyo_exact["ready"] is True
    assert tokyo_exact["owner_go_required"] is True and tokyo_exact["reasons"] == []

    # Tokyo VPS per-slot coverage (UTC labels normalized) -> READY
    tokyo_slots = hx.carry_sameday_gate_status(
        {"00:00 UTC": Decimal("0.95"), "08:00 UTC": Decimal("0.97"), "16:00 UTC": Decimal("0.92")},
        coin_overlap=42,
    )
    assert tokyo_slots["status"] == "READY" and tokyo_slots["ready"] is True
    assert tokyo_slots["effective_coverage"] == Decimal("0.92")
    assert tokyo_slots["slot_coverage"] == {"00:00": Decimal("0.95"), "08:00": Decimal("0.97"), "16:00": Decimal("0.92")}


@pytest.mark.parametrize(
    "cov,overlap,kw",
    [
        (Decimal("0.8999"), 20, {}),                                                      # below 90% bar
        (Decimal("0.95"), 9, {}),                                                         # below overlap 10
        ({"08:00": Decimal("0.99")}, 20, {}),                                             # missing 00:00 & 16:00
        ({"00:00": Decimal("0.95"), "08:00": Decimal("0.99")}, 20, {}),                   # missing 16:00
        ({"16:00": Decimal("0.95"), "08:00": Decimal("0.99")}, 20, {}),                   # missing 00:00
        ({"00:00": Decimal("0.95"), "16:00": Decimal("0.95"), "08:00": Decimal("0.80")}, 20, {}),  # one slot low
        ({"16:00": Decimal("0.95"), "16:00 UTC": Decimal("0.95"), "00:00": Decimal("0.95")}, 20, {}),  # duplicate slot
        ({}, 20, {}),                                                                     # empty slot map
        (Decimal("NaN"), 20, {}),                                                         # NaN coverage
        (Decimal("sNaN"), 20, {}),                                                        # sNaN coverage
        (Decimal("Infinity"), 20, {}),                                                    # Inf coverage
        (Decimal("-0.01"), 20, {}),                                                       # negative coverage
        (Decimal("1.01"), 20, {}),                                                        # > 100% coverage
        (None, 20, {}),                                                                   # missing coverage
        (True, 20, {}),                                                                   # bool coverage
        (Decimal("0.95"), True, {}),                                                      # bool overlap
        (Decimal("0.95"), -1, {}),                                                        # negative overlap
        (Decimal("0.95"), 10.5, {}),                                                      # non-int float overlap
        (Decimal("0.95"), Decimal("10.5"), {}),                                           # non-int Decimal overlap
        (Decimal("0.95"), None, {}),                                                      # missing overlap
        (Decimal("0.95"), 20, {"min_coverage": Decimal("0")}),                            # invalid min_coverage
        (Decimal("0.95"), 20, {"min_coverage": Decimal("NaN")}),                          # NaN min_coverage
        (Decimal("0.95"), 20, {"min_overlap": 0}),                                        # invalid min_overlap
        (Decimal("0.95"), 20, {"min_overlap": True}),                                     # bool min_overlap
    ],
)
def test_carry_sameday_gate_status_fails_closed(cov, overlap, kw):
    res = hx.carry_sameday_gate_status(cov, overlap, **kw)
    assert res["status"] == "BLOCKED" and res["ready"] is False and res["owner_go_required"] is True
    assert res["reasons"]


# --------------------------------------------------------------------------- 3. S01 Pilot Cap Clipping Audit (mainnet.py)
def test_pilot_cap_clipping_audit_s01_27_of_32_and_boundaries():
    # S01 real-world shape: 27/32 carry legs exceed 5% per-coin cap (84.375% >= 50%)
    targets_s01 = {f"C{i:02d}": (Decimal("0.08") if i % 2 == 0 else Decimal("-0.07")) for i in range(27)}
    targets_s01.update({f"S{i:02d}": Decimal("0.03") for i in range(5)})
    targets_s01["FLAT"] = Decimal("0")  # zero-weight leg excluded from active total_count
    snap = copy.deepcopy(targets_s01)

    res = M.pilot_cap_clipping_audit(targets_s01, per_coin_cap=Decimal("0.05"))
    assert targets_s01 == snap  # strictly read-only, no mutation
    assert res["status"] == "WARN" and res["advisory_warning"] is True and res["read_only"] is True
    assert res["clipped_count"] == 27 and res["total_count"] == 32
    assert res["clipped_fraction"] == Decimal("27") / Decimal("32") == Decimal("0.84375")
    assert "S01" in res["warning"] and "pilot_twin" in res["warning"]

    # Exact 50% boundary (16/32) -> advisory warning fires
    at_50 = {f"A{i:02d}": Decimal("0.0501") for i in range(16)} | {f"B{i:02d}": Decimal("0.05") for i in range(16)}
    r50 = M.pilot_cap_clipping_audit(at_50)
    assert r50["clipped_count"] == 16 and r50["total_count"] == 32
    assert r50["clipped_fraction"] == Decimal("0.5") and r50["status"] == "WARN" and r50["advisory_warning"] is True

    # Just below 50% (15/32) and exact +/-0.05 cap NOT counted as clipped -> OK
    below_50 = {f"A{i:02d}": Decimal("-0.06") for i in range(15)} | {f"B{i:02d}": (Decimal("0.05") if i % 2 == 0 else Decimal("-0.05")) for i in range(17)}
    r47 = M.pilot_cap_clipping_audit(below_50)
    assert r47["clipped_count"] == 15 and r47["total_count"] == 32
    assert r47["status"] == "OK" and r47["advisory_warning"] is False and r47["warning"] is None

    # Envelope schema (`hl_core_targets.json` with `binance_sleeve_perps`) and empty targets
    env_res = M.pilot_cap_clipping_audit({"as_of": "2026-11-29", "binance_sleeve_perps": {"BTC": Decimal("0.09"), "ETH": Decimal("0.02")}})
    assert env_res["clipped_count"] == 1 and env_res["total_count"] == 2 and env_res["status"] == "WARN"
    empty_res = M.pilot_cap_clipping_audit({})
    assert empty_res["status"] == "OK" and empty_res["total_count"] == 0 and empty_res["clipped_fraction"] == Decimal("0")


@pytest.mark.parametrize(
    "targets,kw",
    [
        ({"BTC": Decimal("NaN"), "ETH": Decimal("0.02")}, {}),
        ({"BTC": float("inf")}, {}),
        ({"BTC": True}, {}),
        ({"BTC": "not-a-num"}, {}),
        ("not-a-mapping", {}),
        ({"binance_sleeve_perps": "not-a-mapping"}, {}),
        ({"BTC": Decimal("0.08")}, {"per_coin_cap": Decimal("0")}),
        ({"BTC": Decimal("0.08")}, {"per_coin_cap": Decimal("NaN")}),
        ({"BTC": Decimal("0.08")}, {"warn_fraction": Decimal("0")}),
        ({"BTC": Decimal("0.08")}, {"scale": Decimal("-1")}),
    ],
)
def test_pilot_cap_clipping_audit_fails_closed(targets, kw):
    res = M.pilot_cap_clipping_audit(targets, **kw)
    assert res["status"] == "INVALID" and res["advisory_warning"] is True and res["read_only"] is True
    assert res["warning"]


def test_mainnet_readiness_surfaces_s01_audit_readonly_and_never_blocks_halt_or_flatten(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ready_cfg()
    M.set_config({"cap_usd": 5000.0})
    # Write hl_core_targets.json where 3x carry (2*3 = 6x on raw 0.5x file) clips all 4 legs (> 5%)
    tpath = tmp_path / "hl_core_targets.json"
    tpath.write_text(json.dumps({
        "as_of": "2026-11-29",
        "binance_sleeve_perps": {"BTC": 0.02, "ETH": -0.02, "SOL": 0.02, "AVAX": -0.02},
        "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0},
    }), encoding="utf-8")
    monkeypatch.setattr(hx, "TARGETS", tpath)
    cfg = {**M.config(), "runner": "stack_core"}

    r = M.readiness(NOW, fake_post(), cfg=cfg, save=False)
    assert "pilot_clipping_audit" in r
    assert r["pilot_clipping_audit"]["status"] == "WARN"
    assert r["pilot_clipping_audit"]["clipped_count"] == 4 and r["pilot_clipping_audit"]["total_count"] == 4
    assert M.MAX_COIN == 0.05  # live cap untouched
    # Armed readiness skips the disarmed preflight audit
    M._save(M.ARMED, {"at": NOW.isoformat(), "host": M.host_id()})
    assert "pilot_clipping_audit" not in M.readiness(NOW, fake_post(), cfg=cfg, save=False)

    # Risk reductions under HALT/FLATTEN remain completely unblockable
    monkeypatch.setattr(M, "sent_price", lambda ex, sym, mid, side, slippage=None: mid)
    v = M.MainnetVenue(FakeEx(), ADDR, 5000.0, fake_post())
    monkeypatch.setattr(v, "real_account", lambda: (5000.0, {"BTC": 0.01}, 0.1))
    M.HALT.write_text("halt", encoding="utf-8")
    M.FLATTEN.parent.mkdir(parents=True, exist_ok=True)
    M.FLATTEN.write_text("flatten", encoding="utf-8")
    assert v.submit(Order("BTC", -1, 0.001, True, 100000.0, "0x" + "f" * 32)).ok


# --------------------------------------------------------------------------- 4. P1 Testnet Carry Leverage Audit (stack_testnet.py)
def test_testnet_carry_leverage_audit_flags_p1_without_modifying_core_carry_mult():
    before = se.CORE_CARRY_MULT
    # Default reads stack_exec.CORE_CARRY_MULT (5.0 -> 3.33x of 1.5x cited evidence -> P1 WARN)
    rep = tn.testnet_carry_leverage_audit()
    assert se.CORE_CARRY_MULT == before == 5.0  # strictly read-only
    assert rep["status"] == "WARN" and rep["code"] == "P1_UNTESTED_CARRY_LEVERAGE"
    assert rep["p1_warning"] is True and rep["read_only"] is True
    assert rep["carry_mult"] == Decimal("5.0")
    assert rep["evidence_ratio"] == Decimal("5.0") / Decimal("1.5")
    assert "P1" in rep["warning"] and "3.33x" in rep["warning"]

    # Boundary: <= 2.0 OK, > 2.0 WARN
    ok_20 = tn.testnet_carry_leverage_audit(Decimal("2.0"))
    assert ok_20["status"] == "OK" and ok_20["p1_warning"] is False and ok_20["warning"] is None
    ok_15 = tn.testnet_carry_leverage_audit(Decimal("1.5"))
    assert ok_15["status"] == "OK" and ok_15["evidence_ratio"] == Decimal("1")
    warn_201 = tn.testnet_carry_leverage_audit(Decimal("2.01"))
    assert warn_201["status"] == "WARN" and warn_201["p1_warning"] is True and "P1" in warn_201["warning"]

    # Idempotency
    assert tn.testnet_carry_leverage_audit(Decimal("5.0")) == rep


@pytest.mark.parametrize(
    "mult,kw",
    [
        (Decimal("0"), {}),
        (Decimal("-2"), {}),
        (Decimal("NaN"), {}),
        (Decimal("sNaN"), {}),
        (Decimal("Infinity"), {}),
        (float("nan"), {}),
        (True, {}),
        (False, {}),
        ("bad", {}),
        (Decimal("1.5"), {"max_tested_mult": Decimal("0")}),
        (Decimal("1.5"), {"evidence_base_mult": Decimal("-1")}),
        (Decimal("1.5"), {"evidence_base_mult": Decimal("NaN")}),
    ],
)
def test_testnet_carry_leverage_audit_fails_closed(mult, kw):
    rep = tn.testnet_carry_leverage_audit(mult, **kw)
    assert rep["status"] == "INVALID" and rep["p1_warning"] is True and rep["read_only"] is True
    assert rep["warning"]


# --------------------------------------------------------------------------- 5. Lane B Purity & Protected Defaults
def test_lane_b_modules_have_zero_offline_research_imports_and_defaults_unchanged():
    forbidden = ("apex.strategies", "apex.options", "apex.carry_sameday_and_glide_study", "apex.ops_reconcile")
    for rel in ("apex/live/hl_core_exec.py", "apex/live/mainnet.py", "apex/live/stack_testnet.py"):
        tree = ast.parse(Path(rel).read_text(encoding="utf-8"), filename=rel)
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module)
        assert not any(imp.startswith(f) for imp in imports for f in forbidden), (rel, imports)

    # Protected live defaults remain untouched
    assert M.MAX_COIN == 0.05 and M.MAINNET_CORE_CARRY_MULT == 3.0 and se.CORE_CARRY_MULT == 5.0
    # OMS switches: exactly the owner's 2026-12-01 launch posture, 19 of 21 ON, nothing else changed
    off = {k for k in dir(sw) if k.isupper() and isinstance(getattr(sw, k), bool) and getattr(sw, k) is False}
    on = {k for k in dir(sw) if k.isupper() and isinstance(getattr(sw, k), bool) and getattr(sw, k) is True}
    assert off == {"STAGGER_FULL_PASS", "TESTNET_HALT_PER_ORDER"} and len(on) == 19


# --------------------------------------------------------------------------- 6. Cross-Model Lane B Review Regressions (Findings 1-5)
def test_finding1_s01_readonly_purity_rejects_corrupt_bak_and_duplicate_keys(tmp_path, monkeypatch):
    from apex import fsutil
    monkeypatch.chdir(tmp_path)
    ready_cfg()
    M.set_config({"cap_usd": 5000.0})
    notify_calls = []
    monkeypatch.setattr(fsutil, "_tell_corrupt", lambda *a, **k: notify_calls.append((a, k)))

    tpath = tmp_path / "hl_core_targets.json"
    bak = tmp_path / "hl_core_targets.json.bak"
    corrupt_mark = tmp_path / "hl_core_targets.json.corrupt"
    monkeypatch.setattr(hx, "TARGETS", tpath)
    cfg = {**M.config(), "runner": "stack_core"}

    # (a) Truncated primary WITH valid .bak -> MUST NOT fall back to .bak, write .corrupt, or invoke notify
    tpath.write_text('{"as_of": "2026-11-29", "binance_sleeve_perps": {"BTC": 0.001', encoding="utf-8")
    bak.write_text(json.dumps({"as_of": "2026-11-29", "binance_sleeve_perps": {"BTC": 0.001}}), encoding="utf-8")
    r_with_bak = M.readiness(NOW, fake_post(), cfg=cfg, save=False)
    assert "pilot_clipping_audit" in r_with_bak
    assert r_with_bak["pilot_clipping_audit"]["status"] == "INVALID"
    assert r_with_bak["pilot_clipping_audit"]["advisory_warning"] is True
    assert not corrupt_mark.exists() and notify_calls == []

    # (b) Truncated primary WITHOUT .bak -> MUST still surface INVALID (never drop the audit key)
    bak.unlink()
    r_no_bak = M.readiness(NOW, fake_post(), cfg=cfg, save=False)
    assert "pilot_clipping_audit" in r_no_bak
    assert r_no_bak["pilot_clipping_audit"]["status"] == "INVALID"
    assert not corrupt_mark.exists() and notify_calls == []

    # (c) Duplicate keys {"BTC": NaN, "BTC": 0.001} and {"BTC": 0.09, "BTC": 0.001} -> INVALID
    for raw_json in (
        '{"as_of": "2026-11-29", "binance_sleeve_perps": {"BTC": NaN, "BTC": 0.001}}',
        '{"as_of": "2026-11-29", "binance_sleeve_perps": {"BTC": 0.09, "BTC": 0.001}}',
    ):
        tpath.write_text(raw_json, encoding="utf-8")
        r_dup = M.readiness(NOW, fake_post(), cfg=cfg, save=False)
        assert r_dup["pilot_clipping_audit"]["status"] == "INVALID", raw_json
        assert not corrupt_mark.exists() and notify_calls == []


def test_finding2_s01_uses_active_runner_target_file_and_handles_zero_carry_mult(tmp_path, monkeypatch):
    from apex.live import dynamic
    monkeypatch.chdir(tmp_path)
    ready_cfg()
    M.set_config({"cap_usd": 5000.0})

    core_path = tmp_path / "hl_core_targets.json"
    combo_path = tmp_path / "stack_n_targets.json"
    # hl_core_targets has tiny non-clipping legs; stack_n_targets has heavy legs that clip at carry=1.0 (2x)
    core_path.write_text(json.dumps({"as_of": "2026-11-29", "binance_sleeve_perps": {"BTC": 0.001}}), encoding="utf-8")
    combo_path.write_text(json.dumps({"as_of": "2026-11-29", "binance_sleeve_perps": {"BTC": 0.04, "ETH": -0.04}}), encoding="utf-8")
    monkeypatch.setattr(hx, "TARGETS", core_path)
    monkeypatch.setattr(se, "TARGETS_N", combo_path)

    # Default runner stack_combo MUST read stack_n_targets.json (0.04 * 2 * 1.0 = 0.08 > 0.05 -> 2/2 clipped WARN)
    monkeypatch.setattr(dynamic, "mainnet_shares", lambda: {"carry": 1.0, "sleeves": {"trend": 0.5}, "proposals": []})
    r_combo = M.readiness(NOW, fake_post(), cfg={**M.config(), "runner": "stack_combo"}, save=False)
    assert r_combo["pilot_clipping_audit"]["status"] == "WARN"
    assert r_combo["pilot_clipping_audit"]["clipped_count"] == 2 and r_combo["pilot_clipping_audit"]["total_count"] == 2

    # carry_mult == 0.0 MUST evaluate with scale=Decimal("0") (0 clipped legs, OK), NOT fall back to 1.0
    monkeypatch.setattr(dynamic, "mainnet_shares", lambda: {"carry": 0.0, "sleeves": {}, "proposals": []})
    r_zero = M.readiness(NOW, fake_post(), cfg={**M.config(), "runner": "stack_combo"}, save=False)
    assert r_zero["pilot_clipping_audit"]["status"] == "OK"
    assert r_zero["pilot_clipping_audit"]["clipped_count"] == 0 and r_zero["pilot_clipping_audit"]["total_count"] == 0
    assert r_zero["pilot_clipping_audit"]["advisory_warning"] is False

    # Direct pilot_cap_clipping_audit with scale=Decimal("0") stays OK on valid legs and INVALID on NaN legs
    assert M.pilot_cap_clipping_audit({"BTC": Decimal("0.09")}, scale=Decimal("0"))["status"] == "OK"
    assert M.pilot_cap_clipping_audit({"BTC": Decimal("NaN")}, scale=Decimal("0"))["status"] == "INVALID"


def test_finding3_alo_exact_high_precision_tick_overflow_and_zero_max_age():
    # Exact 28-digit tick: 9 * 0.1234567890123456789012345678 = 1.1111111011111111101111111102 (29 sig digits, NO truncation!)
    tick = Decimal("0.1234567890123456789012345678")
    buy_px = hx.select_alo_maker_limit("1.12", "1.20", True, tick)
    assert buy_px == Decimal("1.1111111011111111101111111102")
    assert buy_px <= Decimal("1.12") and buy_px < Decimal("1.20")
    sell_px = hx.select_alo_maker_limit("1.12", "1.20", False, tick)
    assert sell_px == Decimal("1.2345678901234567890123456780")
    assert sell_px >= Decimal("1.20") and sell_px > Decimal("1.12")

    # Extreme negative exponent tick MUST fail closed cleanly without raising decimal.Overflow
    assert hx.select_alo_maker_limit("1.00", "1.05", True, "1e-1000000") is None
    assert hx.select_alo_maker_limit("1.00", "1.05", False, Decimal("1e-1000000")) is None

    # max_book_age_s == 0 MUST fail closed (require max_book_age_s > 0)
    assert hx.select_alo_maker_limit("1.00", "1.05", True, "0.01", book_age_s=0, max_book_age_s=0) is None
    assert hx.select_alo_maker_limit("1.00", "1.05", True, "0.01", book_age_s=0, max_book_age_s=Decimal("5")) == Decimal("1.00")


def test_finding4_carry_sameday_gate_rejects_unicode_digits_and_malformed_suffixes():
    # Unicode superscript digit "²" (.isdigit() is True, int("²") raises ValueError) MUST return BLOCKED without raising
    res_uni = hx.carry_sameday_gate_status({"²": "0.95", "16:00": "0.95"}, 10)
    assert res_uni["status"] == "BLOCKED" and res_uni["ready"] is False

    # Chained suffix "00:00ZUTC" MUST be rejected fail-closed as BLOCKED
    res_zutc = hx.carry_sameday_gate_status({"00:00ZUTC": "0.95", "16:00": "0.95"}, 10)
    assert res_zutc["status"] == "BLOCKED" and res_zutc["ready"] is False

    # Giant Decimal coin_overlap MUST fail closed without hanging
    res_big = hx.carry_sameday_gate_status(Decimal("0.95"), Decimal("1e1000000"))
    assert res_big["status"] == "BLOCKED" and res_big["ready"] is False

    # Canonical ASCII slot formats pass cleanly
    for pair in ({"00": "0.95", "16": "0.95"}, {"00:00Z": "0.95", "16:00Z": "0.95"}, {"00:00 UTC": "0.95", "16:00 UTC": "0.95"}):
        ok = hx.carry_sameday_gate_status(pair, 10)
        assert ok["status"] == "READY" and ok["ready"] is True, pair


def test_finding5_testnet_carry_leverage_audit_catches_decimal_overflow():
    rep = tn.testnet_carry_leverage_audit(Decimal("5"), evidence_base_mult=Decimal("1e-1000000"))
    assert rep["status"] == "INVALID" and rep["p1_warning"] is True and rep["evidence_ratio"] is None and rep["read_only"] is True
    rep2 = tn.testnet_carry_leverage_audit(Decimal("1e1000000"))
    assert rep2["status"] == "INVALID" and rep2["p1_warning"] is True and rep2["evidence_ratio"] is None and rep2["read_only"] is True


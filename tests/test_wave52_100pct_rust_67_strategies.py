"""Wave 52-5 (Pure Lane A) verification suite:
100% Rust-Kernel Coverage Across All 74/74 Active Strategies (Closing the Last 4 Non-Rust
Strategies) + Bit-Exact Python Fallbacks + Native Wave 33 Overlays + Causal prefix_sha256 Proofs.

Covers:
1. Universal Strategy Registry (`apex/universal_strategy_infra_adapter.py`):
   - 74/74 (100.00%) active strategies Rust-kernel backed (`python_reference_active_count == 0`).
   - Zero PY_DECIMAL-only active strategies remain; every `rust_kernel_ids` entry is a valid
     Wave 32-C fleet kernel accepted by `apex/app/data.py::_FLEET_ALL_RUST_KERNELS`.
   - Honest AST detection (synthetic modules without `RUST_KERNELS` stay Python reference).
   - Preserves all Wave 33-B, Wave 33-E, and Wave 51-4 live-rail invariants, seals, and viewer safety.
2. All 4 upgraded strategies:
   - `apex/strategies/mt5_macro_fx_commodities_engine.py`
   - `apex/strategies/options_vol_surface.py`
   - `apex/strategies/rough_vol_variance_arb.py`
   - `apex/strategies/synthetic_parity_arb.py`
   Each verified for:
   - Constitutional safety (`PAPER_SHADOW_ONLY=True`, `LIVE_ORDER_CAPABLE=False`, zero `apex.live`).
   - Native Wave 33 overlay markers, schema, domain vetoes, fail-closed validation, and
     unconditional risk-reduction immunity (`reduce_only`, `HALT`, `FLATTEN`).
   - Compiled Rust fast-path execution (`apex.core_bridge` / `apex_core`) with startup self-parity
     canary AND 0-tolerance bit-exact equality against the exact Python fallback (and `APEX_RUST_CORE=0`).
   - Fail-closed rejection of drifted/tampered/flaky Rust kernels (never trusting a bad kernel).
   - Causal lookahead-shuffling `prefix_sha256` invariance + leaky negative control (with exact
     Rust-vs-Python `prefix_sha256` equality and FIPS 180-4 SHA-256 verification).
"""
from __future__ import annotations

import ast
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from apex import core_bridge
from apex import universal_strategy_infra_adapter as USIA
from apex.app import data as APP_DATA
from apex.strategies import mt5_macro_fx_commodities_engine as MT5
from apex.strategies import options_vol_surface as OVS
from apex.strategies import rough_vol_variance_arb as RV
from apex.strategies import synthetic_parity_arb as SPA
from tests.test_live_reachability import audit_live_lab_boundary

ROOT = Path(__file__).resolve().parents[1]
RUST_BUILT = core_bridge._core is not None and os.environ.get("APEX_RUST_CORE", "1") != "0"
needs_rust = pytest.mark.skipif(not RUST_BUILT, reason="compiled apex_core wheel is not built in this environment")

UPGRADED_FOUR = (
    ("strategies.mt5_macro_fx_commodities_engine", MT5, ("jito_ev", "hl_alo")),
    ("strategies.options_vol_surface", OVS, ("jito_ev", "hl_alo")),
    ("strategies.rough_vol_variance_arb", RV, ("jito_ev", "hl_alo")),
    ("strategies.synthetic_parity_arb", SPA, ("jito_ev", "hl_alo", "mc_sui_deepbook_clob")),
)


@pytest.fixture(autouse=True)
def _clean_rust_bindings():
    """Ensure every test starts and ends with clean module-level Rust bridge bindings."""
    for _, mod, _ in UPGRADED_FOUR:
        mod.unbind_rust_kernel_bridge()
    yield
    for _, mod, _ in UPGRADED_FOUR:
        mod.unbind_rust_kernel_bridge()


class _DriftedBridge:
    """Adversarial bridge whose Rust kernels disagree with the exact Python twins."""

    def __init__(self, *, break_kernel: str = "pairwise_sum") -> None:
        self._break_kernel = break_kernel
        self._core = self

    def available(self) -> bool:
        return True

    def version(self) -> str:
        return "0.1.0-drifted"

    def _f8(self, x: Any) -> bytes:
        return core_bridge._f8(x)

    def pairwise_sum(self, buf: bytes) -> float:
        # Without a built apex_core (the CI runner compiles no Rust), use the bit-exact Python twin: a 0.0 stand-in made every
        # drifted bridge fail the pairwise_sum canary first, so the kernel a test meant to break was never reached.
        if core_bridge._core is not None:
            base = float(core_bridge._core.pairwise_sum(buf))
        else:
            base = SPA._spa_py_pairwise_sum(np.frombuffer(buf, dtype="<f8").tolist())
        return base + (1.0 if self._break_kernel == "pairwise_sum" else 0.0)

    def _speed_route(self, name: str):
        if name == "hl_alo":
            if self._break_kernel == "hl_alo":
                return (lambda *a: "999999"), "rust"
            return (lambda b, a, buy, t, sf, md: core_bridge.fast_hl_alo_maker_price(b, a, buy, t, sf, md)), "rust"
        if name == "jito_ev":
            if self._break_kernel == "jito_ev":
                return (lambda *a: (True, 42)), "rust"
            return (lambda g, c1, c2, c3, fl: core_bridge.fast_jito_ev_lamports(g, c1, c2, c3, fl)), "rust"
        return None, "unsupported"

    def _mc_route(self, name: str):
        if name == "sui_deepbook_clob":
            if self._break_kernel == "mc_sui_deepbook_clob":
                return (lambda amt, pool: (0, 0, 999999, 1, 1, False)), "rust"
            return (lambda amt, pool: core_bridge._mc_sui_deepbook_clob_quote_py(amt, pool)), "rust"
        return None, "unsupported"


class _FlakyRuntimeBridge:
    """Passes startup parity canary, then raises RuntimeError once armed on live calls."""

    def __init__(self) -> None:
        self.armed = False
        self._core = self

    def available(self) -> bool:
        return True

    def version(self) -> str:
        return "0.1.0-flaky"

    def _f8(self, x: Any) -> bytes:
        return core_bridge._f8(x)

    def pairwise_sum(self, buf: bytes) -> float:
        if self.armed:
            raise RuntimeError("injected runtime pairwise_sum fault")
        arr = np.frombuffer(buf, dtype="<f8").tolist()
        return MT5._mt5_py_pairwise_sum(arr)

    def _speed_route(self, name: str):
        if name == "hl_alo":
            def _hl(b, a, buy, t, sf, md):
                if self.armed:
                    raise RuntimeError("injected runtime hl_alo fault")
                return MT5._mt5_py_hl_alo_maker_price(b, a, buy, t, sf, md)
            return _hl, "rust"
        if name == "jito_ev":
            def _je(g, c1, c2, c3, fl):
                if self.armed:
                    raise RuntimeError("injected runtime jito_ev fault")
                return MT5._mt5_py_jito_ev(g, c1, c2, c3, fl)
            return _je, "rust"
        return None, "unsupported"

    def _mc_route(self, name: str):
        if name == "sui_deepbook_clob":
            def _clob(amt, pool):
                if self.armed:
                    raise RuntimeError("injected runtime clob fault")
                return SPA._spa_py_deepbook_clob_quote(amt, pool)
            return _clob, "rust"
        return None, "unsupported"


# ---------------------------------------------------------------------------
# 1. Universal Registry: 100% Rust-Backed Active Strategies (74/74, 0 Non-Rust)
# ---------------------------------------------------------------------------


def test_universal_registry_reports_100pct_rust_backed_zero_non_rust_active() -> None:
    snap = USIA.build_universal_strategy_registry_snapshot(ROOT)
    assert USIA.verify_registry_snapshot(snap) is True
    assert USIA.find_viewer_safety_violations(snap) == []

    summary = snap["summary"]
    # Wave 62: pinned to the curated catalog's own counts (fails naming any scanned module without a catalog row).
    pins = USIA.catalog_derived_counts(ROOT)
    n_active = pins["active_strategy_count"]
    assert summary["total_modules"] == pins["total_modules"]
    assert summary["active_strategy_count"] == n_active
    assert summary["rust_kernel_backed_active_count"] == n_active
    assert summary["python_reference_active_count"] == 0
    assert summary["rust_kernel_backed_active_pct"] == "100.00"
    assert summary["all_active_rust_kernel_backed"] is True
    assert summary["all_active_fully_covered"] is True
    # Preserves Wave 51-4 live-rail fields verbatim
    assert summary["active_with_live_rail_count"] == n_active
    assert summary["active_missing_live_rail_count"] == 0
    assert summary["active_live_rail_coverage_pct"] == "100.00"
    assert summary["live_rails_covered_count"] == 7
    assert summary["all_rails_disarmed_by_default"] is True
    # Mt5 overlay adds +1 native Wave 33 overlay (66 -> 67)
    assert summary["wave33_native_overlay_count"] >= 67

    fleet_set = set(APP_DATA._FLEET_ALL_RUST_KERNELS)
    assert set(USIA.RUST_KERNEL_IDS) == fleet_set
    for kernels in USIA.STRATEGY_RUST_KERNELS.values():
        assert set(kernels) <= fleet_set

    active = [row for row in snap["strategies"] if row["is_active_strategy"]]
    assert len(active) == n_active
    non_rust = [row for row in active if not row["rust_kernel_ids"] or row["rust_path"] != "RUST_KERNEL"]
    assert non_rust == [], f"Found remaining non-Rust active strategies: {[r['strategy_id'] for r in non_rust]}"

    by_id = {row["strategy_id"]: row for row in snap["strategies"]}
    for sid, _, expected_kernels in UPGRADED_FOUR:
        row = by_id[sid]
        assert row["is_active_strategy"] is True
        assert row["lifecycle_status"] == USIA.STATUS_NATIVE
        assert row["rust_path"] == "RUST_KERNEL"
        assert tuple(row["rust_kernel_ids"]) == expected_kernels
        assert set(row["rust_kernel_ids"]) <= fleet_set
        assert row["has_wave33_native_overlay"] is True
        assert "WAVE33_INFRA_UPGRADED" in row["wave33_overlay_markers"]
        assert "apply_wave33_infra_overlay" in row["wave33_overlay_markers"]
        assert USIA.UPG_RUST in row["native_hooks_detected"]
        assert USIA.UPG_CAUSAL in row["native_hooks_detected"]
        assert row["infra_upgrade_sources"][USIA.UPG_RUST] == USIA.SRC_NATIVE
        assert row["infra_upgrade_sources"][USIA.UPG_CAUSAL] == USIA.SRC_NATIVE
        assert row["live_order_capable"] is False


def test_registry_honesty_synthetic_module_without_rust_kernels_stays_python(tmp_path: Path) -> None:
    strat = tmp_path / "apex" / "strategies"
    strat.mkdir(parents=True)
    (strat / "plain_option_idea.py").write_text(
        '"""Plain option research without Rust bindings."""\ndef run():\n    return 1\n',
        encoding="utf-8",
    )
    snap = USIA.build_universal_strategy_registry_snapshot(tmp_path, include_proof=False)
    assert USIA.verify_registry_snapshot(snap) is True
    assert snap["summary"]["rust_kernel_backed_active_count"] == 0
    assert snap["summary"]["python_reference_active_count"] == 1
    assert snap["summary"]["all_active_rust_kernel_backed"] is False
    row = snap["strategies"][0]
    assert row["rust_path"] == USIA.PYTHON_REFERENCE_PATH
    assert row["rust_kernel_ids"] == []


def test_universal_wrapper_tickets_carry_rust_kernels_for_upgraded_four() -> None:
    now = USIA.SAMPLE_NOW_MS
    tel_deribit = USIA.InfraTelemetry(
        now_ms=now,
        telemetry_ts_ms=now - 5_000,
        btc_price=Decimal("96000"),
        btc_ma200=Decimal("90000"),
        r2_box_stress_bp=Decimal("35"),
        bocpd_changepoint_prob=Decimal("0.1"),
        conformal_halfwidth_bps=Decimal("3"),
        vpin=Decimal("0.20"),
        execution_style="TAKER",
    )
    tel_mt5 = USIA.InfraTelemetry(
        now_ms=now,
        telemetry_ts_ms=now - 5_000,
        btc_price=Decimal("96000"),
        btc_ma200=Decimal("90000"),
        r2_box_stress_bp=Decimal("35"),
        bocpd_changepoint_prob=Decimal("0.1"),
        conformal_halfwidth_bps=Decimal("3"),
        vpin=Decimal("0.20"),
        execution_style="TAKER",
        mt5_account_mode="DEMO",
    )
    cases = (
        ("strategies.mt5_macro_fx_commodities_engine", "XAUUSD", "icmarkets_mt5_demo", Decimal("2650"), tel_mt5, ("jito_ev", "hl_alo")),
        ("strategies.options_vol_surface", "BTC", "deribit", Decimal("96000"), tel_deribit, ("jito_ev", "hl_alo")),
        ("strategies.rough_vol_variance_arb", "BTC", "deribit", Decimal("96000"), tel_deribit, ("jito_ev", "hl_alo")),
        ("strategies.synthetic_parity_arb", "BTC", "deribit", Decimal("96000"), tel_deribit, ("jito_ev", "hl_alo", "mc_sui_deepbook_clob")),
    )
    for sid, sym, venue, px, tel, expected_kernels in cases:
        sig = USIA.UniversalSignal(
            symbol=sym,
            raw_weight=Decimal("0.25"),
            expected_edge_bps=Decimal("30"),
            price=px,
            atr_pct=Decimal("0.02"),
            venue=venue,
            strategy_id=sid,
            signal_ts_ms=now - 1_000,
        )
        ticket = USIA.apply_universal_infra_to_signal(sig, tel)
        assert ticket["decision"] == USIA.DECISION_APPROVED, (sid, ticket["reject_codes"])
        assert ticket["rust_path"] == "RUST_KERNEL"
        assert tuple(ticket["rust_kernel_ids"]) == expected_kernels
        assert ticket["paper_shadow_only"] is True
        assert ticket["live_order_capable"] is False


# ---------------------------------------------------------------------------
# 2. Constitutional Constants, Zero apex.live, & FIPS 180-4 SHA-256 Parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("sid,mod,expected_kernels", UPGRADED_FOUR, ids=[c[0] for c in UPGRADED_FOUR])
def test_constitutional_metadata_and_zero_live_imports(sid: str, mod: Any, expected_kernels: tuple[str, ...]) -> None:
    assert mod.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert mod.PAPER_SHADOW_ONLY is True
    assert mod.LIVE_ORDER_CAPABLE is False
    assert mod.live_order_capable is False
    assert mod.WAVE33_INFRA_UPGRADED is True
    assert mod.WAVE33_OVERLAY_MODULE == sid.rsplit(".", 1)[-1]
    assert mod.WAVE33_OVERLAY_SCHEMA == f"apex.wave33.{mod.WAVE33_OVERLAY_MODULE}.v1"
    assert mod.WAVE33_OVERLAY_EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert mod.WAVE33_OVERLAY_LIVE_ORDER_CAPABLE is False
    assert set(mod.RUST_KERNELS) == set(expected_kernels)
    assert set(mod.RUST_KERNELS) <= set(USIA.RUST_KERNEL_IDS)
    assert callable(mod.apply_wave33_infra_overlay)
    assert callable(mod.prove_wave33_causality)
    assert callable(mod.bind_rust_kernel_bridge)
    assert callable(mod.unbind_rust_kernel_bridge)
    assert callable(mod.verify_rust_kernel_parity)
    assert callable(mod.rust_kernel_status)

    src_path = Path(mod.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("apex.live")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("apex.live")


def test_live_reachability_clean_and_pure_sha256_matches_hashlib() -> None:
    assert audit_live_lab_boundary(ROOT) == []
    vectors = (
        b"",
        b"abc",
        b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq",
        b"apex-wave52-5-causal-prefix-proof-" * 17,
    )
    for payload in vectors:
        expected = hashlib.sha256(payload).hexdigest()
        assert OVS._ovs_pure_sha256_hex(payload) == expected
        assert RV._rv_pure_sha256_hex(payload) == expected
        assert SPA._spa_pure_sha256_hex(payload) == expected


# ---------------------------------------------------------------------------
# 3. Strategy #1: mt5_macro_fx_commodities_engine Rust Fast-Path + Wave 33
# ---------------------------------------------------------------------------


@needs_rust
def test_mt5_rust_fast_path_zero_tolerance_parity_and_overlay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APEX_RUST_CORE", raising=False)
    bind_res = MT5.bind_rust_kernel_bridge(core_bridge)
    assert bind_res["parity_verified"] is True
    assert bind_res["rust_kernel_used"] is True
    assert bind_res["engine"] == "rust"
    assert bind_res["vectors_checked"] >= 10
    assert MT5.rust_kernel_status()["engine"] == "rust"

    # Build >128-bar OHLC series to exercise recursive Rust pairwise_sum branch too
    n = 160
    closes = [2500.0 + 18.0 * math.sin(i * 0.13) + 0.45 * i for i in range(n)]
    highs = [c + 12.5 + 3.0 * abs(math.cos(i * 0.21)) for i, c in enumerate(closes)]
    lows = [c - 11.0 - 2.5 * abs(math.sin(i * 0.17)) for i, c in enumerate(closes)]

    rust_res = MT5.compute_mt5_atr_superatr_trend_zscore_fast(highs, lows, closes, use_rust=True)
    py_res = MT5.compute_mt5_atr_superatr_trend_zscore_fast(highs, lows, closes, use_rust=False)
    assert rust_res["engine"] == "rust" and rust_res["rust_kernel_used"] is True
    assert py_res["engine"] == "python" and py_res["rust_kernel_used"] is False
    for key in (
        "last_close", "atr", "atr_fast", "atr_slow", "super_atr", "atr_pct", "super_atr_pct",
        "atr4x_stop_pct", "trend_log_ret", "rolling_mean_ret", "rolling_std_ret",
        "ret_zscore", "trend_vol_z", "trend_signal",
    ):
        assert rust_res[key] == py_res[key], f"0-tolerance parity drift on MT5.{key}"

    # Passive quote snapping (hl_alo) + exact integer micro-bp edge gate (jito_ev)
    for is_buy in (True, False):
        q_rust = MT5.evaluate_mt5_passive_quote_and_edge_fast(
            best_bid="2650.12",
            best_ask="2650.48",
            is_buy=is_buy,
            tick="0.01",
            gross_edge_bp="14.5",
            half_spread_bp="0.80",
            commission_side_bp="0.35",
            slippage_bp="0.60",
            sig_figs=5,
            max_decimals=2,
            use_rust=True,
        )
        q_py = MT5.evaluate_mt5_passive_quote_and_edge_fast(
            best_bid="2650.12",
            best_ask="2650.48",
            is_buy=is_buy,
            tick="0.01",
            gross_edge_bp="14.5",
            half_spread_bp="0.80",
            commission_side_bp="0.35",
            slippage_bp="0.60",
            sig_figs=5,
            max_decimals=2,
            use_rust=False,
        )
        assert q_rust["engine"] == "rust" and q_rust["rust_kernel_used"] is True
        assert q_py["engine"] == "python" and q_py["rust_kernel_used"] is False
        assert q_rust["passive_price"] == q_py["passive_price"]
        assert q_rust["edge_passed"] == q_py["edge_passed"] is True
        assert q_rust["net_edge_ubp"] == q_py["net_edge_ubp"]
        assert q_rust["net_edge_bp"] == q_py["net_edge_bp"] == "12.7500"

    # Native Wave 33 overlay: Rust vs Python parity, DEMO guard, vetoes, and risk-reduction immunity
    now = 1_796_000_000_000
    good_tel = {
        "observed_at_ms": now - 500,
        "account_mode": "DEMO",
        "server": "ICMarketsSC-Demo01",
        "price": Decimal("2650"),
        "atr_pct": Decimal("0.02"),
        "side": 1,
        "btc_price": Decimal("96000"),
        "btc_ma200": Decimal("90000"),
        "box_stress_bp": Decimal("40"),
        "gross_edge_bp": Decimal("18"),
        "half_spread_bp": Decimal("0.80"),
        "commission_side_bp": Decimal("0.35"),
        "slippage_bp": Decimal("0.60"),
    }
    ov_rust = MT5.apply_wave33_infra_overlay(good_tel, now_ms=now, use_rust=True)
    ov_py = MT5.apply_wave33_infra_overlay(good_tel, now_ms=now, use_rust=False)
    assert ov_rust["allowed"] is True and ov_rust["engine"] == "rust" and ov_rust["rust_kernel_used"] is True
    assert ov_py["allowed"] is True and ov_py["engine"] == "python" and ov_py["rust_kernel_used"] is False
    for k in ("allowed", "reason", "regime", "size_multiplier", "stop_distance_pct", "stop_price_reference", "net_edge_bp"):
        assert ov_rust[k] == ov_py[k]
    assert ov_rust["stop_distance_pct"] == "0.08000000"  # 4 * 0.02
    assert ov_rust["net_edge_bp"] == "14.5000"  # 18 - 2*(0.80+0.35+0.60)

    # Vetoes: live MT5, Drift, O4, weekend, negative net edge, stale, NaN, live=True
    assert MT5.apply_wave33_infra_overlay({**good_tel, "account_mode": "LIVE"}, now_ms=now)["reason"] == "MT5_DEMO_REQUIRED"
    assert MT5.apply_wave33_infra_overlay({**good_tel, "server": "ICMarketsSC-Live01"}, now_ms=now)["reason"] == "MT5_DEMO_REQUIRED"
    assert MT5.apply_wave33_infra_overlay({**good_tel, "drift_veto": True}, now_ms=now)["reason"] == "DRIFT_BLOCKED"
    assert MT5.apply_wave33_infra_overlay({**good_tel, "o4_veto": True}, now_ms=now)["reason"] == "O4_VETO"
    assert MT5.apply_wave33_infra_overlay({**good_tel, "is_weekend": True}, now_ms=now)["reason"] == "WEEKEND_ENTRY_FREEZE"
    assert MT5.apply_wave33_infra_overlay({**good_tel, "gross_edge_bp": Decimal("3.0")}, now_ms=now)["reason"] == "NONPOSITIVE_NET_EDGE"
    assert MT5.apply_wave33_infra_overlay({**good_tel, "observed_at_ms": now - 9_999}, now_ms=now)["reason"] == "STALE_TELEMETRY"
    assert MT5.apply_wave33_infra_overlay({**good_tel, "price": Decimal("NaN")}, now_ms=now)["reason"] == "INVALID_TELEMETRY"
    with pytest.raises(PermissionError):
        MT5.apply_wave33_infra_overlay(good_tel, now_ms=now, live=True)

    # Risk-reduction immunity bypasses missing/hostile telemetry
    for rr_kw in ({"reduce_only": True}, {"action": "HALT"}, {"action": "FLATTEN"}):
        rr = MT5.apply_wave33_infra_overlay(None, now_ms=None, **rr_kw)
        assert rr["allowed"] is True and rr["reason"] == "RISK_REDUCTION" and rr["risk_reduction_bypass"] is True

    # Environment switch APEX_RUST_CORE=0 immediately routes to exact Python with 0-tolerance parity
    monkeypatch.setenv("APEX_RUST_CORE", "0")
    env_off = MT5.compute_mt5_atr_superatr_trend_zscore_fast(highs, lows, closes, use_rust=True)
    assert env_off["engine"] == "python" and env_off["rust_kernel_used"] is False
    assert env_off["atr"] == rust_res["atr"] and env_off["trend_signal"] == rust_res["trend_signal"]


# ---------------------------------------------------------------------------
# 4. Strategy #2: options_vol_surface Rust Fast-Path + SVI Arbitrage-Free Intact
# ---------------------------------------------------------------------------


@needs_rust
def test_options_vol_surface_rust_fast_path_parity_and_svi_no_arb(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APEX_RUST_CORE", raising=False)
    bind_res = OVS.bind_rust_kernel_bridge(core_bridge)
    assert bind_res["parity_verified"] is True
    assert bind_res["rust_kernel_used"] is True
    assert bind_res["engine"] == "rust"

    # Calibrate an arbitrage-free SVI slice and verify SVI checks stay 100% intact
    forward = 95_000.0
    tte = 30.0 / 365.0
    true_params = OVS.SVIParams(a=0.025, b=0.08, rho=-0.35, m=0.0, sigma=0.18)
    ks = np.linspace(-0.35, 0.35, 11)
    strikes = forward * np.exp(ks)
    mkt_ivs = np.sqrt(np.asarray(OVS.svi_total_variance(ks, true_params), dtype=np.float64) / tte)
    cal = OVS.calibrate_svi_slice(strikes, forward, tte, mkt_ivs)
    assert cal["butterfly_no_arb"] is True

    returns = [0.018 * math.sin(i * 0.27) + 0.006 * math.cos(i * 0.53) for i in range(150)]
    rust_ewma = OVS.fast_ewma_vol_and_surface_variance(
        returns, lam=0.94, svi_params=cal["params"], use_rust=True
    )
    py_ewma = OVS.fast_ewma_vol_and_surface_variance(
        returns, lam=0.94, svi_params=cal["params"], use_rust=False
    )
    assert rust_ewma["engine"] == "rust" and rust_ewma["rust_kernel_used"] is True
    assert py_ewma["engine"] == "python" and py_ewma["rust_kernel_used"] is False
    assert rust_ewma["svi_butterfly_check"]["no_arbitrage"] is True
    for k in (
        "realized_var_period", "realized_var_ann", "realized_vol_ann",
        "ewma_var_period", "ewma_var_ann", "ewma_vol_ann", "svi_mean_total_var",
    ):
        assert rust_ewma[k] == py_ewma[k], f"0-tolerance parity drift on OVS.{k}"

    q_rust = OVS.fast_option_quote_and_vrp_gate(
        best_bid="0.0415",
        best_ask="0.0425",
        is_buy=False,
        tick="0.0005",
        gross_vrp_bp="20.01",
        wing_cost_bp="7.10",
        venue_fee_bp="3.00",
        slip_bp="0.50",
        use_rust=True,
    )
    q_py = OVS.fast_option_quote_and_vrp_gate(
        best_bid="0.0415",
        best_ask="0.0425",
        is_buy=False,
        tick="0.0005",
        gross_vrp_bp="20.01",
        wing_cost_bp="7.10",
        venue_fee_bp="3.00",
        slip_bp="0.50",
        use_rust=False,
    )
    assert q_rust["engine"] == "rust" and q_rust["rust_kernel_used"] is True
    assert q_rust["passive_price"] == q_py["passive_price"] == "0.0425"
    assert q_rust["vrp_passed"] == q_py["vrp_passed"] is True
    assert q_rust["net_vrp_ubp"] == q_py["net_vrp_ubp"]
    assert q_rust["net_vrp_bp"] == q_py["net_vrp_bp"] == "9.41"


# ---------------------------------------------------------------------------
# 5. Strategy #3: rough_vol_variance_arb Rust Fast-Path Parity
# ---------------------------------------------------------------------------


@needs_rust
def test_rough_vol_variance_arb_rust_fast_path_zero_tolerance_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APEX_RUST_CORE", raising=False)
    bind_res = RV.bind_rust_kernel_bridge(core_bridge)
    assert bind_res["parity_verified"] is True
    assert bind_res["rust_kernel_used"] is True
    assert bind_res["engine"] == "rust"

    rv_series = [0.52 + 0.14 * math.sin(i * 0.43) + 0.05 * math.cos(i * 1.17) for i in range(180)]
    rust_rv = RV.fast_realized_variance_and_rough_vol_scaling(rv_series, lags=(1, 2, 4, 8, 16), use_rust=True)
    py_rv = RV.fast_realized_variance_and_rough_vol_scaling(rv_series, lags=(1, 2, 4, 8, 16), use_rust=False)
    assert rust_rv["engine"] == "rust" and rust_rv["rust_kernel_used"] is True
    assert py_rv["engine"] == "python" and py_rv["rust_kernel_used"] is False
    for k in (
        "mean_realized_var", "mean_realized_vol", "hurst_h", "hurst_by_q",
        "regime", "skew_power_exponent", "calendar_skew_hedge_ratio",
    ):
        assert rust_rv[k] == py_rv[k], f"0-tolerance parity drift on RV.{k}"

    q_rust = RV.fast_variance_swap_ev_and_tick_gate(
        best_bid="1280.25",
        best_ask="1284.75",
        is_buy=True,
        tick="0.25",
        gross_var_edge_bp="48.5",
        replication_spread_bp="12.0",
        wing_cap_cost_bp="8.5",
        fee_drag_bp="3.0",
        use_rust=True,
    )
    q_py = RV.fast_variance_swap_ev_and_tick_gate(
        best_bid="1280.25",
        best_ask="1284.75",
        is_buy=True,
        tick="0.25",
        gross_var_edge_bp="48.5",
        replication_spread_bp="12.0",
        wing_cap_cost_bp="8.5",
        fee_drag_bp="3.0",
        use_rust=False,
    )
    assert q_rust["engine"] == "rust" and q_rust["rust_kernel_used"] is True
    assert q_rust["passive_price"] == q_py["passive_price"]
    assert q_rust["ev_passed"] == q_py["ev_passed"] is True
    assert q_rust["net_edge_ubp"] == q_py["net_edge_ubp"]
    assert q_rust["net_edge_bp"] == q_py["net_edge_bp"] == "25"


# ---------------------------------------------------------------------------
# 6. Strategy #4: synthetic_parity_arb Rust Fast-Path Parity (Parity + Box + CLOB)
# ---------------------------------------------------------------------------


@needs_rust
def test_synthetic_parity_arb_rust_fast_path_zero_tolerance_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APEX_RUST_CORE", raising=False)
    bind_res = SPA.bind_rust_kernel_bridge(core_bridge)
    assert bind_res["parity_verified"] is True
    assert bind_res["rust_kernel_used"] is True
    assert bind_res["engine"] == "rust"

    for box_side, prem in (("BUY", "23"), ("SELL", "27.5")):
        r_res = SPA.fast_parity_and_box_spread_kernel(
            best_bid="2495.5",
            best_ask="2500.5",
            is_buy=(box_side == "BUY"),
            tick="0.5",
            strike_low="100",
            strike_high="125.1",
            box_premium_usd=prem,
            box_side=box_side,
            option_fees_usd="0.2",
            financing_cost_usd="0.3",
            unwind_cost_usd="0.1",
            tte_years=0.25,
            use_rust=True,
        )
        p_res = SPA.fast_parity_and_box_spread_kernel(
            best_bid="2495.5",
            best_ask="2500.5",
            is_buy=(box_side == "BUY"),
            tick="0.5",
            strike_low="100",
            strike_high="125.1",
            box_premium_usd=prem,
            box_side=box_side,
            option_fees_usd="0.2",
            financing_cost_usd="0.3",
            unwind_cost_usd="0.1",
            tte_years=0.25,
            use_rust=False,
        )
        assert r_res["engine"] == "rust" and r_res["rust_kernel_used"] is True
        assert p_res["engine"] == "python" and p_res["rust_kernel_used"] is False
        for k in (
            "passive_price", "box_payoff_usd", "gross_parity_usd", "gross_cashflow_sum",
            "net_parity_uusd", "net_parity_usd", "parity_passed", "implied_box_rate_apr",
        ):
            assert r_res[k] == p_res[k], f"0-tolerance parity drift on SPA.{k} ({box_side})"
        assert r_res["parity_passed"] is True

    # Q64.64 CLOB level-walking kernel (mc_sui_deepbook_clob) parity on buy & sell
    q_one = 1 << 64
    for sell_base, amt, lvls in (
        (True, 650, ((3 * q_one, 400), (2 * q_one, 500))),
        (False, 1_800, ((q_one, 500), (2 * q_one, 600))),
    ):
        c_rust = SPA.fast_clob_level_walk_kernel(
            amount_in=amt, levels=lvls, sell_base=sell_base, taker_fee_ppm=500, lot_size=10, min_size=10, use_rust=True
        )
        c_py = SPA.fast_clob_level_walk_kernel(
            amount_in=amt, levels=lvls, sell_base=sell_base, taker_fee_ppm=500, lot_size=10, min_size=10, use_rust=False
        )
        assert c_rust["engine"] == "rust" and c_rust["rust_kernel_used"] is True
        assert c_py["engine"] == "python" and c_py["rust_kernel_used"] is False
        for k in ("amount_in_used", "fee", "amount_out", "levels_used", "last_price_q64", "book_exhausted"):
            assert c_rust[k] == c_py[k], f"0-tolerance parity drift on SPA CLOB.{k}"


# ---------------------------------------------------------------------------
# 7. Adversarial Fail-Closed Tests: Drifted Canary & Runtime Kernel Faults
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_kernel", ("pairwise_sum", "hl_alo", "jito_ev"))
@pytest.mark.parametrize("sid,mod,_", UPGRADED_FOUR, ids=[c[0] for c in UPGRADED_FOUR])
def test_drifted_rust_kernel_fails_closed_at_startup_parity_canary(
    sid: str, mod: Any, _: tuple[str, ...], bad_kernel: str
) -> None:
    drifted = _DriftedBridge(break_kernel=bad_kernel)
    rep = mod.bind_rust_kernel_bridge(drifted)
    assert rep["parity_verified"] is False
    assert rep["rust_kernel_used"] is False
    assert rep["engine"] == "python"
    assert "parity canary" in rep["reason"]
    # Module refuses to bind the untrusted bridge and stays on exact Python fallback
    assert mod.rust_kernel_status()["engine"] == "python"
    assert mod.rust_kernel_status()["rust_kernel_used"] is False


def test_drifted_clob_kernel_fails_closed_on_synthetic_parity_arb() -> None:
    drifted = _DriftedBridge(break_kernel="mc_sui_deepbook_clob")
    rep = SPA.bind_rust_kernel_bridge(drifted)
    assert rep["parity_verified"] is False
    assert rep["rust_kernel_used"] is False
    assert "mc_sui_deepbook_clob" in rep["reason"]


def test_flaky_runtime_fault_falls_back_to_exact_python_without_crediting_rust() -> None:
    flaky = _FlakyRuntimeBridge()
    for _, mod, _ in UPGRADED_FOUR:
        assert mod.bind_rust_kernel_bridge(flaky)["parity_verified"] is True

    flaky.armed = True
    closes = [100.0 + i * 0.5 for i in range(40)]
    highs = [c + 1.5 for c in closes]
    lows = [c - 1.5 for c in closes]

    m_fault = MT5.compute_mt5_atr_superatr_trend_zscore_fast(highs, lows, closes, use_rust=True)
    m_py = MT5.compute_mt5_atr_superatr_trend_zscore_fast(highs, lows, closes, use_rust=False)
    assert m_fault["rust_kernel_used"] is False and m_fault["atr"] == m_py["atr"]

    o_fault = OVS.fast_option_quote_and_vrp_gate(
        best_bid="0.04", best_ask="0.05", is_buy=True, tick="0.001",
        gross_vrp_bp="15", wing_cost_bp="4", venue_fee_bp="2", use_rust=True,
    )
    o_py = OVS.fast_option_quote_and_vrp_gate(
        best_bid="0.04", best_ask="0.05", is_buy=True, tick="0.001",
        gross_vrp_bp="15", wing_cost_bp="4", venue_fee_bp="2", use_rust=False,
    )
    assert o_fault["rust_kernel_used"] is False and o_fault["net_vrp_ubp"] == o_py["net_vrp_ubp"]

    r_fault = RV.fast_variance_swap_ev_and_tick_gate(
        best_bid="100.5", best_ask="101.5", is_buy=True, tick="0.5",
        gross_var_edge_bp="30", replication_spread_bp="5", wing_cap_cost_bp="4", fee_drag_bp="2", use_rust=True,
    )
    r_py = RV.fast_variance_swap_ev_and_tick_gate(
        best_bid="100.5", best_ask="101.5", is_buy=True, tick="0.5",
        gross_var_edge_bp="30", replication_spread_bp="5", wing_cap_cost_bp="4", fee_drag_bp="2", use_rust=False,
    )
    assert r_fault["rust_kernel_used"] is False and r_fault["net_edge_ubp"] == r_py["net_edge_ubp"]

    q_one = 1 << 64
    s_fault = SPA.fast_clob_level_walk_kernel(
        amount_in=400, levels=((2 * q_one, 500),), sell_base=True, taker_fee_ppm=500, lot_size=10, min_size=10, use_rust=True
    )
    s_py = SPA.fast_clob_level_walk_kernel(
        amount_in=400, levels=((2 * q_one, 500),), sell_base=True, taker_fee_ppm=500, lot_size=10, min_size=10, use_rust=False
    )
    assert s_fault["rust_kernel_used"] is False and s_fault["amount_out"] == s_py["amount_out"]


# ---------------------------------------------------------------------------
# 8. Causal Lookahead-Shuffling prefix_sha256 Proof (Rust & Python Identical)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("sid,mod,_", UPGRADED_FOUR, ids=[c[0] for c in UPGRADED_FOUR])
def test_all_four_preserve_causal_prefix_sha256_invariance_rust_and_python(
    sid: str, mod: Any, _: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("APEX_RUST_CORE", raising=False)
    if RUST_BUILT:
        assert mod.bind_rust_kernel_bridge(core_bridge)["parity_verified"] is True

    proof_rust = mod.prove_wave33_causality(use_rust=True)
    proof_py = mod.prove_wave33_causality(use_rust=False)
    for label, proof in (("rust", proof_rust), ("python", proof_py)):
        assert proof["causal_invariant_holds"] is True, (sid, label)
        assert proof["prefix_identical"] is True, (sid, label)
        assert proof["full_changed"] is True, (sid, label)
        assert proof["negative_control_detects_lookahead"] is True, (sid, label)
        assert proof["proof_has_power"] is True, (sid, label)
        assert len(proof["prefix_sha256"]) == 64
        json.dumps(proof, allow_nan=False)

    # Bit-exact causality digest invariance across Rust fast-path and exact Python fallback!
    assert proof_rust["prefix_sha256"] == proof_py["prefix_sha256"]
    assert proof_rust["full_base_sha256"] == proof_py["full_base_sha256"]
    assert proof_rust["full_mutated_sha256"] == proof_py["full_mutated_sha256"]

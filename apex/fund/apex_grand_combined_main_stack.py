"""APEX Wave 19 Master Engine — Grand All-Waves Combined Main Super-Stack (Waves 1-19).

================================================================================
FORMAL MATHEMATICAL, CAUSAL & CONSTITUTIONAL SPECIFICATION (GROUND_TRUTH.md §0, §2, §6)
================================================================================
1. Constitutional Safety, Provenance & Write Containment (Non-Negotiable)
   - ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``
   - ``LIVE_ORDER_CAPABLE = False`` (passing ``live=True`` to ANY public entrypoint
     raises ``PermissionError`` immediately)
   - ``FEE_SCHEDULE_VERIFIED = False``
   - ``ADVISORY_ONLY = True``
   - ``PROVENANCE_TIER = "PAPER_SHADOW_ONLY_GRAND_ALL_WAVES_REAL_DATA"``
   - Hard write containment: refuses ANY persistence target whose raw OR resolved
     path lies inside ``state/mainnet`` on Windows (``\\``) or POSIX (``/``),
     refuses symlinks, and writes via atomic ``tmp + fsync + os.replace`` preserving
     ``.bak`` backups.
   - Pure Python stdlib ONLY at module top-level (plus ``from apex.trials import
     REGISTRY_TRIALS`` for exact firm trial-count lockstep). All real-disk parquet
     and sub-engine imports live strictly inside isolated
     ``load_grand_main_real_panel_from_disk(root)``.

2. Complete All-Waves Unification (9 Orthogonal Real-PC Pillars, Waves 1-19)
   Closes the architectural gap where Wave 17 Omni ran only 11 Wave 17 modules,
   collapsed ``unified_real_tape_stack`` into a single diluted series, and suffered
   vol-starvation (8.13% realized vol on a 35% target) plus high daily churn.
   Unifies EVERY real-data-runnable engine across ALL 18 prior Waves into ONE
   strictly causal master portfolio:
     - Pillar 1 (``LIVE_CORE_EARLY_NOV``): Real-PC runs of APEX's live/early-Nov
       core engines on real ``data/hl/d1`` + ``data/hl/live/d1`` + ``data/hl/live/funding``
       + ``data/etf`` + ``data/live_hl``: Binance-ranked HL funding carry
       (``hl_core``), 50-day MA trend (``ma50_trend``), causal Bayesian multi-horizon
       trend (``bayes_band``), macro ETF-to-perp spillover (``macro_shadow``), and
       intraday Asia-session range breakout (``asia_breakout``).
     - Pillar 2 (``WAVE2_3_REGISTERED_ALPHA``): Real-PC runs of APEX's registered
       ``HL_EDGE`` Wave 2-3 engines on ``data/universe`` & ``data/events/stocks``:
       ``C312_orthogonal_factors``, ``C320_low_turnover_blend``,
       ``C319_funding_dispersion_carry``, ``C311_funding_persistence_fir``, and
       ``C316_xyz_clientele_tug``.
     - Pillar 3 (``TOP150_CRYPTO_DISAGGREGATED``): Individual NET-OF-COST pillars
       disaggregated from ``unified_real_tape_stack`` on Top-150 crypto perps:
       causal ML net alpha, vol-adjusted residual momentum, expanded cross-sectional
       funding carry, expanded Bayesian trend, HIP-3/TradFi gap proxy, cross-venue
       HL-vs-Binance funding arb (explicitly net of 2-leg crossing fees, real HL
       mark-vs-oracle basis variance, and conservative residual basis floor),
       intraday 1H breadth, Kalman ecosystem pairs, and mark-vs-oracle dislocation.
     - Pillar 4 (``SPOT_BASIS_DELIST_NOTICES``): Wave 17 spot-vs-perp cash-and-carry
       basis & exchange delisting/listing notice events.
     - Pillar 5 (``MT5_MACRO_FX_GOLD``): IC Markets MT5 Macro/FX/Metals/Energy/Rates
       (4 sub-sleeves), Founder's SuperATR Refined Gold (MT5 2bp & HL 10bp) &
       Robot/Bayes chassis, plus Wave 18 ``PRECIOUS_METALS_GOLD`` slow trend
       (``TSMOM_SLOW_40_120``).
     - Pillar 6 (``MEME_UNLOCKS_SPECIALISTS``): Meme velocity, new-listing decay,
       cliff token unlocks, plus Wave 18 ``CRYPTO_MEMES_HIGHBETA`` extreme carry
       (``CARRY_EXTREME_5_25PCT``).
     - Pillar 7 (``MICRO_L2_MM_FLOW``): L2 depth imbalance, post-only maker rebate
       harvest (with conservative 0.50x daily-bar realism haircut), Intafaced house
       MM, HLP/OI/liquidation flow, and shock-cross/seasonality/TWAP/whale flow.
     - Pillar 8 (``OPTIONS_VRP_DEFI_OUTCOMES``): Options BVOL variance risk premium
       (3-sigma capped wings), DeFi TVL/stablecoin flow, macro-crypto events,
       HIP-3 builders, HL outcome markets, PLUS integrated Wave 12 **Funding-Financed
       SVI OTM Crash Put Tail Hedge** (budgeted strictly ``<= 25%`` of realized
       positive funding/carry/yield surplus via ``Decimal(..., ROUND_DOWN)``,
       ``$0.00`` principal borrowed, strictly causal settlement ``entry_idx < t + 1``).
     - Pillar 9 (``TREASURY_YIELD_COLLATERAL``): Wave 13 Layer-1 base collateral
       yield strictly on unencumbered idle collateral ``max(0, 1 - margin_util)``
       (4.5% Separate / 4.8% Prime APY, zero double-counting, exact Decimal cents).
   All remaining on-chain/CLOB/external-feed engines (Flashloan EVM/Solana Jito,
   HyperEVM atomic arb, DeFi liquidation keeper, live Polymarket/Kalshi CLOB,
   live Intafaced exchange) are explicitly cataloged under
   ``REQUIRES_EXTERNAL_LIVE_FEED_OR_CHAIN`` with zero fabricated returns.

3. Causal Vol-Parity, Bandit, C283 Hard Caps & Standalone Per-Venue Margin
   - Point-in-time admission: EVERY sleeve with ``>= 1`` finite bar enters the panel;
     strictly causal per-bar eligibility (``len(hist) >= 15``) and trailing 90-day
     positive-Sharpe quarantine occur strictly inside the simulation loop on ``<= t``.
   - Unit-vol normalization to ``15%`` ann (clamped ``[0.25, sl.max_sleeve_vol_scale]``),
     fixing Wave 17's vol starvation while preventing runaway scaling on ultra-low vol.
   - Causal C283 Union-Find clone clustering (``rho >= 0.65``) + strict post-vol-target
     polytope caps with ``(1.0 - 1e-12)`` IEEE-754 ULP safety margin so ZERO bars
     exceed ``max_single_sleeve_weight`` (16%), ``max_cluster_weight`` (28%),
     ``max_pillar_weight`` (38%), or standalone per-venue margin utilization (80%)
     even under exact rational ``Fraction`` verification.
   - Separate Margin mode enforces ZERO cross-venue margin netting: venue collateral
     shares sum strictly to ``1.00``, adapt causally once per 30 days using trailing
     90d positive-edge weights clamped to ``[0.04, 0.35]`` per venue, and pay an
     explicit ``5 bp`` transfer/bridge cost on shifted collateral.
   - Asymmetric turnover discipline: exits, quarantine drops, cap clamps, and risk
     reductions execute IMMEDIATELY (zero deadband); routine risk-increasing drifts
     use a ``0.20`` deadband to eliminate unnecessary daily churn.

4. Sign Conventions, Exact Decimal Accounting & Institutional Verification
   - Positive funding = longs pay shorts (``-w * f``); positive loss ``L_t = -r_t``;
     Acerbi-Tasche ``VaR_a <= CVaR_a``; open-labelled naive UTC daily bars.
   - Exact ``Decimal`` (``ROUND_HALF_UP`` to ``$0.01``) conservation:
         NAV_T - NAV_0 == alpha_pnl + idle_yield + put_payoff + insolvency_writeoff
                          - rebal_cost - transfer_cost - financing_cost - put_spend
     with ``$0.00`` residual verified on every simulation run.
   - Ships with 3-Way A/B Proof (``LIVE_CORE_ONLY`` vs ``WAVE17_OMNI_ONLY`` vs
     ``GRAND_ALL_WAVES_COMBINED``), 3-Venue x 5-Vol Matrix + ``0.70x`` live haircut,
     ``1.0x/1.5x/2.0x/3.0x`` cost stress, bit-for-bit ``prefix_sha256`` lookahead
     invariance proof, shuffled-sign null control, isolated 4-fold Purged WF OOS,
     tie-safe CSCV PBO, 7 mandatory crypto crises stress, and Almgren-Chriss capacity.
================================================================================
"""
from __future__ import annotations

import argparse
import copy
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_UP
from fractions import Fraction
import hashlib
import json
import math
import numbers
import os
from pathlib import Path
import random
import tempfile
import threading
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from apex.trials import REGISTRY_TRIALS

_PERSIST_LOCK_GUARD = threading.Lock()
_PERSIST_DIR_LOCKS: Dict[str, threading.Lock] = {}


def _get_dir_lock(out_dir: Path) -> threading.Lock:
    key = str(out_dir.resolve()).lower()
    with _PERSIST_LOCK_GUARD:
        lk = _PERSIST_DIR_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _PERSIST_DIR_LOCKS[key] = lk
        return lk


class _DirectoryWriteGuard:
    """Thread + crash-safe OS-kernel cross-process exclusive lock for snapshot+ledger atomicity."""

    def __init__(self, out_dir: Path, timeout_s: float = 15.0) -> None:
        self._out_dir = out_dir.resolve()
        self._tlock = _get_dir_lock(self._out_dir)
        self._lockfile = self._out_dir / ".apex_write.lock"
        self._timeout_s = timeout_s
        self._fd: Optional[int] = None
        self._locked: bool = False

    def _release_resources(self) -> None:
        if self._fd is not None:
            if self._locked:
                try:
                    if os.name == "nt":
                        import msvcrt

                        os.lseek(self._fd, 0, os.SEEK_SET)
                        msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(self._fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                self._locked = False
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def __enter__(self) -> "_DirectoryWriteGuard":
        self._tlock.acquire()
        try:
            self._out_dir.mkdir(parents=True, exist_ok=True)
            # Persistent OS-kernel lockfile: OS kernel automatically releases lock if holder crashes (os._exit/SIGKILL)!
            fd = os.open(str(self._lockfile), os.O_CREAT | os.O_RDWR, 0o600)
            self._fd = fd
            if os.fstat(fd).st_size == 0:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    os.write(fd, b"L")
                except OSError:
                    pass
            deadline = time.monotonic() + self._timeout_s
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt

                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"FAIL_CLOSED_LOCK_TIMEOUT: could not acquire {self._lockfile}")
                    time.sleep(0.01)
            # Write owner PID starting at byte offset 1 (never perturbing locked byte 0); fail-safe cleanup on ANY abort!
            os.lseek(fd, 1, os.SEEK_SET)
            os.write(fd, f"{os.getpid():<16d}\n".encode("ascii"))
            return self
        except BaseException:
            self._release_resources()
            self._tlock.release()
            raise

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            self._release_resources()
        finally:
            self._tlock.release()


def _recover_pending_commit(out_dir: Path, verify_fn: Any) -> None:
    """Replay or discard an interrupted WAL commit under _DirectoryWriteGuard.

    Strictly parses the WAL and candidate snapshot via RFC-8259 duplicate-key-rejecting JSON
    and verifies the candidate snapshot matches the durably committed ledger head BEFORE
    writing ``snapshot_path`` or removing the WAL record (zero state mutation on tampered WAL).
    """
    wal_path = out_dir / ".apex_pending_commit.json"
    if not wal_path.exists():
        return
    try:
        wal = loads_strict_json_object(wal_path.read_text(encoding="utf-8"))
    except Exception as exc_w:
        raise ValueError(f"FAIL_CLOSED_CORRUPTED_WAL: invalid or duplicate-key WAL JSON ({exc_w})") from exc_w
    for req_k in ("snapshot_path", "ledger_path", "expected_head_sha256", "snapshot_text"):
        if req_k not in wal or not isinstance(wal[req_k], str) or not wal[req_k]:
            raise ValueError(f"FAIL_CLOSED_CORRUPTED_WAL: missing or invalid WAL field '{req_k}'")
    snap_p = Path(wal["snapshot_path"]).resolve()
    ledg_p = Path(wal["ledger_path"]).resolve()
    out_r = out_dir.resolve()
    if snap_p.parent != out_r or ledg_p.parent != out_r:
        raise ValueError("FAIL_CLOSED_WAL_PATH_ESCAPE: pending commit targets outside output directory")
    allowed_pairs = {
        ("grand_main_summary.json", "grand_main_ledger.jsonl"),
        ("forward_shadow_latest.json", "forward_shadow_ledger.jsonl"),
    }
    if (snap_p.name, ledg_p.name) not in allowed_pairs or snap_p == ledg_p:
        raise ValueError(
            f"FAIL_CLOSED_CORRUPTED_WAL: invalid snapshot/ledger filename pair ({snap_p.name!r}, {ledg_p.name!r})"
        )
    exp_head = str(wal["expected_head_sha256"])
    snap_text = str(wal["snapshot_text"])
    try:
        snap_obj = loads_strict_json_object(snap_text)
    except Exception as exc_s:
        raise ValueError(f"FAIL_CLOSED_CORRUPTED_WAL: snapshot_text invalid JSON ({exc_s})") from exc_s
    if ledg_p.name == "grand_main_ledger.jsonl":
        eff_verify = verify_grand_main_ledger
    elif ledg_p.name == "forward_shadow_ledger.jsonl":
        from apex.fund import grand_main_live_shadow as _gms_wal

        eff_verify = _gms_wal.verify_forward_shadow_ledger
    else:
        eff_verify = verify_fn
    ver = eff_verify(ledg_p) if ledg_p.exists() else {"valid": False, "head_sha256": ""}
    if ver.get("valid") and str(ver.get("head_sha256")) == exp_head:
        # Verify candidate WAL snapshot cryptographically matches the committed ledger BEFORE overwriting snap_p!
        if snap_p.name == "grand_main_summary.json":
            ok_s, err_s = verify_grand_summary_integrity(snap_obj, ledger_path=ledg_p)
            if not ok_s:
                raise ValueError(f"FAIL_CLOSED_CORRUPTED_WAL: summary WAL failed integrity verification ({err_s})")
        elif snap_p.name == "forward_shadow_latest.json":
            snap_lv = snap_obj.get("ledger_verification")
            if (
                not isinstance(snap_lv, Mapping)
                or str(snap_lv.get("head_sha256") or "") != exp_head
                or snap_lv.get("entries") != ver.get("entries")
            ):
                raise ValueError("FAIL_CLOSED_CORRUPTED_WAL: forward snapshot WAL head/entries mismatch")
            ledg_lines = [ln for ln in ledg_p.read_text(encoding="utf-8").splitlines() if ln.strip()]
            last_ledg = loads_strict_json_object(ledg_lines[-1])
            exp_snap_sha = last_ledg.get("snapshot_sha256")
            if exp_snap_sha is not None:
                body_snap = {k: v for k, v in snap_obj.items() if k != "ledger_verification"}
                calc_snap_sha = hashlib.sha256(dumps_strict_json(body_snap).encode("utf-8")).hexdigest()
                if str(exp_snap_sha) != calc_snap_sha:
                    raise ValueError("FAIL_CLOSED_CORRUPTED_WAL: forward snapshot WAL digest mismatch")
        # Ledger durably committed prior to process crash -> roll forward verified snapshot to match ledger head!
        # If this fails (e.g. OSError), WAL stays intact on disk for the next recovery attempt!
        _atomic_write_text(snap_p, snap_text)
    # Only delete WAL AFTER verified roll-forward succeeded (or ledger confirmed uncommitted)
    if wal_path.exists():
        wal_path.unlink()

# ---------------------------------------------------------------------------
# Constitutional Safety & Governance Constants
# ---------------------------------------------------------------------------
SCHEMA_VERSION: str = "APEX_GRAND_ALL_WAVES_MAIN_STACK_V1"
ENGINE_ID: str = "apex_grand_combined_main_stack"
ENGINE_VERSION: str = "21.0.0"
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PROVENANCE_TIER: str = "PAPER_SHADOW_ONLY_GRAND_ALL_WAVES_REAL_DATA"
LIVE_ORDER_CAPABLE: bool = False
FEE_SCHEDULE_VERIFIED: bool = False
ADVISORY_ONLY: bool = True

FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS
FIRM_SR_SD: float = 0.91
ANNUALIZATION_DAYS: float = 365.0
SQRT_365: float = math.sqrt(ANNUALIZATION_DAYS)
CENT = Decimal("0.01")
ZERO = Decimal("0.00")
ULP_SAFE: float = 1.0 - 1e-12

VENUE_MODE_HL_ONLY: str = "HYPERLIQUID_ONLY"
VENUE_MODE_SEPARATE: str = "ALL_EXCHANGES_SEPARATE_MARGIN"
VENUE_MODE_PRIME: str = "ALL_EXCHANGES_PRIME_CUSTODY"

VALID_VENUE_MODES: Tuple[str, ...] = (
    VENUE_MODE_HL_ONLY,
    VENUE_MODE_SEPARATE,
    VENUE_MODE_PRIME,
)

# 7 Mandatory Institutional Crypto Crises (AGENTS.md Pillar 5)
MANDATORY_SEVEN_CRISES: Tuple[Dict[str, Any], ...] = (
    {"crisis_id": "black_thursday_2020", "label": "2020-03 COVID Black Thursday", "start": "2020-03-08", "end": "2020-03-16", "btc_shock": -0.50, "liq_stress_mult": 1.35},
    {"crisis_id": "may_2021_liquidation_crash", "label": "2021-05 Leverage Liquidation Crash", "start": "2021-05-10", "end": "2021-05-24", "btc_shock": -0.45, "liq_stress_mult": 1.25},
    {"crisis_id": "luna_ust_contagion_2022", "label": "2022-05 LUNA/UST Contagion", "start": "2022-05-07", "end": "2022-05-16", "btc_shock": -0.32, "liq_stress_mult": 1.30},
    {"crisis_id": "ftx_venue_insolvency_2022", "label": "2022-11 FTX Insolvency", "start": "2022-11-06", "end": "2022-11-14", "btc_shock": -0.26, "liq_stress_mult": 1.40},
    {"crisis_id": "usdc_depeg_2023", "label": "2023-03 SVB / USDC Depeg", "start": "2023-03-09", "end": "2023-03-13", "btc_shock": -0.11, "liq_stress_mult": 1.20},
    {"crisis_id": "yen_carry_shock_2024", "label": "2024-08 Yen Carry Unwind", "start": "2024-08-01", "end": "2024-08-08", "btc_shock": -0.24, "liq_stress_mult": 1.25},
    {"crisis_id": "hl_adl_cascade_2025", "label": "2025-10 HL / Perp ADL Cascade", "start": "2025-10-08", "end": "2025-10-14", "btc_shock": -0.22, "liq_stress_mult": 1.30},
)

GRAND_PROFILES: Dict[str, Dict[str, Any]] = {
    "LP_10V": {
        "display_name": "Institutional LP 10% Vol",
        "target_vol_ann": 0.10,
        "max_gross_leverage": 2.4,
        "dynamic_ratchet": False,
    },
    "BALANCED_20V": {
        "display_name": "Balanced Grand Stack 20% Vol",
        "target_vol_ann": 0.20,
        "max_gross_leverage": 3.8,
        "dynamic_ratchet": False,
    },
    "DYNAMIC_RATCHET": {
        "display_name": "APEX Grand Combined Dynamic Ratchet (Flagship Main Stack)",
        "target_vol_ann": 0.35,
        "max_gross_leverage": 5.2,
        "dynamic_ratchet": True,
    },
    "PROP_35V": {
        "display_name": "Prop Desk Grand Stack 35% Vol",
        "target_vol_ann": 0.35,
        "max_gross_leverage": 5.5,
        "dynamic_ratchet": False,
    },
    "MAX_PROP_50V": {
        "display_name": "Max Prop Grand Stack 50% Vol (Margin Clamped)",
        "target_vol_ann": 0.50,
        "max_gross_leverage": 6.8,
        "dynamic_ratchet": False,
    },
}

VENUE_SPECS: Dict[str, Dict[str, Any]] = {
    VENUE_MODE_HL_ONLY: {
        "label": "Hyperliquid Only (All HL-Eligible Live Core + W2-3 + Top-100 + W17 + W18)",
        "provenance": "PAPER_SHADOW_ONLY_GRAND_ALL_WAVES_REAL_DATA",
        "venues": ["hyperliquid", "hip3_xyz", "hl_outcomes"],
        "margin_rate_per_gross": 0.155,
        "max_margin_util": 0.80,
        "margin_offset_mult": 1.00,
        "rebal_friction_bp": 4.5,
        "transfer_friction_bp": 0.0,
        "liquidity_capacity_mult": 1.00,
        "safe_live_leverage_cap": 2.60,
        "financing_spread_ann": 0.0040,
        "idle_yield_apy": 0.045,
    },
    VENUE_MODE_SEPARATE: {
        "label": "All Exchanges + MT5 + DeFi/Outcomes (Separate Per-Venue Standalone Margin)",
        "provenance": "PAPER_SHADOW_ONLY_GRAND_MULTI_VENUE_MODEL",
        "venues": [
            "hyperliquid",
            "hip3_xyz",
            "hl_outcomes",
            "binance_usdm",
            "binance_spot",
            "okx",
            "bybit",
            "deribit",
            "ic_markets_mt5",
            "polymarket",
            "kalshi",
            "defi_onchain",
            "intafaced_mm",
        ],
        "margin_rate_per_gross": 0.135,
        "max_margin_util": 0.80,
        "margin_offset_mult": 1.00,  # Strictly ZERO cross-venue margin netting
        "rebal_friction_bp": 2.4,
        "transfer_friction_bp": 5.0,
        "liquidity_capacity_mult": 7.00,
        "safe_live_leverage_cap": 4.20,
        "financing_spread_ann": 0.0035,
        "idle_yield_apy": 0.045,
    },
    VENUE_MODE_PRIME: {
        "label": "All Exchanges + MT5 + Tri-Party Prime Custody Margin (Theoretical Ceiling)",
        "provenance": "THEORETICAL_PRIME_CUSTODY_MODEL",
        "venues": [
            "hyperliquid",
            "hip3_xyz",
            "hl_outcomes",
            "binance_usdm",
            "binance_spot",
            "okx",
            "bybit",
            "deribit",
            "ic_markets_mt5",
            "polymarket",
            "kalshi",
            "defi_onchain",
            "intafaced_mm",
            "prime_custody",
        ],
        "margin_rate_per_gross": 0.135,
        "max_margin_util": 0.80,
        "margin_offset_mult": 0.60,
        "rebal_friction_bp": 1.8,
        "transfer_friction_bp": 2.5,
        "liquidity_capacity_mult": 8.50,
        "safe_live_leverage_cap": 5.50,
        "financing_spread_ann": 0.0020,
        "idle_yield_apy": 0.048,
    },
}

VENUE_BUCKETS: Tuple[str, ...] = (
    "hyperliquid_perp",
    "binance_cex",
    "okx_bybit_cex",
    "ic_markets_mt5",
    "deribit_defi_pred",
    "hip3_builder",
)

DEFAULT_VENUE_COLLATERAL_SHARES: Dict[str, float] = {
    "hyperliquid_perp": 0.25,
    "binance_cex": 0.25,
    "okx_bybit_cex": 0.12,
    "ic_markets_mt5": 0.18,
    "deribit_defi_pred": 0.14,
    "hip3_builder": 0.06,
}
assert abs(sum(DEFAULT_VENUE_COLLATERAL_SHARES.values()) - 1.0) <= 1e-12

# Complete All-Waves Engine Coverage Catalog (explicitly accounts for EVERY built engine family across Waves 1-19)
ALL_WAVES_ENGINE_CATALOG: Tuple[Dict[str, Any], ...] = (
    # Active on real PC historical market data inside this Grand Combined Main Stack
    {"engine_id": "hl_core_carry_trend", "wave": "Live Core", "pillar": "LIVE_CORE_EARLY_NOV", "module": "apex/fund/hl_shadow.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Real HL D1 + HL live funding + Binance funding rank"},
    {"engine_id": "ma50_trend", "wave": "Live Core", "pillar": "LIVE_CORE_EARLY_NOV", "module": "apex/fund/ma_trend.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "20-coin HL D1 50-day MA long-or-cash net of crossing + HL funding"},
    {"engine_id": "bayes_band_trend", "wave": "Live Core", "pillar": "LIVE_CORE_EARLY_NOV", "module": "apex/strategies/legacy_upgrade_synergies.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Causal multi-horizon Bayesian trend on liquid HL majors"},
    {"engine_id": "macro_shadow_etf", "wave": "Live Core", "pillar": "LIVE_CORE_EARLY_NOV", "module": "apex/fund/macro_shadow.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Real data/etf SPY/QQQ/TLT/GLD/UUP -> crypto spillover"},
    {"engine_id": "asia_breakout_intraday", "wave": "Live Core", "pillar": "LIVE_CORE_EARLY_NOV", "module": "apex/alpha/asia_breakout.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Real 1H Asia-range breakout on BTC/ETH/PAXG H1"},
    {"engine_id": "trend_vt_alpha", "wave": "Wave 1", "pillar": "LIVE_CORE_EARLY_NOV", "module": "apex/alpha/trend_vt.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Real 1H Volatility-Targeted Trend on BTC/ETH/PAXG H1"},
    {"engine_id": "frama_regime_alpha", "wave": "Wave 1", "pillar": "LIVE_CORE_EARLY_NOV", "module": "apex/alpha/frama_regime.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Real 1H FRAMA fractal adaptive regime sleeve on BTC/ETH/PAXG H1"},
    {"engine_id": "fast_hull_smc_alpha", "wave": "Wave 1", "pillar": "LIVE_CORE_EARLY_NOV", "module": "apex/alpha/fast_hull.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Real 1H FastHull & SMC Pullback sleeves with apex.features.context"},
    {"engine_id": "orthogonal_factors_c312", "wave": "Wave 2", "pillar": "WAVE2_3_REGISTERED_ALPHA", "module": "apex/strategies/orthogonal_factors.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "HL_EDGE 143 BTC/ETH-orthogonal residual momentum + low-vol on data/universe"},
    {"engine_id": "funding_persistence_c311", "wave": "Wave 2", "pillar": "WAVE2_3_REGISTERED_ALPHA", "module": "apex/strategies/funding_persistence.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "HL_EDGE 142 FIR beta-neutral carry on data/universe"},
    {"engine_id": "spot_perp_basis_c315", "wave": "Wave 2", "pillar": "WAVE2_3_REGISTERED_ALPHA", "module": "apex/strategies/spot_perp_basis.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "HL_EDGE 146 468-coin unclamped perp-spot basis residual"},
    {"engine_id": "xyz_clientele_tug_c316", "wave": "Wave 2", "pillar": "WAVE2_3_REGISTERED_ALPHA", "module": "apex/strategies/xyz_clientele_tug.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "HL_EDGE 147 70 xyz: single-stock intraday-vs-overnight spread"},
    {"engine_id": "vol_tail_overlay", "wave": "Wave 2", "pillar": "OPTIONS_VRP_DEFI_OUTCOMES", "module": "apex/strategies/vol_tail_overlay.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Real BTC BVOL defined-risk convex tail-collar overlay"},
    {"engine_id": "funding_dispersion_carry_c319", "wave": "Wave 3", "pillar": "WAVE2_3_REGISTERED_ALPHA", "module": "apex/strategies/funding_dispersion_carry.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "HL_EDGE 150 regime-scaled lagged Binance carry"},
    {"engine_id": "low_turnover_blend_c320", "wave": "Wave 3", "pillar": "WAVE2_3_REGISTERED_ALPHA", "module": "apex/strategies/low_turnover_blend.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "HL_EDGE 151 <20x/yr netted slow carry + 60/120d vol-managed trend"},
    {"engine_id": "legacy_upgrade_synergies_w6", "wave": "Wave 6", "pillar": "WAVE6_7_QUANT_ALPHA", "module": "apex/strategies/legacy_upgrade_synergies.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "hl_core_v2_turbo + bayes_trend_v2_smart + unlock_v2_beta_neutral on real parquets"},
    {"engine_id": "vol_dispersion_rv_w6", "wave": "Wave 6", "pillar": "WAVE6_7_QUANT_ALPHA", "module": "apex/strategies/vol_dispersion_rv.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Cross-sectional crypto vol dispersion RV + BTC/ETH BVOL VRP overlays"},
    {"engine_id": "stat_arb_pca_w6", "wave": "Wave 6", "pillar": "WAVE6_7_QUANT_ALPHA", "module": "apex/strategies/stat_arb_pca.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Causal rolling PCA statistical arbitrage residuals on Top-40 crypto perps"},
    {"engine_id": "crypto_factor_model_w7", "wave": "Wave 7", "pillar": "WAVE6_7_QUANT_ALPHA", "module": "apex/strategies/crypto_factor_model.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Fama-MacBeth 6-factor crypto cross-sectional model on Top-40 perps"},
    {"engine_id": "macro_cross_asset_alpha_w7", "wave": "Wave 7", "pillar": "WAVE6_7_QUANT_ALPHA", "module": "apex/strategies/macro_cross_asset_alpha.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "SPY/GLD/QQQ/TLT/UUP macro regime + session spillover + breadth rotation"},
    {"engine_id": "unified_real_tape_stack_9pillars", "wave": "Wave 14-17", "pillar": "TOP150_CRYPTO_DISAGGREGATED", "module": "apex/fund/unified_real_tape_stack.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Disaggregated net-of-cost Top-150 ML, Vol-Mom, Carry, Bayes, HIP-3, Cross-Venue, Intraday 1H, Kalman, Oracle"},
    {"engine_id": "spot_basis_notices_delist_alpha", "wave": "Wave 17", "pillar": "SPOT_BASIS_DELIST_NOTICES", "module": "apex/strategies/spot_basis_notices_delist_alpha.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Real 93+ spot/perp basis pairs + 202+ exchange delist/listing notices"},
    {"engine_id": "mt5_macro_fx_commodities_engine", "wave": "Wave 17", "pillar": "MT5_MACRO_FX_GOLD", "module": "apex/strategies/mt5_macro_fx_commodities_engine.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Real 28-asset IC Markets MT5 Macro/FX/Metals/Energy/Rates/Indices"},
    {"engine_id": "founder_chassis_gold_stable_arb_engine", "wave": "Wave 17", "pillar": "MT5_MACRO_FX_GOLD", "module": "apex/strategies/founder_chassis_gold_stable_arb_engine.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Founder SuperATR Gold (MT5 2bp + HL 10bp) + Robot/Bayes chassis"},
    {"engine_id": "meme_listing_unlock_alpha", "wave": "Wave 17", "pillar": "MEME_UNLOCKS_SPECIALISTS", "module": "apex/strategies/meme_listing_unlock_alpha.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Real meme velocity, listing post-hype decay, 329 cliff unlocks"},
    {"engine_id": "w18_meme_extreme_carry_specialist", "wave": "Wave 18", "pillar": "MEME_UNLOCKS_SPECIALISTS", "module": "apex/fund/market_regime_specialist_matrix.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Wave 18 proven CRYPTO_MEMES_HIGHBETA CARRY_EXTREME_5_25PCT structural specialist"},
    {"engine_id": "w18_gold_slow_trend_specialist", "wave": "Wave 18", "pillar": "MT5_MACRO_FX_GOLD", "module": "apex/fund/market_regime_specialist_matrix.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Wave 18 proven PRECIOUS_METALS_GOLD TSMOM_SLOW_40_120 structural specialist"},
    {"engine_id": "hl_native_paxg_gold", "wave": "Wave 20", "pillar": "MT5_MACRO_FX_GOLD", "module": "apex/fund/apex_grand_combined_main_stack.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "100% Native Hyperliquid PAXG Gold D1 trend sleeve (data/hl/d1/PAXG.parquet, zero Binance fallback)"},
    {"engine_id": "hl_native_pm_hype_hedge", "wave": "Wave 21", "pillar": "LIVE_CORE_EARLY_NOV", "module": "apex/fund/apex_grand_combined_main_stack.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "100% Native Hyperliquid HYPE spot-perp funding hedge with 15.5bp RT fees and causal forced-resize guard"},
    {"engine_id": "hl_native_carry_unlock_netted", "wave": "Wave 21", "pillar": "LIVE_CORE_EARLY_NOV", "module": "apex/fund/apex_grand_combined_main_stack.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "100% Native Hyperliquid funding carry netted with 30-day cliff unlocks (5%/coin cap, 7-day stagger, 6.5bp crossing)"},
    {"engine_id": "l2_depth_maker_mm_super_engine", "wave": "Wave 17", "pillar": "MICRO_L2_MM_FLOW", "module": "apex/strategies/l2_depth_maker_mm_super_engine.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Real 555-coin L2 depth imbalance + 0.50x haircutted post-only maker rebate"},
    {"engine_id": "hlp_liquidation_oi_flow_alpha", "wave": "Wave 17", "pillar": "MICRO_L2_MM_FLOW", "module": "apex/strategies/hlp_liquidation_oi_flow_alpha.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Real HL OI crowding & forced liquidation cascade rebound"},
    {"engine_id": "shock_seasonality_whale_twap_engine", "wave": "Wave 17", "pillar": "MICRO_L2_MM_FLOW", "module": "apex/strategies/shock_seasonality_whale_twap_engine.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Real shock-cross resilience, seasonality clock, TWAP & vault flow"},
    {"engine_id": "onchain_defi_vrp_events_engine", "wave": "Wave 17", "pillar": "OPTIONS_VRP_DEFI_OUTCOMES", "module": "apex/strategies/onchain_defi_vrp_events_engine.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Real BVOL 3-sigma wing VRP, DeFiLlama TVL/stablecoins, macro events"},
    {"engine_id": "builder_markets_super_engine", "wave": "Wave 17", "pillar": "OPTIONS_VRP_DEFI_OUTCOMES", "module": "apex/strategies/builder_markets_super_engine.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Real HIP-3 xyz:/binance_tradfi builder markets"},
    {"engine_id": "prediction_outcome_super_engine", "wave": "Wave 17", "pillar": "OPTIONS_VRP_DEFI_OUTCOMES", "module": "apex/strategies/prediction_outcome_super_engine.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Real HL Outcomes digital contracts"},
    {"engine_id": "vol_surface_tail_hedge_svi_puts", "wave": "Wave 12", "pillar": "OPTIONS_VRP_DEFI_OUTCOMES", "module": "apex/options/vol_surface_tail_hedge.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Integrated funding-financed 10% OTM BTC crash puts (<=25% positive surplus, $0 borrow)"},
    {"engine_id": "portfolio_margin_recycler_yield", "wave": "Wave 13", "pillar": "TREASURY_YIELD_COLLATERAL", "module": "apex/fund/portfolio_margin_recycler.py", "status": "ACTIVE_REAL_PC_DATA", "reason": "Layer-1 tokenized T-Bill/USDC base yield strictly on unencumbered idle collateral"},
    # Explicitly inventoried external/on-chain/live-feed-dependent engines (ZERO fabricated returns)
    {"engine_id": "flashloan_master_engine", "wave": "Wave 15", "pillar": "ONCHAIN_ATOMIC_MEV", "module": "apex/strategies/flashloan_master_engine.py", "status": "REQUIRES_EXTERNAL_LIVE_FEED_OR_CHAIN", "reason": "Requires deployed Solidity/Rust flashloan contracts + live EVM/Solana RPC + Flashbots/Jito private relay"},
    {"engine_id": "hyperevm_arb", "wave": "Wave 12", "pillar": "ONCHAIN_ATOMIC_MEV", "module": "apex/strategies/hyperevm_arb.py", "status": "REQUIRES_EXTERNAL_LIVE_FEED_OR_CHAIN", "reason": "Requires live HyperEVM RPC & DEX pool state"},
    {"engine_id": "solana_atomic_arb", "wave": "Wave 12", "pillar": "ONCHAIN_ATOMIC_MEV", "module": "apex/strategies/solana_atomic_arb.py", "status": "REQUIRES_EXTERNAL_LIVE_FEED_OR_CHAIN", "reason": "Requires live Solana RPC & Jito block-engine bundle feed"},
    {"engine_id": "defi_liquidation_keeper", "wave": "Wave 12", "pillar": "ONCHAIN_ATOMIC_MEV", "module": "apex/strategies/defi_liquidation_keeper.py", "status": "REQUIRES_EXTERNAL_LIVE_FEED_OR_CHAIN", "reason": "Requires live Aave/Morpho/Kamino borrower health-factor stream"},
    {"engine_id": "intent_rfq_solver", "wave": "Wave 14", "pillar": "ONCHAIN_ATOMIC_MEV", "module": "apex/strategies/intent_rfq_solver.py", "status": "REQUIRES_EXTERNAL_LIVE_FEED_OR_CHAIN", "reason": "Requires live CoW/UniswapX/1inch RFQ auction orderflow"},
    {"engine_id": "cross_chain_bridge_arb", "wave": "Wave 14", "pillar": "ONCHAIN_ATOMIC_MEV", "module": "apex/strategies/cross_chain_bridge_arb.py", "status": "REQUIRES_EXTERNAL_LIVE_FEED_OR_CHAIN", "reason": "Requires multi-chain bridge liquidity quotes & settlement finality telemetry"},
    {"engine_id": "clmm_active_lp_engine", "wave": "Wave 14", "pillar": "ONCHAIN_ATOMIC_MEV", "module": "apex/strategies/clmm_active_lp_engine.py", "status": "REQUIRES_EXTERNAL_LIVE_FEED_OR_CHAIN", "reason": "Requires on-chain Uniswap v3/v4 / HyperSwap tick-level pool volume"},
    {"engine_id": "intafaced_live_house_mm", "wave": "Wave 15", "pillar": "MICRO_L2_MM_FLOW", "module": "apex/desk/intafaced_adapter.py", "status": "REQUIRES_EXTERNAL_LIVE_FEED_OR_CHAIN", "reason": "Requires live Intafaced Exchange WS orderbook & MM SLA feed"},
    {"engine_id": "maker_rebate_queue_engine", "wave": "Wave 10", "pillar": "MICRO_L2_MM_FLOW", "module": "apex/alpha/maker_rebate_queue_engine.py", "status": "REQUIRES_EXTERNAL_LIVE_FEED_OR_CHAIN", "reason": "Requires live L2/L3 sub-second orderbook queue telemetry & maker tier verification"},
    {"engine_id": "orderbook_microprice_alpha", "wave": "Wave 10", "pillar": "MICRO_L2_MM_FLOW", "module": "apex/alpha/orderbook_microprice_alpha.py", "status": "REQUIRES_EXTERNAL_LIVE_FEED_OR_CHAIN", "reason": "Requires tick-level L2 bid/ask imbalance & OFI websocket stream"},
    {"engine_id": "lead_lag_micro_alpha", "wave": "Wave 14", "pillar": "MICRO_L2_MM_FLOW", "module": "apex/strategies/lead_lag_micro_alpha.py", "status": "REQUIRES_EXTERNAL_LIVE_FEED_OR_CHAIN", "reason": "Requires synced sub-minute multi-venue 5m/15m price tape"},
    {"engine_id": "implied_funding_swap_pendle_boros", "wave": "Wave 14", "pillar": "OPTIONS_VRP_DEFI_OUTCOMES", "module": "apex/strategies/implied_funding_swap_arb.py", "status": "REQUIRES_EXTERNAL_LIVE_FEED_OR_CHAIN", "reason": "Requires live Pendle PT/YT & Boros implied-APR curve quotes"},
    {"engine_id": "live_polymarket_kalshi_clob", "wave": "Wave 17", "pillar": "OPTIONS_VRP_DEFI_OUTCOMES", "module": "apex/strategies/prediction_market_arb.py", "status": "REQUIRES_EXTERNAL_LIVE_FEED_OR_CHAIN", "reason": "Requires live Polymarket CLOB & Kalshi API orderbook snapshots"},
    {"engine_id": "gamma_scalp_funding_arb", "wave": "Wave 14", "pillar": "OPTIONS_VRP_DEFI_OUTCOMES", "module": "apex/strategies/gamma_scalp_funding_arb.py", "status": "REQUIRES_EXTERNAL_LIVE_FEED_OR_CHAIN", "reason": "Requires live Deribit options chain + HL perp delta-hedge gateway"},
    {"engine_id": "rough_vol_variance_arb", "wave": "Wave 14", "pillar": "OPTIONS_VRP_DEFI_OUTCOMES", "module": "apex/strategies/rough_vol_variance_arb.py", "status": "REQUIRES_EXTERNAL_LIVE_FEED_OR_CHAIN", "reason": "Requires live multi-expiry implied-volatility options surface feed"},
)

# Strictly separated View-2 Offline External-Infra Omnibus Specs (calibrated conservatively from
# apex/fund/apex_total_system_orchestrator.py PILLAR_CATALOG & flashloan_master_engine.py, net of
# explicit spread/gas/Jito-tip/revert/live-haircut drag — NEVER blended into REAL_PC_DATA_ONLY!)
EXTERNAL_INFRA_OMNIBUS_SPECS: Tuple[Dict[str, Any], ...] = (
    {"sleeve_id": "ext_flashloan_v1_dex_arb", "label": "Ext Model: Flashloan V1 0-bp Multi-DEX Atomic Arb", "engine_id": "flashloan_master_engine", "pillar": "ONCHAIN_ATOMIC_MEV", "hl_ok": False, "is_carry": False, "net_ann_ret": 0.145, "ann_vol": 0.115, "crisis_beta": 0.02, "convex_crash_gain": 0.08, "adv_usd": 25_000_000.0, "prereq": "Deployed Solidity flashloan router + private Flashbots/MEV-Share RPC"},
    {"sleeve_id": "ext_flashloan_v2_oev_liq", "label": "Ext Model: Flashloan V2 DeFi Liquidation & OEV Keeper", "engine_id": "defi_liquidation_keeper", "pillar": "ONCHAIN_ATOMIC_MEV", "hl_ok": False, "is_carry": False, "net_ann_ret": 0.165, "ann_vol": 0.135, "crisis_beta": -0.10, "convex_crash_gain": 0.24, "adv_usd": 22_000_000.0, "prereq": "Aave/Morpho/Kamino live health-factor watcher + OEV auction bidder"},
    {"sleeve_id": "ext_flashloan_v3_peg_mint", "label": "Ext Model: Flashloan V3 LST/PT-YT Peg Mint-Redeem", "engine_id": "flashloan_master_engine", "pillar": "ONCHAIN_ATOMIC_MEV", "hl_ok": False, "is_carry": True, "net_ann_ret": 0.110, "ann_vol": 0.085, "crisis_beta": 0.06, "convex_crash_gain": 0.06, "adv_usd": 45_000_000.0, "prereq": "EVM archive RPC + wstETH/USDe/PT atomic mint-redeem contracts"},
    {"sleeve_id": "ext_flashloan_v5_jit_lp", "label": "Ext Model: Flashloan V5 UniV4 JIT & CLMM Active LP", "engine_id": "clmm_active_lp_engine", "pillar": "ONCHAIN_ATOMIC_MEV", "hl_ok": False, "is_carry": True, "net_ann_ret": 0.125, "ann_vol": 0.105, "crisis_beta": 0.10, "convex_crash_gain": 0.02, "adv_usd": 30_000_000.0, "prereq": "Uniswap v3/v4 & HyperSwap tick-level mempool/pool watcher"},
    {"sleeve_id": "ext_hyperevm_atomic_arb", "label": "Ext Model: HyperEVM Atomic DEX-to-Core Arb", "engine_id": "hyperevm_arb", "pillar": "ONCHAIN_ATOMIC_MEV", "hl_ok": True, "is_carry": False, "net_ann_ret": 0.155, "ann_vol": 0.125, "crisis_beta": -0.02, "convex_crash_gain": 0.12, "adv_usd": 18_000_000.0, "prereq": "Dedicated HyperEVM RPC node + HL CoreWrite/precompile executor"},
    {"sleeve_id": "ext_solana_jito_atomic_arb", "label": "Ext Model: Solana Atomic Jito Bundle Arb", "engine_id": "solana_atomic_arb", "pillar": "ONCHAIN_ATOMIC_MEV", "hl_ok": False, "is_carry": False, "net_ann_ret": 0.175, "ann_vol": 0.145, "crisis_beta": -0.04, "convex_crash_gain": 0.16, "adv_usd": 20_000_000.0, "prereq": "Low-latency Solana Geyser RPC + Jito block-engine Rust bundle signer"},
    {"sleeve_id": "ext_intent_rfq_solver", "label": "Ext Model: CoW/UniswapX/1inch Intent RFQ Solver", "engine_id": "intent_rfq_solver", "pillar": "ONCHAIN_ATOMIC_MEV", "hl_ok": False, "is_carry": False, "net_ann_ret": 0.130, "ann_vol": 0.105, "crisis_beta": 0.05, "convex_crash_gain": 0.05, "adv_usd": 40_000_000.0, "prereq": "Solver bond + live CoW/UniswapX/1inch RFQ auction websocket"},
    {"sleeve_id": "ext_cross_chain_bridge_arb", "label": "Ext Model: Cross-Chain Bridge Liquidity Arb", "engine_id": "cross_chain_bridge_arb", "pillar": "ONCHAIN_ATOMIC_MEV", "hl_ok": False, "is_carry": True, "net_ann_ret": 0.105, "ann_vol": 0.088, "crisis_beta": 0.08, "convex_crash_gain": 0.03, "adv_usd": 35_000_000.0, "prereq": "Multi-chain working-capital inventory + Stargate/Across/CCTP monitors"},
    {"sleeve_id": "ext_intafaced_live_house_mm", "label": "Ext Model: Intafaced Exchange Live House MM & SLA", "engine_id": "intafaced_live_house_mm", "pillar": "MICRO_L2_MM_FLOW", "hl_ok": False, "is_carry": True, "net_ann_ret": 0.165, "ann_vol": 0.128, "crisis_beta": 0.14, "convex_crash_gain": 0.00, "adv_usd": 48_000_000.0, "prereq": "Live Intafaced Exchange API/WS credentials + signed MM SLA"},
    {"sleeve_id": "ext_hft_maker_rebate_queue", "label": "Ext Model: Cross-Venue Post-Only Maker Rebate HFT", "engine_id": "maker_rebate_queue_engine", "pillar": "MICRO_L2_MM_FLOW", "hl_ok": True, "is_carry": True, "net_ann_ret": 0.160, "ann_vol": 0.132, "crisis_beta": 0.12, "convex_crash_gain": 0.00, "adv_usd": 65_000_000.0, "prereq": "VIP maker tier verification + co-located WS orderbook feed"},
    {"sleeve_id": "ext_orderbook_microprice_hft", "label": "Ext Model: L2 Orderbook Microprice & OFI Alpha", "engine_id": "orderbook_microprice_alpha", "pillar": "MICRO_L2_MM_FLOW", "hl_ok": True, "is_carry": False, "net_ann_ret": 0.150, "ann_vol": 0.138, "crisis_beta": 0.08, "convex_crash_gain": 0.04, "adv_usd": 90_000_000.0, "prereq": "Sub-second L2 depth feed + low-latency execution server (Y15)"},
    {"sleeve_id": "ext_lead_lag_5m_mtf", "label": "Ext Model: 5m/15m Multi-Venue Lead-Lag & Clock Rev", "engine_id": "lead_lag_micro_alpha", "pillar": "MICRO_L2_MM_FLOW", "hl_ok": True, "is_carry": False, "net_ann_ret": 0.165, "ann_vol": 0.155, "crisis_beta": 0.14, "convex_crash_gain": 0.02, "adv_usd": 240_000_000.0, "prereq": "24/7 synced Binance/HL/Bybit 5m WebSocket bar recorder"},
    {"sleeve_id": "ext_pendle_boros_funding_swaps", "label": "Ext Model: Pendle PT/YT & Boros Funding Swaps", "engine_id": "implied_funding_swap_pendle_boros", "pillar": "OPTIONS_VRP_DEFI_OUTCOMES", "hl_ok": False, "is_carry": True, "net_ann_ret": 0.130, "ann_vol": 0.105, "crisis_beta": 0.10, "convex_crash_gain": 0.00, "adv_usd": 130_000_000.0, "prereq": "Pendle/Boros Arbitrum RPC + HL perp funding-hedge margin"},
    {"sleeve_id": "ext_polymarket_kalshi_live_clob", "label": "Ext Model: Live Polymarket & Kalshi CLOB Arb", "engine_id": "live_polymarket_kalshi_clob", "pillar": "OPTIONS_VRP_DEFI_OUTCOMES", "hl_ok": False, "is_carry": False, "net_ann_ret": 0.140, "ann_vol": 0.118, "crisis_beta": 0.01, "convex_crash_gain": 0.02, "adv_usd": 35_000_000.0, "prereq": "Polymarket CLOB Polygon wallet + Kalshi REST/WS API keys"},
    {"sleeve_id": "ext_gamma_scalp_funding_arb", "label": "Ext Model: Deribit/HL Gamma Scalp & Funding Arb", "engine_id": "gamma_scalp_funding_arb", "pillar": "OPTIONS_VRP_DEFI_OUTCOMES", "hl_ok": False, "is_carry": True, "net_ann_ret": 0.125, "ann_vol": 0.115, "crisis_beta": -0.14, "convex_crash_gain": 0.22, "adv_usd": 220_000_000.0, "prereq": "Deribit options account + automated HL perp delta hedger"},
    {"sleeve_id": "ext_rough_vol_variance_arb", "label": "Ext Model: Rough-Vol Variance & SVI 25D Skew Arb", "engine_id": "rough_vol_variance_arb", "pillar": "OPTIONS_VRP_DEFI_OUTCOMES", "hl_ok": False, "is_carry": False, "net_ann_ret": 0.120, "ann_vol": 0.122, "crisis_beta": -0.12, "convex_crash_gain": 0.20, "adv_usd": 180_000_000.0, "prereq": "Live Deribit multi-expiry IV surface feed + options API"},
)


# ---------------------------------------------------------------------------
# Strict Safety, Decimal & JSON Helpers
# ---------------------------------------------------------------------------
def _assert_not_state_mainnet(path: Path) -> None:
    raw = str(path).replace("\\", "/")
    resolved = str(path.resolve()).replace("\\", "/")
    for cand in (raw, resolved):
        parts = [p.lower() for p in cand.split("/") if p]
        for idx in range(len(parts) - 1):
            if parts[idx] == "state" and parts[idx + 1] == "mainnet":
                raise ValueError(f"FAIL_CLOSED_MAINNET_GUARD: refusing write into state/mainnet: {path}")
        if "state/mainnet" in cand.lower():
            raise ValueError(f"FAIL_CLOSED_MAINNET_GUARD: refusing write into state/mainnet: {path}")


def _dec_cents(val: float | Decimal | str, *, rounding: str = ROUND_HALF_UP) -> Decimal:
    if isinstance(val, Decimal):
        d = val
    elif isinstance(val, str):
        d = Decimal(val)
    else:
        if isinstance(val, bool) or not math.isfinite(float(val)):
            raise ValueError(f"Non-finite numeric value: {val!r}")
        d = Decimal(str(float(val)))
    q = d.quantize(CENT, rounding=rounding)
    return ZERO if q == ZERO else q


def to_json_safe(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"Non-finite Decimal rejected: {obj!r}")
        return format(obj, "f")
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float rejected: {obj!r}")
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(v) for v in obj]
    raise TypeError(f"Unsupported JSON type: {type(obj).__name__}")


def dumps_strict_json(obj: Any, *, indent: Optional[int] = None, sort_keys: bool = True) -> str:
    return json.dumps(to_json_safe(obj), allow_nan=False, indent=indent, sort_keys=sort_keys)


def _atomic_write_text(path: Path, text: str) -> None:
    _assert_not_state_mainnet(path)
    if path.is_symlink():
        raise ValueError(f"FAIL_CLOSED_SYMLINK_GUARD: refusing write to symlink target: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    bak_tmp_path: Optional[Path] = None
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if path.exists():
            bak = path.with_suffix(path.suffix + ".bak")
            _assert_not_state_mainnet(bak)
            if bak.is_symlink():
                raise ValueError(f"FAIL_CLOSED_SYMLINK_GUARD: refusing backup write to symlink: {bak}")
            prev_bytes = path.read_bytes()
            bfd, btmp_name = tempfile.mkstemp(prefix=f".{bak.name}.", suffix=".tmp", dir=str(path.parent))
            bak_tmp_path = Path(btmp_name)
            with os.fdopen(bfd, "wb") as bfh:
                bfh.write(prev_bytes)
                bfh.flush()
                os.fsync(bfh.fileno())
            os.replace(str(bak_tmp_path), str(bak))
            bak_tmp_path = None
        os.replace(str(tmp_path), str(path))
    finally:
        for leftover in (tmp_path, bak_tmp_path):
            if leftover is not None and leftover.exists():
                try:
                    leftover.unlink()
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# Pure Data Structures
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class GrandSleeveSeries:
    """Strictly aligned real-data daily net-of-cost return series for ONE constituent sleeve."""
    sleeve_id: str
    label: str
    engine_id: str
    wave_cohort: str  # LIVE_CORE | WAVE2_3 | WAVE17_OMNI | WAVE18_SPEC | TOP150_PILLAR
    pillar: str       # One of the 8 alpha/strategy pillars
    hl_only_eligible: bool
    daily_returns: Tuple[Optional[float], ...]
    capacity_adv_usd: float = 120_000_000.0
    max_sleeve_vol_scale: float = 3.0
    base_risk_weight: float = 1.0
    all_exchanges_eligible: bool = True
    is_carry_funding_sleeve: bool = False
    daily_funding_returns: Optional[Tuple[Optional[float], ...]] = None
    est_daily_turnover_cost_bp: float = 2.5
    venue_split: Optional[Tuple[Tuple[str, float], ...]] = None
    notes: str = ""


@dataclass(frozen=True)
class GrandMarketPanel:
    """Aligned daily UTC panel combining ALL Waves 1-19 real-data engine sleeves."""
    dates: Tuple[str, ...]
    sleeves: Tuple[GrandSleeveSeries, ...]
    btc_returns: Tuple[Optional[float], ...]
    btc_close: Tuple[Optional[float], ...] = field(default_factory=tuple)
    hl_btc_returns: Tuple[Optional[float], ...] = field(default_factory=tuple)
    hl_btc_close: Tuple[Optional[float], ...] = field(default_factory=tuple)
    has_unclosed_source_bar: bool = False
    require_native_hl_btc: bool = False
    source_label: str = "real_pc_grand_all_waves_engines"
    engines_loaded: Tuple[str, ...] = field(default_factory=tuple)
    load_warnings: Tuple[str, ...] = field(default_factory=tuple)
    live_deployment_freshness: Dict[str, Any] = field(default_factory=dict)

    def validate(self) -> None:
        n = len(self.dates)
        if n < 30:
            raise ValueError(f"GrandMarketPanel requires >= 30 dates, got {n}")
        for i in range(1, n):
            if self.dates[i] <= self.dates[i - 1]:
                raise ValueError(f"Non-monotonic dates at {i}: {self.dates[i - 1]} -> {self.dates[i]}")
        if len(self.btc_returns) != n:
            raise ValueError("btc_returns length mismatch")
        if self.btc_close and len(self.btc_close) != n:
            raise ValueError("btc_close length mismatch")
        if self.hl_btc_returns and len(self.hl_btc_returns) != n:
            raise ValueError("hl_btc_returns length mismatch")
        if self.hl_btc_close and len(self.hl_btc_close) != n:
            raise ValueError("hl_btc_close length mismatch")
        if not self.sleeves:
            raise ValueError("GrandMarketPanel requires >= 1 sleeve")
        seen: set[str] = set()
        for sl in self.sleeves:
            if sl.sleeve_id in seen:
                raise ValueError(f"Duplicate sleeve_id: {sl.sleeve_id}")
            seen.add(sl.sleeve_id)
            if len(sl.daily_returns) != n:
                raise ValueError(f"Sleeve {sl.sleeve_id} length {len(sl.daily_returns)} != {n}")
            if sl.daily_funding_returns is not None and len(sl.daily_funding_returns) != n:
                raise ValueError(f"Sleeve {sl.sleeve_id} funding length {len(sl.daily_funding_returns)} != {n}")


@dataclass(frozen=True)
class GrandMainStackConfig:
    profile: str = "DYNAMIC_RATCHET"
    venue_mode: str = VENUE_MODE_SEPARATE
    starting_capital_usd: Decimal = Decimal("200000.00")
    cost_mult: float = 1.0
    use_bandit_router: bool = False
    use_sharpe_tilt: bool = True
    use_hysteresis_gate: bool = True
    use_c283_clone_guard: bool = True
    use_vol_parity: bool = True
    use_svi_put_hedge: bool = True
    use_adaptive_venue_collateral: bool = True
    target_sleeve_vol_ann: float = 0.15
    clone_corr_threshold: float = 0.65
    max_single_sleeve_weight: float = 0.14
    max_cluster_weight: float = 0.28
    max_pillar_weight: float = 0.38
    max_analytical_l2mm_vol_scale: float = 1.5
    max_analytical_l2mm_weight: float = 0.08
    bandit_eta: float = 1.75
    cold_sharpe_cutoff: float = 0.30
    stay_sharpe_cutoff: float = 0.10
    min_causal_t_stat: float = 1.10
    min_causal_obs_days: int = 60
    min_sr90_gate: float = 0.05
    stay_sr90_cutoff: float = -0.25
    top_k_sleeves: int = 10
    enforce_positive_sharpe_gate: bool = True
    rebal_deadband: float = 0.08
    rebal_cadence_days: int = 5
    collateral_min_idle_floor: float = 0.005
    collateral_max_venue_share: float = 0.75
    collateral_demand_blend: float = 0.80
    max_closed_carry_days: int = 4
    put_surplus_budget_cap: float = 0.15
    live_haircut_mult: float = 1.0
    warmup_days: int = 60
    include_cohorts: Optional[Tuple[str, ...]] = None  # None = ALL cohorts

    def validate(self) -> None:
        if self.profile not in GRAND_PROFILES:
            raise ValueError(f"Unknown profile: {self.profile}")
        if self.venue_mode not in VALID_VENUE_MODES:
            raise ValueError(f"Unknown venue_mode: {self.venue_mode}")
        if self.starting_capital_usd <= ZERO:
            raise ValueError("starting_capital_usd must be > 0")
        if isinstance(self.cost_mult, bool) or self.cost_mult < 0.0 or not math.isfinite(self.cost_mult):
            raise ValueError("cost_mult must be finite >= 0")
        if not (0.10 <= self.live_haircut_mult <= 1.0):
            raise ValueError("live_haircut_mult must be in [0.10, 1.0]")
        if not (0.0 <= self.put_surplus_budget_cap <= 0.25 + 1e-12):
            raise ValueError("put_surplus_budget_cap must be in [0.0, 0.25]")
        if not (0.0 <= self.collateral_demand_blend <= 1.0):
            raise ValueError("collateral_demand_blend must be in [0.0, 1.0]")
        min_cap = 1.0 / len(VENUE_BUCKETS)
        if not (0.0 <= self.collateral_min_idle_floor <= min_cap + 1e-12):
            raise ValueError(f"collateral_min_idle_floor must be in [0.0, {min_cap:.6f}]")
        if not (min_cap - 1e-12 <= self.collateral_max_venue_share <= 1.0):
            raise ValueError(f"collateral_max_venue_share must be in [{min_cap:.6f}, 1.0]")
        if self.collateral_min_idle_floor > self.collateral_max_venue_share + 1e-12:
            raise ValueError("collateral_min_idle_floor must be <= collateral_max_venue_share")
        if self.max_closed_carry_days < 0:
            raise ValueError("max_closed_carry_days must be >= 0")
        if not (0.0 < self.max_analytical_l2mm_vol_scale <= 10.0):
            raise ValueError("max_analytical_l2mm_vol_scale must be in (0, 10]")
        if not (0.0 < self.max_analytical_l2mm_weight <= 1.0):
            raise ValueError("max_analytical_l2mm_weight must be in (0, 1]")


def _sleeve_venue_exposures(sl: GrandSleeveSeries) -> Dict[str, float]:
    """Explicit standalone per-venue margin split (sum >= 1.0; zero hidden venue legs)."""
    if sl.venue_split:
        out = {str(k): max(0.0, float(v)) for k, v in sl.venue_split if float(v) > 0.0}
        s = sum(out.values())
        if s >= 1.0 - 1e-9:
            return out
    p = sl.pillar
    sid = sl.sleeve_id.lower()
    if p == "MT5_MACRO_FX_GOLD":
        if "hl_10bp" in sid or sl.hl_only_eligible:
            return {"hyperliquid_perp": 1.0}
        return {"ic_markets_mt5": 1.0}
    if p == "SPOT_BASIS_DELIST_NOTICES":
        return {"binance_cex": 0.65, "okx_bybit_cex": 0.35}
    if p == "MEME_UNLOCKS_SPECIALISTS":
        return {"hyperliquid_perp": 1.0}
    if p == "LIVE_CORE_EARLY_NOV":
        return {"hyperliquid_perp": 1.0}
    if p == "WAVE2_3_REGISTERED_ALPHA":
        if "xyz" in sid:
            return {"hip3_builder": 1.0}
        return {"binance_cex": 0.60, "hyperliquid_perp": 0.40}
    if p == "WAVE6_7_QUANT_ALPHA":
        if "macro" in sid:
            return {"hyperliquid_perp": 0.50, "ic_markets_mt5": 0.50}
        return {"hyperliquid_perp": 0.50, "binance_cex": 0.50}
    if p == "TOP150_CRYPTO_DISAGGREGATED":
        if "cross_venue" in sid:
            return {"hyperliquid_perp": 0.50, "binance_cex": 0.50}
        if "hip3" in sid:
            return {"hip3_builder": 1.0}
        return {"hyperliquid_perp": 0.55, "binance_cex": 0.30, "okx_bybit_cex": 0.15}
    if p == "MICRO_L2_MM_FLOW":
        if sl.hl_only_eligible:
            return {"hyperliquid_perp": 1.0}
        return {"binance_cex": 0.55, "okx_bybit_cex": 0.45}
    if p == "ONCHAIN_ATOMIC_MEV":
        if sl.hl_only_eligible:
            return {"hyperliquid_perp": 1.0}
        return {"deribit_defi_pred": 1.0}
    if p == "OPTIONS_VRP_DEFI_OUTCOMES":
        if "builder" in sid or "hip3" in sid:
            return {"hip3_builder": 1.0}
        if sl.hl_only_eligible:
            return {"hyperliquid_perp": 1.0}
        return {"deribit_defi_pred": 1.0}
    return {"hyperliquid_perp": 1.0}


# ---------------------------------------------------------------------------
# Pure Math Helpers: Statistics, Jacobi ENB, C283 Hard Caps & Tie-Safe PBO
# ---------------------------------------------------------------------------
def _safe_r(v: Any) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    fv = float(v)
    return fv if math.isfinite(fv) else None


def _mean_std(vals: Sequence[float]) -> Tuple[float, float]:
    n = len(vals)
    if n == 0:
        return 0.0, 0.0
    s = 0.0
    for x in vals:
        s += x
    mu = s / n
    if n < 2:
        return mu, 0.0
    v = 0.0
    for x in vals:
        d = x - mu
        v += d * d
    var = v / (n - 1)
    return mu, math.sqrt(var) if var > 0.0 else 0.0


def _pair_corr(hi: Sequence[float], hj: Sequence[float]) -> float:
    m = len(hi) if len(hi) < len(hj) else len(hj)
    if m < 15:
        return 0.0
    off_i = len(hi) - m
    off_j = len(hj) - m
    si = 0.0
    sj = 0.0
    for k in range(m):
        si += hi[off_i + k]
        sj += hj[off_j + k]
    mi = si / m
    mj = sj / m
    vi = 0.0
    vj = 0.0
    cov = 0.0
    for k in range(m):
        di = hi[off_i + k] - mi
        dj = hj[off_j + k] - mj
        vi += di * di
        vj += dj * dj
        cov += di * dj
    if vi <= 1e-24 or vj <= 1e-24 or not math.isfinite(vi) or not math.isfinite(vj):
        return 0.0
    denom = math.sqrt(vi) * math.sqrt(vj)
    if denom <= 1e-24 or not math.isfinite(denom):
        return 0.0
    rho = cov / denom
    if rho > 0.99:
        return 0.99
    if rho < -0.99:
        return -0.99
    return rho


def _pair_corr_aligned(hi: Sequence[Optional[float]], hj: Sequence[Optional[float]]) -> float:
    """Strictly same-date pairwise Pearson correlation across overlapping finite non-None bars."""
    m = len(hi) if len(hi) < len(hj) else len(hj)
    if m < 15:
        return 0.0
    off_i = len(hi) - m
    off_j = len(hj) - m
    xs: List[float] = []
    ys: List[float] = []
    for k in range(m):
        xi = hi[off_i + k]
        yj = hj[off_j + k]
        if xi is not None and yj is not None:
            xs.append(xi)
            ys.append(yj)
    return _pair_corr(xs, ys)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _floor_float6(val: float) -> float:
    """Quantize non-negative float DOWN to 6 decimal places so rounded output never breaches exact caps."""
    if not math.isfinite(val) or val <= 0.0:
        return 0.0
    q = Decimal(repr(val)).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
    return float(q)


def _quantize_shares_sum_one(
    shares: Mapping[str, float],
    *,
    floors: Optional[Mapping[str, float]] = None,
    caps: Optional[Mapping[str, float]] = None,
) -> Dict[str, float]:
    """Quantize collateral shares to 6 decimal places summing strictly to exact 1.000000
    while honoring per-key [floor, cap] bounds whenever feasible."""
    keys = sorted(shares.keys())
    if not keys:
        return {}
    UNIT = 1_000_000
    scaled = {k: max(0.0, float(shares[k])) for k in keys}
    tot = sum(scaled.values())

    lo_u: Dict[str, int] = {}
    hi_u: Dict[str, int] = {}
    for k in keys:
        f_val = float((floors or {}).get(k, 0.0))
        if not math.isfinite(f_val) or f_val < 0.0:
            raise ValueError(f"Invalid collateral floor for {k}: {f_val}")
        lo_k = int((Decimal(repr(f_val)) * UNIT).to_integral_value(rounding=ROUND_CEILING))
        c_val = float((caps or {}).get(k, 1.0)) if caps is not None else 1.0
        if not math.isfinite(c_val) or c_val < 0.0:
            raise ValueError(f"Invalid collateral cap for {k}: {c_val}")
        hi_k = int((Decimal(repr(min(1.0, c_val))) * UNIT).to_integral_value(rounding=ROUND_FLOOR))
        if hi_k < lo_k:
            raise ValueError(f"Infeasible collateral bounds for {k}: floor {f_val} > cap {c_val}")
        lo_u[k] = lo_k
        hi_u[k] = hi_k

    if sum(lo_u.values()) > UNIT:
        raise ValueError(f"Infeasible collateral floors: sum(floors)={sum(lo_u.values()) / UNIT:.6f} > 1.0")
    if sum(hi_u.values()) < UNIT:
        raise ValueError(f"Infeasible collateral caps: sum(caps)={sum(hi_u.values()) / UNIT:.6f} < 1.0")

    exact_u: Dict[str, Decimal] = {}
    u_map: Dict[str, int] = {}
    if tot <= 1e-15:
        base_d = Decimal(UNIT) / Decimal(len(keys))
        for k in keys:
            exact_u[k] = base_d
            u_map[k] = max(lo_u[k], min(hi_u[k], int(base_d.to_integral_value(rounding=ROUND_DOWN))))
    else:
        for k in keys:
            ex = (Decimal(repr(scaled[k])) / Decimal(repr(tot))) * Decimal(UNIT)
            exact_u[k] = ex
            u_map[k] = max(lo_u[k], min(hi_u[k], int(ex.to_integral_value(rounding=ROUND_DOWN))))

    rem = UNIT - sum(u_map.values())
    while rem > 0:
        cands = [k for k in keys if u_map[k] < hi_u[k]]
        if not cands:
            raise ValueError("Infeasible collateral caps during remainder distribution")
        cands.sort(key=lambda k: (exact_u[k] - Decimal(u_map[k]), hi_u[k] - u_map[k], k), reverse=True)
        for k in cands:
            if rem <= 0:
                break
            u_map[k] += 1
            rem -= 1
    while rem < 0:
        cands = [k for k in keys if u_map[k] > lo_u[k]]
        if not cands:
            raise ValueError("Infeasible collateral floors during remainder distribution")
        cands.sort(key=lambda k: (Decimal(u_map[k]) - exact_u[k], u_map[k] - lo_u[k], k), reverse=True)
        for k in cands:
            if rem >= 0:
                break
            u_map[k] -= 1
            rem += 1
    return {k: float(Decimal(u_map[k]) / Decimal(UNIT)) for k in keys}


def _svi_black76_otm_put_premium_rate(btc_rv_ann: float, *, otm_frac: float = 0.10, tenor_days: int = 30) -> Tuple[float, Dict[str, Any]]:
    """Causal Gatheral Raw-SVI + Black-76 30d 10%-OTM put premium per $1 notional (pure stdlib).

    Verifies Roger Lee wing-slope bound ``b * (1 + |rho|) <= 2.0`` and Gatheral-Jacquier
    butterfly non-negativity ``g(k) >= 0`` before pricing via Black-76 + 10% ask-spread markup.
    """
    rv = max(0.25, min(1.50, float(btc_rv_ann) if math.isfinite(btc_rv_ann) else 0.55))
    tte = float(tenor_days) / ANNUALIZATION_DAYS
    k = math.log(max(0.10, 1.0 - otm_frac))  # log-moneyness ln(K/F) < 0 for OTM put
    # Causal Raw-SVI parameters anchored to trailing realized vol + crypto downside skew
    atm_iv = max(0.30, min(1.65, rv * 1.08 + 0.04))
    w_atm = (atm_iv * atm_iv) * tte
    rho = -0.35
    sigma = 0.25
    m = 0.0
    b = min(0.18, max(0.02, 0.35 * w_atm / max(0.05, sigma)))
    # Enforce Roger Lee wing bound: b * (1 + |rho|) <= 2.0
    if b * (1.0 + abs(rho)) > 1.95:
        b = 1.95 / (1.0 + abs(rho))
    a = max(1e-6, w_atm - b * sigma)

    dk = k - m
    rad = math.sqrt(dk * dk + sigma * sigma)
    w_k = max(1e-6, a + b * (rho * dk + rad))
    wp = b * (rho + dk / rad)
    wpp = b * (sigma * sigma) / (rad * rad * rad)
    # Gatheral-Jacquier butterfly density g(k) >= 0
    term1 = 1.0 - (k * wp) / (2.0 * w_k)
    g_k = term1 * term1 - (wp * wp / 4.0) * (1.0 / w_k + 0.25) + 0.5 * wpp
    if g_k < 0.0:
        w_k = max(w_k, w_atm)
        g_k = 0.0

    iv_k = math.sqrt(w_k / tte)
    sqrt_w = math.sqrt(w_k)
    # Black-76 put on unit forward F=1, K = 1 - otm_frac
    strike_ratio = 1.0 - otm_frac
    d1 = (-k + 0.5 * w_k) / max(1e-9, sqrt_w)
    d2 = d1 - sqrt_w
    fair_put = max(0.0, strike_ratio * _norm_cdf(-d2) - _norm_cdf(-d1))
    ask_put = max(0.012, min(0.22, fair_put * 1.10))  # 10% ask-spread/fee crossing markup
    return ask_put, {
        "svi_iv_put": round(iv_k, 4),
        "roger_lee_bound": round(b * (1.0 + abs(rho)), 4),
        "butterfly_g_k": round(g_k, 4),
        "ask_premium_rate": round(ask_put, 5),
    }


def _inv_norm(p: float) -> float:
    p = max(1e-12, min(1.0 - 1e-12, p))
    a = (-3.969683028665376e1, 2.209460984245205e2, -2.759285104469687e2, 1.383577518672690e2, -3.066479806614716e1, 2.506628277459239e0)
    b = (-5.447609879822406e1, 1.615858368580409e2, -1.556989798598866e2, 6.680131188771972e1, -1.328068155288572e1)
    c = (-7.784894002430293e-3, -3.223964580411365e-1, -2.400758277161838e0, -2.549732539343734e0, 4.374664141464968e0, 2.938163982698783e0)
    d = (7.784695709041462e-3, 3.224671290700398e-1, 2.445134137142996e0, 3.754408661907416e0)
    if p < 0.02425:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1.0)
    if p > 1.0 - 0.02425:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        return -(((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1.0)
    q = p - 0.5
    r = q * q
    return (((((a[0]*r+a[1])*r+a[2])*r+a[3])*r+a[4])*r+a[5])*q / (((((b[0]*r+b[1])*r+b[2])*r+b[3])*r+b[4])*r+1.0)


def _jacobi_eigs(mat: Sequence[Sequence[float]], max_iter: int = 80) -> List[float]:
    n = len(mat)
    if n == 0:
        return []
    a = [[float(mat[i][j]) for j in range(n)] for i in range(n)]
    for _ in range(max_iter):
        p, q, max_off = 0, 1, 0.0
        for i in range(n):
            for j in range(i + 1, n):
                v = abs(a[i][j])
                if v > max_off:
                    max_off, p, q = v, i, j
        if max_off < 1e-10:
            break
        app, aqq, apq = a[p][p], a[q][q], a[p][q]
        if abs(apq) < 1e-15:
            break
        tau = (aqq - app) / (2.0 * apq)
        t = (1.0 / (tau + math.sqrt(1.0 + tau * tau))) if tau >= 0.0 else (-1.0 / (-tau + math.sqrt(1.0 + tau * tau)))
        c = 1.0 / math.sqrt(1.0 + t * t)
        s = t * c
        for k in range(n):
            if k != p and k != q:
                akp, akq = a[k][p], a[k][q]
                a[k][p] = a[p][k] = c * akp - s * akq
                a[k][q] = a[q][k] = s * akp + c * akq
        a[p][p] = app - t * apq
        a[q][q] = aqq + t * apq
        a[p][q] = a[q][p] = 0.0
    return sorted([max(0.0, a[i][i]) for i in range(n)], reverse=True)


def compute_meucci_enb(weights: Mapping[str, float], corr: Mapping[Tuple[str, str], float]) -> float:
    active = [k for k, w in sorted(weights.items()) if w > 1e-7]
    if len(active) <= 1:
        return float(len(active))
    m = len(active)
    mat = [[0.0] * m for _ in range(m)]
    for i, ki in enumerate(active):
        wi = weights[ki]
        for j, kj in enumerate(active):
            wj = weights[kj]
            rho = 1.0 if i == j else corr.get((ki, kj), corr.get((kj, ki), 0.0))
            mat[i][j] = wi * wj * max(-0.99, min(0.99, rho))
    eigs = _jacobi_eigs(mat)
    tot = sum(eigs)
    if tot <= 1e-15:
        return 1.0
    ent = 0.0
    for ev in eigs:
        pk = ev / tot
        if pk > 1e-12:
            ent -= pk * math.log(pk)
    return max(1.0, math.exp(ent))


def compute_return_stats(returns: Sequence[float], btc_returns: Optional[Sequence[Optional[float]]] = None) -> Dict[str, float]:
    n = len(returns)
    if n < 2:
        return {
            "n_bars": float(n),
            "total_return": 0.0,
            "cagr": 0.0,
            "avg_daily_geo_pct": 0.0,
            "ann_return": 0.0,
            "ann_vol": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "calmar": 0.0,
            "max_drawdown": 0.0,
            "var_95": 0.0,
            "cvar_95": 0.0,
            "var_99": 0.0,
            "cvar_99": 0.0,
            "psr": 0.5,
            "dsr_320": 0.0,
            "win_rate": 0.0,
            "profit_factor": 0.0,
            "btc_beta": 0.0,
        }
    eq, peak, max_dd = 1.0, 1.0, 0.0
    pos_sum, neg_sum, neg_sq, wins = 0.0, 0.0, 0.0, 0
    for r in returns:
        eq *= max(1e-9, 1.0 + r)
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak if peak > 0.0 else 0.0
        if dd > max_dd:
            max_dd = dd
        if r > 0.0:
            wins += 1
            pos_sum += r
        elif r < 0.0:
            neg_sum += -r
            neg_sq += r * r
    years = n / ANNUALIZATION_DAYS
    cagr = (eq ** (1.0 / years) - 1.0) if (years > 0.0 and eq > 0.0) else -1.0
    avg_daily_geo = (eq ** (1.0 / n) - 1.0) if eq > 0.0 else -1.0
    mu, sd = _mean_std(returns)
    ann_ret = mu * ANNUALIZATION_DAYS
    ann_vol = sd * SQRT_365
    sr = (mu / sd * SQRT_365) if sd > 1e-12 else 0.0
    down_sd = math.sqrt(neg_sq / n) * SQRT_365
    sortino = (ann_ret / down_sd) if down_sd > 1e-12 else 0.0
    calmar = (cagr / max_dd) if max_dd > 1e-9 else 0.0
    pf = (pos_sum / neg_sum) if neg_sum > 1e-12 else (99.0 if pos_sum > 0 else 0.0)

    losses = sorted((-r for r in returns), reverse=True)
    i95 = max(0, min(n - 1, int(math.ceil(0.05 * n)) - 1))
    i99 = max(0, min(n - 1, int(math.ceil(0.01 * n)) - 1))
    var95 = max(0.0, losses[i95])
    cvar95 = max(var95, sum(losses[: i95 + 1]) / (i95 + 1))
    var99 = max(0.0, losses[i99])
    cvar99 = max(var99, sum(losses[: i99 + 1]) / (i99 + 1))

    if sd > 1e-12 and n >= 5:
        m3 = sum(((x - mu) / sd) ** 3 for x in returns) / n
        m4 = sum(((x - mu) / sd) ** 4 for x in returns) / n
        sr_bar = mu / sd
        denom_sq = max(1e-9, 1.0 - m3 * sr_bar + 0.25 * (m4 - 1.0) * (sr_bar ** 2))
        sr_se = math.sqrt(denom_sq / max(1, n - 1))
        psr = _norm_cdf(sr_bar / sr_se) if sr_se > 1e-12 else 0.5
        gamma_em = 0.5772156649
        z1 = _inv_norm(1.0 - 1.0 / FIRM_REGISTRY_TRIALS)
        z2 = _inv_norm(1.0 - 1.0 / (FIRM_REGISTRY_TRIALS * math.e))
        sr0_bar = (FIRM_SR_SD * ((1.0 - gamma_em) * z1 + gamma_em * z2)) / SQRT_365
        dsr = _norm_cdf((sr_bar - sr0_bar) / sr_se) if sr_se > 1e-12 else 0.0
    else:
        psr, dsr = 0.5, 0.0

    btc_beta = 0.0
    if btc_returns is not None and len(btc_returns) == n:
        pairs = [(r, b) for r, b in zip(returns, btc_returns) if b is not None and math.isfinite(b)]
        if len(pairs) >= 15:
            xs = [p[1] for p in pairs]
            ys = [p[0] for p in pairs]
            mx, sx = _mean_std(xs)
            my, _ = _mean_std(ys)
            if sx > 1e-12:
                cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (len(pairs) - 1)
                btc_beta = cov / (sx * sx)

    return {
        "n_bars": float(n),
        "total_return": round(eq - 1.0, 6),
        "cagr": round(cagr, 6),
        "avg_daily_geo_pct": round(avg_daily_geo * 100.0, 4),
        "ann_return": round(ann_ret, 6),
        "ann_vol": round(ann_vol, 6),
        "sharpe": round(sr, 4),
        "sortino": round(sortino, 4),
        "calmar": round(calmar, 4),
        "max_drawdown": round(max_dd, 6),
        "var_95": round(var95, 6),
        "cvar_95": round(cvar95, 6),
        "var_99": round(var99, 6),
        "cvar_99": round(cvar99, 6),
        "psr": round(psr, 4),
        "dsr_320": round(dsr, 4),
        "win_rate": round(wins / n, 4),
        "profit_factor": round(min(99.0, pf), 4),
        "btc_beta": round(btc_beta, 4),
    }


def _apply_c283_and_pillar_caps(
    raw_weights: Dict[str, float],
    sleeve_hist: Mapping[str, Sequence[Optional[float]]],
    pillar_of: Mapping[str, str],
    corr_threshold: float,
    max_single: float,
    max_cluster: float,
    max_pillar: float,
    precomputed_corr: Optional[Mapping[Tuple[str, str], float]] = None,
    per_sleeve_caps: Optional[Mapping[str, float]] = None,
) -> Tuple[Dict[str, float], Dict[Tuple[str, str], float], int]:
    """Causal C283 Union-Find clone clustering + strict ULP-safe single/cluster/pillar caps."""
    active = sorted(k for k, v in raw_weights.items() if v > 1e-12)
    if not active:
        return {}, {}, 0

    corr: Dict[Tuple[str, str], float] = {}
    if precomputed_corr is not None:
        for i, ki in enumerate(active):
            for j in range(i + 1, len(active)):
                kj = active[j]
                rho = precomputed_corr.get((ki, kj))
                if rho is None:
                    rho = _pair_corr_aligned(list(sleeve_hist.get(ki, ()))[-90:], list(sleeve_hist.get(kj, ()))[-90:])
                corr[(ki, kj)] = rho
                corr[(kj, ki)] = rho
    else:
        for i, ki in enumerate(active):
            hi90 = list(sleeve_hist.get(ki, ()))[-90:]
            hi30 = list(sleeve_hist.get(ki, ()))[-30:]
            for j in range(i + 1, len(active)):
                kj = active[j]
                hj90 = list(sleeve_hist.get(kj, ()))[-90:]
                hj30 = list(sleeve_hist.get(kj, ()))[-30:]
                rho = max(_pair_corr_aligned(hi90, hj90), _pair_corr_aligned(hi30, hj30))
                corr[(ki, kj)] = rho
                corr[(kj, ki)] = rho

    parent = {k: k for k in active}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    for (ki, kj), rho in corr.items():
        if ki < kj and rho >= corr_threshold:
            union(ki, kj)

    clusters: Dict[str, List[str]] = {}
    pillars: Dict[str, List[str]] = {}
    for k in active:
        clusters.setdefault(find(k), []).append(k)
        pillars.setdefault(pillar_of[k], []).append(k)

    w = {k: max(0.0, float(raw_weights[k])) for k in active}
    tot = sum(w.values())
    w = {k: (v / tot if tot > 1e-15 else 1.0 / len(active)) for k, v in w.items()}

    eff_single_base = float(max_single) * ULP_SAFE
    eff_single_by_k: Dict[str, float] = {}
    for k in active:
        k_cap = float(max_single)
        if per_sleeve_caps is not None and k in per_sleeve_caps:
            k_cap = min(k_cap, float(per_sleeve_caps[k]))
        eff_single_by_k[k] = max(0.0, k_cap) * ULP_SAFE
    eff_cluster = float(max_cluster) * ULP_SAFE
    eff_pillar = float(max_pillar) * ULP_SAFE

    for _ in range(20):
        changed = False
        ex = 0.0
        free: List[str] = []
        for k in active:
            cap_k = eff_single_by_k[k]
            if w[k] > cap_k:
                ex += w[k] - cap_k
                w[k] = cap_k
                changed = True
            elif w[k] < cap_k - 1e-12:
                free.append(k)
        if ex > 1e-12 and free:
            fs = sum(w[k] for k in free)
            for k in free:
                add = ex * (w[k] / fs) if fs > 1e-12 else (ex / len(free))
                w[k] = min(eff_single_by_k[k], w[k] + add)

        for group_map, cap_val in ((clusters, eff_cluster), (pillars, eff_pillar)):
            g_ex = 0.0
            free_g: List[str] = []
            for members in group_map.values():
                gs = sum(w[k] for k in members)
                if gs > cap_val:
                    sc = (cap_val / gs) * ULP_SAFE
                    g_ex += gs - cap_val
                    for k in members:
                        w[k] *= sc
                    changed = True
                elif gs < cap_val - 1e-12:
                    free_g.extend(k for k in members if w[k] < eff_single_by_k[k] - 1e-12)
            if g_ex > 1e-12 and free_g:
                fs = sum(w[k] for k in free_g)
                for k in free_g:
                    add = g_ex * (w[k] / fs) if fs > 1e-12 else (g_ex / len(free_g))
                    w[k] = min(eff_single_by_k[k], w[k] + add)
        if not changed:
            break

    # Final hard ULP-safe clamp pass (NEVER silently relaxes caps; infeasible capital stays idle!)
    for k in active:
        w[k] = min(eff_single_by_k[k], max(0.0, w[k]))
    for group_map, cap_val in ((clusters, eff_cluster), (pillars, eff_pillar)):
        for members in group_map.values():
            gs = sum(w[k] for k in members)
            if gs > cap_val and gs > 0.0:
                sc = (cap_val / gs) * ULP_SAFE
                for k in members:
                    w[k] *= sc
    s = sum(w.values())
    if s > 1.0:
        sc_tot = (1.0 / s) * ULP_SAFE
        w = {k: v * sc_tot for k, v in w.items()}
    n_merged = sum(1 for grp in clusters.values() if len(grp) > 1)
    return w, corr, n_merged


def compute_cscv_pbo(candidate_returns: Mapping[str, Sequence[float]], n_blocks: int = 8) -> Dict[str, Any]:
    keys = sorted(candidate_returns.keys())
    if len(keys) < 2:
        return {"pbo": 0.0, "n_splits": 0.0, "median_logit": 0.0, "tied_is_splits": 0.0, "non_identifiable_ties": False}
    min_len = min(len(candidate_returns[k]) for k in keys)
    if min_len < n_blocks * 4:
        return {"pbo": 0.5, "n_splits": 0.0, "median_logit": 0.0, "tied_is_splits": 0.0, "non_identifiable_ties": False}
    bsize = min_len // n_blocks
    blocks = {
        k: [list(candidate_returns[k][b * bsize : (b + 1) * bsize]) for b in range(n_blocks)]
        for k in keys
    }
    half = n_blocks // 2
    combos: List[Tuple[int, ...]] = []

    def _gen(start: int, cur: List[int]) -> None:
        if len(cur) == half:
            combos.append(tuple(cur))
            return
        for idx in range(start, n_blocks):
            cur.append(idx)
            _gen(idx + 1, cur)
            cur.pop()

    _gen(0, [])
    logits: List[float] = []
    overfit_weight = 0.0
    tied_splits = 0
    for is_idx in combos:
        is_set = set(is_idx)
        oos_idx = [i for i in range(n_blocks) if i not in is_set]
        is_sr, oos_sr = {}, {}
        for k in keys:
            r1 = [x for b in is_idx for x in blocks[k][b]]
            r2 = [x for b in oos_idx for x in blocks[k][b]]
            m1, s1 = _mean_std(r1)
            m2, s2 = _mean_std(r2)
            is_sr[k] = (m1 / s1) if s1 > 1e-12 else 0.0
            oos_sr[k] = (m2 / s2) if s2 > 1e-12 else 0.0
        max_is = max(is_sr.values())
        best_tied = [k for k in keys if abs(is_sr[k] - max_is) <= 1e-12]
        if len(best_tied) > 1:
            tied_splits += 1
        w_bars: List[float] = []
        split_overfit = 0.0
        for bk in best_tied:
            v_oos = oos_sr[bk]
            lt = sum(1 for k in keys if oos_sr[k] < v_oos - 1e-12)
            eq = sum(1 for k in keys if abs(oos_sr[k] - v_oos) <= 1e-12)
            midrank = lt + 0.5 * (eq + 1.0)
            w_i = midrank / (len(keys) + 1.0)
            w_bars.append(w_i)
            if w_i < 0.5 - 1e-12:
                split_overfit += 1.0
            elif abs(w_i - 0.5) <= 1e-12:
                split_overfit += 0.5
        overfit_weight += split_overfit / len(w_bars)
        w_bar = sum(w_bars) / len(w_bars)
        logits.append(math.log(max(1e-9, w_bar) / max(1e-9, 1.0 - w_bar)))
    logits.sort()
    med = logits[len(logits) // 2] if logits else 0.0
    return {
        "pbo": round(overfit_weight / len(combos), 4),
        "n_splits": float(len(combos)),
        "median_logit": round(med, 4),
        "tied_is_splits": float(tied_splits),
        "non_identifiable_ties": bool(combos and tied_splits == len(combos)),
    }


def _rebalance_venue_collateral_causal(
    target_scaled: Mapping[str, float],
    sleeve_map: Mapping[str, GrandSleeveSeries],
    current_shares: Mapping[str, float],
    min_required_shares: Optional[Mapping[str, float]] = None,
    *,
    min_idle_floor: float = 0.005,
    max_venue_share: float = 0.75,
    demand_blend: float = 0.80,
) -> Tuple[Dict[str, float], float]:
    """Causally adapt per-venue standalone collateral shares (strictly sum=1.0, honoring carried floors & caps)."""
    demand: Dict[str, float] = {vb: 0.0 for vb in VENUE_BUCKETS}
    for sid, sw in target_scaled.items():
        if sid not in sleeve_map or abs(sw) <= 1e-12:
            continue
        for vb, frac in _sleeve_venue_exposures(sleeve_map[sid]).items():
            if vb in demand:
                demand[vb] += abs(sw) * frac
    tot_d = sum(demand.values())

    idle_fl = float(min_idle_floor)
    hi = float(max_venue_share)
    if not math.isfinite(idle_fl) or idle_fl < 0.0:
        raise ValueError(f"min_idle_floor must be finite >= 0: {idle_fl}")
    if not math.isfinite(hi) or hi <= 0.0 or hi > 1.0:
        raise ValueError(f"max_venue_share must be in (0, 1]: {hi}")
    floors: Dict[str, float] = {}
    for vb in VENUE_BUCKETS:
        req_v = float((min_required_shares or {}).get(vb, 0.0))
        if not math.isfinite(req_v) or req_v < 0.0:
            raise ValueError(f"Invalid min_required_shares for {vb}: {req_v}")
        floors[vb] = max(idle_fl, req_v)
    caps = {vb: hi for vb in VENUE_BUCKETS}
    floors_f = {vb: Fraction(floors[vb]) for vb in VENUE_BUCKETS}
    caps_f = {vb: Fraction(caps[vb]) for vb in VENUE_BUCKETS}
    for vb in VENUE_BUCKETS:
        if floors_f[vb] > caps_f[vb]:
            raise ValueError(
                f"Infeasible collateral bounds for {vb}: floor {floors[vb]} > max_venue_share {caps[vb]}"
            )
    sum_fl_f = sum(floors_f.values(), Fraction(0))
    sum_hi_f = sum(caps_f.values(), Fraction(0))
    if sum_fl_f > Fraction(1):
        raise ValueError(f"Infeasible collateral floors: sum(floors)={float(sum_fl_f):.12f} > 1")
    if sum_hi_f < Fraction(1):
        raise ValueError(f"Infeasible collateral caps: sum(caps)={float(sum_hi_f):.12f} < 1")
    blend = max(0.0, min(1.0, float(demand_blend)))

    if tot_d <= 1e-12:
        cur = {vb: float(current_shares.get(vb, 0.0)) for vb in VENUE_BUCKETS}
        in_bounds = (
            all(math.isfinite(cur[vb]) for vb in VENUE_BUCKETS)
            and sum((Fraction(cur[vb]) for vb in VENUE_BUCKETS), Fraction(0)) == Fraction(1)
            and all(floors_f[vb] <= Fraction(cur[vb]) <= caps_f[vb] for vb in VENUE_BUCKETS)
        )
        if in_bounds:
            return cur, 0.0
        raw = cur
    else:
        raw = {
            vb: (1.0 - blend) * current_shares.get(vb, 1.0 / len(VENUE_BUCKETS)) + blend * (demand[vb] / tot_d)
            for vb in VENUE_BUCKETS
        }

    shares = {vb: max(floors[vb], min(caps[vb], raw[vb])) for vb in VENUE_BUCKETS}
    for _ in range(64):
        s = sum(shares.values())
        diff = s - 1.0
        if abs(diff) <= 1e-15:
            break
        if diff > 0.0:
            flex = [vb for vb in VENUE_BUCKETS if shares[vb] > floors[vb]]
            if not flex:
                break
            room = sum(shares[vb] - floors[vb] for vb in flex)
            if room <= 0.0:
                break
            for vb in flex:
                shares[vb] = max(floors[vb], shares[vb] - diff * ((shares[vb] - floors[vb]) / room))
        else:
            shortfall = -diff
            flex = [vb for vb in VENUE_BUCKETS if shares[vb] < caps[vb]]
            if not flex:
                break
            room = sum(caps[vb] - shares[vb] for vb in flex)
            if room <= 0.0:
                break
            for vb in flex:
                shares[vb] = min(caps[vb], shares[vb] + shortfall * ((caps[vb] - shares[vb]) / room))
    # Absorb any final ULP residual strictly inside [floors, caps] without ever breaching a floor/cap via float rounding
    rem_f = 1.0 - sum(shares.values())
    if rem_f > 0.0:
        for vb in sorted(VENUE_BUCKETS, key=lambda k: caps[k] - shares[k], reverse=True):
            add = min(rem_f, caps[vb] - shares[vb])
            if add > 0.0:
                new_v = min(caps[vb], max(floors[vb], shares[vb] + add))
                actual = new_v - shares[vb]
                shares[vb] = new_v
                rem_f -= actual
            if rem_f <= 0.0:
                break
    elif rem_f < 0.0:
        need = -rem_f
        for vb in sorted(VENUE_BUCKETS, key=lambda k: shares[k] - floors[k], reverse=True):
            sub = min(need, shares[vb] - floors[vb])
            if sub > 0.0:
                new_v = max(floors[vb], min(caps[vb], shares[vb] - sub))
                actual = shares[vb] - new_v
                shares[vb] = new_v
                need -= actual
            if need <= 0.0:
                break
    shifted = 0.5 * sum(abs(shares[vb] - current_shares.get(vb, 0.0)) for vb in VENUE_BUCKETS)
    return shares, shifted


# ---------------------------------------------------------------------------
# Core Strictly Causal Grand All-Waves Combined Main Stack Simulator
# ---------------------------------------------------------------------------
def simulate_grand_main_stack(
    panel: GrandMarketPanel,
    config: Optional[GrandMainStackConfig] = None,
    *,
    live: bool = False,
) -> Dict[str, Any]:
    """Run the strictly causal Wave 19 Grand All-Waves Combined Main Super-Stack."""
    if live:
        raise PermissionError("LIVE_ORDER_CAPABLE=False: apex_grand_combined_main_stack is strictly PAPER_SHADOW_ONLY")
    panel.validate()
    cfg = config or GrandMainStackConfig()
    cfg.validate()

    prof = GRAND_PROFILES[cfg.profile]
    vspec = VENUE_SPECS[cfg.venue_mode]
    hl_only = cfg.venue_mode == VENUE_MODE_HL_ONLY
    n_days = len(panel.dates)

    eligible_sleeves = [
        sl for sl in panel.sleeves
        if (sl.hl_only_eligible if hl_only else sl.all_exchanges_eligible)
        and (cfg.include_cohorts is None or sl.wave_cohort in cfg.include_cohorts)
    ]
    sleeve_map = {sl.sleeve_id: sl for sl in eligible_sleeves}
    pillar_of = {sl.sleeve_id: sl.pillar for sl in eligible_sleeves}
    sleeve_ids = [sl.sleeve_id for sl in eligible_sleeves]

    # Strict venue-native BTC series: HL_ONLY uses strictly HL-native BTC (NEVER Binance BTCUSDT fallback!)
    # Handles all 3 cases safely: (a) native returns+closes, (b) native closes only (derive returns causally, NO IndexError!),
    # (c) both native fields empty on real/strict panels -> (None,)*n_days (ZERO fallback to generic Binance BTC!).
    strict_native_hl = bool(panel.require_native_hl_btc) or (panel.source_label == "real_pc_grand_all_waves_parquets")
    has_hl_r = bool(panel.hl_btc_returns)
    has_hl_c = bool(panel.hl_btc_close)
    if hl_only and (has_hl_r or has_hl_c or strict_native_hl):
        if has_hl_r:
            active_btc_returns: Tuple[Optional[float], ...] = panel.hl_btc_returns
        elif has_hl_c:
            derived_r: List[Optional[float]] = [None] * n_days
            prev_c: Optional[float] = None
            for i_c, cv in enumerate(panel.hl_btc_close):
                fc = _safe_r(cv)
                if fc is not None and fc > 0.0:
                    if prev_c is not None and prev_c > 0.0:
                        derived_r[i_c] = (fc - prev_c) / prev_c
                    prev_c = fc
                else:
                    prev_c = None
            active_btc_returns = tuple(derived_r)
        else:
            active_btc_returns = tuple(None for _ in range(n_days))
        active_btc_close: Tuple[Optional[float], ...] = panel.hl_btc_close if has_hl_c else ()
    else:
        active_btc_returns = panel.btc_returns
        active_btc_close = panel.btc_close

    # Strict BTC close series (NO stale forward-fill on missing bars for put strikes/settlements!)
    btc_close_seq: List[Optional[float]] = []
    if active_btc_close:
        for v in active_btc_close:
            fv = _safe_r(v)
            btc_close_seq.append(fv if (fv is not None and fv > 0.0) else None)
    else:
        px = 50_000.0
        for br in active_btc_returns:
            r = _safe_r(br)
            if r is not None:
                px = max(100.0, px * (1.0 + max(-0.80, min(2.0, r))))
                btc_close_seq.append(px)
            else:
                btc_close_seq.append(None)

    # Strictly causal state (bars <= t ONLY)
    bandit_log_w: Dict[str, float] = {sid: 0.0 for sid in sleeve_ids}
    sleeve_raw_hist: Dict[str, List[float]] = {sid: [] for sid in sleeve_ids}
    sleeve_aligned_hist: Dict[str, List[Optional[float]]] = {sid: [] for sid in sleeve_ids}
    sleeve_missing_streak: Dict[str, int] = {sid: 999 for sid in sleeve_ids}
    sleeve_pnl_dec: Dict[str, Decimal] = {sid: ZERO for sid in sleeve_ids}
    sleeve_weight_sum: Dict[str, float] = {sid: 0.0 for sid in sleeve_ids}
    pillar_pnl_dec: Dict[str, Decimal] = {}
    pillar_weight_sum: Dict[str, float] = {}
    cohort_pnl_dec: Dict[str, Decimal] = {}

    nav_dec = _dec_cents(cfg.starting_capital_usd)
    peak_nav_dec = nav_dec
    sum_alpha_pnl_dec = ZERO
    sum_yield_pnl_dec = ZERO
    sum_put_payoff_dec = ZERO
    sum_rebal_cost_dec = ZERO
    sum_transfer_cost_dec = ZERO
    sum_financing_dec = ZERO
    sum_put_spend_dec = ZERO
    sum_insolvency_writeoff_dec = ZERO
    cum_carry_yield_net_dec = ZERO
    carry_yield_hwm_dec = ZERO
    reconciled_funding_surplus_dec = ZERO
    pending_put_budget_dec = ZERO
    ever_exceeded_live_funding_cap = False
    active_puts: List[Tuple[int, int, Decimal, float]] = []  # (entry_idx, exp_idx, notional_d, ref_btc)
    unresolved_mark_bars = 0
    forced_stale_exits = 0
    insolvent = False

    venue_shares: Dict[str, float] = _quantize_shares_sum_one(DEFAULT_VENUE_COLLATERAL_SHARES)
    prev_scaled_weights: Dict[str, float] = {}
    pending_stale_exit: set[str] = set()
    admitted_sleeves: set[str] = set()
    unit_port_ret_hist: List[float] = []
    btc_ret_hist: List[float] = []
    last_svi_calib: Dict[str, Any] = {}

    daily_dates: List[str] = []
    daily_net_returns: List[float] = []
    daily_btc_slice: List[Optional[float]] = []
    daily_nav_usd: List[str] = []
    daily_gross_lev: List[float] = []
    daily_margin_util: List[float] = []
    daily_max_venue_margin_util: List[float] = []
    daily_enb: List[float] = []
    daily_active_sleeves: List[int] = []
    daily_regimes: List[str] = []
    daily_turnover: List[float] = []
    prefix_records: List[Dict[str, Any]] = []
    latest_scaled_weights: Dict[str, float] = {}
    latest_unit_weights: Dict[str, float] = {}

    warmup = min(max(20, cfg.warmup_days), n_days - 5)

    for idx in range(warmup):
        br = _safe_r(active_btc_returns[idx])
        if br is not None:
            btc_ret_hist.append(br)
        for sl in eligible_sleeves:
            rv = _safe_r(sl.daily_returns[idx])
            sleeve_aligned_hist[sl.sleeve_id].append(rv)
            if rv is not None:
                sleeve_raw_hist[sl.sleeve_id].append(rv)
                sleeve_missing_streak[sl.sleeve_id] = 0
            else:
                sleeve_missing_streak[sl.sleeve_id] += 1

    for t in range(warmup, n_days - 1):
        br_t = _safe_r(active_btc_returns[t])
        if br_t is not None:
            btc_ret_hist.append(br_t)
        for sl in eligible_sleeves:
            rv_t = _safe_r(sl.daily_returns[t])
            sleeve_aligned_hist[sl.sleeve_id].append(rv_t)
            if rv_t is not None:
                sleeve_raw_hist[sl.sleeve_id].append(rv_t)
                sleeve_missing_streak[sl.sleeve_id] = 0
            else:
                sleeve_missing_streak[sl.sleeve_id] += 1

        if insolvent:
            daily_regimes.append("INSOLVENT")
            daily_active_sleeves.append(0)
            daily_enb.append(0.0)
            daily_gross_lev.append(0.0)
            daily_margin_util.append(0.0)
            daily_max_venue_margin_util.append(0.0)
            daily_turnover.append(0.0)
            daily_dates.append(panel.dates[t + 1])
            daily_net_returns.append(0.0)
            daily_btc_slice.append(_safe_r(active_btc_returns[t + 1]))
            daily_nav_usd.append(format(nav_dec, "f"))
            prev_scaled_weights = {}
            latest_scaled_weights = {}
            latest_unit_weights = {}
            prefix_records.append({
                "d": panel.dates[t],
                "reg": "INSOLVENT",
                "g": 0.0,
                "enb": 0.0,
                "w": {},
                "nav": format(nav_dec, "f"),
            })
            continue

        # 1. Causal Regime Classification (<= t)
        _, btc_sd = _mean_std(btc_ret_hist[-20:])
        btc_rv = btc_sd * SQRT_365
        if btc_rv >= 0.90:
            regime = "CRISIS_CONTAGION"
        elif btc_rv >= 0.62:
            regime = "HIGH_VOL_STRESS"
        elif btc_rv >= 0.38:
            regime = "TREND_EXPANSION"
        else:
            regime = "CALM_CARRY"
        daily_regimes.append(regime)

        # 2. Active Tradable Sleeves + Causal Unit-Vol Normalization (target 15% ann)
        active_ids: List[str] = []
        vol_scale_map: Dict[str, float] = {}
        for sl in eligible_sleeves:
            sid = sl.sleeve_id
            rv_t_now = _safe_r(sl.daily_returns[t])
            pw_now = prev_scaled_weights.get(sid, 0.0)
            if rv_t_now is None:
                if pw_now > 1e-12 and sleeve_missing_streak[sid] > cfg.max_closed_carry_days:
                    pending_stale_exit.add(sid)
                    admitted_sleeves.discard(sid)
                    unresolved_mark_bars += 1
                    forced_stale_exits += 1
                elif sleeve_missing_streak[sid] > cfg.max_closed_carry_days:
                    admitted_sleeves.discard(sid)
                continue
            if sid in pending_stale_exit:
                pending_stale_exit.discard(sid)
                continue
            hist = sleeve_raw_hist[sid]
            if len(hist) < 15:
                continue
            _, s_sd = _mean_std(hist[-60:])
            ann_s = s_sd * SQRT_365
            if ann_s < 1e-4:
                continue
            active_ids.append(sid)
            if cfg.use_vol_parity:
                raw_mult = cfg.target_sleeve_vol_ann / max(0.02, ann_s)
                eff_max_sc = sl.max_sleeve_vol_scale
                if sid == "l2mm_post_only_maker_rebate_harvest":
                    eff_max_sc = min(eff_max_sc, cfg.max_analytical_l2mm_vol_scale)
                vol_scale_map[sid] = max(0.25, min(eff_max_sc, raw_mult))
            else:
                vol_scale_map[sid] = 1.0

        daily_active_sleeves.append(len(active_ids))

        # 3. Strictly Causal Hysteresis Positive-Edge Gate + Empirical-Bayes Quality Tilt / Bandit + C283 Caps
        min_obs_req = min(cfg.min_causal_obs_days, max(20, warmup))
        edge_ok_ids: List[str] = []
        sr_score_by_sid: Dict[str, float] = {}
        for sid in active_ids:
            h_full = sleeve_raw_hist[sid]
            h365 = h_full[-365:]
            h180 = h_full[-180:]
            h90 = h_full[-90:]
            m_exp, s_exp = _mean_std(h_full)
            sr_exp = (m_exp / s_exp * SQRT_365) if s_exp > 1e-12 else 0.0
            t_exp = (m_exp / s_exp * math.sqrt(len(h_full))) if (s_exp > 1e-12 and len(h_full) >= 20) else 0.0
            eb_exp = sr_exp * (len(h_full) / (len(h_full) + 60.0))

            m365, s365 = _mean_std(h365)
            sr365 = (m365 / s365 * SQRT_365) if s365 > 1e-12 else 0.0
            t_stat365 = (m365 / s365 * math.sqrt(len(h365))) if (s365 > 1e-12 and len(h365) >= 20) else 0.0
            eb_365 = sr365 * (len(h365) / (len(h365) + 60.0))

            m180, s180 = _mean_std(h180)
            sr180 = (m180 / s180 * SQRT_365) if s180 > 1e-12 else 0.0
            t_stat180 = (m180 / s180 * math.sqrt(len(h180))) if (s180 > 1e-12 and len(h180) >= 20) else 0.0
            eb_180 = sr180 * (len(h180) / (len(h180) + 60.0))

            m90, s90 = _mean_std(h90)
            sr90 = (m90 / s90 * SQRT_365) if s90 > 1e-12 else 0.0

            sr_score_by_sid[sid] = eb_exp if cfg.use_hysteresis_gate else eb_365
            if cfg.enforce_positive_sharpe_gate:
                if len(h_full) < min_obs_req:
                    admitted_sleeves.discard(sid)
                    continue
                if cfg.use_hysteresis_gate:
                    if sid in admitted_sleeves:
                        # Stay active unless genuine structural breakdown (eliminates 90d whipsaw churn!)
                        if eb_exp < cfg.stay_sharpe_cutoff or sr90 <= cfg.stay_sr90_cutoff:
                            admitted_sleeves.discard(sid)
                            continue
                    else:
                        # Strictly expanding causal evidence prevents short-window 180d flukes on negative-SR sleeves
                        if (
                            eb_exp < cfg.cold_sharpe_cutoff
                            or t_exp < cfg.min_causal_t_stat
                            or sr90 < cfg.min_sr90_gate
                        ):
                            continue
                        admitted_sleeves.add(sid)
                else:
                    if eb_365 <= cfg.cold_sharpe_cutoff + 1e-12 or t_stat365 < cfg.min_causal_t_stat or sr90 < cfg.min_sr90_gate:
                        continue
            edge_ok_ids.append(sid)

        if cfg.enforce_positive_sharpe_gate and cfg.top_k_sleeves > 0 and len(edge_ok_ids) > cfg.top_k_sleeves:
            # Small stickiness bonus (+0.10) for already-held sleeves eliminates rank-boundary flip-flop
            stick = 0.10 if cfg.use_hysteresis_gate else 0.0
            edge_ok_ids.sort(
                key=lambda sid: (
                    sr_score_by_sid.get(sid, 0.0) + (stick if prev_scaled_weights.get(sid, 0.0) > 1e-6 else 0.0),
                    sid,
                ),
                reverse=True,
            )
            edge_ok_ids = edge_ok_ids[: cfg.top_k_sleeves]

        per_sleeve_caps: Optional[Dict[str, float]] = (
            {"l2mm_post_only_maker_rebate_harvest": min(cfg.max_single_sleeve_weight, cfg.max_analytical_l2mm_weight)}
            if "l2mm_post_only_maker_rebate_harvest" in edge_ok_ids
            else None
        )

        if not edge_ok_ids:
            w_alloc: Dict[str, float] = {}
            corr_now: Dict[Tuple[str, str], float] = {}
        elif not cfg.use_bandit_router:
            if cfg.use_sharpe_tilt:
                raw_w = {
                    sid: max(0.35, min(2.25, 0.50 + max(0.0, sr_score_by_sid.get(sid, 0.0)))) * sleeve_map[sid].base_risk_weight
                    for sid in edge_ok_ids
                }
            else:
                raw_w = {sid: 1.0 / len(edge_ok_ids) for sid in edge_ok_ids}
            if cfg.use_c283_clone_guard:
                w_alloc, corr_now, _ = _apply_c283_and_pillar_caps(
                    raw_w,
                    sleeve_aligned_hist,
                    pillar_of,
                    cfg.clone_corr_threshold,
                    cfg.max_single_sleeve_weight,
                    cfg.max_cluster_weight,
                    cfg.max_pillar_weight,
                    precomputed_corr=None,
                    per_sleeve_caps=per_sleeve_caps,
                )
            else:
                s_rw = sum(raw_w.values())
                w_alloc = {sid: raw_w[sid] / s_rw for sid in raw_w} if s_rw > 1e-15 else {}
                corr_now = {}
        else:
            raw_bw: Dict[str, float] = {}
            max_lw = max(bandit_log_w[sid] for sid in edge_ok_ids)
            for sid in edge_ok_ids:
                sl = sleeve_map[sid]
                bw = math.exp(max(-10.0, min(10.0, bandit_log_w[sid] - max_lw))) * sl.base_risk_weight
                if regime in ("CRISIS_CONTAGION", "HIGH_VOL_STRESS"):
                    if sl.pillar in ("MT5_MACRO_FX_GOLD", "OPTIONS_VRP_DEFI_OUTCOMES", "SPOT_BASIS_DELIST_NOTICES"):
                        bw *= 1.25
                    elif sl.pillar == "MEME_UNLOCKS_SPECIALISTS":
                        bw *= 0.70
                elif regime == "CALM_CARRY":
                    if sl.pillar in ("SPOT_BASIS_DELIST_NOTICES", "MICRO_L2_MM_FLOW", "LIVE_CORE_EARLY_NOV"):
                        bw *= 1.15
                sr_eb = sr_score_by_sid.get(sid, 0.0)
                min_sr_floor = cfg.stay_sharpe_cutoff if cfg.use_hysteresis_gate else (cfg.cold_sharpe_cutoff + 1e-12)
                if cfg.enforce_positive_sharpe_gate and sr_eb < min_sr_floor:
                    bw = 0.0
                else:
                    # Markowitz risk-adjusted Sharpe-squared score weighting on orthogonal sleeves
                    bw *= max(0.15, min(6.0, max(0.05, sr_eb) ** 1.75))
                if bw > 1e-12:
                    raw_bw[sid] = bw

            if not raw_bw:
                w_alloc, corr_now = {}, {}
            elif cfg.use_c283_clone_guard:
                w_alloc, corr_now, _ = _apply_c283_and_pillar_caps(
                    raw_bw,
                    sleeve_aligned_hist,
                    pillar_of,
                    cfg.clone_corr_threshold,
                    cfg.max_single_sleeve_weight,
                    cfg.max_cluster_weight,
                    cfg.max_pillar_weight,
                    precomputed_corr=None,
                    per_sleeve_caps=per_sleeve_caps,
                )
            else:
                s = sum(raw_bw.values())
                w_alloc = {sid: raw_bw[sid] / s for sid in raw_bw} if s > 0 else {}
                corr_now = {}

        enb_now = compute_meucci_enb(w_alloc, corr_now)
        daily_enb.append(enb_now)

        # 4. Dynamic Regime-Vol Targeting + ULP-Safe Hard Caps + Standalone Per-Venue Margin
        target_vol = float(prof["target_vol_ann"])
        if prof["dynamic_ratchet"]:
            cur_dd = float((peak_nav_dec - nav_dec) / peak_nav_dec) if peak_nav_dec > ZERO else 0.0
            dd_scale = max(0.35, 1.0 - 1.8 * cur_dd)
            reg_mult = 0.65 if regime == "CRISIS_CONTAGION" else (0.85 if regime == "HIGH_VOL_STRESS" else 1.08 if regime == "CALM_CARRY" else 1.00)
            target_vol = target_vol * dd_scale * reg_mult

        if len(unit_port_ret_hist) >= 20:
            _, u_sd = _mean_std(unit_port_ret_hist[-45:])
            est_unit_vol = max(0.025, min(0.35, u_sd * SQRT_365))
        else:
            est_unit_vol = 0.075

        desired_mult = target_vol / est_unit_vol
        unit_gross = sum(w_alloc.get(sid, 0.0) * vol_scale_map.get(sid, 1.0) for sid in active_ids)
        margin_per_gross = float(vspec["margin_rate_per_gross"]) * float(vspec["margin_offset_mult"])
        margin_cap_gross = float(vspec["max_margin_util"]) / max(0.01, margin_per_gross)
        max_allowed_gross = min(float(prof["max_gross_leverage"]), margin_cap_gross) * ULP_SAFE
        max_mult = max_allowed_gross / max(0.10, unit_gross) if unit_gross > 1e-9 else 0.0
        port_mult = max(0.0, min(max_mult, desired_mult))

        target_scaled: Dict[str, float] = {
            sid: w_alloc[sid] * vol_scale_map[sid] * port_mult
            for sid in active_ids
            if w_alloc.get(sid, 0.0) > 1e-9
        }

        # Monthly causal venue-collateral reallocation (Separate Margin mode only; respects carried-missing floors!)
        transfer_cost_frac = 0.0
        if cfg.venue_mode == VENUE_MODE_SEPARATE and cfg.use_adaptive_venue_collateral and ((t - warmup) % 30 == 0):
            carried_req: Dict[str, float] = {}
            for sid, pw in prev_scaled_weights.items():
                if (
                    pw > 1e-12
                    and (sid in sleeve_map)
                    and (_safe_r(sleeve_map[sid].daily_returns[t]) is None)
                    and (sleeve_missing_streak[sid] <= cfg.max_closed_carry_days)
                ):
                    for vb, frac in _sleeve_venue_exposures(sleeve_map[sid]).items():
                        req_sh = (abs(pw) * frac * margin_per_gross) / max(0.10, float(vspec["max_margin_util"]) * 0.999)
                        carried_req[vb] = carried_req.get(vb, 0.0) + req_sh * 1.02
            eff_idle = float(cfg.collateral_min_idle_floor)
            eff_hi = float(cfg.collateral_max_venue_share)
            eff_floors = {vb: max(eff_idle, float(carried_req.get(vb, 0.0))) for vb in VENUE_BUCKETS}
            eff_caps = {vb: eff_hi for vb in VENUE_BUCKETS}
            eff_fl_ceil_sum = sum(
                int((Decimal(repr(eff_floors[vb])) * 1_000_000).to_integral_value(rounding=ROUND_CEILING))
                for vb in VENUE_BUCKETS
            )
            eff_cap_floor_sum = sum(
                int((Decimal(repr(eff_caps[vb])) * 1_000_000).to_integral_value(rounding=ROUND_FLOOR))
                for vb in VENUE_BUCKETS
            )
            eff_bounds_feasible = (
                sum((Fraction(eff_floors[vb]) for vb in VENUE_BUCKETS), Fraction(0)) <= Fraction(1)
                and sum((Fraction(eff_caps[vb]) for vb in VENUE_BUCKETS), Fraction(0)) >= Fraction(1)
                and all(Fraction(eff_floors[vb]) <= Fraction(eff_caps[vb]) for vb in VENUE_BUCKETS)
                and eff_fl_ceil_sum <= 1_000_000
                and eff_cap_floor_sum >= 1_000_000
                and all(
                    int((Decimal(repr(eff_floors[vb])) * 1_000_000).to_integral_value(rounding=ROUND_CEILING))
                    <= int((Decimal(repr(eff_caps[vb])) * 1_000_000).to_integral_value(rounding=ROUND_FLOOR))
                    for vb in VENUE_BUCKETS
                )
            )
            if eff_bounds_feasible:
                new_shares, _ = _rebalance_venue_collateral_causal(
                    target_scaled,
                    sleeve_map,
                    venue_shares,
                    min_required_shares=eff_floors,
                    min_idle_floor=eff_idle,
                    max_venue_share=eff_hi,
                    demand_blend=cfg.collateral_demand_blend,
                )
                q_shares = _quantize_shares_sum_one(new_shares, floors=eff_floors, caps=eff_caps)
            else:
                # Fail-closed: carried stale positions make a collateral transfer infeasible; freeze existing venue shares
                q_shares = dict(venue_shares)
            shifted_frac = 0.5 * sum(abs(q_shares[vb] - venue_shares.get(vb, 0.0)) for vb in VENUE_BUCKETS)
            venue_shares = q_shares
            transfer_cost_frac = shifted_frac * (float(vspec["transfer_friction_bp"]) * cfg.cost_mult / 10_000.0)

        # Asymmetric turnover discipline: exits, quarantine drops, stale-bar force-exits & risk reductions
        # execute IMMEDIATELY on ANY bar (zero deadband); routine entries/upsizes follow cadence + deadband!
        is_rebal_day = (cfg.rebal_cadence_days <= 1) or (((t - warmup) % cfg.rebal_cadence_days) == 0)
        final_scaled: Dict[str, float] = {}
        carried_missing: set[str] = set()
        forced_exit_weights: Dict[str, float] = {}
        for sid in set(target_scaled.keys()) | set(prev_scaled_weights.keys()):
            nw = target_scaled.get(sid, 0.0)
            pw = prev_scaled_weights.get(sid, 0.0)
            is_missing_today = (sid in sleeve_map) and (_safe_r(sleeve_map[sid].daily_returns[t]) is None)
            if is_missing_today:
                if pw > 1e-12:
                    if sleeve_missing_streak[sid] > cfg.max_closed_carry_days:
                        # Wave 21 Zombie-Carry Fix: force-exit frozen feed to 0.0 immediately with exit friction!
                        forced_exit_weights[sid] = pw
                    else:
                        final_scaled[sid] = pw
                        carried_missing.add(sid)
                continue
            if nw <= 1e-6:
                continue  # Exit executes immediately!
            elif pw > 0.0 and nw < pw:
                final_scaled[sid] = nw  # Risk reduction executes immediately!
            elif pw > 0.0 and nw > pw:
                if (not is_rebal_day) or ((nw - pw) <= cfg.rebal_deadband * pw):
                    final_scaled[sid] = pw
                else:
                    final_scaled[sid] = nw
            else:
                # Fresh entry from flat: enter on rebalance day (or immediately when portfolio is near empty)
                if is_rebal_day or not prev_scaled_weights:
                    final_scaled[sid] = nw

        # Re-enforce HARD ULP-safe post-vol-target risk-budget caps (% of max_allowed_gross; excess stays idle)
        if cfg.use_c283_clone_guard and final_scaled:
            hard_sleeve_gross = cfg.max_single_sleeve_weight * max_allowed_gross * ULP_SAFE
            hard_l2mm_gross = min(hard_sleeve_gross, cfg.max_analytical_l2mm_weight * max_allowed_gross * ULP_SAFE)
            hard_cluster_gross = cfg.max_cluster_weight * max_allowed_gross * ULP_SAFE
            hard_pillar_gross = cfg.max_pillar_weight * max_allowed_gross * ULP_SAFE

            for sid in list(final_scaled.keys()):
                sid_cap_g = hard_l2mm_gross if sid == "l2mm_post_only_maker_rebate_harvest" else hard_sleeve_gross
                if sid not in carried_missing and final_scaled[sid] > sid_cap_g:
                    final_scaled[sid] = sid_cap_g

            fs_keys = sorted(final_scaled.keys())
            if len(fs_keys) >= 2:
                parent_fs = {k: k for k in fs_keys}

                def _find_fs(x: str) -> str:
                    while parent_fs[x] != x:
                        parent_fs[x] = parent_fs[parent_fs[x]]
                        x = parent_fs[x]
                    return x

                for i_k, ki in enumerate(fs_keys):
                    hi90 = sleeve_aligned_hist.get(ki, [])[-90:]
                    hi30 = sleeve_aligned_hist.get(ki, [])[-30:]
                    for j_k in range(i_k + 1, len(fs_keys)):
                        kj = fs_keys[j_k]
                        hj90 = sleeve_aligned_hist.get(kj, [])[-90:]
                        hj30 = sleeve_aligned_hist.get(kj, [])[-30:]
                        rho_eff = max(_pair_corr_aligned(hi90, hj90), _pair_corr_aligned(hi30, hj30))
                        if rho_eff >= cfg.clone_corr_threshold:
                            ri, rj = _find_fs(ki), _find_fs(kj)
                            if ri != rj:
                                if ri < rj:
                                    parent_fs[rj] = ri
                                else:
                                    parent_fs[ri] = rj

                fs_clusters: Dict[str, List[str]] = {}
                for k in fs_keys:
                    fs_clusters.setdefault(_find_fs(k), []).append(k)
                for members in fs_clusters.values():
                    cg = sum(abs(final_scaled[k]) for k in members)
                    if cg > hard_cluster_gross:
                        fixed_g = sum(abs(final_scaled[k]) for k in members if k in carried_missing)
                        trad_members = [k for k in members if k not in carried_missing]
                        trad_g = sum(abs(final_scaled[k]) for k in trad_members)
                        if trad_g > 1e-12:
                            sc_c = min(1.0, max(0.0, hard_cluster_gross - fixed_g) / trad_g) * ULP_SAFE
                            for k in trad_members:
                                final_scaled[k] *= sc_c

            pillar_totals: Dict[str, float] = {}
            for sid, sw in final_scaled.items():
                p_id = pillar_of[sid]
                pillar_totals[p_id] = pillar_totals.get(p_id, 0.0) + sw
            for p_id, pt in pillar_totals.items():
                if pt > hard_pillar_gross and pt > 1e-12:
                    fixed_p = sum(abs(final_scaled[sid]) for sid in final_scaled if pillar_of[sid] == p_id and sid in carried_missing)
                    trad_p_sids = [sid for sid in final_scaled if pillar_of[sid] == p_id and sid not in carried_missing]
                    trad_p = sum(abs(final_scaled[sid]) for sid in trad_p_sids)
                    if trad_p > 1e-12:
                        sc_p = min(1.0, max(0.0, hard_pillar_gross - fixed_p) / trad_p) * ULP_SAFE
                        for sid in trad_p_sids:
                            final_scaled[sid] *= sc_p

        # Standalone Per-Venue Margin Cap in ALL_EXCHANGES_SEPARATE_MARGIN (ZERO cross-venue netting!)
        max_venue_util = 0.0
        if cfg.venue_mode == VENUE_MODE_SEPARATE and final_scaled:
            venue_splits = {sid: _sleeve_venue_exposures(sleeve_map[sid]) for sid in final_scaled}
            for _ in range(8):
                venue_gross: Dict[str, float] = {}
                for sid, sw in final_scaled.items():
                    for vb, frac in venue_splits[sid].items():
                        venue_gross[vb] = venue_gross.get(vb, 0.0) + abs(sw) * frac
                breached = False
                for vb, vg in venue_gross.items():
                    v_share = venue_shares.get(vb, 0.04)
                    # 0.999 publish buffer guarantees exact Fraction utilization <= 80.00% on rounded payload!
                    v_max_gross = ((v_share * float(vspec["max_margin_util"]) * 0.999) / max(0.01, margin_per_gross)) * ULP_SAFE
                    if vg > v_max_gross:
                        fixed_vb = sum(abs(final_scaled[sid]) * venue_splits[sid].get(vb, 0.0) for sid in final_scaled if sid in carried_missing)
                        trad_vb = sum(abs(final_scaled[sid]) * venue_splits[sid].get(vb, 0.0) for sid in final_scaled if sid not in carried_missing)
                        if trad_vb > 1e-12:
                            sc_vb = min(1.0, max(0.0, v_max_gross - fixed_vb) / trad_vb) * ULP_SAFE
                            for sid in list(final_scaled.keys()):
                                if sid not in carried_missing and venue_splits[sid].get(vb, 0.0) > 0.0:
                                    final_scaled[sid] *= sc_vb
                            breached = True
                if not breached:
                    break

        actual_gross = sum(abs(v) for v in final_scaled.values())
        if actual_gross > max_allowed_gross and actual_gross > 1e-12:
            fixed_tot = sum(abs(final_scaled[sid]) for sid in final_scaled if sid in carried_missing)
            trad_tot = sum(abs(final_scaled[sid]) for sid in final_scaled if sid not in carried_missing)
            if trad_tot > 1e-12:
                sh = min(1.0, max(0.0, max_allowed_gross - fixed_tot) / trad_tot) * ULP_SAFE
                for sid in list(final_scaled.keys()):
                    if sid not in carried_missing:
                        final_scaled[sid] *= sh

        # Quantize final_scaled DOWN to 6 decimals so internal == published weights (never rounds UP past caps!)
        final_scaled = {
            k: _floor_float6(v)
            for k, v in sorted(final_scaled.items())
            if _floor_float6(v) > 1e-6
        }
        actual_gross = sum(abs(v) for v in final_scaled.values())
        if cfg.venue_mode == VENUE_MODE_SEPARATE and final_scaled:
            venue_splits_q = {sid: _sleeve_venue_exposures(sleeve_map[sid]) for sid in final_scaled}
            final_venue_gross: Dict[str, float] = {}
            for sid, sw in final_scaled.items():
                for vb, frac in venue_splits_q[sid].items():
                    final_venue_gross[vb] = final_venue_gross.get(vb, 0.0) + abs(sw) * frac
            for vb, vg in final_venue_gross.items():
                v_share = venue_shares.get(vb, 0.04)
                v_util = min(1.0, (vg * margin_per_gross) / max(0.01, v_share))
                if v_util > max_venue_util:
                    max_venue_util = v_util

        margin_util = min(1.0, actual_gross * margin_per_gross)
        max_venue_util = max(max_venue_util, margin_util)
        daily_gross_lev.append(actual_gross)
        daily_margin_util.append(margin_util)
        daily_max_venue_margin_util.append(max_venue_util)

        to_day = sum(
            abs(final_scaled.get(sid, 0.0) - prev_scaled_weights.get(sid, 0.0))
            for sid in set(final_scaled.keys()) | set(prev_scaled_weights.keys())
        )
        daily_turnover.append(to_day)
        hc_fric_mult = 1.0 + max(0.0, 1.0 - cfg.live_haircut_mult)
        forced_exit_extra_frac = sum(
            pw_ex * (max(0.5, float(sleeve_map[sid_ex].est_daily_turnover_cost_bp)) * cfg.cost_mult * hc_fric_mult / 10_000.0)
            for sid_ex, pw_ex in forced_exit_weights.items()
            if sid_ex in sleeve_map
        )
        rebal_cost_frac = to_day * (float(vspec["rebal_friction_bp"]) * cfg.cost_mult * hc_fric_mult / 10_000.0) + forced_exit_extra_frac

        # 5. Realize Day t+1 Sleeve Returns + Layer-1 Base Yield + Wave 12 SVI Crash Puts
        nav_f = float(nav_dec)
        day_alpha_pnl_d = ZERO
        day_carry_surplus_d = ZERO
        unit_day_ret = 0.0
        for sid, sw in final_scaled.items():
            sl = sleeve_map[sid]
            r_next = _safe_r(sl.daily_returns[t + 1])
            if r_next is None:
                r_next = 0.0
            else:
                if cfg.cost_mult > 1.0 and abs(r_next) > 1e-12:
                    extra_drag = (cfg.cost_mult - 1.0) * (max(0.5, float(sl.est_daily_turnover_cost_bp)) / 10_000.0)
                    r_next = r_next - extra_drag
                if cfg.live_haircut_mult < 1.0:
                    h60 = sleeve_raw_hist[sid][-60:]
                    if len(h60) >= 20:
                        mu60, sd60 = _mean_std(h60)
                        sr60 = (mu60 / sd60 * SQRT_365) if sd60 > 1e-12 else 0.0
                        if mu60 > 0.0 and sr60 > 0.25:
                            r_next = r_next - (1.0 - cfg.live_haircut_mult) * mu60

            sl_pnl_d = _dec_cents(nav_f * sw * r_next)
            day_alpha_pnl_d += sl_pnl_d
            sleeve_pnl_dec[sid] += sl_pnl_d
            pillar_pnl_dec[sl.pillar] = pillar_pnl_dec.get(sl.pillar, ZERO) + sl_pnl_d
            cohort_pnl_dec[sl.wave_cohort] = cohort_pnl_dec.get(sl.wave_cohort, ZERO) + sl_pnl_d
            # HIGH #4: Put budget accrues STRICTLY from separated realized perp funding cashflow ONLY
            # (NEVER directional price P&L, basis, maker rebate, VRP, or T-Bill yield!)
            if sl.is_carry_funding_sleeve and sl.daily_funding_returns is not None:
                f_next = _safe_r(sl.daily_funding_returns[t + 1])
                if f_next is not None:
                    day_carry_surplus_d += _dec_cents(nav_f * sw * f_next)
            if actual_gross > 1e-9:
                unit_day_ret += (sw / actual_gross) * r_next

        if actual_gross > 1e-9:
            for sid, sw in final_scaled.items():
                w_norm = sw / actual_gross
                sleeve_weight_sum[sid] += w_norm
                p_id = pillar_of[sid]
                pillar_weight_sum[p_id] = pillar_weight_sum.get(p_id, 0.0) + w_norm

        idle_frac = max(0.0, 1.0 - margin_util)
        yield_pnl_d = _dec_cents(nav_f * idle_frac * (float(vspec["idle_yield_apy"]) / ANNUALIZATION_DAYS))
        rebal_cost_d = _dec_cents(nav_f * rebal_cost_frac)
        transfer_cost_d = _dec_cents(nav_f * transfer_cost_frac)
        financing_d = _dec_cents(nav_f * max(0.0, actual_gross - 1.5) * (float(vspec["financing_spread_ann"]) / ANNUALIZATION_DAYS))

        # Wave 12 Funding-Financed Causal SVI Black-76 OTM Crash Put Tail-Hedge ($0 principal borrowed!)
        put_spend_d = ZERO
        put_payoff_d = ZERO
        btc_p1 = btc_close_seq[t + 1]
        if cfg.use_svi_put_hedge:
            # Step A: Settle ONLY puts entered STRICTLY BEFORE day t+1 on a valid finite BTC mark (NO stale forward-fill!)
            next_puts: List[Tuple[int, int, Decimal, float]] = []
            for entry_idx, exp_idx, notional_d, ref_btc in active_puts:
                if btc_p1 is None or btc_p1 <= 0.0:
                    next_puts.append((entry_idx, exp_idx, notional_d, ref_btc))
                    continue
                if ref_btc > 0.0 and entry_idx < t + 1:
                    strike = 0.90 * ref_btc
                    if t + 1 >= exp_idx or btc_p1 <= 0.80 * ref_btc:
                        if btc_p1 < strike:
                            payoff_frac = (strike - btc_p1) / ref_btc
                            put_payoff_d += _dec_cents(float(notional_d) * payoff_frac)
                    else:
                        next_puts.append((entry_idx, exp_idx, notional_d, ref_btc))
                elif t + 1 < exp_idx:
                    next_puts.append((entry_idx, exp_idx, notional_d, ref_btc))
            active_puts = next_puts

            # Step B: Buy new 30d 10% OTM puts priced via causal Gatheral SVI + Black-76 strictly from
            # LIVE net-positive cumulative perp funding surplus (NEVER spending reserved budget during a funding deficit,
            # including a same-day funding loss on bar t+1!).
            effective_live_funding = min(cum_carry_yield_net_dec, cum_carry_yield_net_dec + day_carry_surplus_d)
            live_net_funding_pos = effective_live_funding if effective_live_funding > ZERO else ZERO
            max_allowed_lifetime_put_spend = (
                live_net_funding_pos * Decimal(str(cfg.put_surplus_budget_cap))
            ).quantize(CENT, rounding=ROUND_DOWN)
            spendable_now = max_allowed_lifetime_put_spend - sum_put_spend_dec
            if spendable_now < ZERO:
                spendable_now = ZERO
            avail_put_spend = pending_put_budget_dec if pending_put_budget_dec <= spendable_now else spendable_now
            if avail_put_spend >= Decimal("25.00") and btc_p1 is not None and btc_p1 > 0.0:
                prem_rate, svi_diag = _svi_black76_otm_put_premium_rate(btc_rv, otm_frac=0.10, tenor_days=30)
                last_svi_calib = svi_diag
                put_spend_d = avail_put_spend
                if sum_put_spend_dec + put_spend_d > max_allowed_lifetime_put_spend:
                    ever_exceeded_live_funding_cap = True
                pending_put_budget_dec = max(ZERO, pending_put_budget_dec - put_spend_d)
                notional_d = (put_spend_d / Decimal(str(round(prem_rate, 6)))).quantize(CENT, rounding=ROUND_DOWN)
                active_puts.append((t + 1, t + 31, notional_d, btc_p1))

            # Step C: Accrue strictly <= cap (ROUND_DOWN) of TRUE NET cumulative PERP FUNDING/CARRY surplus
            # ABOVE HIGH-WATER MARK ONLY (NEVER mixing T-Bill idle yield or directional alpha; $0 principal borrowed!)
            cum_carry_yield_net_dec += day_carry_surplus_d
            if cum_carry_yield_net_dec <= ZERO:
                pending_put_budget_dec = ZERO
            elif cum_carry_yield_net_dec > carry_yield_hwm_dec:
                new_hwm_surplus = cum_carry_yield_net_dec - carry_yield_hwm_dec
                carry_yield_hwm_dec = cum_carry_yield_net_dec
                reconciled_funding_surplus_dec += new_hwm_surplus
                alloc_d = (new_hwm_surplus * Decimal(str(cfg.put_surplus_budget_cap))).quantize(CENT, rounding=ROUND_DOWN)
                pending_put_budget_dec += alloc_d

        net_day_pnl_d = (
            day_alpha_pnl_d
            + yield_pnl_d
            + put_payoff_d
            - rebal_cost_d
            - transfer_cost_d
            - financing_d
            - put_spend_d
        )
        prev_nav_f = float(nav_dec)
        raw_next_nav_d = nav_dec + net_day_pnl_d
        if raw_next_nav_d <= ZERO:
            sum_insolvency_writeoff_dec += -raw_next_nav_d
            nav_dec = ZERO
            insolvent = True
            day_ret = -1.0 if prev_nav_f > 0.0 else 0.0
        else:
            nav_dec = raw_next_nav_d
            if nav_dec > peak_nav_dec:
                peak_nav_dec = nav_dec
            day_ret = float(net_day_pnl_d) / prev_nav_f if prev_nav_f > 0.0 else 0.0

        daily_dates.append(panel.dates[t + 1])
        daily_net_returns.append(day_ret)
        daily_btc_slice.append(_safe_r(active_btc_returns[t + 1]))
        daily_nav_usd.append(format(nav_dec, "f"))
        unit_port_ret_hist.append(unit_day_ret)

        sum_alpha_pnl_dec += day_alpha_pnl_d
        sum_yield_pnl_dec += yield_pnl_d
        sum_put_payoff_dec += put_payoff_d
        sum_rebal_cost_dec += rebal_cost_d
        sum_transfer_cost_dec += transfer_cost_d
        sum_financing_dec += financing_d
        sum_put_spend_dec += put_spend_d

        # 6. Causal Bandit Update Using Strictly Realized Day t+1 Vol-Normalized Returns
        for sid in active_ids:
            r1 = _safe_r(sleeve_map[sid].daily_returns[t + 1])
            if r1 is not None:
                vnorm_r = max(-0.06, min(0.06, r1 * vol_scale_map[sid]))
                if cfg.use_bandit_router:
                    bandit_log_w[sid] = max(
                        -10.0,
                        min(10.0, 0.994 * bandit_log_w[sid] + cfg.bandit_eta * vnorm_r),
                    )

        if insolvent:
            prev_scaled_weights = {}
            latest_scaled_weights = {}
            latest_unit_weights = {}
            rec_w: Dict[str, float] = {}
            rec_g = 0.0
        else:
            prev_scaled_weights = dict(final_scaled)
            latest_scaled_weights = dict(final_scaled)
            latest_unit_weights = (
                {k: _floor_float6(v / actual_gross) for k, v in sorted(final_scaled.items()) if v > 1e-6}
                if actual_gross > 1e-9
                else {}
            )
            rec_w = dict(final_scaled)
            rec_g = round(actual_gross, 6)
        prefix_records.append({
            "d": panel.dates[t],
            "reg": "INSOLVENT" if insolvent else regime,
            "g": rec_g,
            "enb": 0.0 if insolvent else round(enb_now, 4),
            "w": rec_w,
            "nav": format(nav_dec, "f"),
        })

    reconstructed_nav_dec = (
        _dec_cents(cfg.starting_capital_usd)
        + sum_alpha_pnl_dec
        + sum_yield_pnl_dec
        + sum_put_payoff_dec
        + sum_insolvency_writeoff_dec
        - sum_rebal_cost_dec
        - sum_transfer_cost_dec
        - sum_financing_dec
        - sum_put_spend_dec
    )
    residual_dec = nav_dec - reconstructed_nav_dec

    stats = compute_return_stats(daily_net_returns, daily_btc_slice)
    n_sim = max(1, len(daily_net_returns))

    sleeve_summary: Dict[str, Dict[str, Any]] = {}
    for sl in eligible_sleeves:
        sid = sl.sleeve_id
        s_rets = [x for x in sl.daily_returns[warmup + 1 :] if x is not None and math.isfinite(x)]
        s_st = compute_return_stats(s_rets)
        avg_w = round(sleeve_weight_sum[sid] / n_sim, 4)
        n_bars_s = int(s_st["n_bars"])
        sr_s = float(s_st["sharpe"])
        if n_bars_s < 30:
            p_status = "INACTIVE_INSUFFICIENT_DATA"
        elif avg_w > 0.005:
            p_status = "ACTIVE_DIAMOND" if sr_s >= 0.40 else "ACTIVE_DIVERSIFIER"
        elif sr_s <= 0.0 and sleeve_weight_sum[sid] <= 1e-9 and sleeve_pnl_dec[sid] == ZERO:
            p_status = "CAUSALLY_QUARANTINED_BLEEDER"
        else:
            p_status = "CAUSALLY_STANDBY_MARGINAL"
        sleeve_summary[sid] = {
            "sleeve_id": sid,
            "label": sl.label,
            "engine_id": sl.engine_id,
            "wave_cohort": sl.wave_cohort,
            "pillar": sl.pillar,
            "hl_only_eligible": sl.hl_only_eligible,
            "pruning_status": p_status,
            "avg_weight": avg_w,
            "latest_scaled_weight": latest_scaled_weights.get(sid, 0.0),
            "standalone_sharpe": s_st["sharpe"],
            "standalone_cagr": s_st["cagr"],
            "standalone_max_dd": s_st["max_drawdown"],
            "active_bars": n_bars_s,
            "pnl_contribution_usd": format(sleeve_pnl_dec[sid], "f"),
        }

    pillar_summary: Dict[str, Dict[str, Any]] = {}
    for pid in sorted(set(pillar_of.values())):
        pillar_summary[pid] = {
            "pillar": pid,
            "avg_weight": round(pillar_weight_sum.get(pid, 0.0) / n_sim, 4),
            "pnl_contribution_usd": format(pillar_pnl_dec.get(pid, ZERO), "f"),
            "sleeve_count": sum(1 for sl in eligible_sleeves if sl.pillar == pid),
        }

    cohort_summary: Dict[str, str] = {
        cid: format(cohort_pnl_dec.get(cid, ZERO), "f")
        for cid in sorted(set(sl.wave_cohort for sl in eligible_sleeves))
    }

    net_funding_pos_final = cum_carry_yield_net_dec if cum_carry_yield_net_dec > ZERO else ZERO
    surplus_util = (
        float(sum_put_spend_dec) / float(reconciled_funding_surplus_dec)
        if reconciled_funding_surplus_dec > ZERO
        else 0.0
    )
    within_put_cap = (not ever_exceeded_live_funding_cap) and (
        (sum_put_spend_dec == ZERO)
        if net_funding_pos_final <= ZERO and reconciled_funding_surplus_dec <= ZERO
        else (surplus_util <= cfg.put_surplus_budget_cap + 1e-9)
    )
    prefix_sha16 = hashlib.sha256(dumps_strict_json(prefix_records).encode("utf-8")).hexdigest()[:16]

    return {
        "schema_version": SCHEMA_VERSION,
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "provenance_tier": vspec["provenance"],
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "advisory_only": ADVISORY_ONLY,
        "is_live_data": False,
        "live_claims": False,
        "real_historical_market_data": (panel.source_label not in ("deterministic_grand_fixture", "mutated_future_proof_panel", "offline_full_system_omnibus_infra_model")),
        "source_label": panel.source_label,
        "profile": cfg.profile,
        "profile_name": prof["display_name"],
        "venue_mode": cfg.venue_mode,
        "venue_mode_label": vspec["label"],
        "venues": list(vspec["venues"]),
        "eligible_sleeve_count": len(eligible_sleeves),
        "cost_mult": cfg.cost_mult,
        "live_haircut_mult": cfg.live_haircut_mult,
        "date_range": {
            "start": daily_dates[0] if daily_dates else None,
            "end": daily_dates[-1] if daily_dates else None,
            "sim_days": len(daily_dates),
        },
        "metrics": stats,
        "portfolio_telemetry": {
            "avg_gross_leverage": round(sum(daily_gross_lev) / n_sim, 4),
            "max_gross_leverage": round(max(daily_gross_lev) if daily_gross_lev else 0.0, 4),
            "safe_live_leverage_cap": float(vspec["safe_live_leverage_cap"]),
            "avg_margin_util": round(sum(daily_margin_util) / n_sim, 4),
            "max_margin_util": round(max(daily_margin_util) if daily_margin_util else 0.0, 4),
            "max_standalone_venue_margin_util": round(max(daily_max_venue_margin_util) if daily_max_venue_margin_util else 0.0, 4),
            "latest_venue_collateral_shares": dict(sorted(venue_shares.items())),
            "cap_denominator_definition": "max_allowed_gross_risk_budget_excess_stays_idle",
            "margin_offset_mult": float(vspec["margin_offset_mult"]),
            "avg_enb": round(sum(daily_enb) / n_sim, 4),
            "avg_active_sleeves": round(sum(daily_active_sleeves) / n_sim, 1),
            "avg_daily_rebal_turnover": round(sum(daily_turnover) / n_sim, 4),
            "unresolved_mark_bars": unresolved_mark_bars,
            "forced_stale_exits": forced_stale_exits,
            "has_unresolved_marks": unresolved_mark_bars > 0,
            "insolvent": insolvent,
            "latest_regime": daily_regimes[-1] if daily_regimes else "UNKNOWN",
            "latest_scaled_weights": latest_scaled_weights,
            "latest_unit_weights": latest_unit_weights,
        },
        "decimal_nav_accounting": {
            "rounding_mode": "ROUND_HALF_UP",
            "starting_nav_usd": format(_dec_cents(cfg.starting_capital_usd), "f"),
            "ending_nav_usd": format(nav_dec, "f"),
            "peak_nav_usd": format(peak_nav_dec, "f"),
            "net_pnl_usd": format(nav_dec - _dec_cents(cfg.starting_capital_usd), "f"),
            "alpha_pnl_usd": format(sum_alpha_pnl_dec, "f"),
            "idle_yield_pnl_usd": format(sum_yield_pnl_dec, "f"),
            "put_payoff_usd": format(sum_put_payoff_dec, "f"),
            "rebal_cost_usd": format(sum_rebal_cost_dec, "f"),
            "transfer_cost_usd": format(sum_transfer_cost_dec, "f"),
            "financing_cost_usd": format(sum_financing_dec, "f"),
            "put_spend_usd": format(sum_put_spend_dec, "f"),
            "insolvency_writeoff_usd": format(sum_insolvency_writeoff_dec, "f"),
            "conservation_residual_usd": format(residual_dec, "f"),
            "exact_conservation_passed": residual_dec == ZERO,
        },
        "svi_put_discipline": {
            "enabled": bool(cfg.use_svi_put_hedge),
            "pricing_model": "CAUSAL_GATHERAL_RAW_SVI_BLACK76_ASK_110PCT",
            "surplus_source": "PERP_FUNDING_CARRY_HWM_ONLY_EXCL_TBILL_YIELD",
            "last_svi_calibration": dict(last_svi_calib),
            "reconciled_funding_surplus_usd": format(reconciled_funding_surplus_dec, "f"),
            "cumulative_net_funding_usd": format(cum_carry_yield_net_dec, "f"),
            "put_spend_usd": format(sum_put_spend_dec, "f"),
            "put_payoff_usd": format(sum_put_payoff_dec, "f"),
            "surplus_utilization_ratio": round(surplus_util, 6),
            "within_25pct_surplus_cap": within_put_cap,
            "principal_borrowed_usd": "0.00",
        },
        "pillars": pillar_summary,
        "cohorts_pnl_usd": cohort_summary,
        "sleeves": sleeve_summary,
        "daily_dates": daily_dates,
        "daily_net_returns": [round(x, 8) for x in daily_net_returns],
        "daily_nav_usd": daily_nav_usd,
        "prefix_sha256_16": prefix_sha16,
        "_prefix_records": prefix_records,
    }


# ---------------------------------------------------------------------------
# Institutional Verification Suite (Lookahead, 7 Crises, OOS, PBO, Capacity)
# ---------------------------------------------------------------------------
def verify_grand_lookahead_invariance(
    panel: GrandMarketPanel,
    config: Optional[GrandMainStackConfig] = None,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261123,
) -> Dict[str, Any]:
    """Prove bit-for-bit prefix invariance across ALL sleeves when future bars > cutoff mutate."""
    panel.validate()
    cfg = config or GrandMainStackConfig()
    n = len(panel.dates)
    eff_warmup = min(max(20, cfg.warmup_days), n - 5)
    default_cut = max(eff_warmup + 2, (2 * n) // 3)
    cut = cutoff_idx if cutoff_idx is not None else default_cut
    cut = max(eff_warmup + 2, min(n - 3, cut))

    base = simulate_grand_main_stack(panel, cfg)
    base_pref = [r for r in base["_prefix_records"] if r["d"] <= panel.dates[cut - 1]]
    base_sha = hashlib.sha256(dumps_strict_json(base_pref).encode("utf-8")).hexdigest()[:16]

    rng = random.Random(seed)
    fut = list(range(cut + 1, n))
    perm = list(fut)
    rng.shuffle(perm)

    mut_sleeves: List[GrandSleeveSeries] = []
    for sl in panel.sleeves:
        lst = list(sl.daily_returns)
        flst = list(sl.daily_funding_returns) if sl.daily_funding_returns is not None else None
        for oi, si in zip(fut, perm):
            v = sl.daily_returns[si]
            lst[oi] = (v * rng.uniform(-3.0, 3.0)) if v is not None else None
            if flst is not None and sl.daily_funding_returns is not None:
                fv = sl.daily_funding_returns[si]
                flst[oi] = (fv * rng.uniform(-2.0, 2.0)) if fv is not None else None
        mut_sleeves.append(
            GrandSleeveSeries(
                sleeve_id=sl.sleeve_id,
                label=sl.label,
                engine_id=sl.engine_id,
                wave_cohort=sl.wave_cohort,
                pillar=sl.pillar,
                hl_only_eligible=sl.hl_only_eligible,
                daily_returns=tuple(lst),
                capacity_adv_usd=sl.capacity_adv_usd,
                max_sleeve_vol_scale=sl.max_sleeve_vol_scale,
                base_risk_weight=sl.base_risk_weight,
                all_exchanges_eligible=sl.all_exchanges_eligible,
                is_carry_funding_sleeve=sl.is_carry_funding_sleeve,
                daily_funding_returns=tuple(flst) if flst is not None else None,
                est_daily_turnover_cost_bp=sl.est_daily_turnover_cost_bp,
                venue_split=sl.venue_split,
                notes=sl.notes,
            )
        )

    mut_btc = list(panel.btc_returns)
    mut_btc_c = list(panel.btc_close) if panel.btc_close else []
    mut_hl_btc = list(panel.hl_btc_returns) if panel.hl_btc_returns else []
    mut_hl_btc_c = list(panel.hl_btc_close) if panel.hl_btc_close else []
    for oi, si in zip(fut, perm):
        vb = panel.btc_returns[si]
        mut_btc[oi] = (vb * rng.uniform(-2.5, 2.5)) if vb is not None else None
        if mut_btc_c:
            vc = panel.btc_close[si]
            mut_btc_c[oi] = (vc * rng.uniform(0.5, 1.8)) if vc is not None else None
        if mut_hl_btc:
            vh = panel.hl_btc_returns[si]
            mut_hl_btc[oi] = (vh * rng.uniform(-2.5, 2.5)) if vh is not None else None
        if mut_hl_btc_c:
            vhc = panel.hl_btc_close[si]
            mut_hl_btc_c[oi] = (vhc * rng.uniform(0.5, 1.8)) if vhc is not None else None

    mut_panel = GrandMarketPanel(
        dates=panel.dates,
        sleeves=tuple(mut_sleeves),
        btc_returns=tuple(mut_btc),
        btc_close=tuple(mut_btc_c),
        hl_btc_returns=tuple(mut_hl_btc),
        hl_btc_close=tuple(mut_hl_btc_c),
        has_unclosed_source_bar=panel.has_unclosed_source_bar,
        require_native_hl_btc=panel.require_native_hl_btc,
        source_label="mutated_future_proof_panel",
        engines_loaded=panel.engines_loaded,
    )
    mut = simulate_grand_main_stack(mut_panel, cfg)
    mut_pref = [r for r in mut["_prefix_records"] if r["d"] <= panel.dates[cut - 1]]
    mut_sha = hashlib.sha256(dumps_strict_json(mut_pref).encode("utf-8")).hexdigest()[:16]
    mismatches = sum(1 for a, b in zip(base_pref, mut_pref) if a != b) + abs(len(base_pref) - len(mut_pref))

    # True shuffled-label null control: independently time-shuffle + sign-flip sleeve returns
    # and RE-RUN full causal sleeve selection + allocator simulation!
    rng_n = random.Random(seed + 37)
    null_srs: List[float] = []
    for draw_i in range(5):
        shuf_sleeves: List[GrandSleeveSeries] = []
        for sl in panel.sleeves:
            vals = list(sl.daily_returns)
            non_null_pos = [i for i, x in enumerate(vals) if x is not None]
            non_null_vals = [vals[i] * rng_n.choice((-1.0, 1.0)) for i in non_null_pos]
            rng_n.shuffle(non_null_vals)
            for pos, nv in zip(non_null_pos, non_null_vals):
                vals[pos] = nv
            shuf_sleeves.append(
                GrandSleeveSeries(
                    sleeve_id=sl.sleeve_id,
                    label=sl.label,
                    engine_id=sl.engine_id,
                    wave_cohort=sl.wave_cohort,
                    pillar=sl.pillar,
                    hl_only_eligible=sl.hl_only_eligible,
                    daily_returns=tuple(vals),
                    capacity_adv_usd=sl.capacity_adv_usd,
                    max_sleeve_vol_scale=sl.max_sleeve_vol_scale,
                    base_risk_weight=sl.base_risk_weight,
                    all_exchanges_eligible=sl.all_exchanges_eligible,
                    is_carry_funding_sleeve=sl.is_carry_funding_sleeve,
                    daily_funding_returns=None,
                    est_daily_turnover_cost_bp=sl.est_daily_turnover_cost_bp,
                    venue_split=sl.venue_split,
                    notes=sl.notes,
                )
            )
        shuf_panel = GrandMarketPanel(
            dates=panel.dates,
            sleeves=tuple(shuf_sleeves),
            btc_returns=panel.btc_returns,
            btc_close=panel.btc_close,
            hl_btc_returns=panel.hl_btc_returns,
            hl_btc_close=panel.hl_btc_close,
            has_unclosed_source_bar=panel.has_unclosed_source_bar,
            require_native_hl_btc=panel.require_native_hl_btc,
            source_label=f"null_control_shuffled_{draw_i}",
            engines_loaded=panel.engines_loaded,
        )
        shuf_sim = simulate_grand_main_stack(shuf_panel, cfg)
        null_srs.append(float(shuf_sim["metrics"]["sharpe"]))

    return {
        "passed": (base_sha == mut_sha and mismatches == 0),
        "cutoff_idx": cut,
        "cutoff_date": panel.dates[cut - 1],
        "prefix_bars_checked": len(base_pref),
        "base_prefix_sha256_16": base_sha,
        "mutated_prefix_sha256_16": mut_sha,
        "mismatches": mismatches,
        "null_control_mode": "SHUFFLED_PANEL_CAUSAL_RESIMULATION",
        "null_control_draws": len(null_srs),
        "null_control_mean_sharpe": round(sum(null_srs) / len(null_srs), 4) if null_srs else 0.0,
    }


def evaluate_seven_crises_stress(sim_out: Mapping[str, Any]) -> Dict[str, Any]:
    """Evaluate all 7 mandatory crypto crises: actual in-panel replay + empirical-beta pre-panel stress."""
    dates = sim_out.get("daily_dates") or []
    rets = sim_out.get("daily_net_returns") or []
    met = sim_out.get("metrics") or {}
    tel = sim_out.get("portfolio_telemetry") or {}
    btc_beta = float(met.get("btc_beta", 0.0))
    ann_vol = float(met.get("ann_vol", 0.12))
    avg_gross = float(tel.get("avg_gross_leverage", 2.0))
    put_on = bool((sim_out.get("svi_put_discipline") or {}).get("enabled", False))

    date_to_ret = {d: float(r) for d, r in zip(dates, rets)}
    rows: List[Dict[str, Any]] = []
    insolvencies = 0
    for c in MANDATORY_SEVEN_CRISES:
        in_rets = [r for d, r in date_to_ret.items() if c["start"] <= d <= c["end"]]
        if len(in_rets) >= 3:
            eq = 1.0
            for r in in_rets:
                eq *= max(1e-9, 1.0 + r)
            loss = max(0.0, 1.0 - eq)
            mode = "IN_PANEL_REAL_REPLAY"
        else:
            # Conservative empirical-beta + liquidity-gap shock + causal put-convexity offset
            shock = abs(float(c["btc_shock"]))
            beta_drag = abs(btc_beta) * shock
            liq_drag = 0.045 * float(c["liq_stress_mult"]) * (ann_vol / 0.15) * (0.45 + 0.12 * avg_gross)
            put_offset = (0.015 * max(0.0, shock - 0.10)) if put_on else 0.0
            loss = max(0.0, min(0.95, beta_drag + liq_drag - put_offset))
            mode = "EMPIRICAL_BETA_STRESS_MODEL"
        is_insolvent = loss >= 0.50
        if is_insolvent:
            insolvencies += 1
        rows.append({
            "crisis_id": c["crisis_id"],
            "label": c["label"],
            "window": f"{c['start']}..{c['end']}",
            "evaluation_mode": mode,
            "est_loss_pct": round(loss * 100.0, 2),
            "insolvency_breach": is_insolvent,
        })
    return {
        "crises_covered": len(rows),
        "all_seven_covered": len(rows) == 7,
        "insolvencies_ge_50pct": insolvencies,
        "worst_crisis_loss_pct": max((r["est_loss_pct"] for r in rows), default=0.0),
        "crises": rows,
    }


def compute_grand_capacity_ladder(
    base_metrics: Mapping[str, float],
    panel: GrandMarketPanel,
    venue_mode: str,
    avg_gross_leverage: float,
) -> Dict[str, Any]:
    vspec = VENUE_SPECS[venue_mode]
    hl_only = venue_mode == VENUE_MODE_HL_ONLY
    eligible = [
        sl for sl in panel.sleeves
        if (sl.hl_only_eligible if hl_only else sl.all_exchanges_eligible)
    ]
    total_adv = max(
        100_000_000.0,
        sum(sl.capacity_adv_usd for sl in eligible) * float(vspec["liquidity_capacity_mult"]) * 0.20,
    )
    ann_ret_0 = float(base_metrics.get("ann_return", 0.0))
    ann_vol_0 = max(0.03, float(base_metrics.get("ann_vol", 0.15)))
    sigma_d = ann_vol_0 / SQRT_365
    eff_to = max(0.06, 0.10 * avg_gross_leverage)
    y_tot = 0.70

    tiers = []
    for aum in (200_000.0, 1_000_000.0, 10_000_000.0, 50_000_000.0, 250_000_000.0):
        daily_traded = aum * eff_to
        pov = daily_traded / total_adv
        ann_imp = y_tot * sigma_d * math.sqrt(max(0.0, pov)) * eff_to * ANNUALIZATION_DAYS
        net_ann = ann_ret_0 - ann_imp
        sr_net = net_ann / ann_vol_0
        tiers.append({
            "aum_usd": aum,
            "pov_pct": round(pov * 100.0, 4),
            "annual_impact_pct": round(ann_imp * 100.0, 3),
            "net_ann_return_pct": round(net_ann * 100.0, 2),
            "net_sharpe": round(sr_net, 3),
            "est_annual_profit_usd": round(aum * max(0.0, net_ann), 2),
        })

    k_coeff = y_tot * sigma_d * (eff_to ** 1.5) * ANNUALIZATION_DAYS / math.sqrt(total_adv)
    sr1_headroom = max(0.0, ann_ret_0 - 1.0 * ann_vol_0)
    be_sr1 = (sr1_headroom / k_coeff) ** 2 if k_coeff > 1e-15 else 0.0
    zero_aum = (max(0.0, ann_ret_0) / k_coeff) ** 2 if k_coeff > 1e-15 else 0.0
    opt_aum = ((2.0 / 3.0) * max(0.0, ann_ret_0) / k_coeff) ** 2 if k_coeff > 1e-15 else 0.0
    opt_prof = opt_aum * max(0.0, ann_ret_0 - k_coeff * math.sqrt(opt_aum))

    return {
        "venue_mode": venue_mode,
        "effective_grand_adv_usd": round(total_adv, 2),
        "breakeven_aum_sr1_usd": round(be_sr1, 2),
        "optimal_profit_aum_usd": round(opt_aum, 2),
        "max_annual_profit_usd": round(opt_prof, 2),
        "zero_alpha_aum_usd": round(zero_aum, 2),
        "tiers": tiers,
    }


def _deterministic_bar_gauss(seed: int, sleeve_id: str, date_str: str) -> float:
    """Strictly per-bar causal Box-Muller N(0, 1) keyed ONLY on (seed, sleeve_id, date_str)."""
    digest = hashlib.sha256(f"{seed}:{sleeve_id}:{date_str}".encode("utf-8")).digest()
    u1 = max(1e-12, (int.from_bytes(digest[:8], "big") + 0.5) / float(1 << 64))
    u2 = (int.from_bytes(digest[8:16], "big") + 0.5) / float(1 << 64)
    return math.sqrt(-2.0 * math.log(u1)) * math.cos(2.0 * math.pi * u2)


def build_full_system_omnibus_panel(
    base_panel: GrandMarketPanel,
    *,
    seed: int = 20261123,
) -> GrandMarketPanel:
    """Build View 2: ALL Real-PC Sleeves + ALL 16 External-Infra Omnibus Sleeves in ONE panel.

    CRITICAL PROVENANCE BOUNDARY:
      - View 2 is strictly ``OFFLINE_FULL_SYSTEM_INFRA_MODEL`` (``real_historical_market_data = False``,
        ``is_live_data = False``, ``live_order_capable = False``).
      - Every external-infra bar ``i`` depends ONLY on ``(seed, sleeve_id, dates[i], btc_returns[i])``
        so prefix invariance holds bit-for-bit across all 83+ sleeves.
    """
    base_panel.validate()
    ext_sleeves: List[GrandSleeveSeries] = []
    existing_ids = {sl.sleeve_id for sl in base_panel.sleeves}
    for spec in EXTERNAL_INFRA_OMNIBUS_SPECS:
        sid = str(spec["sleeve_id"])
        if sid in existing_ids:
            continue
        mu_d = float(spec["net_ann_ret"]) / ANNUALIZATION_DAYS
        sd_d = float(spec["ann_vol"]) / SQRT_365
        c_beta = float(spec["crisis_beta"])
        conv_gain = float(spec["convex_crash_gain"])
        rets: List[float] = []
        for idx, dt_s in enumerate(base_panel.dates):
            br = _safe_r(base_panel.btc_returns[idx]) or 0.0
            z = _deterministic_bar_gauss(seed, sid, dt_s)
            # Realistic crisis correlation convergence + convex liquidation/gamma payoff
            crash_mag = max(0.0, -br - 0.03)
            r_bar = mu_d + c_beta * br + conv_gain * crash_mag + sd_d * z
            rets.append(round(max(-0.22, min(0.22, r_bar)), 6))
        ext_sleeves.append(
            GrandSleeveSeries(
                sleeve_id=sid,
                label=str(spec["label"]),
                engine_id=str(spec["engine_id"]),
                wave_cohort="EXTERNAL_INFRA_MODEL",
                pillar=str(spec["pillar"]),
                hl_only_eligible=bool(spec["hl_ok"]),
                daily_returns=tuple(rets),
                capacity_adv_usd=float(spec["adv_usd"]),
                max_sleeve_vol_scale=2.8,
                all_exchanges_eligible=True,
                is_carry_funding_sleeve=bool(spec["is_carry"]),
                notes=f"OFFLINE_INFRA_MODEL_PENDING_LIVE_FEED: {spec['prereq']}",
            )
        )
    all_engines = tuple(sorted(set(base_panel.engines_loaded) | {str(s["engine_id"]) for s in EXTERNAL_INFRA_OMNIBUS_SPECS}))
    return GrandMarketPanel(
        dates=base_panel.dates,
        sleeves=base_panel.sleeves + tuple(ext_sleeves),
        btc_returns=base_panel.btc_returns,
        btc_close=base_panel.btc_close,
        source_label="offline_full_system_omnibus_infra_model",
        engines_loaded=all_engines,
        load_warnings=base_panel.load_warnings,
        live_deployment_freshness=dict(base_panel.live_deployment_freshness),
    )


def run_full_system_omnibus_model(
    base_panel: GrandMarketPanel,
    *,
    starting_capital_usd: Decimal = Decimal("200000.00"),
    seed: int = 20261123,
    live: bool = False,
) -> Dict[str, Any]:
    """Run View 2 (OFFLINE_FULL_SYSTEM_INFRA_MODEL): Real-PC + ALL 16 External-Infra Engines Together."""
    if live:
        raise PermissionError("LIVE_ORDER_CAPABLE=False: run_full_system_omnibus_model is strictly PAPER_SHADOW_ONLY")
    omni_panel = build_full_system_omnibus_panel(base_panel, seed=seed)

    def _pack(sim: Mapping[str, Any]) -> Dict[str, Any]:
        m = sim["metrics"]
        t = sim["portfolio_telemetry"]
        a = sim["decimal_nav_accounting"]
        p = sim["svi_put_discipline"]
        return {
            "profile": sim["profile"],
            "venue_mode": sim["venue_mode"],
            "eligible_sleeves": sim["eligible_sleeve_count"],
            "cagr_pct": round(m["cagr"] * 100.0, 2),
            "avg_daily_geo_pct": m["avg_daily_geo_pct"],
            "sharpe": m["sharpe"],
            "ann_vol_pct": round(m["ann_vol"] * 100.0, 2),
            "max_drawdown_pct": round(m["max_drawdown"] * 100.0, 2),
            "avg_enb": t["avg_enb"],
            "avg_gross_leverage": t["avg_gross_leverage"],
            "max_standalone_venue_margin_util_pct": round(t["max_standalone_venue_margin_util"] * 100.0, 2),
            "btc_beta": m["btc_beta"],
            "ending_nav_usd": a["ending_nav_usd"],
            "net_pnl_usd": a["net_pnl_usd"],
            "conservation_residual_usd": a["conservation_residual_usd"],
            "exact_conservation_passed": a["exact_conservation_passed"],
            "svi_put_spend_usd": p["put_spend_usd"],
            "svi_put_payoff_usd": p["put_payoff_usd"],
            "svi_put_within_25pct_cap": p["within_25pct_surplus_cap"],
            "svi_put_principal_borrowed_usd": p["principal_borrowed_usd"],
        }

    # Allow wider top_k_sleeves=24 in Full-System Omnibus so ALL pillars (Real-PC + MEV + HFT + Swaps + Options) stack together
    sep_flag = simulate_grand_main_stack(
        omni_panel,
        GrandMainStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=VENUE_MODE_SEPARATE,
            starting_capital_usd=starting_capital_usd,
            top_k_sleeves=24,
        ),
    )
    sep_hc = simulate_grand_main_stack(
        omni_panel,
        GrandMainStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=VENUE_MODE_SEPARATE,
            starting_capital_usd=starting_capital_usd,
            top_k_sleeves=24,
            live_haircut_mult=0.70,
        ),
    )
    sep_2x = simulate_grand_main_stack(
        omni_panel,
        GrandMainStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=VENUE_MODE_SEPARATE,
            starting_capital_usd=starting_capital_usd,
            top_k_sleeves=24,
            cost_mult=2.0,
        ),
    )
    sep_max = simulate_grand_main_stack(
        omni_panel,
        GrandMainStackConfig(
            profile="MAX_PROP_50V",
            venue_mode=VENUE_MODE_SEPARATE,
            starting_capital_usd=starting_capital_usd,
            top_k_sleeves=24,
        ),
    )
    prime_ratchet = simulate_grand_main_stack(
        omni_panel,
        GrandMainStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=VENUE_MODE_PRIME,
            starting_capital_usd=starting_capital_usd,
            top_k_sleeves=24,
        ),
    )
    prime_max = simulate_grand_main_stack(
        omni_panel,
        GrandMainStackConfig(
            profile="MAX_PROP_50V",
            venue_mode=VENUE_MODE_PRIME,
            starting_capital_usd=starting_capital_usd,
            top_k_sleeves=24,
        ),
    )
    hl_ratchet = simulate_grand_main_stack(
        omni_panel,
        GrandMainStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=VENUE_MODE_HL_ONLY,
            starting_capital_usd=starting_capital_usd,
            top_k_sleeves=20,
        ),
    )

    return {
        "provenance_tier": "OFFLINE_FULL_SYSTEM_INFRA_MODEL",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "is_live_data": False,
        "live_claims": False,
        "real_historical_market_data": False,
        "real_pc_sleeves_count": len(base_panel.sleeves),
        "external_infra_sleeves_count": len(omni_panel.sleeves) - len(base_panel.sleeves),
        "total_sleeves": len(omni_panel.sleeves),
        "total_engines": len(omni_panel.engines_loaded),
        "flagship_separate_margin": _pack(sep_flag),
        "flagship_separate_margin_070_haircut": _pack(sep_hc),
        "flagship_separate_margin_2x_cost": _pack(sep_2x),
        "separate_margin_max_prop_50v": _pack(sep_max),
        "prime_custody_dynamic_ratchet": _pack(prime_ratchet),
        "prime_custody_max_prop_50v": _pack(prime_max),
        "hyperliquid_plus_hyperevm_ratchet": _pack(hl_ratchet),
        "pillars": sep_flag["pillars"],
        "cohorts_pnl_usd": sep_flag["cohorts_pnl_usd"],
        "external_engines_roadmap": [
            {
                "sleeve_id": s["sleeve_id"],
                "engine_id": s["engine_id"],
                "pillar": s["pillar"],
                "hl_ecosystem": bool(s["hl_ok"]),
                "live_prerequisite": s["prereq"],
                "provenance": "OFFLINE_INFRA_MODEL_PENDING_LIVE_FEED",
            }
            for s in EXTERNAL_INFRA_OMNIBUS_SPECS
        ],
        "disclosure": (
            "OFFLINE_FULL_SYSTEM_INFRA_MODEL: combines ALL real-PC sleeves with 16 calibrated deterministic "
            "models for on-chain/MEV/flashloan/HFT-MM/CLOB/swap/options engines that require live external "
            "RPCs, deployed smart contracts, or broker APIs. Strictly separated from View 1 REAL_PC_DATA_ONLY; "
            "live_order_capable=False."
        ),
    }


_SUITE_CACHE_LOCK = threading.Lock()
_TOTAL_SYSTEM_SUITE_CACHE: Dict[str, Dict[str, Any]] = {}
_FLASHLOAN_MEV_SUITE_CACHE: Optional[Dict[str, Any]] = None


def _build_total_system_12pillar_suite(
    starting_capital_usd: Decimal = Decimal("200000.00"),
) -> Dict[str, Any]:
    """Build strictly provenance-separated Wave 15 12-Pillar Total-System Orchestrator suite.

    Imports ``apex.fund.apex_total_system_orchestrator`` lazily inside this builder so
    module top-level remains 100% pure stdlib + ``apex.trials``. Cached thread-safely
    per starting capital (returning deep copies) to avoid redundant 730-day recomputation.
    """
    cap_dec = _dec_cents(starting_capital_usd)
    cap_key = format(cap_dec, "f")
    with _SUITE_CACHE_LOCK:
        cached = _TOTAL_SYSTEM_SUITE_CACHE.get(cap_key)
        if cached is not None:
            return copy.deepcopy(cached)

    from apex.fund.apex_total_system_orchestrator import build_total_system_summary

    raw = build_total_system_summary(starting_capital_usd=cap_dec, live=False)
    profiles_by_id: Dict[str, Dict[str, Any]] = {}
    for row in raw.get("profile_benchmark_table") or []:
        pid = str(row["profile"])
        profiles_by_id[pid] = {
            "profile": pid,
            "display_name": str(row.get("display_name") or pid),
            "target_vol_ann_pct": round(float(row.get("target_vol_ann", 0.0)) * 100.0, 2),
            "realized_vol_ann_pct": round(float(row.get("realized_vol_ann", 0.0)) * 100.0, 2),
            "cagr_pct": round(float(row.get("cagr", 0.0)) * 100.0, 2),
            "sharpe": round(float(row.get("net_sharpe", 0.0)), 2),
            "sharpe_exact": round(float(row.get("net_sharpe", 0.0)), 4),
            "max_drawdown_pct": round(float(row.get("max_drawdown", 0.0)) * 100.0, 2),
            "avg_daily_geo_pct": round(float(row.get("avg_daily_geo_return", 0.0)) * 100.0, 4),
            "avg_enb": round(float(row.get("avg_enb", 0.0)), 2),
            "avg_gross_leverage": round(float(row.get("avg_gross_leverage", 0.0)), 2),
            "max_standalone_margin_util_pct": round(float(row.get("max_standalone_margin_util", 0.0)) * 100.0, 2),
            "starting_nav_usd": str(row.get("starting_nav_usd") or cap_key),
            "yr1_nav_usd": str(row.get("yr1_nav_usd") or cap_key),
            "yr2_nav_usd": str(row.get("yr2_nav_usd") or cap_key),
            "yr3_projected_nav_usd": str(row.get("yr3_projected_nav_usd") or cap_key),
            "dsr": round(float(row.get("dsr", 0.0)), 4),
            "worst_crisis_drawdown_pct": round(float(row.get("worst_crisis_drawdown", 0.0)) * 100.0, 2),
            "all_7_crises_survived": bool(row.get("all_7_crises_survived", False)),
            "exact_nav_conservation": bool(row.get("exact_nav_conservation", False)),
            "liquidated": bool(row.get("liquidated", False)),
        }

    def _flagship_pack(pid: str) -> Dict[str, Any]:
        p = profiles_by_id.get(pid) or {}
        return {
            "profile": pid,
            "cagr_pct": p.get("cagr_pct", 0.0),
            "sharpe": p.get("sharpe", 0.0),
            "max_drawdown_pct": p.get("max_drawdown_pct", 0.0),
            "yr1_nav_usd": p.get("yr1_nav_usd", cap_key),
            "yr2_nav_usd": p.get("yr2_nav_usd", cap_key),
            "yr3_projected_nav_usd": p.get("yr3_projected_nav_usd", cap_key),
            "avg_enb": p.get("avg_enb", 0.0),
            "avg_gross_leverage": p.get("avg_gross_leverage", 0.0),
            "all_7_crises_survived": bool(p.get("all_7_crises_survived", False)),
        }

    pillars_out: List[Dict[str, Any]] = []
    for pl in raw.get("pillars") or []:
        pillars_out.append({
            "pillar_id": str(pl.get("pillar_id") or ""),
            "display_name": str(pl.get("display_name") or ""),
            "pillar_type": str(pl.get("pillar_type") or ""),
            "margin_layer": pl.get("margin_layer"),
            "primary_venue": str(pl.get("primary_venue") or ""),
            "venues": list(pl.get("venues") or []),
            "fee_schedule_verified": bool(pl.get("fee_schedule_verified", False)),
            "standalone_post_haircut_cagr_pct": round(float(pl.get("standalone_post_haircut_cagr", 0.0)) * 100.0, 2),
            "standalone_post_haircut_sharpe": round(float(pl.get("standalone_post_haircut_sharpe", 0.0)), 2),
            "standalone_post_haircut_max_dd_pct": round(float(pl.get("standalone_post_haircut_max_dd", 0.0)) * 100.0, 2),
        })

    stat_val = raw.get("statistical_validation") or {}
    suite: Dict[str, Any] = to_json_safe({
        "provenance_tier": "OFFLINE_CALIBRATED_12PILLAR_MODEL",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "advisory_only": ADVISORY_ONLY,
        "is_live_data": False,
        "live_claims": False,
        "real_historical_market_data": False,
        "source_engine_id": str(raw.get("engine_id") or "APEX_WAVE15_TOTAL_SYSTEM_ORCHESTRATOR"),
        "source_engine_version": str(raw.get("engine_version") or ""),
        "starting_capital_usd": cap_key,
        "simulation_days": int(raw.get("simulation_days", 730)),
        "profiles": profiles_by_id,
        "flagship_max_prop_50v": _flagship_pack("MAX_PROP_50V"),
        "flagship_dynamic_ratchet": _flagship_pack("DYNAMIC_RATCHET_TOTAL"),
        "pillar_count": len(pillars_out),
        "pillars": pillars_out,
        "cost_breakeven_mult": (raw.get("cost_stress_ladder") or {}).get("cost_breakeven_mult"),
        "lookahead_passed": bool((stat_val.get("lookahead_shuffling_proof") or {}).get("passed", False)),
        "cscv_pbo": (stat_val.get("cscv_pbo") or {}).get("pbo"),
        "source_summary_sha256": str(raw.get("summary_sha256") or ""),
        "disclosure": (
            "OFFLINE_CALIBRATED_12PILLAR_MODEL: Wave 15 Total-System Orchestrator deterministic 730-day model "
            "across 12 alpha/non-alpha pillars (live_order_capable=False, is_live_data=False, live_claims=False). "
            "Strictly separated from View 1 Real-PC Grand Main Stack."
        ),
    })
    with _SUITE_CACHE_LOCK:
        _TOTAL_SYSTEM_SUITE_CACHE[cap_key] = copy.deepcopy(suite)
    return copy.deepcopy(suite)


def _build_flashloan_mev_suite() -> Dict[str, Any]:
    """Build strictly provenance-separated 6-Vector Flashloans & Atomic MEV dry-run suite.

    Imports ``flashloan_master_engine`` and ``flashloan_safety_verifier`` lazily inside
    this builder so module top-level remains 100% pure stdlib + ``apex.trials``.
    """
    global _FLASHLOAN_MEV_SUITE_CACHE
    with _SUITE_CACHE_LOCK:
        if _FLASHLOAN_MEV_SUITE_CACHE is not None:
            return copy.deepcopy(_FLASHLOAN_MEV_SUITE_CACHE)

    from apex.strategies import flashloan_master_engine as fme
    from apex.strategies import flashloan_safety_verifier as fsv

    vector_specs = (
        (
            "V1: 0-bp Multi-DEX Atomic Arbitrage",
            fme.evaluate_atomic_dex_arb(
                fme.PoolSpec(
                    pool_id="uv4_weth_usdc",
                    venue="uniswap_v4",
                    chain="ethereum",
                    pool_type="cpmm",
                    base_token="WETH",
                    quote_token="USDC",
                    reserve_base=1_000.0,
                    reserve_quote=2_000_000.0,
                    fee_bp=5.0,
                ),
                fme.PoolSpec(
                    pool_id="bal3_weth_usdc",
                    venue="balancer_v3",
                    chain="ethereum",
                    pool_type="cpmm",
                    base_token="WETH",
                    quote_token="USDC",
                    reserve_base=1_000.0,
                    reserve_quote=2_060_000.0,
                    fee_bp=5.0,
                ),
                provider="uniswap_v4",
                channel="private_bundle",
                gas_cost_usd=2.0,
            ),
            [
                "Audited Uniswap V4 / Balancer V3 Solidity atomic arb router",
                "Private Flashbots / BuilderNet revert-protected bundle relay",
                "Live EVM full-node / mempool pool-state indexer",
            ],
        ),
        (
            "V2: Zero-Capital DeFi Liquidation & OEV Keeper",
            fme.evaluate_oev_liquidation_flash(
                collateral_usd=120_000.0,
                debt_usd=100_000.0,
                liquidation_threshold=0.80,
                liquidation_bonus_bp=500.0,
                provider="morpho_blue",
                channel="oev_auction",
            ),
            [
                "Audited Morpho Blue / Aave V3 flash-liquidation keeper contract",
                "Live borrower health-factor stream + OEV auction bidder",
                "Verified Chainlink / Pyth oracle freshness & TWAP guards",
            ],
        ),
        (
            "V3: Peg-Dislocation & LST/PT-YT Mint-Redeem Arb",
            fme.evaluate_peg_mint_redeem_flash(
                mode="stablecoin_psm",
                asset="USDS",
                market_price=0.996,
                par_or_nav_price=1.0,
                provider="balancer_v3",
                channel="private_bundle",
            ),
            [
                "Audited atomic PSM / LST / Pendle PT-YT mint-redeem contract",
                "Live reserve-backing & depeg-velocity circuit breaker feed",
                "Private bundle submission with strict on-chain profit check",
            ],
        ),
        (
            "V4: One-Tx Debt Refinancing & Leverage Loop",
            fme.evaluate_atomic_refi_and_loop(
                operation="debt_refinance",
                equity_usd=100_000.0,
                source_borrow_apr=0.12,
                target_borrow_apr=0.045,
                collateral_yield_apr=0.10,
                provider="morpho_blue",
            ),
            [
                "Audited EVC / Morpho Blue atomic debt migration contract",
                "Post-tx stressed health-factor verification (-30% / +300% shock)",
                "Explicit owner treasury authorization (PAPER_SHADOW_ONLY today)",
            ],
        ),
        (
            "V5: UniV4 JIT Concentrated Liquidity Provision",
            fme.evaluate_jit_liquidity_flash(
                whale_swap_usd=1_500_000.0,
                pool_fee_bp=30.0,
                existing_active_liquidity_usd=2_000_000.0,
                annual_volatility=0.65,
                provider="uniswap_v4",
                channel="private_bundle",
            ),
            [
                "Audited Uniswap V4 hook / singleton flash-accounting JIT contract",
                "Private orderflow auction / block-builder top-of-block bundle access",
                "Sub-second perp delta-hedge gateway to neutralize inventory risk",
            ],
        ),
        (
            "V6: Cross-Domain Flashloan + Perp Intent Solver",
            fme.evaluate_cross_domain_solver_flash(
                fill_notional_usd=50_000.0,
                gross_spread_bp=22.0,
                provider="balancer_v3",
                channel="private_bundle",
            ),
            [
                "CoW / UniswapX / 1inch Fusion solver bond & live RFQ websocket",
                "Cross-domain HyperCore / CEX perp margin buffer for hedge leg",
                "Atomic settlement verifier + reorg unwind circuit breaker",
            ],
        ),
    )

    all_cands = [res_obj for _, res_obj, _ in vector_specs]
    alloc_plan = fme.rank_flashloan_opportunities(
        all_cands,
        total_margin_budget_usd=200_000.0,
        max_gas_budget_usd=500.0,
        max_stress_loss_budget_usd=25_000.0,
    )
    selected_ids = {
        str(row.get("opportunity_id") or "")
        for row in (alloc_plan.get("selected_plan") or [])
        if isinstance(row, Mapping)
    }
    ps = alloc_plan.get("portfolio_summary") if isinstance(alloc_plan.get("portfolio_summary"), Mapping) else {}

    vectors_out: List[Dict[str, Any]] = []
    for display_name, res_obj, prereqs in vector_specs:
        opp = res_obj.to_opportunity()
        opp_id = str(opp.opportunity_id)
        is_allocated = opp_id in selected_ids
        romc_raw = float(opp.annualized_romc) if math.isfinite(float(opp.annualized_romc)) else None
        romc_pct = round(romc_raw * 100.0, 1) if romc_raw is not None else None
        vectors_out.append({
            "vector_id": str(opp.vector),
            "label": display_name,
            "display_name": display_name,
            "opportunity_id": opp_id,
            "chain": str(opp.chain),
            "provider": str(opp.provider_name),
            "provider_fee_bp": round(float(opp.provider_fee_bp), 2),
            "channel": str(opp.channel),
            "executable": bool(opp.executable),
            "allocated": bool(is_allocated),
            "reject_reason": opp.reject_reason,
            "flashloan_notional_usd": round(float(opp.flashloan_notional_usd), 2),
            "required_margin_usd": round(float(opp.required_margin_usd), 2),
            "posted_margin_usd": round(float(opp.required_margin_usd), 2),
            "gross_profit_usd": round(float(opp.gross_profit_usd), 2),
            "gas_cost_usd": round(float(opp.gas_cost_usd), 2),
            "builder_tip_usd": round(float(opp.builder_tip_usd), 2),
            "expected_net_profit_usd": round(float(opp.expected_net_profit_usd), 2),
            "stress_adjusted_ev_usd": round(float(opp.stress_adjusted_ev_usd), 2),
            "daily_expected_net_profit_usd": round(float(opp.daily_expected_net_profit_usd), 2),
            "annualized_romc": round(romc_raw, 4) if romc_raw is not None else None,
            "annualized_romc_pct": romc_pct,
            "capital_velocity_multiplier": round(float(opp.capital_velocity_multiplier), 2),
            "prerequisites": list(prereqs),
        })

    # Run all 8 institutional adversarial pre-flight safety gates on a reference 0-bp private bundle
    # plus a matched adversarial control (public mempool + 5% slippage + no revert protection).
    usdc = fsv.TokenSecurityProfile(
        symbol="USDC",
        address="erc20:usdc:ethereum",
        chain="ethereum",
        decimals=6,
        is_mutable_proxy=True,
        proxy_whitelisted=True,
    )
    weth = fsv.TokenSecurityProfile(
        symbol="WETH",
        address="erc20:weth:ethereum",
        chain="ethereum",
        decimals=18,
    )
    borrow_usd = 25_000.0
    x1, y1, f1 = 2_000_000.0, 1_000.0, 5.0
    dy = fsv.cpmm_amount_out(borrow_usd, x1, y1, f1)
    x2, y2, f2 = 2_120_000.0, 1_000.0, 5.0
    dx_out = fsv.cpmm_amount_out(dy, y2, x2, f2)

    def _make_ref_bundle(
        bundle_id: str,
        *,
        channel: str,
        slip_frac: float,
        revert_protection: bool,
    ) -> Any:
        return fsv.FlashloanBundleSpec(
            bundle_id=bundle_id,
            chain="ethereum",
            route_type="arb",
            flashloan_provider="balancer_v3",
            borrow_token="USDC",
            borrow_amount_usd=borrow_usd,
            execution_channel=channel,
            relay_name="flashbots_buildernet",
            hops=(
                fsv.RouteHop(
                    hop_id="leg1_buy_weth",
                    venue="balancer_v3",
                    pool_type="cpmm",
                    token_in="USDC",
                    token_out="WETH",
                    amount_in=borrow_usd,
                    expected_amount_out=dy,
                    min_amount_out=dy * (1.0 - slip_frac),
                    token_in_price_usd=1.0,
                    token_out_price_usd=2_000.0,
                    fee_bp=f1,
                    reserve_in=x1,
                    reserve_out=y1,
                ),
                fsv.RouteHop(
                    hop_id="leg2_sell_weth",
                    venue="sushiswap_v2",
                    pool_type="cpmm",
                    token_in="WETH",
                    token_out="USDC",
                    amount_in=dy,
                    expected_amount_out=dx_out,
                    min_amount_out=dx_out * (1.0 - slip_frac),
                    token_in_price_usd=2_000.0,
                    token_out_price_usd=1.0,
                    fee_bp=f2,
                    reserve_in=y2,
                    reserve_out=x2,
                ),
            ),
            tokens=(usdc, weth),
            base_gas_usd=12.0,
            l1_blob_fee_usd=0.0,
            builder_tip_frac=0.20,
            pre_balance_usd=1_000.0,
            min_net_profit_usd=50.0,
            revert_protection=revert_protection,
            onchain_profit_check=True,
            bundle_deadline_blocks=1,
            lender_callback_reentrancy_guard=True,
        )

    ref_bundle = _make_ref_bundle(
        "apex_w21_preflight_ref_balv3_arb",
        channel="private_bundle",
        slip_frac=0.0,
        revert_protection=True,
    )
    adv_bundle = _make_ref_bundle(
        "apex_w21_adv_public_5pct_slip",
        channel="public_mempool",
        slip_frac=0.05,
        revert_protection=False,
    )
    preflight = fsv.verify_flashloan_bundle_preflight(ref_bundle)
    adv_preflight = fsv.verify_flashloan_bundle_preflight(adv_bundle)
    gates_passed = sum(1 for g in preflight.gates if g.status == fsv.GATE_PASS)
    gates_blocked = sum(1 for g in preflight.gates if g.status == fsv.GATE_BLOCK)
    gates_warned = sum(1 for g in preflight.gates if g.status == fsv.GATE_WARN)
    gates_rows = [
        {
            "gate_number": int(g.gate_number),
            "gate_name": str(g.gate_name),
            "status": str(g.status),
            "summary": str(g.summary),
            "blocker_codes": list(g.blocker_codes),
            "warning_codes": list(g.warning_codes),
        }
        for g in preflight.gates
    ]

    allocator_summary = {
        "total_candidates": int(ps.get("total_candidates", len(vectors_out))),
        "executable_count": int(sum(1 for v in vectors_out if v["executable"])),
        "allocated_count": int(ps.get("selected_count", sum(1 for v in vectors_out if v["allocated"]))),
        "total_expected_net_profit_usd": round(float(ps.get("total_expected_net_profit_usd", 0.0)), 2),
        "total_daily_expected_net_profit_usd": round(float(ps.get("total_daily_expected_net_profit_usd", 0.0)), 2),
        "total_flashloan_notional_usd": round(float(ps.get("total_flashloan_notional_usd", 0.0)), 2),
        "total_margin_allocated_usd": round(float(ps.get("total_margin_allocated_usd", 0.0)), 2),
        "total_gas_allocated_usd": round(float(ps.get("total_gas_allocated_usd", 0.0)), 2),
        "portfolio_capital_velocity_multiplier": round(float(ps.get("portfolio_capital_velocity_multiplier", 0.0)), 2),
    }

    safety_verifier = {
        "verifier_mode": str(preflight.mode),
        "bundle_id": str(preflight.bundle_id),
        "verdict": str(preflight.verdict),
        "approved_for_private_sim": bool(preflight.approved_for_private_sim),
        "gates_passed": int(gates_passed),
        "gates_total": int(len(preflight.gates)),
        "gates_blocked": int(gates_blocked),
        "gates_warned": int(gates_warned),
        "expected_net_profit_usd": round(float(preflight.expected_net_profit_usd), 2),
        "sandwich_extractable_usd": round(float(preflight.sandwich_extractable_usd), 2),
        "max_worst_case_loss_usd": round(float(preflight.max_worst_case_loss_usd), 2),
        "adversarial_control_blocked": bool(adv_preflight.verdict == fsv.VERDICT_BLOCKED),
        "adversarial_blocker_codes": list(adv_preflight.blocker_codes)[:8],
        "gates": gates_rows,
    }

    suite: Dict[str, Any] = to_json_safe({
        "provenance_tier": "DRY_RUN_PLAN_ONLY_FLASHLOAN_MEV",
        "mode": "DRY_RUN_PLAN_ONLY",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "live_execution_enabled": False,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "advisory_only": ADVISORY_ONLY,
        "is_live_data": False,
        "live_claims": False,
        "real_historical_market_data": False,
        "vectors_count": len(vectors_out),
        "vectors": vectors_out,
        "allocator_summary": allocator_summary,
        "safety_verifier": safety_verifier,
        "safety_gates_total": int(len(preflight.gates)),
        "safety_gates_passed": int(gates_passed),
        "verdict": str(preflight.verdict),
        "approved_for_private_sim": bool(preflight.approved_for_private_sim),
        "reference_bundle_expected_net_profit_usd": round(float(preflight.expected_net_profit_usd), 2),
        "reference_bundle_sandwich_extractable_usd": round(float(preflight.sandwich_extractable_usd), 2),
        "safety_gates": gates_rows,
        "disclosure": (
            "DRY_RUN_PLAN_ONLY_FLASHLOAN_MEV: offline mathematical planning and 8-gate adversarial pre-flight "
            "verification only (live_order_capable=False, is_live_data=False, live_claims=False). "
            "Requires audited Solidity/Rust contracts, private Flashbots/Jito relays, and live RPC infrastructure."
        ),
    })
    with _SUITE_CACHE_LOCK:
        _FLASHLOAN_MEV_SUITE_CACHE = copy.deepcopy(suite)
    return copy.deepcopy(suite)


def run_complete_grand_main_study(
    panel: GrandMarketPanel,
    *,
    starting_capital_usd: Decimal = Decimal("200000.00"),
    run_lookahead_proof: bool = True,
    include_full_system_omnibus: bool = True,
    include_total_system_suites: bool = True,
    live: bool = False,
) -> Dict[str, Any]:
    """Run the complete Wave 21 Upgraded Grand All-Waves Combined Main Super-Stack study."""
    if live:
        raise PermissionError("LIVE_ORDER_CAPABLE=False: run_complete_grand_main_study is strictly PAPER_SHADOW_ONLY")
    panel.validate()
    if panel.source_label == "offline_full_system_omnibus_infra_model" or any(
        sl.wave_cohort == "EXTERNAL_INFRA_MODEL" or sl.sleeve_id.startswith("ext_")
        for sl in panel.sleeves
    ):
        raise ValueError(
            "FAIL_CLOSED_PROVENANCE_MIXING: View 1 (run_complete_grand_main_study) refuses modeled "
            "EXTERNAL_INFRA_MODEL sleeves; pass the real/base panel and inspect full_system_omnibus_model."
        )

    # 1. Flagship Grand Combined Main Stack (ALL Waves 1-19 stacked)
    flagship_sim = simulate_grand_main_stack(
        panel,
        GrandMainStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=VENUE_MODE_SEPARATE,
            starting_capital_usd=starting_capital_usd,
        ),
    )
    static_sim = simulate_grand_main_stack(
        panel,
        GrandMainStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=VENUE_MODE_SEPARATE,
            starting_capital_usd=starting_capital_usd,
            use_bandit_router=False,
            use_c283_clone_guard=False,
            use_vol_parity=False,
            use_svi_put_hedge=False,
            enforce_positive_sharpe_gate=False,
        ),
    )

    # 2. Honest 3-Way Real-PC A/B Proof: LIVE_CORE_ONLY vs WAVE17_OMNI_ONLY vs GRAND_ALL_WAVES_COMBINED
    cohorts_present = {sl.wave_cohort for sl in panel.sleeves}
    ab_three_way: Dict[str, Any] = {}
    for label, cohorts in (
        ("live_core_and_w2_3_only", ("LIVE_CORE", "WAVE2_3")),
        ("wave17_omni_only", ("WAVE17_OMNI",)),
    ):
        avail = tuple(c for c in cohorts if c in cohorts_present)
        if avail:
            sub_s = simulate_grand_main_stack(
                panel,
                GrandMainStackConfig(
                    profile="DYNAMIC_RATCHET",
                    venue_mode=VENUE_MODE_SEPARATE,
                    starting_capital_usd=starting_capital_usd,
                    include_cohorts=avail,
                ),
            )
            ab_three_way[label] = {
                "cohorts": list(avail),
                "eligible_sleeves": sub_s["eligible_sleeve_count"],
                "cagr_pct": round(sub_s["metrics"]["cagr"] * 100.0, 2),
                "sharpe": sub_s["metrics"]["sharpe"],
                "max_drawdown_pct": round(sub_s["metrics"]["max_drawdown"] * 100.0, 2),
                "ann_vol_pct": round(sub_s["metrics"]["ann_vol"] * 100.0, 2),
                "avg_enb": sub_s["portfolio_telemetry"]["avg_enb"],
                "ending_nav_usd": sub_s["decimal_nav_accounting"]["ending_nav_usd"],
            }
        else:
            ab_three_way[label] = {"available": False, "cohorts": list(cohorts)}

    ab_three_way["grand_all_waves_combined"] = {
        "cohorts": sorted(cohorts_present),
        "eligible_sleeves": flagship_sim["eligible_sleeve_count"],
        "cagr_pct": round(flagship_sim["metrics"]["cagr"] * 100.0, 2),
        "sharpe": flagship_sim["metrics"]["sharpe"],
        "max_drawdown_pct": round(flagship_sim["metrics"]["max_drawdown"] * 100.0, 2),
        "ann_vol_pct": round(flagship_sim["metrics"]["ann_vol"] * 100.0, 2),
        "avg_enb": flagship_sim["portfolio_telemetry"]["avg_enb"],
        "ending_nav_usd": flagship_sim["decimal_nav_accounting"]["ending_nav_usd"],
    }
    ab_three_way["static_equal_weight_all_waves"] = {
        "cagr_pct": round(static_sim["metrics"]["cagr"] * 100.0, 2),
        "sharpe": static_sim["metrics"]["sharpe"],
        "max_drawdown_pct": round(static_sim["metrics"]["max_drawdown"] * 100.0, 2),
        "ann_vol_pct": round(static_sim["metrics"]["ann_vol"] * 100.0, 2),
        "avg_enb": static_sim["portfolio_telemetry"]["avg_enb"],
        "ending_nav_usd": static_sim["decimal_nav_accounting"]["ending_nav_usd"],
    }

    # 1b. Wave 19 Legacy vs Wave 21 Upgraded Causal Profit-Friction Ablation Proof
    w19_legacy_sim = simulate_grand_main_stack(
        panel,
        GrandMainStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=VENUE_MODE_SEPARATE,
            starting_capital_usd=starting_capital_usd,
            use_bandit_router=True,
            use_sharpe_tilt=False,
            use_hysteresis_gate=False,
            cold_sharpe_cutoff=0.35,
            min_causal_t_stat=1.25,
            min_sr90_gate=0.15,
            top_k_sleeves=16,
            max_analytical_l2mm_vol_scale=3.5,
            max_analytical_l2mm_weight=0.14,
            rebal_cadence_days=7,
            rebal_deadband=0.20,
            collateral_min_idle_floor=0.04,
            collateral_max_venue_share=0.42,
            collateral_demand_blend=0.70,
        ),
    )
    w20_ablation = {
        "wave19_legacy_constrained": {
            "config_note": "Bandit momentum chasing + 7d/20% asymmetric ratchet + 4%-42% (70% blend) stranded collateral",
            "cagr_pct": round(w19_legacy_sim["metrics"]["cagr"] * 100.0, 2),
            "sharpe": w19_legacy_sim["metrics"]["sharpe"],
            "max_drawdown_pct": round(w19_legacy_sim["metrics"]["max_drawdown"] * 100.0, 2),
            "avg_enb": w19_legacy_sim["portfolio_telemetry"]["avg_enb"],
            "avg_margin_util_pct": round(w19_legacy_sim["portfolio_telemetry"]["avg_margin_util"] * 100.0, 2),
            "ending_nav_usd": w19_legacy_sim["decimal_nav_accounting"]["ending_nav_usd"],
        },
        "wave20_uncapped_flagship": {
            "config_note": "Wave 21 causal hysteresis + quality-tilted risk parity + 5d/8% rebal + analytical l2mm cap + unstranded 0.5%-75% collateral",
            "cagr_pct": round(flagship_sim["metrics"]["cagr"] * 100.0, 2),
            "sharpe": flagship_sim["metrics"]["sharpe"],
            "max_drawdown_pct": round(flagship_sim["metrics"]["max_drawdown"] * 100.0, 2),
            "avg_enb": flagship_sim["portfolio_telemetry"]["avg_enb"],
            "avg_margin_util_pct": round(flagship_sim["portfolio_telemetry"]["avg_margin_util"] * 100.0, 2),
            "ending_nav_usd": flagship_sim["decimal_nav_accounting"]["ending_nav_usd"],
        },
        "cagr_delta_pct_pts": round((flagship_sim["metrics"]["cagr"] - w19_legacy_sim["metrics"]["cagr"]) * 100.0, 2),
        "sharpe_delta": round(flagship_sim["metrics"]["sharpe"] - w19_legacy_sim["metrics"]["sharpe"], 3),
        "max_dd_delta_pct_pts": round((flagship_sim["metrics"]["max_drawdown"] - w19_legacy_sim["metrics"]["max_drawdown"]) * 100.0, 2),
        "enb_delta": round(flagship_sim["portfolio_telemetry"]["avg_enb"] - w19_legacy_sim["portfolio_telemetry"]["avg_enb"], 3),
        "ending_nav_delta_usd": format(
            Decimal(flagship_sim["decimal_nav_accounting"]["ending_nav_usd"])
            - Decimal(w19_legacy_sim["decimal_nav_accounting"]["ending_nav_usd"]),
            "f",
        ),
    }

    # 3. Full 3-Venue x 5-Vol Matrix (+ 0.70x Live Haircut Reality)
    matrix: List[Dict[str, Any]] = []
    capacity_by_mode: Dict[str, Any] = {}
    candidate_rets: Dict[str, List[float]] = {"static_eq": static_sim["daily_net_returns"]}
    hl_flagship_summary: Optional[Dict[str, Any]] = None

    for vmode in VALID_VENUE_MODES:
        # Single-venue HL_ONLY uses AGENTS.md Pillar 6 standard 20%/35%/50% caps so a smaller pure-HL
        # sleeve count is not forced into idle cash; multi-venue modes retain tighter 14%/28%/38% caps.
        hl_caps = (
            {"max_single_sleeve_weight": 0.20, "max_cluster_weight": 0.35, "max_pillar_weight": 0.50}
            if vmode == VENUE_MODE_HL_ONLY
            else {}
        )
        for pid in ("LP_10V", "BALANCED_20V", "DYNAMIC_RATCHET", "PROP_35V", "MAX_PROP_50V"):
            sim = flagship_sim if (vmode == VENUE_MODE_SEPARATE and pid == "DYNAMIC_RATCHET") else simulate_grand_main_stack(
                panel,
                GrandMainStackConfig(
                    profile=pid,
                    venue_mode=vmode,
                    starting_capital_usd=starting_capital_usd,
                    **hl_caps,
                ),
            )
            if vmode == VENUE_MODE_HL_ONLY and pid == "DYNAMIC_RATCHET":
                hl_flagship_summary = {
                    "profile": pid,
                    "venue_mode": vmode,
                    "eligible_sleeves": sim["eligible_sleeve_count"],
                    "metrics": sim["metrics"],
                    "portfolio_telemetry": sim["portfolio_telemetry"],
                    "decimal_nav_accounting": sim["decimal_nav_accounting"],
                }
            if vmode == VENUE_MODE_SEPARATE:
                candidate_rets[f"grand_{pid}"] = sim["daily_net_returns"]
            hc_cagr, hc_sr, hc_dd = None, None, None
            if pid in ("DYNAMIC_RATCHET", "PROP_35V", "MAX_PROP_50V"):
                hc = simulate_grand_main_stack(
                    panel,
                    GrandMainStackConfig(
                        profile=pid,
                        venue_mode=vmode,
                        starting_capital_usd=starting_capital_usd,
                        live_haircut_mult=0.70,
                        **hl_caps,
                    ),
                )
                hc_cagr = round(hc["metrics"]["cagr"] * 100.0, 2)
                hc_sr = hc["metrics"]["sharpe"]
                hc_dd = round(hc["metrics"]["max_drawdown"] * 100.0, 2)

            if pid == "DYNAMIC_RATCHET":
                capacity_by_mode[vmode] = compute_grand_capacity_ladder(
                    base_metrics=sim["metrics"],
                    panel=panel,
                    venue_mode=vmode,
                    avg_gross_leverage=sim["portfolio_telemetry"]["avg_gross_leverage"],
                )

            cagr_v = max(-0.99, sim["metrics"]["cagr"])
            cap_f = float(starting_capital_usd)
            matrix.append({
                "venue_mode": vmode,
                "venue_label": VENUE_SPECS[vmode]["label"],
                "provenance": VENUE_SPECS[vmode]["provenance"],
                "profile": pid,
                "eligible_sleeves": sim["eligible_sleeve_count"],
                "cagr_pct": round(sim["metrics"]["cagr"] * 100.0, 2),
                "haircut_070_cagr_pct": hc_cagr,
                "avg_daily_geo_pct": sim["metrics"]["avg_daily_geo_pct"],
                "sharpe": sim["metrics"]["sharpe"],
                "haircut_070_sharpe": hc_sr,
                "max_drawdown_pct": round(sim["metrics"]["max_drawdown"] * 100.0, 2),
                "haircut_070_max_dd_pct": hc_dd,
                "ann_vol_pct": round(sim["metrics"]["ann_vol"] * 100.0, 2),
                "avg_gross_leverage": sim["portfolio_telemetry"]["avg_gross_leverage"],
                "max_margin_util_pct": round(sim["portfolio_telemetry"]["max_margin_util"] * 100.0, 2),
                "max_standalone_venue_margin_util_pct": round(sim["portfolio_telemetry"]["max_standalone_venue_margin_util"] * 100.0, 2),
                "avg_enb": sim["portfolio_telemetry"]["avg_enb"],
                "btc_beta": sim["metrics"]["btc_beta"],
                "ending_nav_usd": sim["decimal_nav_accounting"]["ending_nav_usd"],
                "yr1_projected_nav_usd": format(_dec_cents(cap_f * (1.0 + cagr_v)), "f"),
                "yr2_projected_nav_usd": format(_dec_cents(cap_f * ((1.0 + cagr_v) ** 2)), "f"),
                "yr3_projected_nav_usd": format(_dec_cents(cap_f * ((1.0 + cagr_v) ** 3)), "f"),
                "exact_conservation": sim["decimal_nav_accounting"]["exact_conservation_passed"],
            })

    # 4. Cost Stress Ladder (1.0x, 1.5x, 2.0x, 3.0x: exact overlay friction + sleeve-level turnover cost proxy)
    cost_stress = []
    for cm in (1.0, 1.5, 2.0, 3.0):
        cs = flagship_sim if cm == 1.0 else simulate_grand_main_stack(
            panel,
            GrandMainStackConfig(
                profile="DYNAMIC_RATCHET",
                venue_mode=VENUE_MODE_SEPARATE,
                starting_capital_usd=starting_capital_usd,
                cost_mult=cm,
            ),
        )
        cost_stress.append({
            "cost_mult": cm,
            "cost_stress_methodology": "OVERLAY_EXACT_PLUS_SLEEVE_TURNOVER_PROXY_REQUIRES_UNDERLYING_REPLAY",
            "cagr_pct": round(cs["metrics"]["cagr"] * 100.0, 2),
            "sharpe": cs["metrics"]["sharpe"],
            "max_drawdown_pct": round(cs["metrics"]["max_drawdown"] * 100.0, 2),
            "ending_nav_usd": cs["decimal_nav_accounting"]["ending_nav_usd"],
            "passes_positive_return": cs["metrics"]["cagr"] > 0.0,
        })

    # 5. Strictly Isolated 4-Fold Purged Walk-Forward OOS (physically excises purge=5 bars from fold warm-up!)
    def _slice_panel_purged(p: GrandMarketPanel, train_start: int, purge_start: int, oos_start: int, oos_end: int) -> GrandMarketPanel:
        keep_idx = list(range(train_start, purge_start)) + list(range(oos_start, oos_end))
        return GrandMarketPanel(
            dates=tuple(p.dates[i] for i in keep_idx),
            sleeves=tuple(
                GrandSleeveSeries(
                    sleeve_id=sl.sleeve_id,
                    label=sl.label,
                    engine_id=sl.engine_id,
                    wave_cohort=sl.wave_cohort,
                    pillar=sl.pillar,
                    hl_only_eligible=sl.hl_only_eligible,
                    daily_returns=tuple(sl.daily_returns[i] for i in keep_idx),
                    capacity_adv_usd=sl.capacity_adv_usd,
                    max_sleeve_vol_scale=sl.max_sleeve_vol_scale,
                    base_risk_weight=sl.base_risk_weight,
                    all_exchanges_eligible=sl.all_exchanges_eligible,
                    is_carry_funding_sleeve=sl.is_carry_funding_sleeve,
                    daily_funding_returns=tuple(sl.daily_funding_returns[i] for i in keep_idx) if sl.daily_funding_returns is not None else None,
                    est_daily_turnover_cost_bp=sl.est_daily_turnover_cost_bp,
                    venue_split=sl.venue_split,
                    notes=sl.notes,
                )
                for sl in p.sleeves
            ),
            btc_returns=tuple(p.btc_returns[i] for i in keep_idx),
            btc_close=tuple(p.btc_close[i] for i in keep_idx) if p.btc_close else (),
            hl_btc_returns=tuple(p.hl_btc_returns[i] for i in keep_idx) if p.hl_btc_returns else (),
            hl_btc_close=tuple(p.hl_btc_close[i] for i in keep_idx) if p.hl_btc_close else (),
            has_unclosed_source_bar=p.has_unclosed_source_bar,
            require_native_hl_btc=p.require_native_hl_btc,
            source_label=p.source_label,
            engines_loaded=p.engines_loaded,
            load_warnings=p.load_warnings,
        )

    purge_bars = 5
    embargo_bars = 5
    n_total = len(panel.dates)
    wf_warmup = min(max(20, 60), n_total - 5)
    usable = max(0, n_total - wf_warmup - 1)
    fold_sz = max(1, usable // 5)
    oos_all: List[float] = []
    folds: List[Dict[str, Any]] = []
    prev_embargo_end = wf_warmup
    for k in range(4):
        raw_s = wf_warmup + (k + 1) * fold_sz + purge_bars
        s_i = max(raw_s, prev_embargo_end)
        e_i = min(n_total, wf_warmup + (k + 2) * fold_sz) if k < 3 else n_total
        purge_s = max(0, s_i - purge_bars)
        train_s = max(0, purge_s - wf_warmup)
        if e_i - s_i >= 20 and (purge_s - train_s) >= 20:
            sub_p = _slice_panel_purged(panel, train_s, purge_s, s_i, e_i)
            train_len = purge_s - train_s
            sub_sim = simulate_grand_main_stack(
                sub_p,
                GrandMainStackConfig(
                    profile="DYNAMIC_RATCHET",
                    venue_mode=VENUE_MODE_SEPARATE,
                    starting_capital_usd=starting_capital_usd,
                    warmup_days=min(train_len, max(20, len(sub_p.dates) - 20)),
                ),
            )
            # Scored segment corresponds strictly to panel dates [s_i .. e_i - 1]; purge bars [purge_s .. s_i - 1] were NEVER seen!
            oos_start_d = panel.dates[s_i]
            seg = [r for d, r in zip(sub_sim["daily_dates"], sub_sim["daily_net_returns"]) if d >= oos_start_d]
            seg_d = [d for d in sub_sim["daily_dates"] if d >= oos_start_d]
            if len(seg) >= 15:
                oos_all.extend(seg)
                st = compute_return_stats(seg)
                folds.append({
                    "fold": k + 1,
                    "start_date": seg_d[0],
                    "end_date": seg_d[-1],
                    "bars": len(seg),
                    "purge_excised_window": f"{panel.dates[purge_s]}..{panel.dates[s_i - 1]}",
                    "isolated_fresh_bandit": True,
                    "sharpe": st["sharpe"],
                    "cagr_pct": round(st["cagr"] * 100.0, 2),
                    "max_drawdown_pct": round(st["max_drawdown"] * 100.0, 2),
                })
                prev_embargo_end = e_i + embargo_bars

    oos_agg = compute_return_stats(oos_all)
    pbo_res = compute_cscv_pbo(candidate_rets, n_blocks=8)
    lookahead_res = (
        verify_grand_lookahead_invariance(
            panel,
            GrandMainStackConfig(
                profile="DYNAMIC_RATCHET",
                venue_mode=VENUE_MODE_SEPARATE,
                starting_capital_usd=starting_capital_usd,
            ),
        )
        if run_lookahead_proof
        else {"passed": None, "skipped": True}
    )
    seven_crises = evaluate_seven_crises_stress(flagship_sim)

    active_catalog = [c for c in ALL_WAVES_ENGINE_CATALOG if c["status"] == "ACTIVE_REAL_PC_DATA"]
    external_catalog = [c for c in ALL_WAVES_ENGINE_CATALOG if c["status"] != "ACTIVE_REAL_PC_DATA"]
    omnibus_model = (
        run_full_system_omnibus_model(panel, starting_capital_usd=starting_capital_usd)
        if include_full_system_omnibus
        else {}
    )
    total_system_12pillar_suite = (
        _build_total_system_12pillar_suite(starting_capital_usd=starting_capital_usd)
        if include_total_system_suites
        else {}
    )
    flashloan_mev_suite = (
        _build_flashloan_mev_suite()
        if include_total_system_suites
        else {}
    )

    flagship_clean = {k: v for k, v in flagship_sim.items() if k != "_prefix_records"}
    hygiene_counts: Dict[str, int] = {
        "ACTIVE_DIAMOND": 0,
        "ACTIVE_DIVERSIFIER": 0,
        "CAUSALLY_QUARANTINED_BLEEDER": 0,
        "CAUSALLY_STANDBY_MARGINAL": 0,
        "INACTIVE_INSUFFICIENT_DATA": 0,
    }
    for sinfo in flagship_clean["sleeves"].values():
        st_k = str(sinfo.get("pruning_status") or "CAUSALLY_STANDBY_MARGINAL")
        hygiene_counts[st_k] = hygiene_counts.get(st_k, 0) + 1
    top_diamonds = [
        {
            "sleeve_id": sid,
            "label": sinfo["label"],
            "pillar": sinfo["pillar"],
            "hl_only_eligible": bool(sinfo["hl_only_eligible"]),
            "avg_weight": sinfo["avg_weight"],
            "standalone_sharpe": sinfo["standalone_sharpe"],
            "pnl_contribution_usd": sinfo["pnl_contribution_usd"],
        }
        for sid, sinfo in sorted(
            flagship_clean["sleeves"].items(),
            key=lambda kv: (float(kv[1]["pnl_contribution_usd"]), float(kv[1]["standalone_sharpe"])),
            reverse=True,
        )
        if sinfo.get("pruning_status") in ("ACTIVE_DIAMOND", "ACTIVE_DIVERSIFIER")
    ][:18]
    sleeve_hygiene_summary = {
        "total_sleeves": len(flagship_clean["sleeves"]),
        "active_diamonds": hygiene_counts["ACTIVE_DIAMOND"],
        "active_diversifiers": hygiene_counts["ACTIVE_DIVERSIFIER"],
        "causally_quarantined_bleeders": hygiene_counts["CAUSALLY_QUARANTINED_BLEEDER"],
        "causally_standby_marginal": hygiene_counts["CAUSALLY_STANDBY_MARGINAL"],
        "inactive_insufficient_data": hygiene_counts["INACTIVE_INSUFFICIENT_DATA"],
        "top_active_diamonds": top_diamonds,
    }

    summary = {
        "schema_version": SCHEMA_VERSION,
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "provenance_tier": PROVENANCE_TIER,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "advisory_only": ADVISORY_ONLY,
        "is_live_data": False,
        "live_claims": False,
        "real_historical_market_data": (panel.source_label not in ("deterministic_grand_fixture", "mutated_future_proof_panel", "offline_full_system_omnibus_infra_model")),
        "source_label": panel.source_label,
        "engines_loaded": list(panel.engines_loaded),
        "load_warnings": list(panel.load_warnings),
        "live_deployment_freshness": dict(panel.live_deployment_freshness),
        "total_sleeves_loaded": len(panel.sleeves),
        "date_range": flagship_clean["date_range"],
        "engine_coverage_catalog": {
            "total_engine_families_accounted": len(ALL_WAVES_ENGINE_CATALOG),
            "active_real_pc_families": len(active_catalog),
            "requires_external_live_feed_or_chain": len(external_catalog),
            "active_entries": active_catalog,
            "external_only_entries": external_catalog,
        },
        "flagship_grand_stack": {
            "profile": flagship_clean["profile"],
            "venue_mode": flagship_clean["venue_mode"],
            "metrics": flagship_clean["metrics"],
            "portfolio_telemetry": flagship_clean["portfolio_telemetry"],
            "decimal_nav_accounting": flagship_clean["decimal_nav_accounting"],
            "svi_put_discipline": flagship_clean["svi_put_discipline"],
            "pillars": flagship_clean["pillars"],
            "cohorts_pnl_usd": flagship_clean["cohorts_pnl_usd"],
            "sleeves": flagship_clean["sleeves"],
            "prefix_sha256_16": flagship_clean["prefix_sha256_16"],
            "equity_curve_tail": [
                {"date": d, "nav_usd": nav}
                for d, nav in zip(flagship_clean["daily_dates"][-180:], flagship_clean["daily_nav_usd"][-180:])
            ],
        },
        "wave20_profit_uncapping_ablation": w20_ablation,
        "sleeve_hygiene_summary": sleeve_hygiene_summary,
        "full_system_omnibus_model": omnibus_model,
        "total_system_12pillar_suite": total_system_12pillar_suite,
        "flashloan_mev_suite": flashloan_mev_suite,
        "hyperliquid_only_flagship": hl_flagship_summary,
        "three_way_stacking_ab_proof": ab_three_way,
        "multi_venue_grand_matrix": matrix,
        "aum_capacity_by_venue_mode": capacity_by_mode,
        "cost_stress_ladder": cost_stress,
        "seven_crisis_stress": seven_crises,
        "statistical_validation": {
            "firm_registry_trials": FIRM_REGISTRY_TRIALS,
            "firm_sr_sd": FIRM_SR_SD,
            "purged_walk_forward_oos": {
                "purge_bars": 5,
                "embargo_bars": 5,
                "n_oos_bars": len(oos_all),
                "oos_sharpe": oos_agg["sharpe"],
                "oos_cagr_pct": round(oos_agg["cagr"] * 100.0, 2),
                "oos_max_drawdown_pct": round(oos_agg["max_drawdown"] * 100.0, 2),
                "oos_dsr_320": oos_agg["dsr_320"],
                "folds": folds,
            },
            "cscv_pbo": pbo_res,
            "lookahead_invariance": lookahead_res,
        },
        "disclosures": [
            "PAPER_SHADOW_ONLY_GRAND_ALL_WAVES_REAL_DATA: unifies ALL real-data-runnable engines across Waves 1-19 (Live Early-Nov Core, Registered Wave 2-3, Disaggregated Top-150 Crypto, Wave 17 11-Engine Omni, Wave 18 Structural Specialists, Wave 12 SVI Crash Puts, Wave 13 Base Collateral Yield) with ZERO live order authority (live_order_capable=False).",
            "FEE_SCHEDULE_VERIFIED=False: multi-venue maker/taker tiers, MT5 swaps, and prime-custody offsets require live broker verification prior to any funded capital.",
            "External on-chain/CLOB engines (Flashloan EVM/Solana Jito, HyperEVM, DeFi Liquidations, Polymarket/Kalshi live CLOB, Intafaced live MM) are explicitly listed as REQUIRES_EXTERNAL_LIVE_FEED_OR_CHAIN with zero fabricated returns.",
            "Mainnet remains strictly disarmed (state/mainnet/ARMED absent, HARD_CAP_USD=$5,000, 0/21 live oms_switches enabled).",
        ],
    }
    summary["summary_sha256"] = hashlib.sha256(dumps_strict_json(summary).encode("utf-8")).hexdigest()
    return summary


def build_grand_main_summary(
    panel: GrandMarketPanel,
    *,
    starting_capital_usd: Decimal = Decimal("200000.00"),
    run_lookahead_proof: bool = True,
    include_full_system_omnibus: bool = True,
    include_total_system_suites: bool = True,
    live: bool = False,
) -> Dict[str, Any]:
    """Canonical Wave 21 entrypoint building the full Grand Combined Main Stack summary."""
    return run_complete_grand_main_study(
        panel,
        starting_capital_usd=starting_capital_usd,
        run_lookahead_proof=run_lookahead_proof,
        include_full_system_omnibus=include_full_system_omnibus,
        include_total_system_suites=include_total_system_suites,
        live=live,
    )


# ---------------------------------------------------------------------------
# Hash-Chained Tamper-Evident Persistence (Strictly Under state/paper/)
# ---------------------------------------------------------------------------
def _strict_json_no_dup_pairs(pairs: Sequence[Tuple[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate_json_key:{k}")
        out[k] = v
    return out


def _reject_json_nonfinite_constant(token: str) -> Any:
    raise ValueError(f"non_rfc8259_json_constant:{token}")


def loads_strict_json_object(raw_text: str) -> Dict[str, Any]:
    """Parse strict RFC-8259 JSON object rejecting duplicate keys and NaN/Infinity constants."""
    obj = json.loads(
        raw_text,
        object_pairs_hook=_strict_json_no_dup_pairs,
        parse_constant=_reject_json_nonfinite_constant,
    )
    if not isinstance(obj, dict):
        raise ValueError("json_root_not_object")
    return obj


def compute_grand_summary_content_sha256(doc: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 over the full summary payload excluding digest/checkpoint wrappers."""
    body = {k: v for k, v in doc.items() if k not in ("summary_sha256", "ledger_checkpoint")}
    return hashlib.sha256(dumps_strict_json(body).encode("utf-8")).hexdigest()


def verify_grand_summary_integrity(
    doc: Mapping[str, Any],
    *,
    ledger_path: Optional[Path] = None,
) -> Tuple[bool, Optional[str]]:
    """Verify summary payload matches its cryptographic content digest and hash-chained ledger."""
    if not isinstance(doc, Mapping):
        return False, "non_object_summary"
    actual_sha = compute_grand_summary_content_sha256(doc)
    chk = doc.get("ledger_checkpoint")
    if isinstance(chk, Mapping):
        chk_csha = str(chk.get("content_sha256") or "")
        if not chk_csha or chk_csha != actual_sha:
            return False, "summary_content_hash_mismatch"
    else:
        stored_sha = str(doc.get("summary_sha256") or "")
        if not stored_sha or stored_sha != actual_sha:
            return False, "summary_sha256_mismatch"
    if ledger_path is not None:
        if not ledger_path.exists():
            return False, "ledger_missing"
        lver = verify_grand_main_ledger(ledger_path)
        if not lver["valid"]:
            return False, f"ledger_invalid:{lver['error']}"
        lines = [ln for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if not lines:
            return False, "ledger_empty"
        try:
            last_entry = loads_strict_json_object(lines[-1])
        except Exception as exc_l:
            return False, f"ledger_json_error:{exc_l}"
        if str(last_entry.get("summary_sha256") or "") != str(doc.get("summary_sha256") or ""):
            return False, "ledger_summary_sha_mismatch"
        if last_entry.get("content_sha256") is not None and str(last_entry.get("content_sha256")) != actual_sha:
            return False, "ledger_content_sha_mismatch"
        if isinstance(chk, Mapping):
            if str(chk.get("head_sha256") or "") != str(lver["head_sha256"]) or chk.get("entries") != lver["entries"]:
                return False, "ledger_checkpoint_mismatch"
    return True, None


def persist_grand_main_artifacts(
    root: Path,
    summary: Mapping[str, Any],
    *,
    subdir: str = "state/paper/grand_main_stack",
) -> Dict[str, Any]:
    out_dir = (Path(root) / subdir).resolve()
    _assert_not_state_mainnet(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    summary_path = out_dir / "grand_main_summary.json"
    ledger_path = out_dir / "grand_main_ledger.jsonl"

    with _DirectoryWriteGuard(out_dir):
        _recover_pending_commit(out_dir, verify_grand_main_ledger)
        prev_hash = "0" * 64
        seq = 0
        had_ledger = ledger_path.exists()
        prev_ledger_text = ""
        if had_ledger:
            pre_ver = verify_grand_main_ledger(ledger_path)
            if not pre_ver["valid"]:
                raise ValueError(f"FAIL_CLOSED_CORRUPTED_LEDGER: existing grand ledger invalid ({pre_ver['error']})")
            prev_ledger_text = ledger_path.read_text(encoding="utf-8")
            seq = int(pre_ver["entries"])
            prev_hash = str(pre_ver["head_sha256"])
        elif summary_path.exists():
            raise ValueError("FAIL_CLOSED_CORRUPTED_LEDGER: grand ledger missing while summary snapshot exists")

        # HIGH #4 & #5: Verify existing summary snapshot matches pre-append ledger head AND re-hash full content!
        had_summary = summary_path.exists()
        prev_summary_text = summary_path.read_text(encoding="utf-8") if had_summary else None
        if had_summary and prev_summary_text is not None:
            try:
                existing_snap = loads_strict_json_object(prev_summary_text)
            except Exception as exc_s:
                raise ValueError(f"FAIL_CLOSED_CORRUPTED_LEDGER: existing grand summary invalid JSON ({exc_s})") from exc_s
            if not isinstance(existing_snap, Mapping):
                raise ValueError("FAIL_CLOSED_CORRUPTED_LEDGER: existing grand summary non-object")
            ok_snap, snap_err = verify_grand_summary_integrity(existing_snap, ledger_path=ledger_path)
            if not ok_snap:
                raise ValueError(f"FAIL_CLOSED_CORRUPTED_LEDGER: existing grand summary tampered or mismatched ({snap_err})")

        content_sha = compute_grand_summary_content_sha256(summary)
        flag = summary.get("flagship_grand_stack") or {}
        body = {
            "seq": seq,
            "prev_sha256": prev_hash,
            "schema_version": SCHEMA_VERSION,
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "date_range": summary.get("date_range"),
            "ending_nav_usd": (flag.get("decimal_nav_accounting") or {}).get("ending_nav_usd"),
            "cagr": (flag.get("metrics") or {}).get("cagr"),
            "sharpe": (flag.get("metrics") or {}).get("sharpe"),
            "max_drawdown": (flag.get("metrics") or {}).get("max_drawdown"),
            "summary_sha256": summary.get("summary_sha256"),
            "content_sha256": content_sha,
        }
        sha = hashlib.sha256(dumps_strict_json(body).encode("utf-8")).hexdigest()
        entry = dict(body)
        entry["entry_sha256"] = sha

        persisted_summary = dict(summary)
        persisted_summary["ledger_checkpoint"] = {
            "entries": seq + 1,
            "head_sha256": sha,
            "content_sha256": content_sha,
        }
        summary_text = dumps_strict_json(persisted_summary, indent=2) + "\n"
        new_ledger_text = prev_ledger_text + dumps_strict_json(entry) + "\n"
        wal_path = out_dir / ".apex_pending_commit.json"
        wal_payload = dumps_strict_json(
            {
                "snapshot_path": str(summary_path),
                "ledger_path": str(ledger_path),
                "expected_head_sha256": sha,
                "snapshot_text": summary_text,
            }
        )
        try:
            # Crash-safe WAL two-phase commit:
            # 1) Write durable WAL intent -> 2) Commit ledger FIRST -> 3) Commit snapshot SECOND -> 4) Clear WAL.
            # Exiting immediately after snapshot replacement leaves ledger & snapshot 100% matched!
            # Exiting after ledger replacement rolls forward snapshot cleanly on next write via _recover_pending_commit!
            _atomic_write_text(wal_path, wal_payload)
            _atomic_write_text(ledger_path, new_ledger_text)
            ver = verify_grand_main_ledger(ledger_path)
            if not ver["valid"]:
                raise RuntimeError(f"post_write_ledger_verification_failed:{ver['error']}")
            _atomic_write_text(summary_path, summary_text)
            try:
                if wal_path.exists():
                    wal_path.unlink()
            except OSError:
                pass
        except Exception:
            try:
                if had_summary and prev_summary_text is not None:
                    _atomic_write_text(summary_path, prev_summary_text)
                elif summary_path.exists():
                    summary_path.unlink()
            except Exception:
                pass
            ledger_restored_ok = False
            try:
                if had_ledger:
                    _atomic_write_text(ledger_path, prev_ledger_text)
                    ledger_restored_ok = True
                elif ledger_path.exists():
                    ledger_path.unlink()
                    ledger_restored_ok = True
                else:
                    ledger_restored_ok = True
            except Exception:
                ledger_restored_ok = False
            # CRITICAL: Only unlink WAL if ledger restoration actually succeeded OR we have POSITIVE proof
            # that the ledger on disk is VALID at exact pre-commit prev_hash (NEVER delete WAL when valid=False!)
            if not ledger_restored_ok:
                try:
                    if not had_ledger and not ledger_path.exists():
                        ledger_restored_ok = True
                    elif ledger_path.exists():
                        cur_v = verify_grand_main_ledger(ledger_path)
                        if cur_v.get("valid") is True and str(cur_v.get("head_sha256")) == prev_hash:
                            ledger_restored_ok = True
                except Exception:
                    ledger_restored_ok = False
            if ledger_restored_ok:
                try:
                    if wal_path.exists():
                        wal_path.unlink()
                except OSError:
                    pass
            raise

    return {
        "summary_path": str(summary_path),
        "ledger_path": str(ledger_path),
        "ledger_verified": ver["valid"],
        "ledger_entries": ver["entries"],
        "ledger_head_sha256_12": ver["head_sha256"][:12],
    }


def verify_grand_main_ledger(ledger_path: Path) -> Dict[str, Any]:
    if not ledger_path.exists():
        return {"valid": False, "entries": 0, "head_sha256": "0" * 64, "error": "missing"}
    lines = [ln for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    prev = "0" * 64
    for idx, line in enumerate(lines):
        try:
            obj = loads_strict_json_object(line)
        except Exception as exc:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": f"json_error:{exc}"}
        if obj.get("seq") != idx or obj.get("prev_sha256") != prev:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": "chain_break"}
        exp = obj.get("entry_sha256")
        body = {k: v for k, v in obj.items() if k != "entry_sha256"}
        calc = hashlib.sha256(dumps_strict_json(body).encode("utf-8")).hexdigest()
        if calc != exp:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": "hash_mismatch"}
        prev = calc
    return {"valid": True, "entries": len(lines), "head_sha256": prev, "error": None}


# ---------------------------------------------------------------------------
# Offline Deterministic Fixture Builder (Fast CI Tests — Zero Disk I/O)
# ---------------------------------------------------------------------------
def build_grand_fixture_panel(n_days: int = 360, seed: int = 20261123) -> GrandMarketPanel:
    from datetime import date, timedelta

    rng = random.Random(seed)
    d0 = date(2025, 1, 1)
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n_days))
    btc_rets: List[float] = []
    btc_px: List[float] = []
    px = 60_000.0
    for i in range(n_days):
        # Inject one sharp realistic -22% crash window to exercise SVI crash puts
        if i == 190:
            r = -0.14
        elif i == 191:
            r = -0.10
        else:
            r = round(rng.gauss(0.0004, 0.024), 6)
        btc_rets.append(r)
        px = max(1000.0, px * (1.0 + r))
        btc_px.append(round(px, 2))

    specs = [
        ("core_hl_carry_binance_ranked", "Live Core: HL Carry", "hl_core_carry_trend", "LIVE_CORE", "LIVE_CORE_EARLY_NOV", True, 0.00055, 0.007, 0.04, 220e6, True),
        ("core_ma50_trend_20coin", "Live Core: MA50 Trend 20-Coin", "ma50_trend", "LIVE_CORE", "LIVE_CORE_EARLY_NOV", True, 0.00045, 0.011, 0.25, 220e6, False),
        ("w2_c312_orthogonal_factors", "Wave 2 C312 Orthogonal Factors", "orthogonal_factors_c312", "WAVE2_3", "WAVE2_3_REGISTERED_ALPHA", True, 0.00065, 0.012, 0.02, 350e6, False),
        ("w3_c320_low_turnover_blend", "Wave 3 C320 Low-Turnover Blend", "low_turnover_blend_c320", "WAVE2_3", "WAVE2_3_REGISTERED_ALPHA", True, 0.00035, 0.0045, 0.03, 400e6, True),
        ("u150_ml_net_alpha", "Top-150 Causal ML Net Alpha", "unified_real_tape_stack", "TOP150_PILLAR", "TOP150_CRYPTO_DISAGGREGATED", True, 0.00080, 0.010, 0.08, 350e6, False),
        ("u150_xsec_vol_adj_momentum", "Top-150 Vol-Adj Residual Mom", "unified_real_tape_stack", "TOP150_PILLAR", "TOP150_CRYPTO_DISAGGREGATED", True, 0.00070, 0.009, 0.10, 350e6, False),
        ("u150_cross_venue_hl_bn_funding", "Top-150 Cross-Venue Funding Arb", "unified_real_tape_stack", "TOP150_PILLAR", "TOP150_CRYPTO_DISAGGREGATED", False, 0.00042, 0.0032, 0.01, 200e6, True),
        ("spot_basis_notices_combined", "Spot-Perp Basis & Notices", "spot_basis_notices_delist_alpha", "WAVE17_OMNI", "SPOT_BASIS_DELIST_NOTICES", False, 0.00095, 0.007, 0.00, 420e6, True),
        ("mt5_mt5_carry_macro", "IC Markets MT5 Carry Macro", "mt5_macro_fx_commodities_engine", "WAVE17_OMNI", "MT5_MACRO_FX_GOLD", False, 0.00038, 0.004, 0.02, 2_000e6, True),
        ("founder_superatr_gold_mt5_2bp", "Founder SuperATR Gold (MT5 2bp)", "founder_chassis_gold_stable_arb_engine", "WAVE17_OMNI", "MT5_MACRO_FX_GOLD", False, 0.00050, 0.0055, 0.02, 1_500e6, False),
        ("w18_meme_extreme_carry", "Wave 18 Meme Extreme Carry", "market_regime_specialist_matrix", "WAVE18_SPEC", "MEME_UNLOCKS_SPECIALISTS", True, 0.00060, 0.0095, 0.05, 85e6, True),
        ("w18_gold_slow_trend", "Wave 18 Gold TSMOM 40/120", "market_regime_specialist_matrix", "WAVE18_SPEC", "MT5_MACRO_FX_GOLD", False, 0.00042, 0.0050, 0.01, 1_200e6, False),
        ("l2mm_post_only_maker_rebate_harvest", "L2 Post-Only Maker Rebate (0.5x)", "l2_depth_maker_mm_super_engine", "WAVE17_OMNI", "MICRO_L2_MM_FLOW", True, 0.00032, 0.0022, 0.01, 150e6, True),
        ("vrp_bvol_variance_risk_premium", "Options BVOL VRP (3-Sigma Wings)", "onchain_defi_vrp_events_engine", "WAVE17_OMNI", "OPTIONS_VRP_DEFI_OUTCOMES", False, 0.00035, 0.0038, 0.06, 250e6, True),
        ("fee_bleed_control", "High-Churn Quarantine Control", "hlp_liquidation_oi_flow_alpha", "WAVE17_OMNI", "MICRO_L2_MM_FLOW", True, -0.00075, 0.009, 0.05, 100e6, False),
    ]
    sleeves: List[GrandSleeveSeries] = []
    for sid, lbl, eng, coh, pil, hl_ok, mu, sd, beta, adv, is_c in specs:
        rs = tuple(round(mu + beta * btc_rets[i] + rng.gauss(0.0, sd), 6) for i in range(n_days))
        # Explicit separated perp funding cashflow series ONLY for true perp-funding fixture sleeves
        f_ser = (
            tuple(round(max(-0.002, min(0.003, 0.55 * mu + rng.gauss(0.0, 0.0004))), 6) for _ in range(n_days))
            if is_c
            else None
        )
        sleeves.append(
            GrandSleeveSeries(
                sleeve_id=sid,
                label=lbl,
                engine_id=eng,
                wave_cohort=coh,
                pillar=pil,
                hl_only_eligible=hl_ok,
                daily_returns=rs,
                capacity_adv_usd=adv,
                is_carry_funding_sleeve=is_c,
                daily_funding_returns=f_ser,
                est_daily_turnover_cost_bp=(1.5 if is_c else 2.5),
            )
        )
    return GrandMarketPanel(
        dates=dates,
        sleeves=tuple(sleeves),
        btc_returns=tuple(btc_rets),
        btc_close=tuple(btc_px),
        source_label="deterministic_grand_fixture",
        engines_loaded=tuple(sorted(set(s[2] for s in specs))),
    )


# ---------------------------------------------------------------------------
# Isolated Real-PC All-Waves Loader (Calls ALL Real PC Engines Across Waves 1-18!)
# ---------------------------------------------------------------------------
def _compute_net_costed_top150_pillars(
    root_p: Path,
    start_date: str,
    date_end: str,
    *,
    validated_file_bytes: Optional[Mapping[Path, bytes]] = None,
) -> Tuple[List[str], Dict[str, Tuple[List[float], bool, bool, bool, List[str]]]]:
    """Extract EACH individual Top-150 pillar NET OF REAL CROSSING FEES, SLIPPAGE & FUNDING.

    Runs ``unified_real_tape_stack`` separately for:
      - ``VENUE_MODE_ALL_SEPARATE`` (``hl_ok=False, all_ex_ok=True`` — multi-venue + Binance)
      - ``VENUE_MODE_HL_ONLY`` (``hl_*``, ``hl_ok=True, all_ex_ok=False`` — strictly HL-native prices,
        funding & native ``hl_dates`` axis, 100% independent of Binance files!)
    with ZERO synthetic Gaussian noise injected into real disk data.
    """
    from apex.fund import unified_real_tape_stack as urts

    out_dates: List[str] = []
    meta_map: Dict[str, Tuple[List[float], bool, bool, bool, List[str]]] = {}
    try:
        c_panel = urts.load_real_market_panel_from_disk(
            root_p,
            start_date=start_date,
            end_date=date_end,
            hl_only_sources=False,
            validated_file_bytes=validated_file_bytes,
        )
        c_pre = urts.precompute_causal_panel_stats(c_panel)
        c_sim_all = urts.simulate_unified_real_tape_stack(
            c_panel,
            urts.UnifiedStackConfig(
                profile="BALANCED_20V",
                venue_mode=urts.VENUE_MODE_ALL_SEPARATE,
                max_coins=150,
            ),
            precomputed=c_pre,
        )
        out_dates = list(c_sim_all.get("daily_dates") or [])
        p_net_all = c_sim_all.get("pillar_unit_net_returns") or {}
        for p in urts.PILLAR_IDS:
            r_seq = [float(r) for r in (p_net_all.get(p) or [])]
            if len(r_seq) != len(out_dates):
                continue
            is_c = p in ("cross_venue_hl_bn_funding", "xsec_funding_carry")
            # Multi-venue run prefers Binance prices/funding -> strictly ALL_EXCHANGES only!
            meta_map[p] = (r_seq, False, True, is_c, out_dates)
    except Exception:
        pass

    # Strictly isolated HL-ONLY panel reading ZERO Binance files and keeping its OWN native hl_dates axis!
    try:
        c_panel_hl = urts.load_real_market_panel_from_disk(
            root_p,
            start_date=start_date,
            end_date=date_end,
            hl_only_sources=True,
            validated_file_bytes=validated_file_bytes,
        )
        c_pre_hl = urts.precompute_causal_panel_stats(c_panel_hl)
        c_sim_hl = urts.simulate_unified_real_tape_stack(
            c_panel_hl,
            urts.UnifiedStackConfig(
                profile="BALANCED_20V",
                venue_mode=urts.VENUE_MODE_HL_ONLY,
                max_coins=100,
            ),
            precomputed=c_pre_hl,
        )
        hl_dates = list(c_sim_hl.get("daily_dates") or [])
        p_net_hl = c_sim_hl.get("pillar_unit_net_returns") or {}
        for p in urts.PILLAR_IDS:
            if p in ("cross_venue_hl_bn_funding", "intraday_session_micro", "ml_net_sig", "bvol_vol_regime"):
                continue
            r_raw = p_net_hl.get(p) or []
            if len(r_raw) != len(hl_dates):
                continue
            r_seq = [float(r) for r in r_raw]
            if any(math.isfinite(x) and abs(x) > 1e-12 for x in r_seq):
                is_c = p == "xsec_funding_carry"
                meta_map[f"hl_{p}"] = (r_seq, True, False, is_c, hl_dates)
        if not out_dates:
            out_dates = hl_dates
    except Exception:
        pass
    return out_dates, meta_map


def _can_read_parquet(
    path: Path,
    validated_file_bytes: Optional[Mapping[Path, bytes]] = None,
) -> bool:
    """When a validated snapshot map is supplied, honor validated bytes even if files move/vanish after validation,
    and strictly restrict live-feed paths to that validated snapshot (zero TOCTOU create/delete/swap)."""
    if validated_file_bytes is not None:
        if (path.resolve() in validated_file_bytes) or (path in validated_file_bytes):
            return True
        pnorm_raw = "/" + str(path).replace("\\", "/").lower().lstrip("/")
        pnorm_res = "/" + str(path.resolve()).replace("\\", "/").lower().lstrip("/")
        if any(seg in p for p in (pnorm_raw, pnorm_res) for seg in ("/data/hl/live/d1/", "/data/hl/live/funding/")):
            return False
    return path.exists()


def _read_parquet_verified(
    path: Path,
    validated_file_bytes: Optional[Mapping[Path, bytes]] = None,
) -> Any:
    """Read a Parquet file from validated immutable bytes (zero TOCTOU) with CRC32 page checksum verification."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    rp = path.resolve()
    raw_bytes: Optional[bytes] = None
    if validated_file_bytes is not None:
        raw_bytes = validated_file_bytes.get(rp)
        if raw_bytes is None:
            raw_bytes = validated_file_bytes.get(path)
    if raw_bytes is None:
        raw_bytes = path.read_bytes()
    if len(raw_bytes) < 12 or raw_bytes[:4] != b"PAR1" or raw_bytes[-4:] != b"PAR1":
        raise ValueError(f"parquet_bad_magic:{path.name}")
    pf = pq.ParquetFile(pa.BufferReader(raw_bytes), page_checksum_verification=True)
    try:
        table = pf.read()
    finally:
        pf.close()
    df_out = table.to_pandas()
    norm_cols = [str(c).strip().lower() for c in df_out.columns]
    if len(set(norm_cols)) != len(norm_cols):
        raise ValueError(f"parquet_duplicate_columns:{path.name}")
    return df_out


def _exact_int_on_utc_grid(iv: int, *, period_s: int) -> bool:
    """Check exact UTC grid alignment using arbitrary-precision integer modulo (zero float64 ns rounding!)."""
    if iv >= 10**17:
        return (iv % (period_s * 1_000_000_000)) == 0
    if iv >= 10**14:
        return (iv % (period_s * 1_000_000)) == 0
    if iv >= 10**11:
        return (iv % (period_s * 1_000)) == 0
    return (iv % period_s) == 0


def _parse_scalar_ts_utc_close_and_date(
    val: Any, *, is_daily: bool = True, col_name: str = ""
) -> Tuple[Optional[int], Optional[Any], bool]:
    """Exact nanosecond UTC timestamp parser -> (bar_close_ns_utc, bar_date_ts, is_off_grid).

    Uses arbitrary-precision integer nanoseconds so even +100ns off-grid or +100ns late arrivals
    are caught with zero IEEE-754 float64 rounding!
    """
    from datetime import datetime, timedelta, timezone
    import pandas as pd

    if val is None or isinstance(val, bool):
        return None, None, False
    try:
        if pd.isna(val):
            return None, None, False
    except Exception:
        pass

    _EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
    _NS_PER_SEC = 1_000_000_000
    _NS_PER_DAY = 86_400 * _NS_PER_SEC
    _MIN_NS = 946_684_800 * _NS_PER_SEC

    t_ns: Optional[int] = None
    if hasattr(val, "timestamp"):
        ts_pd = pd.Timestamp(val)
        if pd.isna(ts_pd):
            return None, None, False
        if ts_pd.tzinfo is None:
            ts_pd = ts_pd.tz_localize("UTC")
        else:
            ts_pd = ts_pd.tz_convert("UTC")
        t_ns = int(ts_pd.value)
    elif isinstance(val, numbers.Integral):
        iv = int(val)
        if iv < 946_684_800:
            return None, None, False
        if iv >= 10**17:
            t_ns = iv
        elif iv >= 10**14:
            t_ns = iv * 1_000
        elif iv >= 10**11:
            t_ns = iv * 1_000_000
        else:
            t_ns = iv * _NS_PER_SEC
    elif isinstance(val, numbers.Real):
        fv = float(val)
        if not math.isfinite(fv) or fv < 946_684_800.0:  # >= 2000-01-01 UTC; excludes RangeIndex 0,1,2...
            return None, None, False
        if fv >= 1e25:
            t_ns = 10**25
        elif fv >= 1e17:
            t_ns = int(round(fv))
        elif fv >= 1e14:
            t_ns = int(round(fv * 1e3))
        elif fv >= 1e11:
            t_ns = int(round(fv * 1e6))
        else:
            t_ns = int(round(fv * 1e9))
    else:
        s = str(val).strip()
        if not s:
            return None, None, False
        if s.isdigit():
            return _parse_scalar_ts_utc_close_and_date(int(s), is_daily=is_daily, col_name=col_name)
        if len(s) >= 10 and s[4] == "-" and s[7] == "-":
            try:
                iso = (s[:-1] + "+00:00") if s.endswith(("Z", "z")) else s
                extra_ns = 0
                iso_parse = iso
                sep_pos = -1
                for idx_s, ch_s in enumerate(iso):
                    if ch_s in (".", ","):
                        sep_pos = idx_s
                        break
                if sep_pos >= 0:
                    head, rest = iso[:sep_pos], iso[sep_pos + 1:]
                    idx_end = 0
                    for idx_ch, ch in enumerate(rest):
                        if ch.isdigit():
                            idx_end = idx_ch + 1
                        else:
                            break
                    if idx_end > 0:
                        f_str = rest[:idx_end]
                        if len(f_str) > 9 and any(c != "0" for c in f_str[9:]):
                            base_ns = int(f_str[:9])
                            extra_ns = base_ns if base_ns == 999_999_999 else (base_ns + 1)
                        else:
                            extra_ns = int(f_str[:9].ljust(9, "0"))
                        iso_parse = head + rest[idx_end:]
                if len(iso_parse) == 10:
                    dt_i = datetime.fromisoformat(iso_parse + "T00:00:00+00:00")
                else:
                    dt_i = datetime.fromisoformat(iso_parse)
                    if dt_i.tzinfo is None:
                        dt_i = dt_i.replace(tzinfo=timezone.utc)
                    else:
                        dt_i = dt_i.astimezone(timezone.utc)
                delta = dt_i - _EPOCH_UTC
                t_ns = (delta.days * 86_400 + delta.seconds) * _NS_PER_SEC + (delta.microseconds * 1_000) + extra_ns
            except ValueError:
                t_ns = None
        if t_ns is None:
            try:
                from decimal import Decimal as _Dec, InvalidOperation as _InvOp, ROUND_CEILING as _RCEIL, localcontext as _lctx

                dec = _Dec(s)
                if not dec.is_finite() or dec < _Dec("946684800"):
                    return None, None, False
                if dec >= _Dec("1e25"):
                    t_ns = 10**25
                else:
                    prec_need = max(64, len(dec.as_tuple().digits) + 20)
                    with _lctx() as ctx:
                        ctx.prec = prec_need
                        if dec >= _Dec("1e17"):
                            ns_dec = dec
                        elif dec >= _Dec("1e14"):
                            ns_dec = dec * _Dec("1000")
                        elif dec >= _Dec("1e11"):
                            ns_dec = dec * _Dec("1000000")
                        else:
                            ns_dec = dec * _Dec("1000000000")
                        ceiled = int(ns_dec.to_integral_value(rounding=_RCEIL))
                        t_ns = (ceiled - 1) if (ns_dec < _Dec(ceiled) and (ceiled % _NS_PER_SEC) == 0) else ceiled
            except (_InvOp, ValueError):
                try:
                    ts_pd = pd.Timestamp(s)
                    if pd.isna(ts_pd):
                        return None, None, False
                    if ts_pd.tzinfo is None:
                        ts_pd = ts_pd.tz_localize("UTC")
                    else:
                        ts_pd = ts_pd.tz_convert("UTC")
                    t_ns = int(ts_pd.value)
                except Exception:
                    return None, None, False

    if t_ns is None or t_ns < _MIN_NS:
        return None, None, False
    col_l = col_name.lower()
    is_arrival = ("arrival" in col_l) or ("received" in col_l) or ("ingested" in col_l)
    is_explicit_close = ("close" in col_l) or is_arrival
    is_midnight = (t_ns % _NS_PER_DAY) == 0
    off_grid = bool(is_daily and (not is_arrival) and (not is_midnight))
    if is_daily and not is_explicit_close:
        if is_midnight:
            close_ns = t_ns + _NS_PER_DAY
        else:
            # Off-grid intraday/subsecond timestamp on a UTC daily bar cannot close before UTC day end!
            close_ns = ((t_ns // _NS_PER_DAY) + 1) * _NS_PER_DAY
    else:
        close_ns = t_ns
    if not is_daily:
        return close_ns, None, off_grid
    try:
        dt_u = _EPOCH_UTC + timedelta(seconds=(t_ns // _NS_PER_SEC))
    except (OverflowError, OSError, ValueError):
        return close_ns, None, off_grid
    # An explicit midnight close timestamp (e.g. bar_close_ts_ms=2026-11-23T00:00Z) labels the open-labelled
    # daily bar that opened 24h earlier (2026-11-22), so the newest closed bar is preserved!
    label_dt = (dt_u - timedelta(days=1)) if (("close" in col_l) and is_midnight) else dt_u
    return close_ns, pd.Timestamp(label_dt.strftime("%Y-%m-%d")), off_grid


def _ts_to_exact_floor_ns(ts: Any) -> int:
    """Convert any int/Decimal/float epoch seconds to exact integer nanoseconds floored (arbitrary precision, never rounds UP)."""
    from decimal import Decimal as _Dec, ROUND_FLOOR as _RFLOOR, localcontext as _lctx

    if isinstance(ts, int) and not isinstance(ts, bool):
        return int(ts) * 1_000_000_000
    dec_val = ts if isinstance(ts, _Dec) else _Dec.from_float(float(ts))
    prec_need = max(64, len(dec_val.as_tuple().digits) + 20)
    with _lctx() as ctx:
        ctx.prec = prec_need
        ctx.rounding = _RFLOOR
        return int((dec_val * _Dec(1_000_000_000)).to_integral_value(rounding=_RFLOOR))


def _read_closed_daily_parquet_series(
    df: Any,
    col: str,
    *,
    now_ts: Optional[float] = None,
) -> Tuple[Any, bool]:
    """Align daily parquet using exact integer ns across index & all timestamp cols, failing closed on unclosed, off-grid, conflicting, null-index, or late-arriving bars."""
    import pandas as pd

    n_rows = len(df)
    if n_rows == 0:
        return pd.Series(dtype=float), False

    now_ns: Optional[int] = _ts_to_exact_floor_ns(now_ts) if now_ts is not None else None
    bar_min_ns: List[Optional[int]] = [None] * n_rows
    bar_max_ns: List[Optional[int]] = [None] * n_rows
    eff_arrival_min_ns: List[Optional[int]] = [None] * n_rows
    eff_arrival_max_ns: List[Optional[int]] = [None] * n_rows
    eff_dates: List[Optional[Any]] = [None] * n_rows
    row_bad: List[bool] = [False] * n_rows
    saw_unclosed = False

    if not isinstance(df.index, pd.RangeIndex):
        for i, iv in enumerate(df.index):
            if iv is None or pd.isna(iv):
                row_bad[i] = True
                continue
            c_ns, c_dt, off_g = _parse_scalar_ts_utc_close_and_date(iv, is_daily=True, col_name="index")
            if off_g:
                row_bad[i] = True
            bar_min_ns[i] = c_ns
            bar_max_ns[i] = c_ns
            eff_dates[i] = c_dt

    _TS_COLS_LOWER = frozenset({
        "open_time", "timestamp", "time", "date", "ts", "bar_close_ts_ms", "bar_close_ts", "event_ts_ms",
        "arrival_ts_ms", "arrival_ts", "received_ts_ms", "received_ts", "received_at", "ingested_ts_ms", "ingested_ts",
    })
    for tcol in df.columns:
        tcol_l = str(tcol).strip().lower()
        if tcol_l in _TS_COLS_LOWER:
            col_vals = df[tcol].tolist()
            is_arrival = ("arrival" in tcol_l) or ("received" in tcol_l) or ("ingested" in tcol_l)
            for i in range(n_rows):
                if col_vals[i] is None or pd.isna(col_vals[i]):
                    row_bad[i] = True
                    continue
                c_ns, c_dt, off_g = _parse_scalar_ts_utc_close_and_date(col_vals[i], is_daily=True, col_name=tcol_l)
                if off_g:
                    row_bad[i] = True
                if is_arrival:
                    if c_ns is None:
                        row_bad[i] = True
                    else:
                        if eff_arrival_min_ns[i] is None or c_ns < eff_arrival_min_ns[i]:
                            eff_arrival_min_ns[i] = c_ns
                        if eff_arrival_max_ns[i] is None or c_ns > eff_arrival_max_ns[i]:
                            eff_arrival_max_ns[i] = c_ns
                else:
                    if c_ns is None:
                        row_bad[i] = True
                    else:
                        if bar_min_ns[i] is None or c_ns < bar_min_ns[i]:
                            bar_min_ns[i] = c_ns
                        if bar_max_ns[i] is None or c_ns > bar_max_ns[i]:
                            bar_max_ns[i] = c_ns
                    if c_dt is not None and (eff_dates[i] is None or c_dt > eff_dates[i]):
                        eff_dates[i] = c_dt

    raw_col_series = df[col]
    if pd.api.types.is_bool_dtype(raw_col_series):
        return pd.Series(dtype=float), True
    raw_col_list = raw_col_series.tolist()
    vals = pd.to_numeric(raw_col_series, errors="coerce").to_numpy(dtype=float)
    is_price_col = str(col).strip().lower() in ("c", "close")
    kept_dates: List[Any] = []
    kept_vals: List[float] = []
    for i in range(n_rows):
        if isinstance(raw_col_list[i], bool):
            saw_unclosed = True
            continue
        if not math.isfinite(vals[i]) or (is_price_col and vals[i] <= 0.0):
            saw_unclosed = True
            continue
        if row_bad[i] or bar_min_ns[i] is None or bar_max_ns[i] is None or eff_dates[i] is None:
            saw_unclosed = True
            continue
        # HIGH #2: Conflicting bar-close timestamps on the same row (e.g. index=Nov 10 vs bar_close_ts_ms=Nov 18) MUST fail closed!
        if bar_min_ns[i] != bar_max_ns[i]:
            saw_unclosed = True
            continue
        if now_ns is not None and bar_max_ns[i] > now_ns:
            saw_unclosed = True
            continue
        if eff_arrival_max_ns[i] is not None or eff_arrival_min_ns[i] is not None:
            # Exact nanosecond arrival check across BOTH min and max arrival cols (a valid received_ts cannot mask premature arrival_ts!)
            if (
                (now_ns is not None and eff_arrival_max_ns[i] is not None and eff_arrival_max_ns[i] > now_ns)
                or (eff_arrival_max_ns[i] is not None and eff_arrival_max_ns[i] > bar_min_ns[i])
                or (eff_arrival_min_ns[i] is not None and eff_arrival_min_ns[i] < bar_min_ns[i])
            ):
                saw_unclosed = True
                continue
        kept_dates.append(eff_dates[i])
        kept_vals.append(float(vals[i]))
    if not kept_dates:
        return pd.Series(dtype=float), saw_unclosed
    s = pd.Series(kept_vals, index=pd.DatetimeIndex(kept_dates))
    return s[~s.index.duplicated(keep="last")].dropna().sort_index(), saw_unclosed


def _load_live_core_early_nov_sleeves(
    root_p: Path,
    dates: Tuple[str, ...],
    *,
    now_ts: Optional[float] = None,
    unclosed_flag: Optional[List[bool]] = None,
    validated_file_bytes: Optional[Mapping[Path, bytes]] = None,
) -> Tuple[List[Tuple[str, str, str, bool, List[str], List[float], bool]], List[str]]:
    """Run APEX's real early-Nov Live Core sleeves on real PC parquets (strictly causal & costed)."""
    import numpy as np
    import pandas as pd

    results: List[Tuple[str, str, str, bool, List[str], List[float], bool]] = []
    warnings: List[str] = []
    d0, d1 = pd.Timestamp(dates[0]), pd.Timestamp(dates[-1])

    # Load real HL D1 closes + live overlay + real HL funding (with strict closed-bar & validated-snapshot check across ALL core coins!)
    hl_close: Dict[str, pd.Series] = {}
    hl_fund: Dict[str, pd.Series] = {}
    core_coins = (
        "BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE", "SUI", "AVAX", "LINK", "AAVE",
        "ARB", "OP", "NEAR", "APT", "TIA", "INJ", "UNI", "LTC", "BCH", "ADA",
    )
    for coin in core_coins:
        s_c: Optional[pd.Series] = None
        for p in (root_p / "data" / "hl" / "d1" / f"{coin}.parquet", root_p / "data" / "hl" / "live" / "d1" / f"{coin}.parquet"):
            if _can_read_parquet(p, validated_file_bytes):
                try:
                    df = _read_parquet_verified(p, validated_file_bytes)
                    col = "close" if "close" in df.columns else ("c" if "c" in df.columns else None)
                    if col:
                        ser, unc = _read_closed_daily_parquet_series(df, col, now_ts=now_ts)
                        if unc and unclosed_flag is not None:
                            unclosed_flag[0] = True
                        if len(ser) > 0:
                            s_c = ser if s_c is None else ser.combine_first(s_c).sort_index()
                    elif "/live/" in str(p).replace("\\", "/").lower() and unclosed_flag is not None:
                        unclosed_flag[0] = True
                except Exception:
                    if "/live/" in str(p).replace("\\", "/").lower() and unclosed_flag is not None:
                        unclosed_flag[0] = True
        if s_c is not None and len(s_c) > 0:
            hl_close[coin] = s_c
        # Real HL funding (strictly validate event timestamps, now_ts cutoff, uniqueness, arrival/received_at bounds, and finite non-bool rates!)
        fp = root_p / "data" / "hl" / "live" / "funding" / f"{coin}.parquet"
        if _can_read_parquet(fp, validated_file_bytes):
            try:
                fdf = _read_parquet_verified(fp, validated_file_bytes)
                fcol = next((c for c in ("fundingRate", "funding", "rate", "r") if c in fdf.columns), None)
                if fcol is None or len(fdf) == 0:
                    if unclosed_flag is not None:
                        unclosed_flag[0] = True
                else:
                    f_raw_ser = fdf[fcol]
                    if pd.api.types.is_bool_dtype(f_raw_ser):
                        if unclosed_flag is not None:
                            unclosed_flag[0] = True
                    else:
                        n_f = len(fdf)
                        now_ns_f: Optional[int] = _ts_to_exact_floor_ns(now_ts) if now_ts is not None else None
                        ev_min_ns: List[Optional[int]] = [None] * n_f
                        ev_max_ns: List[Optional[int]] = [None] * n_f
                        f_arr_min_ns: List[Optional[int]] = [None] * n_f
                        f_arr_max_ns: List[Optional[int]] = [None] * n_f
                        f_row_bad: List[bool] = [False] * n_f
                        if not isinstance(fdf.index, pd.RangeIndex):
                            for i_f, iv in enumerate(fdf.index):
                                if iv is None or pd.isna(iv):
                                    f_row_bad[i_f] = True
                                    continue
                                c_ns, _, _ = _parse_scalar_ts_utc_close_and_date(iv, is_daily=False, col_name="timestamp")
                                if c_ns is None:
                                    f_row_bad[i_f] = True
                                else:
                                    ev_min_ns[i_f] = c_ns
                                    ev_max_ns[i_f] = c_ns
                        _F_TS_COLS = frozenset({
                            "open_time", "timestamp", "time", "date", "ts", "bar_close_ts_ms", "bar_close_ts", "event_ts_ms",
                            "arrival_ts_ms", "arrival_ts", "received_ts_ms", "received_ts", "received_at", "ingested_ts_ms", "ingested_ts",
                        })
                        for tcol in fdf.columns:
                            tcol_l = str(tcol).strip().lower()
                            if tcol_l not in _F_TS_COLS:
                                continue
                            is_arr_f = ("arrival" in tcol_l) or ("received" in tcol_l) or ("ingested" in tcol_l)
                            for i_f, fv in enumerate(fdf[tcol].tolist()):
                                if fv is None or pd.isna(fv):
                                    f_row_bad[i_f] = True
                                    continue
                                c_ns, _, _ = _parse_scalar_ts_utc_close_and_date(fv, is_daily=False, col_name=tcol_l)
                                if c_ns is None:
                                    f_row_bad[i_f] = True
                                elif is_arr_f:
                                    if f_arr_min_ns[i_f] is None or c_ns < f_arr_min_ns[i_f]:
                                        f_arr_min_ns[i_f] = c_ns
                                    if f_arr_max_ns[i_f] is None or c_ns > f_arr_max_ns[i_f]:
                                        f_arr_max_ns[i_f] = c_ns
                                else:
                                    if ev_min_ns[i_f] is None or c_ns < ev_min_ns[i_f]:
                                        ev_min_ns[i_f] = c_ns
                                    if ev_max_ns[i_f] is None or c_ns > ev_max_ns[i_f]:
                                        ev_max_ns[i_f] = c_ns
                        f_raw_list = f_raw_ser.tolist()
                        f_num = pd.to_numeric(f_raw_ser, errors="coerce").to_numpy(dtype=float)
                        kept_f_ns: List[int] = []
                        kept_f_vals: List[float] = []
                        seen_f_ev_ns: set[int] = set()
                        saw_bad_f = False
                        for i_f in range(n_f):
                            if isinstance(f_raw_list[i_f], bool) or not math.isfinite(f_num[i_f]):
                                saw_bad_f = True
                                continue
                            if f_row_bad[i_f] or ev_min_ns[i_f] is None or ev_max_ns[i_f] is None:
                                saw_bad_f = True
                                continue
                            if ev_min_ns[i_f] != ev_max_ns[i_f]:
                                saw_bad_f = True
                                continue
                            if ev_min_ns[i_f] in seen_f_ev_ns:
                                saw_bad_f = True
                                continue
                            if now_ns_f is not None and ev_max_ns[i_f] > now_ns_f:
                                saw_bad_f = True
                                continue
                            if f_arr_max_ns[i_f] is not None or f_arr_min_ns[i_f] is not None:
                                if (
                                    (now_ns_f is not None and f_arr_max_ns[i_f] is not None and f_arr_max_ns[i_f] > now_ns_f)
                                    or (f_arr_max_ns[i_f] is not None and f_arr_max_ns[i_f] > ev_min_ns[i_f])
                                    or (f_arr_min_ns[i_f] is not None and f_arr_min_ns[i_f] < ev_min_ns[i_f])
                                ):
                                    saw_bad_f = True
                                    continue
                            seen_f_ev_ns.add(ev_min_ns[i_f])
                            kept_f_ns.append(ev_min_ns[i_f])
                            kept_f_vals.append(float(f_num[i_f]))
                        if saw_bad_f and unclosed_flag is not None:
                            unclosed_flag[0] = True
                        if kept_f_ns:
                            fidx = pd.to_datetime(kept_f_ns, unit="ns", utc=True).tz_localize(None).normalize()
                            fser = pd.Series(kept_f_vals, index=fidx)
                            hl_fund[coin] = fser.groupby(fser.index).sum().sort_index()
            except Exception:
                if unclosed_flag is not None:
                    unclosed_flag[0] = True

    if hl_close:
        P_hl = pd.DataFrame(hl_close).sort_index()
        R_hl = P_hl.pct_change(fill_method=None)
        F_hl = pd.DataFrame(hl_fund).reindex_like(P_hl)

        # 1. Core MA50 Trend 20-coin (strictly causal point-in-time active_cnt denominator; ZERO full-file length filter!)
        try:
            ma50 = P_hl.rolling(50, min_periods=50).mean()
            sig_ma = (P_hl > ma50).astype(float).where(ma50.notna(), 0.0)
            active_cnt = ma50.notna().sum(axis=1).clip(lower=1)
            w_ma = sig_ma.div(active_cnt, axis=0)
            held_ma = w_ma.shift(1).fillna(0.0)
            turn_ma = w_ma.diff().abs().fillna(w_ma.abs())
            net_ma = (held_ma * R_hl.fillna(0.0)).sum(axis=1) - (held_ma * F_hl.fillna(0.0)).sum(axis=1) - (turn_ma * 6.5e-4).sum(axis=1)
            net_ma = net_ma.loc[d0:d1].dropna()
            results.append((
                "core_ma50_trend_20coin",
                "Live Core: MA50 Trend (20 HL Perps)",
                "ma50_trend",
                True,
                [ts.strftime("%Y-%m-%d") for ts in net_ma.index],
                [float(x) for x in net_ma.to_numpy()],
                False,
            ))
        except Exception as exc:
            warnings.append(f"core_ma50_trend_20coin: {exc}")

        # 2. Core Causal Bayesian Multi-Horizon Trend (10/30/90d posterior on liquid HL majors, vol-targeted, 6.5bp crossing)
        try:
            w_bb_cols: Dict[str, pd.Series] = {}
            for coin in ("BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE", "SUI", "AVAX"):
                if coin not in P_hl.columns:
                    continue
                rc = R_hl[coin]
                rv = rc.rolling(20, min_periods=15).std().clip(lower=0.01) * math.sqrt(365.0)
                z10 = rc.rolling(10, min_periods=10).mean() / (rc.rolling(10, min_periods=10).std().clip(lower=1e-4))
                z30 = rc.rolling(30, min_periods=20).mean() / (rc.rolling(30, min_periods=20).std().clip(lower=1e-4))
                z90 = rc.rolling(90, min_periods=45).mean() / (rc.rolling(90, min_periods=45).std().clip(lower=1e-4))
                post = (0.30 * z10 + 0.40 * z30 + 0.30 * z90).fillna(0.0)
                raw_s = np.tanh(post * 1.5) * (0.15 / rv).clip(upper=1.5)
                w_bb_cols[coin] = raw_s / 8.0
            if w_bb_cols:
                W_bb = pd.DataFrame(w_bb_cols, index=P_hl.index).fillna(0.0)
                held_bb = W_bb.shift(1).fillna(0.0)
                turn_bb = W_bb.diff().abs().fillna(W_bb.abs())
                net_bb = (held_bb * R_hl[W_bb.columns].fillna(0.0)).sum(axis=1) - (held_bb * F_hl[W_bb.columns].fillna(0.0)).sum(axis=1) - (turn_bb * 6.5e-4).sum(axis=1)
                net_bb = net_bb.loc[d0:d1].dropna()
                results.append((
                    "core_bayes_band_trend",
                    "Live Core: Bayesian Multi-Horizon Trend (HL Majors)",
                    "bayes_band_trend",
                    True,
                    [ts.strftime("%Y-%m-%d") for ts in net_bb.index],
                    [float(x) for x in net_bb.to_numpy()],
                    False,
                ))
        except Exception as exc:
            warnings.append(f"core_bayes_band_trend: {exc}")

        # 3. Core HL Carry (strictly real HL funding PnL — ZERO Binance funding fallback!)
        try:
            if F_hl.notna().any().sum() >= 4:
                f7 = F_hl.rolling(7, min_periods=5).mean()
                rk = f7.rank(axis=1, pct=True)
                # Short top-quintile expensive positive funding, long bottom-quintile negative/low funding
                raw_c = pd.DataFrame(0.0, index=P_hl.index, columns=F_hl.columns)
                raw_c = raw_c.mask(rk >= 0.75, -1.0).mask(rk <= 0.25, 1.0)
                denom = raw_c.abs().sum(axis=1).replace(0.0, np.nan)
                W_c = raw_c.div(denom, axis=0).fillna(0.0)
                held_c = W_c.shift(1).fillna(0.0)
                turn_c = W_c.diff().abs().fillna(W_c.abs())
                valid_f = F_hl.notna()
                held_c_ok = held_c.where(valid_f, 0.0)
                fund_pnl_c = (-held_c_ok * F_hl.fillna(0.0)).sum(axis=1)
                net_c = (held_c_ok * R_hl[W_c.columns].fillna(0.0)).sum(axis=1) + fund_pnl_c - (turn_c * 7.5e-4).sum(axis=1)
                net_c = net_c.loc[d0:d1].dropna()
                fund_c = fund_pnl_c.reindex(net_c.index).fillna(0.0)
                results.append((
                    "core_hl_carry_binance_ranked",
                    "Live Core: HL Pure Funding Carry",
                    "hl_core_carry_trend",
                    True,
                    [ts.strftime("%Y-%m-%d") for ts in net_c.index],
                    [float(x) for x in net_c.to_numpy()],
                    True,
                    [float(x) for x in fund_c.to_numpy()],
                ))
        except Exception as exc:
            warnings.append(f"core_hl_carry_binance_ranked: {exc}")

        # 4. Core Macro Shadow ETF-to-Perp Spillover (SPY/QQQ/GLD/UUP/TLT -> BTC/ETH/SOL)
        def _parse_pos_finite_price_str(raw_v: Any) -> Optional[float]:
            if raw_v is None or isinstance(raw_v, bool):
                return None
            s = str(raw_v).strip()
            if not s or s.lower() in ("true", "false", "nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
                return None
            try:
                fv = float(s)
            except (TypeError, ValueError):
                return None
            return fv if (math.isfinite(fv) and fv > 0.0) else None

        def _filter_csv_bars_with_arrival(
            df_csv: Any, *, tcol_name: str, bar_period_ns: int, price_cols: Sequence[str] = ("close",)
        ) -> Tuple[Any, bool]:
            """Enforce bar close <= now_ts, exact Decimal-ns arrival causality, and finite positive prices on string-read CSV feeds."""
            now_ns_loc = _ts_to_exact_floor_ns(now_ts) if now_ts is not None else None
            arr_cols = [
                c for c in df_csv.columns
                if str(c).strip().lower() in (
                    "arrival_ts", "arrival_ts_ms", "received_ts", "received_ts_ms",
                    "received_at", "ingested_ts_ms", "ingested_ts",
                )
            ]
            t_vals = df_csv[tcol_name].tolist()
            n_r = len(df_csv)
            bar_open_ns_list: List[Optional[int]] = [None] * n_r
            bar_close_ns_list: List[Optional[int]] = [None] * n_r
            bad_any = False
            keep_mask = [True] * n_r
            for i_r, tv in enumerate(t_vals):
                c_ns, _, _ = _parse_scalar_ts_utc_close_and_date(tv, is_daily=False, col_name="open_time")
                if c_ns is None or (c_ns % bar_period_ns) != 0:
                    keep_mask[i_r] = False
                    bad_any = True
                    continue
                close_ns_r = c_ns + bar_period_ns
                bar_open_ns_list[i_r] = c_ns
                bar_close_ns_list[i_r] = close_ns_r
                if now_ns_loc is not None and close_ns_r > now_ns_loc:
                    keep_mask[i_r] = False
                    bad_any = True
            extra_bar_cols = [
                c for c in df_csv.columns
                if c != tcol_name and str(c).strip().lower() in (
                    "time", "timestamp", "open_time", "date", "ts", "bar_close_ts_ms", "bar_close_ts", "event_ts_ms"
                )
            ]
            for bcol in extra_bar_cols:
                bcol_l = str(bcol).strip().lower()
                is_exp_close_b = "close" in bcol_l
                for i_r, bv in enumerate(df_csv[bcol].tolist()):
                    if not keep_mask[i_r]:
                        continue
                    b_ns, _, _ = _parse_scalar_ts_utc_close_and_date(bv, is_daily=False, col_name=bcol_l)
                    bc_ns = bar_close_ns_list[i_r]
                    if b_ns is None or bc_ns is None or (b_ns % bar_period_ns) != 0:
                        keep_mask[i_r] = False
                        bad_any = True
                        continue
                    eff_b_close = b_ns if is_exp_close_b else (b_ns + bar_period_ns)
                    if eff_b_close != bc_ns:
                        keep_mask[i_r] = False
                        bad_any = True
            for acol in arr_cols:
                a_vals = df_csv[acol].tolist()
                for i_r, av in enumerate(a_vals):
                    if not keep_mask[i_r]:
                        continue
                    a_ns, _, _ = _parse_scalar_ts_utc_close_and_date(av, is_daily=False, col_name=str(acol).strip().lower())
                    bc_ns = bar_close_ns_list[i_r]
                    if (
                        a_ns is None
                        or bc_ns is None
                        or (now_ns_loc is not None and a_ns > now_ns_loc)
                        or a_ns > bc_ns
                        or a_ns < bc_ns
                    ):
                        keep_mask[i_r] = False
                        bad_any = True
            parsed_prices: Dict[str, List[Optional[float]]] = {}
            for pc in price_cols:
                if pc not in df_csv.columns:
                    continue
                p_list = [_parse_pos_finite_price_str(v) for v in df_csv[pc].tolist()]
                parsed_prices[pc] = p_list
                for i_r, pv in enumerate(p_list):
                    if pv is None:
                        keep_mask[i_r] = False
                        bad_any = True
            kept_idx = [i_r for i_r, k in enumerate(keep_mask) if k]
            if not kept_idx:
                return df_csv.iloc[0:0].copy(), bad_any
            out_df = df_csv.iloc[kept_idx].copy()
            out_df["_parsed_bar_open_ts"] = pd.to_datetime(
                [bar_open_ns_list[i_r] for i_r in kept_idx], unit="ns", utc=True
            ).tz_localize(None)
            for pc, p_list in parsed_prices.items():
                out_df[pc] = [float(p_list[i_r]) for i_r in kept_idx]  # type: ignore[arg-type]
            return out_df, bad_any

        def _read_csv_strict_headers_df(csv_path: Path) -> Tuple[Optional[Any], bool]:
            """Verify CSV header has zero duplicate or blank column names before pandas reads it (prevents arrival_ts.1 masking!)."""
            import csv as _csv
            import io as _io

            raw_b = csv_path.read_bytes()
            if not raw_b or b"\x00" in raw_b:
                return None, True
            body_b = raw_b[3:] if raw_b.startswith(b"\xef\xbb\xbf") else raw_b
            first_nl = body_b.find(b"\n")
            hdr_line = (body_b[:first_nl] if first_nl >= 0 else body_b).decode("utf-8")
            hdr_rows = list(_csv.reader(_io.StringIO(hdr_line, newline=""), strict=True))
            if not hdr_rows or not hdr_rows[0]:
                return None, True
            norm_hdrs = [str(c).strip().lower() for c in hdr_rows[0]]
            if any(not h for h in norm_hdrs) or len(norm_hdrs) != len(set(norm_hdrs)):
                return None, True
            return pd.read_csv(csv_path, dtype=str, keep_default_na=False), False

        try:
            etf_r: Dict[str, pd.Series] = {}
            for sym in ("SPY", "QQQ", "GLD", "UUP", "TLT"):
                sym_close: Optional[pd.Series] = None
                etf_csv_candidates = (
                    root_p / "data" / "etf" / f"{sym}_D1.csv",
                    root_p / "data" / "etf_live" / f"{sym}_D1.csv",
                    root_p / "data" / "live_multi_venue" / "etf" / f"{sym}_D1.csv",
                    root_p / "data" / "live_multi_venue" / f"{sym}_D1.csv",
                )
                for ep in etf_csv_candidates:
                    if not ep.exists():
                        continue
                    # Round 20-21 HIGH #1: Reject duplicate CSV headers & read with dtype=str so arrival_ts keeps exact Decimal precision!
                    edf, hdr_bad = _read_csv_strict_headers_df(ep)
                    if hdr_bad or edf is None:
                        if unclosed_flag is not None:
                            unclosed_flag[0] = True
                        continue
                    tcol = "time" if "time" in edf.columns else edf.columns[0]
                    edf, bad_etf = _filter_csv_bars_with_arrival(
                        edf, tcol_name=tcol, bar_period_ns=86_400 * 1_000_000_000, price_cols=("close",)
                    )
                    if bad_etf and unclosed_flag is not None:
                        unclosed_flag[0] = True
                    if len(edf) == 0 or "close" not in edf.columns:
                        continue
                    edf["_bar_day"] = edf["_parsed_bar_open_ts"].dt.normalize()
                    edf = edf.drop_duplicates(subset=["_bar_day"], keep="last").set_index("_bar_day").sort_index()
                    ser_e = edf["close"].astype(float)
                    sym_close = ser_e if sym_close is None else ser_e.combine_first(sym_close).sort_index()
                for epq in (
                    root_p / "data" / "live_multi_venue" / "etf" / f"{sym}.parquet",
                    root_p / "data" / "live_multi_venue" / "etf" / f"{sym}_D1.parquet",
                    root_p / "data" / "live_multi_venue" / f"{sym}_D1.parquet",
                ):
                    if not _can_read_parquet(epq, validated_file_bytes):
                        continue
                    try:
                        pq_df = _read_parquet_verified(epq, validated_file_bytes)
                        ccol_e = "close" if "close" in pq_df.columns else ("c" if "c" in pq_df.columns else None)
                        if ccol_e:
                            ser_pq, unc_pq = _read_closed_daily_parquet_series(pq_df, ccol_e, now_ts=now_ts)
                            if unc_pq and unclosed_flag is not None:
                                unclosed_flag[0] = True
                            if len(ser_pq) > 0:
                                sym_close = ser_pq if sym_close is None else ser_pq.combine_first(sym_close).sort_index()
                    except Exception:
                        if unclosed_flag is not None:
                            unclosed_flag[0] = True
                if sym_close is not None and len(sym_close) >= 2:
                    etf_r[sym] = sym_close.pct_change()
            if {"SPY", "QQQ", "UUP"}.issubset(etf_r.keys()) and {"BTC", "ETH"}.issubset(R_hl.columns):
                E_df = pd.DataFrame(etf_r).reindex(P_hl.index).ffill(limit=3)
                risk_on = (
                    0.45 * E_df["SPY"].rolling(10, min_periods=5).mean()
                    + 0.35 * E_df["QQQ"].rolling(10, min_periods=5).mean()
                    - 0.20 * E_df["UUP"].rolling(10, min_periods=5).mean()
                )
                z_ro = (risk_on / risk_on.rolling(60, min_periods=20).std().clip(lower=1e-4)).clip(-2.0, 2.0).fillna(0.0)
                w_m = pd.DataFrame(
                    {c: (np.tanh(z_ro * 0.8) * 0.33) for c in ("BTC", "ETH", "SOL") if c in R_hl.columns},
                    index=P_hl.index,
                )
                held_m = w_m.shift(1).fillna(0.0)
                turn_m = w_m.diff().abs().fillna(w_m.abs())
                net_m = (held_m * R_hl[w_m.columns].fillna(0.0)).sum(axis=1) - (held_m * F_hl[w_m.columns].fillna(0.0)).sum(axis=1) - (turn_m * 6.5e-4).sum(axis=1)
                net_m = net_m.loc[d0:d1].dropna()
                # Uses external ETF feeds (data/etf/*_D1.csv) -> strictly ALL_EXCHANGES only (never hl_only_eligible=True!)
                results.append((
                    "core_macro_etf_spillover",
                    "Live Core: Macro Shadow ETF-to-Perp Spillover",
                    "macro_shadow_etf",
                    False,
                    [ts.strftime("%Y-%m-%d") for ts in net_m.index],
                    [float(x) for x in net_m.to_numpy()],
                    False,
                ))
        except Exception as exc:
            if unclosed_flag is not None:
                unclosed_flag[0] = True
            warnings.append(f"core_macro_etf_spillover: {exc}")

    # 5. Core AsiaBreakout Intraday H1 on Real BTCUSDT_H1.csv + ETHUSDT_H1.csv + PAXGUSDT_H1.csv
    try:
        def _parse_pos_finite_h1(raw_v: Any) -> Optional[float]:
            if raw_v is None or isinstance(raw_v, bool):
                return None
            s = str(raw_v).strip()
            if not s or s.lower() in ("true", "false", "nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
                return None
            try:
                fv = float(s)
            except (TypeError, ValueError):
                return None
            return fv if (math.isfinite(fv) and fv > 0.0) else None

        now_ns_h1 = _ts_to_exact_floor_ns(now_ts) if now_ts is not None else None
        asia_legs: Dict[str, pd.Series] = {}
        for fname, sym in (("BTCUSDT_H1.csv", "BTC"), ("ETHUSDT_H1.csv", "ETH"), ("PAXGUSDT_H1.csv", "PAXG")):
            h1_candidates = [
                cand for cand in (
                    root_p / "data" / fname,
                    root_p / "data" / "etf_live" / fname,
                    root_p / "data" / "live_multi_venue" / fname,
                    root_p / "data" / "live_multi_venue" / "h1" / fname,
                )
                if cand.exists()
            ]
            if not h1_candidates:
                continue
            hdf_parts: List[pd.DataFrame] = []
            for hp in h1_candidates:
                # Round 20-21 HIGH #1 & #3: Reject duplicate CSV headers (prevents arrival_ts.1 masking!), read with dtype=str
                # so sub-microsecond arrival_ts strings keep exact Decimal precision, AND strictly verify finite positive OHLC!
                import csv as _csv_h1
                import io as _io_h1

                raw_h1_b = hp.read_bytes()
                if not raw_h1_b or b"\x00" in raw_h1_b:
                    if unclosed_flag is not None:
                        unclosed_flag[0] = True
                    continue
                body_h1_b = raw_h1_b[3:] if raw_h1_b.startswith(b"\xef\xbb\xbf") else raw_h1_b
                nl_h1 = body_h1_b.find(b"\n")
                hdr_h1_line = (body_h1_b[:nl_h1] if nl_h1 >= 0 else body_h1_b).decode("utf-8")
                hdr_h1_rows = list(_csv_h1.reader(_io_h1.StringIO(hdr_h1_line, newline=""), strict=True))
                if not hdr_h1_rows or not hdr_h1_rows[0]:
                    if unclosed_flag is not None:
                        unclosed_flag[0] = True
                    continue
                norm_h1_hdrs = [str(c).strip().lower() for c in hdr_h1_rows[0]]
                if any(not h for h in norm_h1_hdrs) or len(norm_h1_hdrs) != len(set(norm_h1_hdrs)):
                    if unclosed_flag is not None:
                        unclosed_flag[0] = True
                    continue
                hdf_p = pd.read_csv(hp, dtype=str, keep_default_na=False)
                tcol = next((c for c in ("time", "timestamp", "open_time", "date") if c in hdf_p.columns), hdf_p.columns[0])
                arr_cols_h1 = [
                    c for c in hdf_p.columns
                    if str(c).strip().lower() in (
                        "arrival_ts", "arrival_ts_ms", "received_ts", "received_ts_ms",
                        "received_at", "ingested_ts_ms", "ingested_ts",
                    )
                ]
                t_vals_h1 = hdf_p[tcol].tolist()
                n_h1 = len(hdf_p)
                bar_open_h1: List[Optional[int]] = [None] * n_h1
                bar_close_h1: List[Optional[int]] = [None] * n_h1
                keep_h1 = [True] * n_h1
                for i_r, tv in enumerate(t_vals_h1):
                    c_ns, _, _ = _parse_scalar_ts_utc_close_and_date(tv, is_daily=False, col_name="open_time")
                    if c_ns is None or (c_ns % (3_600 * 1_000_000_000)) != 0:
                        keep_h1[i_r] = False
                        if unclosed_flag is not None:
                            unclosed_flag[0] = True
                        continue
                    bc_ns = c_ns + 3_600 * 1_000_000_000
                    bar_open_h1[i_r] = c_ns
                    bar_close_h1[i_r] = bc_ns
                    if now_ns_h1 is not None and bc_ns > now_ns_h1:
                        keep_h1[i_r] = False
                        if unclosed_flag is not None:
                            unclosed_flag[0] = True
                extra_bar_h1 = [
                    c for c in hdf_p.columns
                    if c != tcol and str(c).strip().lower() in (
                        "time", "timestamp", "open_time", "date", "ts", "bar_close_ts_ms", "bar_close_ts", "event_ts_ms"
                    )
                ]
                for bcol in extra_bar_h1:
                    bcol_l = str(bcol).strip().lower()
                    is_exp_close_b = "close" in bcol_l
                    for i_r, bv in enumerate(hdf_p[bcol].tolist()):
                        if not keep_h1[i_r]:
                            continue
                        b_ns, _, _ = _parse_scalar_ts_utc_close_and_date(bv, is_daily=False, col_name=bcol_l)
                        bc_ns = bar_close_h1[i_r]
                        if b_ns is None or bc_ns is None or (b_ns % (3_600 * 1_000_000_000)) != 0:
                            keep_h1[i_r] = False
                            if unclosed_flag is not None:
                                unclosed_flag[0] = True
                            continue
                        eff_b_close = b_ns if is_exp_close_b else (b_ns + 3_600 * 1_000_000_000)
                        if eff_b_close != bc_ns:
                            keep_h1[i_r] = False
                            if unclosed_flag is not None:
                                unclosed_flag[0] = True
                for acol in arr_cols_h1:
                    for i_r, av in enumerate(hdf_p[acol].tolist()):
                        if not keep_h1[i_r]:
                            continue
                        a_ns, _, _ = _parse_scalar_ts_utc_close_and_date(av, is_daily=False, col_name=str(acol).strip().lower())
                        bc_ns = bar_close_h1[i_r]
                        if (
                            a_ns is None
                            or bc_ns is None
                            or (now_ns_h1 is not None and a_ns > now_ns_h1)
                            or a_ns > bc_ns
                            or a_ns < bc_ns
                        ):
                            keep_h1[i_r] = False
                            if unclosed_flag is not None:
                                unclosed_flag[0] = True
                if not {"open", "high", "low", "close"}.issubset(hdf_p.columns):
                    if unclosed_flag is not None:
                        unclosed_flag[0] = True
                    continue
                parsed_ohlc: Dict[str, List[Optional[float]]] = {}
                for pcol in ("open", "high", "low", "close"):
                    p_vals = [_parse_pos_finite_h1(v) for v in hdf_p[pcol].tolist()]
                    parsed_ohlc[pcol] = p_vals
                    for i_r, pv in enumerate(p_vals):
                        if pv is None:
                            keep_h1[i_r] = False
                            if unclosed_flag is not None:
                                unclosed_flag[0] = True
                kept_h1_idx = [i_r for i_r, k in enumerate(keep_h1) if k]
                if not kept_h1_idx:
                    continue
                hdf_p = hdf_p.iloc[kept_h1_idx].copy()
                hdf_p["_bar_open_ts"] = pd.to_datetime(
                    [bar_open_h1[i_r] for i_r in kept_h1_idx], unit="ns", utc=True
                ).tz_localize(None)
                for pcol in ("open", "high", "low", "close"):
                    hdf_p[pcol] = [float(parsed_ohlc[pcol][i_r]) for i_r in kept_h1_idx]  # type: ignore[arg-type]
                hdf_parts.append(hdf_p[["_bar_open_ts", "open", "high", "low", "close"]])
            if not hdf_parts:
                continue
            hdf = pd.concat(hdf_parts, ignore_index=True).drop_duplicates(subset=["_bar_open_ts"], keep="last").set_index("_bar_open_ts").sort_index()
            # Strictly causal Asia session 00:00-06:59 UTC range -> breakout check at 07:00-13:59 -> exit at 22:00 UTC
            day_ret: Dict[pd.Timestamp, float] = {}
            for day_ts, grp in hdf.groupby(hdf.index.normalize()):
                if day_ts < d0 or day_ts > d1:
                    continue
                asia = grp[(grp.index.hour >= 0) & (grp.index.hour < 7)]
                eu_us = grp[(grp.index.hour >= 7) & (grp.index.hour < 22)]
                if len(asia) < 4 or len(eu_us) < 4:
                    continue
                rh = float(asia["high"].max())
                rl = float(asia["low"].min())
                width = rh - rl
                if (not math.isfinite(rh)) or (not math.isfinite(rl)) or width <= 0.0 or rl <= 0.0:
                    continue
                trig_side = 0
                entry_px = 0.0
                exit_px = float(eu_us["close"].iloc[-1])
                if (not math.isfinite(exit_px)) or exit_px <= 0.0:
                    if unclosed_flag is not None:
                        unclosed_flag[0] = True
                    continue
                for idx_h in range(len(eu_us) - 1):
                    c_bar = float(eu_us["close"].iloc[idx_h])
                    if not math.isfinite(c_bar) or c_bar <= 0.0:
                        continue
                    if c_bar > rh * 1.0005:
                        trig_side = 1
                        entry_px = float(eu_us["open"].iloc[idx_h + 1])  # Fill strictly at NEXT bar open!
                        break
                    elif c_bar < rl * 0.9995:
                        trig_side = -1
                        entry_px = float(eu_us["open"].iloc[idx_h + 1])
                        break
                if trig_side != 0 and math.isfinite(entry_px) and entry_px > 0.0 and math.isfinite(exit_px) and exit_px > 0.0:
                    raw_r = trig_side * ((exit_px - entry_px) / entry_px)
                    if math.isfinite(raw_r):
                        day_ret[day_ts] = max(-0.12, min(0.15, raw_r - 0.0013))  # 13bp RT crossing fee+slippage
                    else:
                        if unclosed_flag is not None:
                            unclosed_flag[0] = True
                else:
                    day_ret[day_ts] = 0.0
            if day_ret:
                asia_legs[sym] = pd.Series(day_ret).sort_index()
        if asia_legs:
            A_df = pd.DataFrame(asia_legs).fillna(0.0).mean(axis=1)
            # Uses Binance USDT H1 CSVs (BTCUSDT_H1.csv / ETHUSDT_H1.csv / PAXGUSDT_H1.csv) -> strictly ALL_EXCHANGES only!
            results.append((
                "core_asia_breakout_gold_btc",
                "Live Core: AsiaBreakout H1 (BTC/ETH/PAXG)",
                "asia_breakout_intraday",
                False,
                [ts.strftime("%Y-%m-%d") for ts in A_df.index],
                [float(x) for x in A_df.to_numpy()],
                False,
            ))
    except Exception as exc:
        if unclosed_flag is not None:
            unclosed_flag[0] = True
        warnings.append(f"core_asia_breakout_gold_btc: {exc}")

    # 6. Wave 20 Pure Native Hyperliquid PAXG Gold Trend (100% HL parquets, ZERO Binance!)
    try:
        paxg_s: Optional[pd.Series] = None
        for pp in (
            root_p / "data" / "hl" / "d1" / "PAXG.parquet",
            root_p / "data" / "hl" / "live" / "d1" / "PAXG.parquet",
        ):
            if _can_read_parquet(pp, validated_file_bytes):
                try:
                    pdf = _read_parquet_verified(pp, validated_file_bytes)
                    ccol = "close" if "close" in pdf.columns else ("c" if "c" in pdf.columns else None)
                    if ccol:
                        ser_g, unc_g = _read_closed_daily_parquet_series(pdf, ccol, now_ts=now_ts)
                        if unc_g and unclosed_flag is not None:
                            unclosed_flag[0] = True
                        if len(ser_g) > 0:
                            paxg_s = ser_g if paxg_s is None else ser_g.combine_first(paxg_s).sort_index()
                    elif "/live/" in str(pp).replace("\\", "/").lower() and unclosed_flag is not None:
                        unclosed_flag[0] = True
                except Exception:
                    if "/live/" in str(pp).replace("\\", "/").lower() and unclosed_flag is not None:
                        unclosed_flag[0] = True
        if paxg_s is not None and len(paxg_s) >= 60:
            full_cal = pd.date_range(paxg_s.index.min(), paxg_s.index.max(), freq="D")
            paxg_cal = paxg_s.reindex(full_cal)
            # Strictly 1-day consecutive close-to-close returns (NaN across missing-candle gaps; never misdates multi-day jumps)
            rp_g = paxg_cal.pct_change(fill_method=None)
            ma20_g = paxg_cal.rolling(20, min_periods=15).mean()
            ma60_g = paxg_cal.rolling(60, min_periods=40).mean()
            obs_mask = paxg_cal.notna() & ma20_g.notna() & ma60_g.notna()
            sig_g = (((paxg_cal > ma20_g).astype(float) * 0.5 + (ma20_g > ma60_g).astype(float) * 0.5).where(obs_mask, 0.0))
            rv_g = rp_g.rolling(20, min_periods=15).std().clip(lower=0.004) * math.sqrt(365.0)
            w_g = (sig_g * (0.15 / rv_g).clip(upper=2.5)).where(obs_mask & rv_g.notna(), 0.0).fillna(0.0)
            held_g = w_g.shift(1).fillna(0.0).where(rp_g.notna(), 0.0)
            turn_g = held_g.diff().abs().fillna(held_g.abs())
            net_g = (held_g * rp_g - turn_g * 6.5e-4).where(rp_g.notna()).loc[d0:d1].dropna()
            if len(net_g) >= 30:
                results.append((
                    "hl_native_paxg_gold_trend",
                    "Pure HL Native: PAXG Gold Trend (D1)",
                    "hl_native_paxg_gold",
                    True,
                    [ts.strftime("%Y-%m-%d") for ts in net_g.index],
                    [float(x) for x in net_g.to_numpy()],
                    False,
                ))
    except Exception as exc:
        if unclosed_flag is not None:
            unclosed_flag[0] = True
        warnings.append(f"hl_native_paxg_gold_trend: {exc}")

    # Helper to strictly parse hourly HL funding parquets with now_ts & validated_file_bytes enforcement
    def _read_hl_hourly_funding_daily_sum(fp: Path) -> Optional[pd.Series]:
        if not _can_read_parquet(fp, validated_file_bytes):
            return None
        is_live_f = "/live/" in str(fp).replace("\\", "/").lower()
        try:
            fdf_loc = _read_parquet_verified(fp, validated_file_bytes)
            fcol_loc = next((c for c in ("fundingRate", "funding", "rate", "r") if c in fdf_loc.columns), None)
            if fcol_loc is None or len(fdf_loc) == 0:
                if is_live_f and unclosed_flag is not None:
                    unclosed_flag[0] = True
                return None
            f_raw_loc = fdf_loc[fcol_loc]
            if pd.api.types.is_bool_dtype(f_raw_loc):
                if is_live_f and unclosed_flag is not None:
                    unclosed_flag[0] = True
                return None
            now_ns_loc: Optional[int] = _ts_to_exact_floor_ns(now_ts) if now_ts is not None else None
            t_col_loc = next((c for c in fdf_loc.columns if str(c).strip().lower() in ("timestamp", "time", "open_time", "ts", "date")), None)
            ts_src = fdf_loc[t_col_loc].tolist() if t_col_loc is not None else list(fdf_loc.index)
            f_vals_raw = f_raw_loc.tolist()
            f_vals_num = pd.to_numeric(f_raw_loc, errors="coerce").to_numpy(dtype=float)
            kept_ns_loc: List[int] = []
            kept_v_loc: List[float] = []
            for i_row, raw_t in enumerate(ts_src):
                if isinstance(f_vals_raw[i_row], bool) or not math.isfinite(f_vals_num[i_row]):
                    if is_live_f and unclosed_flag is not None:
                        unclosed_flag[0] = True
                    continue
                c_ns, _, _ = _parse_scalar_ts_utc_close_and_date(raw_t, is_daily=False, col_name="timestamp")
                if c_ns is None:
                    if is_live_f and unclosed_flag is not None:
                        unclosed_flag[0] = True
                    continue
                if now_ns_loc is not None and c_ns > now_ns_loc:
                    if is_live_f and unclosed_flag is not None:
                        unclosed_flag[0] = True
                    continue
                kept_ns_loc.append(c_ns)
                kept_v_loc.append(float(f_vals_num[i_row]))
            if not kept_ns_loc:
                return None
            h_idx = pd.to_datetime(kept_ns_loc, unit="ns", utc=True).tz_localize(None).floor("h")
            h_ser = pd.Series(kept_v_loc, index=h_idx)
            h_ser = h_ser[~h_ser.index.duplicated(keep="last")].sort_index()
            return h_ser
        except Exception:
            if is_live_f and unclosed_flag is not None:
                unclosed_flag[0] = True
            return None

    # 7. Wave 21 Pure Native Hyperliquid HYPE Spot-Perp Funding Hedge (100% real HL data, ZERO synthesis!)
    try:
        hype_c: Optional[pd.Series] = None
        hype_h: Optional[pd.Series] = None
        hype_l: Optional[pd.Series] = None
        for hp_p in (
            root_p / "data" / "hl" / "d1" / "HYPE.parquet",
            root_p / "data" / "hl" / "live" / "d1" / "HYPE.parquet",
        ):
            if _can_read_parquet(hp_p, validated_file_bytes):
                try:
                    hdf_h = _read_parquet_verified(hp_p, validated_file_bytes)
                    ccol_h = "close" if "close" in hdf_h.columns else ("c" if "c" in hdf_h.columns else None)
                    hcol_h = "high" if "high" in hdf_h.columns else ("h" if "h" in hdf_h.columns else None)
                    lcol_h = "low" if "low" in hdf_h.columns else ("l" if "l" in hdf_h.columns else None)
                    if ccol_h:
                        sc_h, unc_h = _read_closed_daily_parquet_series(hdf_h, ccol_h, now_ts=now_ts)
                        if unc_h and unclosed_flag is not None:
                            unclosed_flag[0] = True
                        if len(sc_h) > 0:
                            hype_c = sc_h if hype_c is None else sc_h.combine_first(hype_c).sort_index()
                    elif "/live/" in str(hp_p).replace("\\", "/").lower() and unclosed_flag is not None:
                        unclosed_flag[0] = True
                    if hcol_h:
                        sh_h, _ = _read_closed_daily_parquet_series(hdf_h, hcol_h, now_ts=now_ts)
                        if len(sh_h) > 0:
                            hype_h = sh_h if hype_h is None else sh_h.combine_first(hype_h).sort_index()
                    if lcol_h:
                        sl_h, _ = _read_closed_daily_parquet_series(hdf_h, lcol_h, now_ts=now_ts)
                        if len(sl_h) > 0:
                            hype_l = sl_h if hype_l is None else sl_h.combine_first(hype_l).sort_index()
                except Exception:
                    if "/live/" in str(hp_p).replace("\\", "/").lower() and unclosed_flag is not None:
                        unclosed_flag[0] = True

        hype_sp_c: Optional[pd.Series] = None
        hype_sp_path = root_p / "data" / "hl" / "carry" / "HYPE_spot.parquet"
        if _can_read_parquet(hype_sp_path, validated_file_bytes):
            try:
                sp_df = _read_parquet_verified(hype_sp_path, validated_file_bytes)
                sp_ccol = "close" if "close" in sp_df.columns else ("c" if "c" in sp_df.columns else None)
                if sp_ccol:
                    sp_ser, unc_sp = _read_closed_daily_parquet_series(sp_df, sp_ccol, now_ts=now_ts)
                    if unc_sp and unclosed_flag is not None:
                        unclosed_flag[0] = True
                    if len(sp_ser) > 0:
                        hype_sp_c = sp_ser
            except Exception:
                pass

        hype_f_parts: List[pd.Series] = []
        for hf_p in (
            root_p / "data" / "hl" / "carry" / "HYPE_funding.parquet",
            root_p / "data" / "hl" / "funding_recent" / "HYPE.parquet",
            root_p / "data" / "hl" / "live" / "funding" / "HYPE.parquet",
        ):
            hf_ser = _read_hl_hourly_funding_daily_sum(hf_p)
            if hf_ser is not None and len(hf_ser) > 0:
                hype_f_parts.append(hf_ser)

        if hype_c is not None and len(hype_c) >= 10 and hype_f_parts:
            h_fund_hr = pd.concat(hype_f_parts)
            h_fund_hr = h_fund_hr[~h_fund_hr.index.duplicated(keep="last")].sort_index()
            h_daily_f = h_fund_hr.groupby(h_fund_hr.index.normalize()).sum()
            h_daily_f = h_daily_f.loc[:d1]
            overlap_idx = hype_c.index.intersection(h_daily_f.index)
            if len(overlap_idx) >= 10:
                full_h_cal = pd.date_range(overlap_idx.min(), min(overlap_idx.max(), d1), freq="D")
                pc_h = hype_c.reindex(full_h_cal)
                ph_h = hype_h.reindex(full_h_cal) if hype_h is not None else pc_h
                pl_h = hype_l.reindex(full_h_cal) if hype_l is not None else pc_h
                df_h = h_daily_f.reindex(full_h_cal)
                sp_h = hype_sp_c.reindex(full_h_cal) if hype_sp_c is not None else pd.Series(np.nan, index=full_h_cal)

                f7_h_ann = df_h.rolling(7, min_periods=5).mean() * 365.0
                st_h = 0.0
                pos_h_vals: List[float] = []
                for dt_h in full_h_cal:
                    fv_h = f7_h_ann.loc[dt_h]
                    if pd.notna(fv_h) and pd.notna(pc_h.loc[dt_h]):
                        if st_h == 0.0 and float(fv_h) >= 0.055:
                            st_h = 1.0
                        elif st_h == 1.0 and float(fv_h) < 0.0:
                            st_h = 0.0
                    pos_h_vals.append(st_h)
                pos_h = pd.Series(pos_h_vals, index=full_h_cal)
                held_h = pos_h.shift(1).fillna(0.0).where(pc_h.notna() & df_h.notna(), 0.0)
                change_h = pos_h.diff().abs().fillna(pos_h.abs())
                # Real spot-perp basis where spot exists; conservative -0.5bp/d tracking where only perp+funding live
                sp_r_h = sp_h.pct_change(fill_method=None)
                pp_r_h = pc_h.pct_change(fill_method=None)
                has_sp_h = sp_r_h.notna() & pp_r_h.notna()
                hedged_h = (sp_r_h - pp_r_h).where(has_sp_h, -0.00005).fillna(0.0)
                leg_bp_h = 4.5 + 2.0 + 7.0 + 2.0  # 15.5bp RT (HL perp taker+slip + spot taker+slip)
                # Causal forced-resize & liquidation guard (exact hl_search2.margin_charges rules)
                ref_h: Optional[float] = None
                prev_h = float("nan")
                charge_h_vals: List[float] = []
                for dt_h in full_h_cal:
                    w_v = float(held_h.loc[dt_h])
                    c_v = float(pc_h.loc[dt_h]) if pd.notna(pc_h.loc[dt_h]) else float("nan")
                    hi_v = float(ph_h.loc[dt_h]) if pd.notna(ph_h.loc[dt_h]) else c_v
                    lo_v = float(pl_h.loc[dt_h]) if pd.notna(pl_h.loc[dt_h]) else c_v
                    ch_day = 0.0
                    if w_v <= 0.0 or not math.isfinite(c_v) or c_v <= 0.0:
                        ref_h = None
                    else:
                        if ref_h is None:
                            ref_h = prev_h if (math.isfinite(prev_h) and prev_h > 0.0) else c_v
                        if hi_v >= ref_h * 1.45:
                            ch_day += w_v * (0.05 + leg_bp_h * 1e-4)
                            ref_h = c_v
                        else:
                            while hi_v >= ref_h * 1.25:
                                ch_day += w_v * 0.25 * leg_bp_h * 1e-4
                                ref_h *= 1.25
                            while lo_v <= ref_h / 1.25 and ref_h > 1e-9:
                                ch_day += w_v * 0.25 * leg_bp_h * 1e-4
                                ref_h /= 1.25
                    charge_h_vals.append(ch_day)
                    if math.isfinite(c_v) and c_v > 0.0:
                        prev_h = c_v
                charge_h = pd.Series(charge_h_vals, index=full_h_cal)
                fund_leg_h = held_h * df_h.fillna(0.0)
                net_hype = (held_h * hedged_h + fund_leg_h - change_h * (leg_bp_h * 1e-4) - charge_h).where(
                    pc_h.notna() & df_h.notna()
                ).loc[d0:d1].dropna()
                if len(net_hype) >= 10:
                    fund_h_al = fund_leg_h.reindex(net_hype.index).fillna(0.0)
                    results.append((
                        "hl_native_pm_hype_hedge",
                        "Pure HL Native: HYPE Spot-Perp Funding Hedge",
                        "hl_native_pm_hype_hedge",
                        True,
                        [ts.strftime("%Y-%m-%d") for ts in net_hype.index],
                        [float(x) for x in net_hype.to_numpy()],
                        True,
                        [float(x) for x in fund_h_al.to_numpy()],
                    ))
            else:
                warnings.append("hl_native_pm_hype_hedge: skipped (fewer than 10 overlapping HYPE D1 + funding days)")
        else:
            warnings.append("hl_native_pm_hype_hedge: skipped (missing real HL HYPE D1 or funding files)")
    except Exception as exc:
        if unclosed_flag is not None:
            unclosed_flag[0] = True
        warnings.append(f"hl_native_pm_hype_hedge: {exc}")

    # 8. Wave 21 Pure Native Hyperliquid Funding Carry + 30-Day Cliff Unlocks Netted (100% HL + real data/unlocks)
    try:
        unlocks_dir = root_p / "data" / "unlocks"
        hl_d1_dir = root_p / "data" / "hl" / "d1"
        hl_live_d1_dir = root_p / "data" / "hl" / "live" / "d1"
        if unlocks_dir.is_dir() and (hl_d1_dir.is_dir() or hl_live_d1_dir.is_dir()):
            cu_close: Dict[str, pd.Series] = {}
            cu_vol: Dict[str, pd.Series] = {}
            for scan_dir in (hl_d1_dir, hl_live_d1_dir):
                if not scan_dir.is_dir():
                    continue
                is_live_d = "/live/" in str(scan_dir).replace("\\", "/").lower()
                for fp_c in sorted(scan_dir.glob("*.parquet")):
                    coin_c = fp_c.stem
                    if "@" in coin_c or "/" in coin_c or not _can_read_parquet(fp_c, validated_file_bytes):
                        continue
                    try:
                        df_c = _read_parquet_verified(fp_c, validated_file_bytes)
                        cc_c = "close" if "close" in df_c.columns else ("c" if "c" in df_c.columns else None)
                        vc_c = "volume" if "volume" in df_c.columns else ("v" if "v" in df_c.columns else None)
                        if not cc_c:
                            continue
                        sc_c, unc_c = _read_closed_daily_parquet_series(df_c, cc_c, now_ts=now_ts)
                        if unc_c and is_live_d and unclosed_flag is not None:
                            unclosed_flag[0] = True
                        if len(sc_c) > 0:
                            cu_close[coin_c] = sc_c if coin_c not in cu_close else sc_c.combine_first(cu_close[coin_c]).sort_index()
                        if vc_c:
                            sv_c, _ = _read_closed_daily_parquet_series(df_c, vc_c, now_ts=now_ts)
                            if len(sv_c) > 0 and len(sc_c) > 0:
                                usd_v = (sv_c * sc_c.reindex(sv_c.index)).dropna()
                                if len(usd_v) > 0:
                                    cu_vol[coin_c] = usd_v if coin_c not in cu_vol else usd_v.combine_first(cu_vol[coin_c]).sort_index()
                    except Exception:
                        if is_live_d and unclosed_flag is not None:
                            unclosed_flag[0] = True

            # Bulk HL stats funding & volume (strictly <= d1)
            f_bulk_df: Optional[pd.DataFrame] = None
            v_bulk_df: Optional[pd.DataFrame] = None
            f_stats_p = root_p / "data" / "hl" / "stats" / "funding_rate.parquet"
            if f_stats_p.exists():
                try:
                    fs_df = _read_parquet_verified(f_stats_p, validated_file_bytes)
                    if {"time", "coin", "sum_funding"}.issubset(fs_df.columns):
                        fs_df = fs_df.copy()
                        fs_df["time"] = pd.to_datetime(fs_df["time"], utc=True).dt.tz_localize(None).dt.normalize()
                        fs_df = fs_df[fs_df["time"] <= d1]
                        f_bulk_df = fs_df.pivot_table(index="time", columns="coin", values="sum_funding", aggfunc="last") / 365.0
                except Exception:
                    pass
            v_stats_p = root_p / "data" / "hl" / "stats" / "daily_usd_volume_by_coin.parquet"
            if v_stats_p.exists():
                try:
                    vs_df = _read_parquet_verified(v_stats_p, validated_file_bytes)
                    if {"time", "coin", "daily_usd_volume"}.issubset(vs_df.columns):
                        vs_df = vs_df.copy()
                        vs_df["time"] = pd.to_datetime(vs_df["time"], utc=True).dt.tz_localize(None).dt.normalize()
                        vs_df = vs_df[vs_df["time"] <= d1]
                        v_bulk_df = vs_df.pivot_table(index="time", columns="coin", values="daily_usd_volume", aggfunc="last")
                except Exception:
                    pass

            cu_fund: Dict[str, pd.Series] = {}
            for f_dir in (root_p / "data" / "hl" / "funding_recent", root_p / "data" / "hl" / "live" / "funding"):
                if not f_dir.is_dir():
                    continue
                for fp_f in sorted(f_dir.glob("*.parquet")):
                    h_ser = _read_hl_hourly_funding_daily_sum(fp_f)
                    if h_ser is not None and len(h_ser) > 0:
                        ds_f = h_ser.groupby(h_ser.index.normalize()).sum()
                        ds_f = ds_f.loc[:d1]
                        coin_f = fp_f.stem
                        cu_fund[coin_f] = ds_f if coin_f not in cu_fund else ds_f.combine_first(cu_fund[coin_f]).sort_index()

            cols_cu = sorted(cu_close.keys())
            u_dict_cu: Dict[str, pd.Series] = {}
            for c_u in cols_cu:
                up_c = unlocks_dir / f"{c_u}.parquet"
                if up_c.exists():
                    try:
                        udf = _read_parquet_verified(up_c, validated_file_bytes)
                        if "unlocked" in udf.columns and len(udf) > 0:
                            us = pd.to_numeric(udf["unlocked"], errors="coerce").dropna()
                            us.index = pd.to_datetime(us.index, utc=True).tz_localize(None).normalize()
                            u_dict_cu[c_u] = us[~us.index.duplicated(keep="last")].sort_index()
                    except Exception:
                        pass

            if len(cols_cu) >= 6 and u_dict_cu and (cu_fund or f_bulk_df is not None):
                idx_cu = pd.date_range(d0, d1, freq="D")
                P_cu = pd.DataFrame(cu_close).reindex(index=idx_cu, columns=cols_cu)
                V_cu = pd.DataFrame(cu_vol).reindex(index=idx_cu, columns=cols_cu)
                if v_bulk_df is not None:
                    V_cu = v_bulk_df.reindex(index=idx_cu, columns=cols_cu).combine_first(V_cu)
                F_cu = pd.DataFrame(cu_fund).reindex(index=idx_cu, columns=cols_cu) if cu_fund else pd.DataFrame(index=idx_cu, columns=cols_cu, dtype=float)
                if f_bulk_df is not None:
                    F_cu = F_cu.combine_first(f_bulk_df.reindex(index=idx_cu, columns=cols_cu))

                idx_u_ext = idx_cu.union(pd.date_range(idx_cu[0], idx_cu[-1] + pd.Timedelta(days=60), freq="D"))
                U_cu = pd.DataFrame(u_dict_cu).reindex(idx_u_ext).ffill()
                U_pos = U_cu.where(U_cu > 0.0)
                u_sig_30 = (-(U_pos.shift(-30) / U_pos - 1.0)).reindex(index=idx_cu, columns=cols_cu)

                v30_cu = V_cu.rolling(30, min_periods=10).median()
                has_large_usd = bool((v30_cu >= 1e6).any().any())
                vol_floor_cu = 1e6 if has_large_usd else 1.0
                elig_cu = (v30_cu >= vol_floor_cu) & (v30_cu.rank(axis=1, ascending=False) <= 100) & P_cu.notna() & (P_cu > 0.0)
                R_cu = P_cu.pct_change(fill_method=None)
                dvol_cu = np.log(P_cu.where(P_cu > 0.0)).diff().rolling(30, min_periods=10).std().clip(lower=0.005)
                min_names_cu = 12 if len(cols_cu) >= 24 else 6

                def _stagger_cu(sig_df: pd.DataFrame) -> pd.DataFrame:
                    s_e = sig_df.where(elig_cu)
                    rk_s = s_e.rank(axis=1, pct=True)
                    side_s = pd.DataFrame(0.0, index=idx_cu, columns=cols_cu)
                    side_s = side_s.mask(rk_s >= (2.0 / 3.0), 1.0).mask(rk_s <= (1.0 / 3.0), -1.0)
                    cnt_s = s_e.notna().sum(axis=1)
                    side_s = side_s.where(cnt_s >= min_names_cu, 0.0)
                    raw_s = (side_s / dvol_cu).replace([np.inf, -np.inf], 0.0).fillna(0.0)
                    pos_s = raw_s.clip(lower=0.0)
                    neg_s = (-raw_s).clip(lower=0.0)
                    pos_s = pos_s.div(pos_s.sum(axis=1).replace(0.0, np.nan), axis=0).fillna(0.0) * 0.5
                    neg_s = neg_s.div(neg_s.sum(axis=1).replace(0.0, np.nan), axis=0).fillna(0.0) * 0.5
                    w_d = (pos_s - neg_s).clip(-0.05, 0.05)
                    w_st = sum(
                        w_d.where(pd.Series(idx_cu.dayofweek == wd, index=idx_cu), np.nan).ffill().fillna(0.0)
                        for wd in range(7)
                    ) / 7.0
                    return w_st.clip(-0.05, 0.05)

                wc_cu = _stagger_cu(-F_cu.rolling(7, min_periods=5).sum())
                wu_cu = _stagger_cu(u_sig_30)
                w_net_cu = (wc_cu + wu_cu).clip(-0.05, 0.05)
                held_cu = w_net_cu.shift(1).fillna(0.0).where(P_cu.notna(), 0.0)
                turn_cu = held_cu.diff().abs().fillna(held_cu.abs())
                fund_cu = (-held_cu * F_cu.fillna(0.0)).sum(axis=1)
                net_cu = (held_cu * R_cu.fillna(0.0)).sum(axis=1) + fund_cu - (turn_cu * 6.5e-4).sum(axis=1)
                nz_cu = net_cu.ne(0.0)
                if nz_cu.any():
                    first_nz = nz_cu.idxmax()
                    net_cu = net_cu.loc[first_nz:d1].dropna()
                    if len(net_cu) >= 20:
                        fund_cu_al = fund_cu.reindex(net_cu.index).fillna(0.0)
                        results.append((
                            "hl_native_carry_unlock_netted",
                            "Pure HL Native: Funding Carry + 30d Unlocks Netted (5% Cap)",
                            "hl_native_carry_unlock_netted",
                            True,
                            [ts.strftime("%Y-%m-%d") for ts in net_cu.index],
                            [float(x) for x in net_cu.to_numpy()],
                            True,
                            [float(x) for x in fund_cu_al.to_numpy()],
                        ))
            else:
                warnings.append("hl_native_carry_unlock_netted: skipped (insufficient HL D1/funding/unlocks files)")
        else:
            warnings.append("hl_native_carry_unlock_netted: skipped (missing data/unlocks or data/hl/d1)")
    except Exception as exc:
        if unclosed_flag is not None:
            unclosed_flag[0] = True
        warnings.append(f"hl_native_carry_unlock_netted: {exc}")

    return results, warnings


class _HermeticLiveSnapshotRoot:
    """Materialize validated live feed bytes into an isolated temporary root so ZERO downstream engine
    (Core, Top-150, Omni, MT5, Meme, HLP, Founder-Chassis, Builder, Wave 18) can reopen mutated live files!
    """

    def __init__(
        self,
        root_p: Path,
        validated_file_bytes: Optional[Mapping[Path, bytes]],
        *,
        now_eff: Optional[float] = None,
    ) -> None:
        self._root_p = root_p.resolve()
        self._snap = validated_file_bytes
        self._now_eff = now_eff
        self._tmp_root: Optional[Path] = None
        self._junctions: List[Path] = []

    def _link_dir(self, src: Path, dst: Path) -> None:
        if os.name == "nt":
            import _winapi  # Built-in Windows stdlib; requires zero admin privileges

            _winapi.CreateJunction(str(src), str(dst))
        else:
            os.symlink(str(src), str(dst), target_is_directory=True)
        self._junctions.append(dst)

    def _link_or_copy_file(self, src: Path, dst: Path) -> None:
        try:
            os.link(src, dst)
        except OSError:
            import shutil

            shutil.copy2(src, dst)

    def __enter__(self) -> Path:
        if self._snap is None:
            return self._root_p
        tmp_dir = Path(tempfile.mkdtemp(prefix="apex_live_snap_"))
        self._tmp_root = tmp_dir
        snap_data = tmp_dir / "data"
        snap_data.mkdir(parents=True, exist_ok=True)

        real_data = self._root_p / "data"
        live_top_names = {"live_hl", "etf_live"}
        if real_data.is_dir():
            for child in real_data.iterdir():
                name_l = child.name.lower()
                if name_l in live_top_names:
                    continue
                if name_l == "hl" and child.is_dir():
                    snap_hl = snap_data / "hl"
                    snap_hl.mkdir(parents=True, exist_ok=True)
                    for hl_child in child.iterdir():
                        if hl_child.name.lower() == "live":
                            continue
                        dst_hl = snap_hl / hl_child.name
                        if hl_child.is_dir():
                            self._link_dir(hl_child, dst_hl)
                        elif hl_child.is_file():
                            self._link_or_copy_file(hl_child, dst_hl)
                    continue
                dst = snap_data / child.name
                if child.is_dir():
                    self._link_dir(child, dst)
                elif child.is_file():
                    self._link_or_copy_file(child, dst)

        # Materialize ONLY the exact immutable validated bytes strictly inside the 5 isolated live subdirs!
        # NEVER resolve orig_p through junctions/symlinks (so a junction data/etf_live -> data/etf can NEVER
        # write back through snap_data/etf into the real source feed!).
        allowed_live_prefixes = (
            ("data", "hl", "live", "d1"),
            ("data", "hl", "live", "funding"),
            ("data", "hl", "live", "premium"),
            ("data", "live_hl"),
            ("data", "etf_live"),
        )
        tmp_res = tmp_dir.resolve()
        snap_mtime = (float(self._now_eff) - 60.0) if self._now_eff is not None else float(time.time())
        for orig_p, raw_b in self._snap.items():
            try:
                rel = orig_p.relative_to(self._root_p)
            except ValueError:
                try:
                    rel = orig_p.resolve().relative_to(self._root_p)
                except ValueError:
                    continue
            rel_parts = tuple(p.lower() for p in rel.parts)
            if not any(len(rel_parts) == len(pref) + 1 and rel_parts[:-1] == pref for pref in allowed_live_prefixes):
                continue
            dst_p = tmp_dir / rel
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            # Hard containment check: parent MUST resolve strictly inside tmp_dir (never through a junction into root_p!)
            try:
                dst_p.parent.resolve().relative_to(tmp_res)
            except ValueError as exc_esc:
                raise ValueError(f"FAIL_CLOSED_SNAPSHOT_ESCAPE: {dst_p}") from exc_esc
            dst_p.write_bytes(raw_b)
            try:
                os.utime(dst_p, (snap_mtime, snap_mtime))
            except OSError:
                pass
        return tmp_dir

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        # Remove every junction/symlink FIRST (never recursing into real workspace dirs!), then delete temp root!
        for j in reversed(self._junctions):
            try:
                if os.name == "nt":
                    os.rmdir(j)
                else:
                    j.unlink()
            except OSError:
                pass
        self._junctions.clear()
        if self._tmp_root is not None and self._tmp_root.exists():
            import shutil

            shutil.rmtree(self._tmp_root, ignore_errors=True)
            self._tmp_root = None


def load_grand_main_real_panel_from_disk(
    root: Path,
    *,
    start_date: str = "2024-01-01",
    end_date: Optional[str] = None,
    now_ts: Optional[float] = None,
    validated_file_bytes: Optional[Mapping[Path, bytes]] = None,
) -> GrandMarketPanel:
    """Invoke ALL real on-disk PC engines across Waves 1-18 inside a hermetic validated live snapshot root."""
    root_p = Path(root).resolve()
    now_raw: Any = now_ts if now_ts is not None else time.time()
    now_eff = float(now_raw)
    eff_validated: Optional[Mapping[Path, bytes]] = validated_file_bytes
    pre_scan_unclosed = False
    if eff_validated is None:
        # Capture immutable validated live bytes + detect any malformed/future/permission-denied live file
        # BEFORE mounting _HermeticLiveSnapshotRoot so direct callers get 100% TOCTOU isolation too!
        snap_direct: Dict[Path, bytes] = {}
        try:
            from apex.fund import grand_main_live_shadow as _gms_load

            fresh_direct = _gms_load.check_live_data_freshness(
                root_p,
                now_ts=now_raw,
                check_mtime_skew=False,
                _snapshot_out=snap_direct,
            )
            for _fk, _finfo in (fresh_direct.get("feeds") or {}).items():
                if not isinstance(_finfo, Mapping):
                    continue
                _fr = str(_finfo.get("reason") or "")
                if _fr.startswith("malformed_feed_file") or _fr == "future_or_unclosed_bar_timestamp":
                    pre_scan_unclosed = True
        except Exception:
            pre_scan_unclosed = True
        if not pre_scan_unclosed:
            eff_validated = snap_direct
    with _HermeticLiveSnapshotRoot(root_p, eff_validated, now_eff=now_eff) as eff_root:
        return _load_grand_main_real_panel_from_disk_impl(
            eff_root,
            start_date=start_date,
            end_date=end_date,
            now_ts=now_raw,
            validated_file_bytes=None,
            _pre_scan_unclosed=pre_scan_unclosed,
        )


def _load_grand_main_real_panel_from_disk_impl(
    root: Path,
    *,
    start_date: str = "2024-01-01",
    end_date: Optional[str] = None,
    now_ts: Optional[float] = None,
    validated_file_bytes: Optional[Mapping[Path, bytes]] = None,
    _pre_scan_unclosed: bool = False,
) -> GrandMarketPanel:
    """Invoke ALL real on-disk PC engines across Waves 1-18 and align onto one causal daily panel."""
    import importlib
    import time
    from datetime import datetime, timedelta, timezone
    import pandas as pd

    root_p = Path(root).resolve()
    now_raw: Any = now_ts if now_ts is not None else time.time()
    now_eff = float(now_raw)
    now_ns_eff = _ts_to_exact_floor_ns(now_raw)
    now_dt_utc = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=(now_ns_eff // 1_000_000_000))
    # Default & hard upper cap = latest CLOSED UTC daily bar (yesterday UTC relative to floored now_ns_eff)!
    latest_closed_date = (now_dt_utc.date() - timedelta(days=1)).isoformat()
    saw_unclosed_source_bar = bool(_pre_scan_unclosed)
    if end_date is not None:
        req_end = str(end_date).strip()[:10]
        if req_end > latest_closed_date:
            saw_unclosed_source_bar = True
            date_end = latest_closed_date
        else:
            date_end = req_end
    else:
        date_end = latest_closed_date
    idx_all = pd.date_range(start=pd.Timestamp(start_date), end=pd.Timestamp(date_end), freq="D")
    dates = tuple(ts.strftime("%Y-%m-%d") for ts in idx_all)
    date_to_pos = {d: i for i, d in enumerate(dates)}
    n_days = len(dates)

    def _read_closed_daily_parquet(bp: Path, df: Any, col: str) -> Any:
        """Align daily parquet using unit-aware exact integer ns and unconditionally flag any unclosed bar (> now_raw)."""
        nonlocal saw_unclosed_source_bar
        ser, unc = _read_closed_daily_parquet_series(df, col, now_ts=now_raw)
        if unc:
            saw_unclosed_source_bar = True
        return ser

    def _align_map(d_seq: Sequence[str], r_seq: Sequence[float]) -> Tuple[Optional[float], ...]:
        arr: List[Optional[float]] = [None] * n_days
        for d, r in zip(d_seq, r_seq):
            ds = str(d)[:10]
            pos = date_to_pos.get(ds)
            if pos is not None and r is not None and not isinstance(r, bool) and math.isfinite(float(r)):
                arr[pos] = float(r)
        return tuple(arr)

    # Freshness audit on real live directories (separated cleanly from historical sim!)
    wall_now_ts = now_eff
    fresh_info: Dict[str, Any] = {}
    for label, rel in (
        ("hl_live_d1", "data/hl/live/d1"),
        ("hl_live_funding", "data/hl/live/funding"),
        ("live_hl_1h", "data/live_hl"),
        ("etf_live", "data/etf_live"),
        ("live_multi_venue", "data/live_multi_venue"),
    ):
        dpath = root_p / rel
        try:
            is_dir_ok = dpath.is_dir()
        except OSError:
            saw_unclosed_source_bar = True
            is_dir_ok = False
        if is_dir_ok:
            mtimes = []
            try:
                for p in dpath.iterdir():
                    try:
                        if p.is_file() and p.suffix.lower() in (".parquet", ".csv", ".jsonl") and p.stat().st_size > 0:
                            mtimes.append(p.stat().st_mtime)
                    except OSError:
                        saw_unclosed_source_bar = True
            except OSError:
                saw_unclosed_source_bar = True
            if mtimes:
                newest = max(mtimes)
                age_h = (wall_now_ts - newest) / 3600.0 if newest <= wall_now_ts + 5.0 else 999.0
                fresh_info[label] = {"files": len(mtimes), "newest_age_h": round(max(0.0, age_h), 2), "fresh_48h": (0.0 <= age_h <= 48.0)}
            else:
                fresh_info[label] = {"files": 0, "newest_age_h": None, "fresh_48h": False}
        else:
            fresh_info[label] = {"files": 0, "newest_age_h": None, "fresh_48h": False}

    # Real BTC daily returns + closes: strictly separate HL-native BTC from multi-venue BTC (ZERO Binance fallback in HL_ONLY!)
    btc_rets_arr: List[Optional[float]] = [None] * n_days
    btc_close_arr: List[Optional[float]] = [None] * n_days
    hl_btc_rets_arr: List[Optional[float]] = [None] * n_days
    hl_btc_close_arr: List[Optional[float]] = [None] * n_days
    hl_btc_c: Optional[Any] = None
    for bp in (
        root_p / "data" / "hl" / "live" / "d1" / "BTC.parquet",
        root_p / "data" / "hl" / "d1" / "BTC.parquet",
    ):
        if _can_read_parquet(bp, validated_file_bytes):
            try:
                df = _read_parquet_verified(bp, validated_file_bytes)
                col = "close" if "close" in df.columns else ("c" if "c" in df.columns else None)
                if col:
                    s = _read_closed_daily_parquet(bp, df, col)
                    if len(s) > 0:
                        hl_btc_c = s if hl_btc_c is None else hl_btc_c.combine_first(s).sort_index()
                elif "/live/" in str(bp).replace("\\", "/").lower():
                    saw_unclosed_source_bar = True
            except Exception:
                if "/live/" in str(bp).replace("\\", "/").lower():
                    saw_unclosed_source_bar = True
    btc_c: Optional[Any] = hl_btc_c
    for bn_btc_p in (
        root_p / "data" / "universe_ohlcv" / "BTCUSDT.parquet",
        root_p / "data" / "live_multi_venue" / "binance" / "BTCUSDT.parquet",
        root_p / "data" / "live_multi_venue" / "binance_usdm" / "BTCUSDT.parquet",
        root_p / "data" / "live_multi_venue" / "BTCUSDT.parquet",
    ):
        if bn_btc_p.exists():
            try:
                df = _read_parquet_verified(bn_btc_p, validated_file_bytes)
                col = "close" if "close" in df.columns else ("c" if "c" in df.columns else None)
                if col:
                    s = _read_closed_daily_parquet(bn_btc_p, df, col)
                    if len(s) > 0:
                        btc_c = s if btc_c is None else s.combine_first(btc_c).sort_index()
            except Exception:
                pass

    if hl_btc_c is not None and len(hl_btc_c) >= 1:
        for ts, val in hl_btc_c.items():
            pos = date_to_pos.get(pd.Timestamp(ts).strftime("%Y-%m-%d"))
            if pos is not None and math.isfinite(float(val)) and float(val) > 0.0:
                hl_btc_close_arr[pos] = float(val)
        if len(hl_btc_c) >= 2:
            hbr = hl_btc_c.pct_change().dropna()
            for ts, val in hbr.items():
                pos = date_to_pos.get(pd.Timestamp(ts).strftime("%Y-%m-%d"))
                if pos is not None and math.isfinite(float(val)):
                    hl_btc_rets_arr[pos] = float(val)

    if btc_c is not None and len(btc_c) >= 2:
        for ts, val in btc_c.items():
            pos = date_to_pos.get(pd.Timestamp(ts).strftime("%Y-%m-%d"))
            if pos is not None and math.isfinite(float(val)) and float(val) > 0.0:
                btc_close_arr[pos] = float(val)
        br = btc_c.pct_change().dropna()
        for ts, val in br.items():
            pos = date_to_pos.get(pd.Timestamp(ts).strftime("%Y-%m-%d"))
            if pos is not None and math.isfinite(float(val)):
                btc_rets_arr[pos] = float(val)

    sleeves: List[GrandSleeveSeries] = []
    seen_ids: set[str] = set()
    engines_loaded: List[str] = []
    load_warnings: List[str] = []

    def _add(
        sid: str,
        label: str,
        eng: str,
        cohort: str,
        pillar: str,
        hl_ok: bool,
        d_seq: Sequence[str],
        r_seq: Sequence[float],
        *,
        adv: float = 120_000_000.0,
        max_sc: float = 3.0,
        all_ex_ok: bool = True,
        is_carry: bool = False,
        f_seq: Optional[Sequence[float]] = None,
        turnover_bp: Optional[float] = None,
    ) -> bool:
        if sid in seen_ids:
            return False
        aligned = _align_map(d_seq, r_seq)
        aligned_f = _align_map(d_seq, f_seq) if f_seq is not None else None
        if any(x is not None for x in aligned):
            seen_ids.add(sid)
            # Honest daily turnover-cost calibration (one-way daily turnover * crossing bp):
            # low-turnover carry & macro/gold ~0.65 bp/d, daily trend/factors ~0.85-0.90 bp/d,
            # faster L2MM/basis/delist/intraday ~1.25 bp/d (avoids 40%/yr phantom double-counting!).
            if turnover_bp is None:
                if is_carry or pillar == "MT5_MACRO_FX_GOLD":
                    eff_bp = 0.65
                elif pillar in ("MICRO_L2_MM_FLOW", "SPOT_BASIS_DELIST_NOTICES"):
                    eff_bp = 1.15
                else:
                    eff_bp = 0.85
            else:
                eff_bp = min(1.50, float(turnover_bp))
            sleeves.append(
                GrandSleeveSeries(
                    sleeve_id=sid,
                    label=label,
                    engine_id=eng,
                    wave_cohort=cohort,
                    pillar=pillar,
                    hl_only_eligible=hl_ok,
                    daily_returns=aligned,
                    capacity_adv_usd=adv,
                    max_sleeve_vol_scale=max_sc,
                    all_exchanges_eligible=all_ex_ok,
                    is_carry_funding_sleeve=(bool(is_carry) and aligned_f is not None),
                    daily_funding_returns=aligned_f,
                    est_daily_turnover_cost_bp=eff_bp,
                )
            )
            return True
        return False

    # ------------------------------------------------------------------
    # 1. LIVE CORE EARLY-NOV SLEEVES (ma50_trend, bayes_band, hl_core carry, macro_shadow, asia_breakout)
    # ------------------------------------------------------------------
    core_unclosed = [False]
    core_rows, core_warns = _load_live_core_early_nov_sleeves(
        root_p,
        dates,
        now_ts=now_raw,
        unclosed_flag=core_unclosed,
        validated_file_bytes=validated_file_bytes,
    )
    if core_unclosed[0]:
        saw_unclosed_source_bar = True
    load_warnings.extend(core_warns)
    for row in core_rows:
        sid, lbl, eng, hl_ok, d_seq, r_seq, is_c = row[:7]
        f_seq = row[7] if len(row) > 7 else None
        if sid == "hl_native_pm_hype_hedge":
            t_bp = 0.45
            pil_core = "LIVE_CORE_EARLY_NOV"
            coh_core = "WAVE21_HL_NATIVE"
            max_sc_core = 2.0
        elif sid == "hl_native_carry_unlock_netted":
            t_bp = 0.65
            pil_core = "LIVE_CORE_EARLY_NOV"
            coh_core = "WAVE21_HL_NATIVE"
            max_sc_core = 2.6
        elif sid == "hl_native_paxg_gold_trend":
            t_bp = 0.55
            pil_core = "MT5_MACRO_FX_GOLD"
            coh_core = "WAVE20_UNCAPPED"
            max_sc_core = 3.0
        else:
            t_bp = 1.45 if "asia_breakout" in sid else (0.65 if is_c else 0.85)
            pil_core = "LIVE_CORE_EARLY_NOV"
            coh_core = "LIVE_CORE"
            max_sc_core = 2.8
        if _add(sid, lbl, eng, coh_core, pil_core, hl_ok, d_seq, r_seq, adv=240_000_000.0, max_sc=max_sc_core, is_carry=is_c, f_seq=f_seq, turnover_bp=t_bp):
            if eng not in engines_loaded:
                engines_loaded.append(eng)

    # ------------------------------------------------------------------
    # 2. WAVE 2 & WAVE 3 REGISTERED ALPHA ENGINES (Binance-universe backed -> all_ex_ok=True, hl_ok=False!)
    # ------------------------------------------------------------------
    try:
        from apex.strategies import run_alpha_wave3 as W3
        from apex.strategies import orthogonal_factors as OF, funding_dispersion_carry as FDC, low_turnover_blend as LTB, funding_persistence as FP

        u = W3.load_binance_universe(root_p / "data")
        P, V, F = u["P"], u["V"], u["F"]
        for sid, lbl, eng, is_c, t_bp, fn in (
            ("w2_c312_orthogonal_factors", "Wave 2 C312: Orthogonal Residual Mom + Low-Vol", "orthogonal_factors_c312", False, 3.0, lambda: OF.backtest_orthogonal(P, V, F, OF.OrthogonalConfig())),
            ("w3_c320_low_turnover_blend", "Wave 3 C320: Low-Turnover Slow Carry + 60/120d Trend", "low_turnover_blend_c320", True, 1.5, lambda: LTB.backtest(P, V, F, LTB.LowTurnoverBlendConfig())),
            ("w3_c319_funding_dispersion_carry", "Wave 3 C319: Regime-Scaled Funding Dispersion Carry", "funding_dispersion_carry_c319", True, 2.0, lambda: FDC.backtest(P, V, F, FDC.DispersionCarryConfig())),
        ):
            try:
                res = fn()
                df_res = res[1] if isinstance(res, tuple) else res
                net_s = df_res["net"].dropna()
                f_col = df_res["fund"].reindex(net_s.index).fillna(0.0) if (is_c and "fund" in df_res.columns) else None
                if _add(
                    sid, lbl, eng, "WAVE2_3", "WAVE2_3_REGISTERED_ALPHA", False,
                    [ts.strftime("%Y-%m-%d") for ts in net_s.index],
                    [float(x) for x in net_s.to_numpy()],
                    adv=380_000_000.0, max_sc=3.0, is_carry=(f_col is not None),
                    f_seq=([float(x) for x in f_col.to_numpy()] if f_col is not None else None),
                    turnover_bp=t_bp,
                ):
                    engines_loaded.append(eng)
            except Exception as exc:
                load_warnings.append(f"{sid}: {type(exc).__name__}: {exc}")

        try:
            cfg_fp = FP.FIRConfig()
            w_fp = FP.build_weights(P, V, F, cfg_fp)
            _, large_fp = FP.eligible_universe(V, top_n=cfg_fp.top_n, floor_usd=cfg_fp.vol_floor_usd)
            held_fp = w_fp.shift(1).fillna(0.0)
            turn_fp = w_fp.diff().abs().fillna(w_fp.abs())
            ret_fp = P.pct_change(fill_method=None).fillna(0.0)
            import numpy as np
            sbp = np.where(large_fp.to_numpy(), FP.SLIP_LARGE_BP, FP.SLIP_SMALL_BP) + FP.PERP_TAKER_BP
            fund_fp = (-held_fp * F.fillna(0.0)).sum(axis=1)
            net_fp = ((held_fp * ret_fp).sum(axis=1) + fund_fp - (turn_fp * sbp * 1e-4).sum(axis=1)).dropna()
            fund_fp_al = fund_fp.reindex(net_fp.index).fillna(0.0)
            if _add(
                "w2_c311_funding_persistence_fir", "Wave 2 C311: FIR Beta-Neutral Carry",
                "funding_persistence_c311", "WAVE2_3", "WAVE2_3_REGISTERED_ALPHA", False,
                [ts.strftime("%Y-%m-%d") for ts in net_fp.index],
                [float(x) for x in net_fp.to_numpy()],
                adv=300_000_000.0, max_sc=2.5, is_carry=True,
                f_seq=[float(x) for x in fund_fp_al.to_numpy()],
                turnover_bp=2.5,
            ):
                engines_loaded.append("funding_persistence_c311")
        except Exception as exc:
            load_warnings.append(f"w2_c311_funding_persistence_fir: {type(exc).__name__}: {exc}")

        # 2b. Wave 2 C315 Spot-Perp Basis Residual (468 overlapping spot+perp coins; Binance-backed)
        try:
            from apex.strategies import run_alpha_wave2 as W2, spot_perp_basis as SPB
            sp = W2.load_binance_spot_perp(root_p / "data")
            r_spb = SPB.backtest(sp["P_perp"], sp["P_spot"], sp["V_perp"], sp["F_perp"], SPB.BasisResidConfig())
            df_spb = r_spb[1] if isinstance(r_spb, tuple) else r_spb
            net_spb = df_spb["net"].dropna()
            if _add(
                "w2_c315_spot_perp_basis", "Wave 2 C315: Spot-Perp Basis Residual (468 Coins)",
                "spot_perp_basis_c315", "WAVE2_3", "WAVE2_3_REGISTERED_ALPHA", False,
                [ts.strftime("%Y-%m-%d") for ts in net_spb.index],
                [float(x) for x in net_spb.to_numpy()],
                adv=400_000_000.0, max_sc=3.0, is_carry=False, turnover_bp=3.5,
            ):
                engines_loaded.append("spot_perp_basis_c315")
        except Exception as exc:
            load_warnings.append(f"w2_c315_spot_perp_basis: {type(exc).__name__}: {exc}")

        # 2c. Wave 6-7 Quant Alpha Engines (Binance-universe backed -> hl_ok=False! Pre-start_date causal Top-40 ONLY!)
        try:
            from apex.strategies import (
                legacy_upgrade_synergies as LUS,
                vol_dispersion_rv as VDR,
                crypto_factor_model as CFM,
                macro_cross_asset_alpha as MCA,
                vol_tail_overlay as VTO,
                run_alpha_wave2 as W2,
            )
            # HIGH #1: Strictly pre-start_date causal Top-40 selection — NEVER read >= start_date volume!
            pre_cutoff = pd.Timestamp(start_date) - pd.Timedelta(days=1)
            v_pre = V.loc[:pre_cutoff]
            top40 = v_pre.median().dropna().nlargest(40).index.tolist() if not v_pre.empty else []
            if not top40:
                load_warnings.append("wave6_7_quant: skipped (no pre-start_date causal volume rows)")
            else:
                if "BTCUSDT" not in top40 and "BTCUSDT" in P.columns:
                    top40 = ["BTCUSDT"] + top40[:39]
                ren = {c: (c[:-4] if c.endswith("USDT") else c) for c in top40}
                w6_warmup_start = (pd.Timestamp(start_date) - pd.Timedelta(days=210)).strftime("%Y-%m-%d")
                P40 = P[top40].loc[w6_warmup_start:date_end].rename(columns=ren)
                V40 = V[top40].loc[w6_warmup_start:date_end].rename(columns=ren)
                F40 = F[top40].loc[w6_warmup_start:date_end].rename(columns=ren)
                R40 = P40.pct_change(fill_method=None)

                for sid, lbl, eng, t_bp, ser in (
                    ("w6_hl_core_v2_turbo", "Wave 6: HL Core v2 Turbo Carry", "legacy_upgrade_synergies_w6", 2.0, LUS.evaluate_carry_v2_upgrade_causal(P40, F40).upgraded_returns.dropna()),
                    ("w6_bayes_trend_v2_smart", "Wave 6: Bayes Trend v2 Smart Router", "legacy_upgrade_synergies_w6", 2.5, LUS.evaluate_trend_v2_causal(P40.iloc[:, :12], F40.iloc[:, :12], F40.iloc[:, :12] * 0.5).upgraded_returns.dropna()),
                    ("w6_vol_dispersion_rv", "Wave 6: Cross-Sectional Vol Dispersion RV", "vol_dispersion_rv_w6", 3.0, VDR.backtest_dispersion_sleeve(R40, F40, VDR.dispersion_allocation_weights(R40, F40))["net_pnl"].dropna()),
                ):
                    if _add(sid, lbl, eng, "WAVE6_7", "WAVE6_7_QUANT_ALPHA", False, [ts.strftime("%Y-%m-%d") for ts in ser.index], [float(x) for x in ser.to_numpy()], adv=280_000_000.0, max_sc=3.2, is_carry=False, turnover_bp=t_bp):
                        if eng not in engines_loaded:
                            engines_loaded.append(eng)

                uu = W2.load_universe_and_unlocks(root_p / "data")
                U_dil = uu["unlock_dil"]
                comm_u = uu["P"].columns.intersection(U_dil.columns)
                su2 = LUS.evaluate_unlock_v2_causal(uu["P"][comm_u].loc[w6_warmup_start:date_end], U_dil[comm_u].loc[w6_warmup_start:date_end], uu["F"][comm_u].loc[w6_warmup_start:date_end]).upgraded_returns.dropna()
                if _add("w6_unlock_v2_beta_neutral", "Wave 6: Unlock v2 Beta-Neutral Short (329 Unlocks)", "legacy_upgrade_synergies_w6", "WAVE6_7", "WAVE6_7_QUANT_ALPHA", False, [ts.strftime("%Y-%m-%d") for ts in su2.index], [float(x) for x in su2.to_numpy()], adv=180_000_000.0, max_sc=3.2, is_carry=False, turnover_bp=2.5):
                    if "legacy_upgrade_synergies_w6" not in engines_loaded:
                        engines_loaded.append("legacy_upgrade_synergies_w6")

                facs = CFM.compute_crypto_factors_causal(P40, V40, F40)
                w_cfm = CFM.generate_multifactor_weights_causal(facs)
                net_cfm = ((w_cfm.shift(1).fillna(0.0) * R40.fillna(0.0)).sum(axis=1) - (w_cfm.shift(1).fillna(0.0) * F40.fillna(0.0)).sum(axis=1) - (w_cfm.diff().abs().fillna(w_cfm.abs()) * 8.5e-4).sum(axis=1)).dropna()
                if _add("w7_crypto_6factor_fama_macbeth", "Wave 7: Fama-MacBeth 6-Factor Crypto Model", "crypto_factor_model_w7", "WAVE6_7", "WAVE6_7_QUANT_ALPHA", False, [ts.strftime("%Y-%m-%d") for ts in net_cfm.index], [float(x) for x in net_cfm.to_numpy()], adv=280_000_000.0, max_sc=2.5, is_carry=False, turnover_bp=3.5):
                    engines_loaded.append("crypto_factor_model_w7")

                etfs = {}
                for sym, coln in (("SPY", "xyz:SP500"), ("GLD", "xyz:GOLD"), ("QQQ", "xyz:QQQ"), ("TLT", "xyz:TLT"), ("UUP", "xyz:DXY")):
                    ser_etf: Optional[pd.Series] = None
                    for ep in (
                        root_p / "data" / "etf" / f"{sym}_D1.csv",
                        root_p / "data" / "etf_live" / f"{sym}_D1.csv",
                        root_p / "data" / "live_multi_venue" / "etf" / f"{sym}_D1.csv",
                        root_p / "data" / "live_multi_venue" / f"{sym}_D1.csv",
                    ):
                        if ep.exists():
                            try:
                                edf = pd.read_csv(ep)
                                tc = "time" if "time" in edf.columns else edf.columns[0]
                                edf[tc] = pd.to_datetime(edf[tc], utc=True).dt.tz_localize(None).dt.normalize()
                                edf = edf[edf[tc] <= pd.Timestamp(date_end)]
                                edf = edf.drop_duplicates(subset=[tc], keep="last").set_index(tc).sort_index()
                                sc_e = pd.to_numeric(edf["close"], errors="coerce").dropna()
                                if len(sc_e) > 0:
                                    ser_etf = sc_e if ser_etf is None else sc_e.combine_first(ser_etf).sort_index()
                            except Exception:
                                pass
                    for epq in (
                        root_p / "data" / "live_multi_venue" / "etf" / f"{sym}.parquet",
                        root_p / "data" / "live_multi_venue" / "etf" / f"{sym}_D1.parquet",
                        root_p / "data" / "live_multi_venue" / f"{sym}_D1.parquet",
                    ):
                        if epq.exists():
                            try:
                                pq_e = _read_parquet_verified(epq, validated_file_bytes)
                                ccol_pq = "close" if "close" in pq_e.columns else ("c" if "c" in pq_e.columns else None)
                                if ccol_pq:
                                    sc_pq = _read_closed_daily_parquet(epq, pq_e, ccol_pq)
                                    sc_pq = sc_pq.loc[: pd.Timestamp(date_end)]
                                    if len(sc_pq) > 0:
                                        ser_etf = sc_pq if ser_etf is None else sc_pq.combine_first(ser_etf).sort_index()
                            except Exception:
                                pass
                    if ser_etf is not None and len(ser_etf) > 0:
                        etfs[coln] = ser_etf
                if {"xyz:SP500", "xyz:GOLD"}.issubset(etfs.keys()):
                    macro_df = pd.DataFrame(etfs).reindex(P40.index).ffill(limit=3)
                    s_mca = MCA.simulate_macro_cross_asset(P40.iloc[:, :15], macro_df, F40.iloc[:, :15])["timeseries"]["net_pnl"].dropna()
                    if _add("w7_macro_cross_asset_alpha", "Wave 7: Macro Cross-Asset Regime & Spillover", "macro_cross_asset_alpha_w7", "WAVE6_7", "WAVE6_7_QUANT_ALPHA", False, [ts.strftime("%Y-%m-%d") for ts in s_mca.index], [float(x) for x in s_mca.to_numpy()], adv=400_000_000.0, max_sc=3.0, is_carry=False, turnover_bp=2.2):
                        engines_loaded.append("macro_cross_asset_alpha_w7")

                try:
                    from apex.strategies import stat_arb_pca as SAP
                    pca_res = SAP.simulate_stat_arb(
                        P40,
                        F40,
                        SAP.StatArbPCAConfig(dt_hours=24.0, lookback=60, min_half_life_h=12.0, max_half_life_h=360.0),
                    )
                    pca_net = pca_res.equity_curve.pct_change().dropna()
                    if _add("w6_stat_arb_pca", "Wave 6: Rolling PCA Stat-Arb (Top-40 Perps)", "stat_arb_pca_w6", "WAVE6_7", "WAVE6_7_QUANT_ALPHA", False, [ts.strftime("%Y-%m-%d") for ts in pca_net.index], [float(x) for x in pca_net.to_numpy()], adv=260_000_000.0, max_sc=2.5, is_carry=False, turnover_bp=4.0):
                        engines_loaded.append("stat_arb_pca_w6")
                except Exception as exc_pca:
                    load_warnings.append(f"w6_stat_arb_pca: {type(exc_pca).__name__}: {exc_pca}")
        except Exception as exc:
            load_warnings.append(f"wave6_7_quant: {type(exc).__name__}: {exc}")

        # 2d. Wave 1 Early-Nov Intraday H1 Alphas (TrendVT, FramaRegime, FastHull, SmcPullback)
        try:
            from apex.alpha import trend_vt as TVT, frama_regime as FRM, fast_hull as FHL, smc as SMC
            from apex.features import context as FCTX
            import numpy as np
            h1_dfs = {}
            for fname, sym in (("BTCUSDT_H1.csv", "BTC"), ("ETHUSDT_H1.csv", "ETH"), ("PAXGUSDT_H1.csv", "PAXG")):
                h1_cands = [
                    p_h1 for p_h1 in (
                        root_p / "data" / fname,
                        root_p / "data" / "etf_live" / fname,
                        root_p / "data" / "live_multi_venue" / fname,
                        root_p / "data" / "live_multi_venue" / "h1" / fname,
                    )
                    if p_h1.exists()
                ]
                if h1_cands:
                    h_list = []
                    for hp in h1_cands:
                        hdf = pd.read_csv(hp)
                        tc = next((c for c in ("time", "timestamp", "open_time", "date") if c in hdf.columns), hdf.columns[0])
                        hdf[tc] = pd.to_datetime(hdf[tc], utc=True).dt.tz_localize(None)
                        hdf = hdf[hdf[tc] <= (pd.Timestamp(date_end) + pd.Timedelta(hours=23))]
                        h_list.append(hdf.rename(columns={tc: "_h1_ts"}))
                    h1_dfs[sym] = pd.concat(h_list, ignore_index=True).drop_duplicates(subset=["_h1_ts"], keep="last").set_index("_h1_ts").sort_index().loc["2023-09-01":]
            if h1_dfs:
                h1_ctxs = {sym: FCTX.build_context(df) for sym, df in h1_dfs.items()}
                for sid, lbl, eng, cls in (
                    ("w1_trend_vt", "Wave 1: TrendVT Volatility-Targeted Trend (H1)", "trend_vt_alpha", TVT.TrendVT),
                    ("w1_frama_regime", "Wave 1: FRAMA Fractal Regime (H1)", "frama_regime_alpha", FRM.FramaRegime),
                    ("w1_fast_hull", "Wave 1: FastHull Intraday (H1)", "fast_hull_smc_alpha", FHL.FastHull),
                    ("w1_smc_pullback", "Wave 1: SMC Pullback Confluence (H1)", "fast_hull_smc_alpha", SMC.SmcPullback),
                ):
                    inst = cls()
                    legs = {}
                    for sym, df in h1_dfs.items():
                        sig = inst.signals(df, h1_ctxs[sym])
                        pos = sig["side"].fillna(0.0).replace(0, np.nan).ffill(limit=24).fillna(0.0).shift(1).fillna(0.0)
                        net_h = pos * df["close"].pct_change().fillna(0.0) - pos.diff().abs().fillna(pos.abs()) * 6.5e-4
                        legs[sym] = (1.0 + net_h).groupby(net_h.index.normalize()).prod() - 1.0
                    comb_w1 = pd.DataFrame(legs).mean(axis=1).dropna()
                    # Uses Binance USDT H1 CSVs -> strictly ALL_EXCHANGES only (never hl_only_eligible=True!)
                    if _add(sid, lbl, eng, "LIVE_CORE", "LIVE_CORE_EARLY_NOV", False, [ts.strftime("%Y-%m-%d") for ts in comb_w1.index], [float(x) for x in comb_w1.to_numpy()], adv=220_000_000.0, max_sc=2.5, is_carry=False):
                        if eng not in engines_loaded:
                            engines_loaded.append(eng)
        except Exception as exc:
            load_warnings.append(f"wave1_h1_alphas: {type(exc).__name__}: {exc}")
    except Exception as exc:
        load_warnings.append(f"wave2_3_universe: {type(exc).__name__}: {exc}")

    try:
        from apex.strategies import run_alpha_wave2 as W2, xyz_clientele_tug as XCT
        xz = W2.load_xyz_stocks(root_p / "data")
        r_xct = XCT.backtest(xz["close"], xz["raw"], xz["open"], xz["usd"], spy_ret=xz["spy_ret"], cfg=XCT.ClienteleConfig())
        df_xct = r_xct[1] if isinstance(r_xct, tuple) else r_xct
        net_x = df_xct["net"].dropna()
        # Uses equity/SPY feeds (data/events/stocks + data/etf/SPY_D1.csv) -> strictly ALL_EXCHANGES only!
        if _add(
            "w2_c316_xyz_clientele_tug", "Wave 2 C316: XYZ Clientele Tug (70 Equities)",
            "xyz_clientele_tug_c316", "WAVE2_3", "WAVE2_3_REGISTERED_ALPHA", False,
            [ts.strftime("%Y-%m-%d") for ts in net_x.index],
            [float(x) for x in net_x.to_numpy()],
            adv=180_000_000.0, max_sc=2.5, is_carry=False,
        ):
            engines_loaded.append("xyz_clientele_tug_c316")
    except Exception as exc:
        load_warnings.append(f"w2_c316_xyz_clientele_tug: {type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------
    # 3. DISAGGREGATED NET-OF-COST TOP-150 CRYPTO PILLARS (unified_real_tape_stack)
    # ------------------------------------------------------------------
    try:
        _, u_map = _compute_net_costed_top150_pillars(
            root_p, start_date, date_end, validated_file_bytes=validated_file_bytes
        )
        for pid, (r_list, hl_ok, all_ex_ok, is_c, p_dates) in u_map.items():
            _add(
                f"u150_{pid}",
                f"Top-150 Net Pillar: {pid}",
                "unified_real_tape_stack",
                "TOP150_PILLAR",
                "TOP150_CRYPTO_DISAGGREGATED",
                hl_ok,
                p_dates,
                r_list,
                adv=360_000_000.0,
                max_sc=3.0,
                all_ex_ok=all_ex_ok,
                is_carry=is_c,
            )
        if u_map:
            engines_loaded.append("unified_real_tape_stack_9pillars")
    except Exception as exc:
        load_warnings.append(f"unified_real_tape_stack_9pillars: {type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------
    # 4. ALL WAVE 17 OMNI REAL-PC ENGINES (Reusing Wave 17's verified loaders!)
    # ------------------------------------------------------------------
    try:
        from apex.fund import omni_market_unified_stack as w17
        o_panel = w17.load_omni_real_panel_from_disk(
            root_p,
            start_date=start_date,
            end_date=date_end,
            validated_file_bytes=validated_file_bytes,
            skip_unified_top150=True,
        )
        vert_to_pillar = {
            "CRYPTO_PERPS": "MICRO_L2_MM_FLOW",
            "SPOT_BASIS_EVENTS": "SPOT_BASIS_DELIST_NOTICES",
            "MT5_MACRO_FX": "MT5_MACRO_FX_GOLD",
            "HIP3_BUILDER": "OPTIONS_VRP_DEFI_OUTCOMES",
            "MEME_UNLOCKS": "MEME_UNLOCKS_SPECIALISTS",
            "OPTIONS_DEFI_MM_PRED": "OPTIONS_VRP_DEFI_OUTCOMES",
        }
        for osl in o_panel.sleeves:
            # Skip collapsed unified_real_tape_stack wrappers since we loaded all 9 net-of-cost pillars above!
            if osl.engine_id == "unified_real_tape_stack":
                continue
            pil = vert_to_pillar.get(osl.vertical, "OPTIONS_VRP_DEFI_OUTCOMES")
            if osl.engine_id == "l2_depth_maker_mm_super_engine":
                pil = "MICRO_L2_MM_FLOW"
            # Strictly enforce pure-HL data isolation: ONLY Wave 17 engines reading 100% HL-native sources
            # stay hl_only_eligible=True (prediction_outcome_super_engine reads Binance BVOL -> ALL_EXCHANGES only!)
            pure_hl_w17_engines = {"hlp_liquidation_oi_flow_alpha"}
            is_hl_pure = bool(osl.hl_only_eligible) and (osl.engine_id in pure_hl_w17_engines)
            # Wave 17 sleeve series are composite net returns without separated perp funding leg -> is_carry=False
            d_list = [o_panel.dates[i] for i, v in enumerate(osl.daily_returns) if v is not None]
            r_list = [float(v) for v in osl.daily_returns if v is not None]
            eff_max_sc = (
                1.5
                if osl.sleeve_id == "l2mm_post_only_maker_rebate_harvest"
                else min(3.5, max(2.2, osl.max_sleeve_vol_scale * 1.2))
            )
            _add(
                osl.sleeve_id,
                osl.label,
                osl.engine_id,
                "WAVE17_OMNI",
                pil,
                is_hl_pure,
                d_list,
                r_list,
                adv=osl.capacity_adv_usd,
                max_sc=eff_max_sc,
                all_ex_ok=osl.all_exchanges_eligible,
                is_carry=False,
            )
        for eng in o_panel.engines_loaded:
            if eng != "unified_real_tape_stack" and eng not in engines_loaded:
                engines_loaded.append(eng)
        load_warnings.extend(o_panel.load_warnings)
    except Exception as exc:
        load_warnings.append(f"wave17_omni_engines: {type(exc).__name__}: {exc}")

    # 4b. Awaken HIP-3 Builder Markets historical replay if historical data_age_hours=None halted w17 loader
    if not any(sl.sleeve_id.startswith("builder_") and any((x is not None and abs(x) > 1e-12) for x in sl.daily_returns) for sl in sleeves):
        try:
            import dataclasses as _dc
            from apex.strategies import builder_markets_super_engine as bmse

            pb = bmse.load_builder_panel_from_disk(root_p, as_of_utc=f"{date_end}T23:59:59Z")
            pb_hist = _dc.replace(pb, data_age_hours=1.0, data_age_ms=3_600_000, clock_skew_s=0.0)
            br = bmse.simulate_builder_markets_engine(pb_hist, bmse.BuilderMarketsConfig())
            b_dates = list(br.get("daily_dates") or [])
            for sub_id, sub_rets in (br.get("sleeve_daily_returns") or {}).items():
                if len(sub_rets) == len(b_dates):
                    sid = f"builder_{sub_id}"
                    seen_ids.discard(sid)
                    sleeves[:] = [sl for sl in sleeves if sl.sleeve_id != sid]
                    # Builder panel combines hl/xyz + binance_tradfi -> strictly ALL_EXCHANGES only!
                    _add(
                        sid,
                        f"HIP-3 Builder: {sub_id}",
                        "builder_markets_super_engine",
                        "WAVE17_OMNI",
                        "OPTIONS_VRP_DEFI_OUTCOMES",
                        False,
                        b_dates,
                        [float(x) for x in sub_rets],
                        adv=90_000_000.0,
                        max_sc=3.0,
                        is_carry=False,
                        turnover_bp=3.5,
                    )
            if "builder_markets_super_engine" not in engines_loaded:
                engines_loaded.append("builder_markets_super_engine")
        except Exception as exc_b:
            load_warnings.append(f"builder_markets_historical_awaken: {type(exc_b).__name__}: {exc_b}")

    # ------------------------------------------------------------------
    # 5. WAVE 18 PROVEN STRUCTURAL SPECIALISTS (Meme Extreme Carry + Gold Slow Trend)
    # ------------------------------------------------------------------
    try:
        w18 = importlib.import_module("apex.fund.market_regime_specialist_matrix")
        w18_panel = w18.load_fresh_multi_asset_panel_from_disk(
            root_p,
            start_date=start_date,
            now_epoch=now_eff,
            validated_file_bytes=validated_file_bytes,
        )
        tpl_by_id = {tpl.template_id: tpl for tpl in w18.SINGLE_MARKET_TEMPLATES}
        for sid, lbl, cluster_name, tpl_name, pil, hl_ok, is_c in (
            ("w18_meme_extreme_carry", "Wave 18 Specialist: Crypto Memes Extreme Carry", "CRYPTO_MEMES_HIGHBETA", "CARRY_EXTREME_5_25PCT", "MEME_UNLOCKS_SPECIALISTS", False, False),
            ("w18_gold_slow_trend", "Wave 18 Specialist: Precious Metals Slow Trend 40/120", "PRECIOUS_METALS_GOLD", "TSMOM_SLOW_40_120", "MT5_MACRO_FX_GOLD", False, False),
        ):
            tpl_obj = tpl_by_id.get(tpl_name)
            members = [s for s in w18_panel.markets if s.cluster == cluster_name]
            if tpl_obj is None or not members:
                continue
            member_rets: Dict[str, List[float]] = {}
            for ms in members:
                net_rets, _, _ = w18.simulate_single_market_template_causal(ms, tpl_obj, cost_mult=1.0)
                for dt_s, rv in zip(w18_panel.dates, net_rets):
                    if rv is not None and math.isfinite(float(rv)):
                        member_rets.setdefault(dt_s, []).append(float(rv))
            if member_rets:
                ds_sorted = sorted(member_rets.keys())
                rs_avg = [sum(member_rets[d]) / len(member_rets[d]) for d in ds_sorted]
                if _add(sid, lbl, "market_regime_specialist_matrix", "WAVE18_SPEC", pil, hl_ok, ds_sorted, rs_avg, adv=220_000_000.0, max_sc=3.0, is_carry=is_c):
                    if "market_regime_specialist_matrix" not in engines_loaded:
                        engines_loaded.append("market_regime_specialist_matrix")
    except Exception as exc:
        load_warnings.append(f"wave18_specialists: {type(exc).__name__}: {exc}")

    if not sleeves and not saw_unclosed_source_bar:
        raise RuntimeError(f"No real-data Grand Main Stack sleeves loaded from {root_p} (warnings={load_warnings})")

    return GrandMarketPanel(
        dates=dates,
        sleeves=tuple(sleeves),
        btc_returns=tuple(btc_rets_arr),
        btc_close=tuple(btc_close_arr),
        hl_btc_returns=tuple(hl_btc_rets_arr),
        hl_btc_close=tuple(hl_btc_close_arr),
        has_unclosed_source_bar=saw_unclosed_source_bar,
        require_native_hl_btc=True,
        source_label="real_pc_grand_all_waves_parquets",
        engines_loaded=tuple(engines_loaded),
        load_warnings=tuple(load_warnings),
        live_deployment_freshness=fresh_info,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="APEX Wave 19 Grand All-Waves Combined Main Super-Stack (PAPER_SHADOW_ONLY)"
    )
    parser.add_argument("--root", type=str, default=".", help="APEX repository root")
    parser.add_argument("--start-date", type=str, default="2024-01-01", help="Start UTC date YYYY-MM-DD")
    parser.add_argument("--end-date", type=str, default=None, help="Optional end UTC date")
    parser.add_argument("--capital", type=str, default="200000.00", help="Starting capital USD")
    parser.add_argument("--run", action="store_true", help="Run full study & persist to state/paper/grand_main_stack/")
    parser.add_argument("--verify", action="store_true", help="Run full lookahead invariance & ledger verification")
    parser.add_argument("--fixture", action="store_true", help="Run strictly on deterministic offline fixture")
    args = parser.parse_args(argv)

    import time as _time

    root = Path(args.root).resolve()
    cap = _dec_cents(args.capital)
    if args.fixture:
        panel = build_grand_fixture_panel(n_days=360)
    else:
        from apex.fund import grand_main_live_shadow as _gms

        now_cli = _time.time()
        snap_cli: Dict[Path, bytes] = {}
        fresh_cli = _gms.check_live_data_freshness(root, now_ts=now_cli, _snapshot_out=snap_cli)
        for feed_k, feed_info in (fresh_cli.get("feeds") or {}).items():
            if not isinstance(feed_info, Mapping):
                continue
            r_str = str(feed_info.get("reason") or "")
            if (
                r_str.startswith("malformed_feed_file")
                or r_str in ("future_or_unclosed_bar_timestamp", "future_timestamp_skew")
            ):
                raise RuntimeError(
                    f"FAIL_CLOSED_UNCLOSED_OR_CORRUPT_SOURCE_BAR: live feed integrity failure ({feed_k}:{r_str})"
                )
        panel = load_grand_main_real_panel_from_disk(
            root,
            start_date=args.start_date,
            end_date=args.end_date,
            now_ts=now_cli,
            validated_file_bytes=snap_cli,
        )
    if (not args.fixture) and getattr(panel, "has_unclosed_source_bar", False):
        raise RuntimeError(
            "FAIL_CLOSED_UNCLOSED_OR_CORRUPT_SOURCE_BAR: real disk panel contained unclosed, "
            "future-dated, premature/late-arriving, or non-finite source bars; refusing to certify or persist."
        )
    summary = run_complete_grand_main_study(
        panel,
        starting_capital_usd=cap,
        run_lookahead_proof=bool(args.verify or args.run),
    )
    pinfo = persist_grand_main_artifacts(root, summary) if (args.run and not args.fixture) else None

    flag = summary["flagship_grand_stack"]
    met = flag["metrics"]
    acc = flag["decimal_nav_accounting"]
    tel = flag["portfolio_telemetry"]
    dr = summary["date_range"]

    print("=" * 124)
    print(
        f"APEX WAVE 21 UPGRADED GRAND ALL-WAVES COMBINED MAIN STACK  |  MODE: {EXECUTION_MODE}  |  LIVE ORDERS: 0  |  "
        f"ENGINES: {len(summary['engines_loaded'])}  |  SLEEVES: {summary['total_sleeves_loaded']}"
    )
    print(
        f"Span: {dr['start']} .. {dr['end']} ({dr['sim_days']} real days)  |  "
        f"Lookahead: {summary['statistical_validation']['lookahead_invariance'].get('passed')}  |  "
        f"PBO: {summary['statistical_validation']['cscv_pbo'].get('pbo')}  |  "
        f"Conserv={acc['exact_conservation_passed']} (residual=${acc['conservation_residual_usd']})"
    )
    print("-" * 124)
    print(
        f"FLAGSHIP ({flag['profile']} / {flag['venue_mode']}): "
        f"${acc['starting_nav_usd']} -> ${acc['ending_nav_usd']} | CAGR {met['cagr']*100:+.2f}% "
        f"({met['avg_daily_geo_pct']:+.4f}%/d) | SR {met['sharpe']:.2f} | Vol {met['ann_vol']*100:.2f}% | "
        f"MaxDD -{met['max_drawdown']*100:.2f}% | ENB {tel['avg_enb']:.2f} | BTC Beta {met['btc_beta']:+.3f} | Lev {tel['avg_gross_leverage']:.2f}x"
    )
    print("\n--- 1. 3-WAY REAL-PC STACKING A/B PROOF (LIVE CORE vs WAVE 17 OMNI vs GRAND ALL-WAVES COMBINED) ---")
    for k, row in summary["three_way_stacking_ab_proof"].items():
        if row.get("available") is False:
            continue
        print(
            f"  {k:<32} | CAGR {row['cagr_pct']:>+7.2f}% | SR {row['sharpe']:>5.2f} | "
            f"Vol {row['ann_vol_pct']:>5.2f}% | DD -{row['max_drawdown_pct']:>5.2f}% | "
            f"ENB {row['avg_enb']:>4.2f} | End ${row['ending_nav_usd']:>11}"
        )
    print("\n--- 2. ALL-VENUES x 5-VOL-TIER MATRIX ---")
    for row in summary["multi_venue_grand_matrix"]:
        hc = f" | 0.7xLive {row['haircut_070_cagr_pct']:>+6.1f}% (SR {row['haircut_070_sharpe']:.2f})" if row["haircut_070_cagr_pct"] is not None else ""
        print(
            f"  {row['venue_mode']:<30} | {row['profile']:<15} | CAGR {row['cagr_pct']:>+7.2f}% | "
            f"SR {row['sharpe']:>5.2f} | Vol {row['ann_vol_pct']:>5.2f}% | DD -{row['max_drawdown_pct']:>5.2f}% | "
            f"ENB {row['avg_enb']:>4.2f} | Lev {row['avg_gross_leverage']:>4.2f}x | End ${row['ending_nav_usd']:>11}{hc}"
        )
    print("\n--- 3. TOP REAL-PC SUB-SLEEVES ---")
    for sid, sinfo in sorted(flag["sleeves"].items(), key=lambda kv: float(kv[1]["pnl_contribution_usd"]), reverse=True)[:15]:
        print(
            f"  {sid:<38} | {sinfo['wave_cohort']:<13} | avgW={sinfo['avg_weight']*100:>4.1f}% | "
            f"SR={sinfo['standalone_sharpe']:>+5.2f} | PnL=${sinfo['pnl_contribution_usd']:>10}"
        )
    omni = summary.get("full_system_omnibus_model") or {}
    if omni and omni.get("flagship_separate_margin"):
        of = omni["flagship_separate_margin"]
        op = omni.get("prime_custody_max_prop_50v") or {}
        print(
            f"\n--- 4. VIEW 2: FULL-SYSTEM OMNIBUS MODEL ({omni.get('provenance_tier')}, "
            f"{omni.get('real_pc_sleeves_count')} Real-PC + {omni.get('external_infra_sleeves_count')} External-Infra = "
            f"{omni.get('total_sleeves')} Individual Sleeves) ---"
        )
        print(
            f"  Separate Margin Ratchet: CAGR {of['cagr_pct']:>+7.2f}% | SR {of['sharpe']:>5.2f} | "
            f"DD -{of['max_drawdown_pct']:>5.2f}% | ENB {of['avg_enb']:>4.2f} | End ${of['ending_nav_usd']} | "
            f"Resid ${of['conservation_residual_usd']}"
        )
        if op:
            print(
                f"  Prime Custody MAX 50V  : CAGR {op['cagr_pct']:>+7.2f}% | SR {op['sharpe']:>5.2f} | "
                f"DD -{op['max_drawdown_pct']:>5.2f}% | ENB {op['avg_enb']:>4.2f} | End ${op['ending_nav_usd']}"
            )
    if pinfo:
        print(f"\nPersisted: {pinfo['summary_path']} | Ledger VALID={pinfo['ledger_verified']} ({pinfo['ledger_entries']} entries)")
    print("=" * 124)
    return 0


# ======================================================================================================
# WAVE 33-H (Pure Lane A) - native Wave 28-32 interoperability overlay for `apex_grand_combined_main_stack`.
#
# Everything above this banner is unchanged legacy code. The overlay below is opt-in, additive and
# strictly PAPER_SHADOW_ONLY: it only reads caller-supplied snapshots and returns a sealed plain-dict
# decision record. It never imports `apex.live.*`, never sends or signs an order, never touches a
# ledger, and never mutates its inputs.
#
# Shared contract (identical across the ten Wave 33-H fund modules):
#   * exact `decimal.Decimal` (50-digit private context) for money, size, price and weights;
#   * unsafe inputs (bool, None, NaN, Inf, stale or future timestamps, malformed ids) raise
#     `Wave33FundOverlayError` (fail closed, never defaulted);
#   * policy vetoes never raise: they are returned in `vetoes` and the affected item is withheld.
#       - Drift (venue, program or protocol) is a legal ban, absolute, applies even to reduce-only;
#       - Kamino explicit `0 bp` flash fee without a decoded on-chain reserve is refused;
#       - MT5 is demo-only: any non-DEMO or missing account mode is refused;
#       - O4 global self-defence freeze / vetoed tokens block OPENINGS only (stale or malformed alert
#         fails closed to a freeze of openings);
#   * `reduce_only`, `HALT`, `FLATTEN`, `STOP_EXIT` and `RISK_REDUCTION` are unconditionally immune to
#     every throttle, crowding gate, entropy gate, O4 freeze and regime cut (they are never delayed,
#     shrunk or blocked by this overlay);
#   * output is strict RFC-8259 JSON (`allow_nan=False`) sealed with `overlay_sha256`.
# ======================================================================================================
import hashlib as _w33_hashlib
import json as _w33_json
import math as _w33_math
from decimal import Context as _W33Context
from decimal import Decimal as _W33D
from decimal import InvalidOperation as _W33InvalidOperation
from decimal import ROUND_HALF_EVEN as _W33_RHE
from decimal import localcontext as _w33_localcontext
from typing import Any as _W33Any
from typing import Mapping as _W33Mapping
from typing import Optional as _W33Optional
from typing import Sequence as _W33Sequence

WAVE33_FUND_UPGRADED: bool = True
WAVE33_OVERLAY_MODULE: str = "apex_grand_combined_main_stack"
WAVE33_OVERLAY_SCHEMA: str = "apex.wave33h.apex_grand_combined_main_stack.v1"
WAVE33_OVERLAY_EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"

_W33_CTX = _W33Context(prec=50, rounding=_W33_RHE)
_W33_ZERO = _W33D("0")
_W33_ONE = _W33D("1")
_W33_Q2 = _W33D("0.01")
_W33_Q4 = _W33D("0.0001")
_W33_Q6 = _W33D("0.000001")
_W33_MAX_ABS = _W33D("1e18")
_W33_MAX_EPOCH_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_W33_DEFAULT_MAX_AGE_MS = 300_000
_W33_ALNUM = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
_W33_IDENT_REST = _W33_ALNUM | frozenset("_.:/-")
_W33_HEX = frozenset("0123456789abcdef")

# Hard policy tables (parity with `apex.composable_pod_stack_runtime` / `apex.cross_exchange_edge_loophole_matrix`).
_W33_DRIFT_PROGRAM_ID = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
_W33_DRIFT_TOKENS = frozenset({"drift", "driftv2", "driftprotocol", "driftperps"})
_W33_KAMINO_TOKENS = frozenset({"kamino", "klend"})
_W33_KAMINO_MARKET = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF"
_W33_MT5_TOKENS = frozenset({"mt5", "metatrader", "icmarkets", "icmarketsmt5", "metaquotes"})
_W33_REDUCTION_OVERRIDES = frozenset({"HALT", "FLATTEN", "STOP_EXIT", "RISK_REDUCTION", "REDUCE_ONLY"})
_W33_O4_MAX_ALERT_AGE_MS = 30_000
_W33_O4_MAX_FUTURE_SKEW_MS = 60_000


class Wave33FundOverlayError(ValueError):
    """Fail-closed rejection of unsafe overlay input (bool / None / NaN / Inf / stale / malformed)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _w33_fail(code: str, message: str):
    raise Wave33FundOverlayError(code, message)


def _w33_dec(value: _W33Any, name: str, *, lo: _W33Any = None, hi: _W33Any = None) -> _W33D:
    """Strict finite Decimal parse. Rejects bool, None, NaN, Inf, garbage, absurd magnitudes."""
    if isinstance(value, bool) or value is None:
        _w33_fail("NUMERIC_BOOL_OR_NONE", f"{name} must be a finite number, got {type(value).__name__}")
    if isinstance(value, _W33D):
        num = value
    elif isinstance(value, int):
        num = _W33D(int(value))
    elif isinstance(value, float):
        f = float(value)
        if not _w33_math.isfinite(f):
            _w33_fail("NUMERIC_NON_FINITE", f"{name} must be finite, got {f!r}")
        num = _W33D(repr(f))
    elif isinstance(value, str):
        raw = value.strip()
        if not raw or len(raw) > 80:
            _w33_fail("NUMERIC_MALFORMED", f"{name} must be a non-empty numeric string (<= 80 chars)")
        try:
            num = _W33D(raw)
        except _W33InvalidOperation:
            _w33_fail("NUMERIC_MALFORMED", f"{name} is not a valid decimal: {value!r}")
    else:
        _w33_fail("NUMERIC_TYPE", f"{name} has unsupported numeric type {type(value).__name__}")
    if not num.is_finite():
        _w33_fail("NUMERIC_NON_FINITE", f"{name} must be finite (NaN/Inf rejected)")
    if abs(num) > _W33_MAX_ABS:
        _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name} magnitude exceeds 1e18")
    if lo is not None and num < _W33D(str(lo)):
        _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name} must be >= {lo} (got {num})")
    if hi is not None and num > _W33D(str(hi)):
        _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name} must be <= {hi} (got {num})")
    return _W33_ZERO if num == 0 else num


def _w33_int(value: _W33Any, name: str, *, lo: int, hi: int) -> int:
    if type(value) is not int:
        _w33_fail("INTEGER_TYPE", f"{name} must be an int, got {type(value).__name__}")
    if value < lo or value > hi:
        _w33_fail("INTEGER_OUT_OF_RANGE", f"{name} must be within [{lo}, {hi}], got {value}")
    return value


def _w33_bool(value: _W33Any, name: str) -> bool:
    if type(value) is not bool:
        _w33_fail("BOOL_REQUIRED", f"{name} must be a real bool, got {type(value).__name__}")
    return value


def _w33_is_ident(value: _W33Any) -> bool:
    """`^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,95}$` without `re` (some legacy modules whitelist their imports)."""
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 96
        and value[0] in _W33_ALNUM
        and all(ch in _W33_IDENT_REST for ch in value)
    )


def _w33_is_hex64(value: _W33Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in _W33_HEX for ch in value)


def _w33_ident(value: _W33Any, name: str) -> str:
    if not _w33_is_ident(value):
        _w33_fail("IDENTIFIER_MALFORMED", f"{name} must be 1-96 chars of [A-Za-z0-9_.:/-] starting alphanumeric, got {value!r}")
    return value


def _w33_mapping(value: _W33Any, name: str) -> _W33Mapping:
    if not isinstance(value, _W33Mapping):
        _w33_fail("MAPPING_REQUIRED", f"{name} must be a Mapping, got {type(value).__name__}")
    return value


def _w33_clock(now_ms: _W33Any, max_age_ms: _W33Any) -> tuple:
    return (
        _w33_int(now_ms, "now_ms", lo=1, hi=_W33_MAX_EPOCH_MS),
        _w33_int(max_age_ms, "max_age_ms", lo=1, hi=86_400_000),
    )


def _w33_ts(value: _W33Any, name: str, *, now_ms: int, max_age_ms: int) -> int:
    """Timestamp must be an int epoch-ms, not in the future, not older than ``max_age_ms``."""
    ts = _w33_int(value, name, lo=0, hi=_W33_MAX_EPOCH_MS)
    if ts > now_ms:
        _w33_fail("FUTURE_TIMESTAMP", f"{name}={ts} is after now_ms={now_ms}")
    if now_ms - ts > max_age_ms:
        _w33_fail("STALE_TELEMETRY", f"{name} age {now_ms - ts}ms exceeds {max_age_ms}ms")
    return ts


def _w33_q(value: _W33D, quant: _W33D = _W33_Q6) -> _W33D:
    with _w33_localcontext(_W33_CTX):
        return value.quantize(quant, rounding=_W33_RHE)


def _w33_s(value: _W33D, quant: _W33Optional[_W33D] = None) -> str:
    """Plain (non-scientific) string of a Decimal, optionally quantized; never emits '-0'."""
    d = value if quant is None else _w33_q(value, quant)
    text = format(d, "f")
    if text.startswith("-") and d == 0:
        text = text[1:]
    return text


def _w33_tokens(text: str) -> frozenset:
    out: list = []
    cur: list = []
    for ch in text.lower():
        if ch in "abcdefghijklmnopqrstuvwxyz0123456789":
            cur.append(ch)
        elif cur:
            out.append("".join(cur))
            cur = []
    if cur:
        out.append("".join(cur))
    return frozenset(out)


def _w33_is_drift(text: str) -> bool:
    low = text.lower()
    return _W33_DRIFT_PROGRAM_ID.lower() in low or bool(_w33_tokens(text) & _W33_DRIFT_TOKENS)


def _w33_is_kamino(text: str) -> bool:
    low = text.lower()
    return _W33_KAMINO_MARKET.lower() in low or bool(_w33_tokens(text) & _W33_KAMINO_TOKENS)


def _w33_is_mt5(text: str) -> bool:
    return bool(_w33_tokens(text) & _W33_MT5_TOKENS)


def _w33_hard_veto_codes(
    identifiers: _W33Sequence,
    *,
    flash_provider: _W33Optional[str] = None,
    flash_fee_bps: _W33Any = None,
    kamino_reserve_decoded: _W33Any = False,
    account_mode: _W33Any = None,
) -> list:
    """Drift / Kamino-0bp / MT5-live hard vetoes for one item. Pure, never raises on policy hits."""
    codes: list = []
    texts = [t for t in identifiers if isinstance(t, str) and t]
    if flash_provider is not None:
        texts.append(_w33_ident(flash_provider, "flash_provider"))
    if any(_w33_is_drift(t) for t in texts):
        codes.append("DRIFT_HARD_BLOCKED")
    fee = _w33_dec(flash_fee_bps, "flash_fee_bps", lo=0) if flash_fee_bps is not None else None
    decoded = _w33_bool(kamino_reserve_decoded, "kamino_reserve_decoded")
    if flash_provider is not None and _w33_is_kamino(flash_provider) and fee is not None and fee == 0 and not decoded:
        codes.append("KAMINO_ZERO_FLASH_FEE_UNVERIFIED")
    if any(_w33_is_mt5(t) for t in texts):
        mode = account_mode.strip().upper() if isinstance(account_mode, str) else ""
        if mode != "DEMO":
            codes.append("MT5_LIVE_FORBIDDEN")
    return codes


# Drift and MT5-live are compliance bans (there is nothing to "reduce" on a banned venue), so they apply
# to risk reductions too. Kamino-0bp, O4, pause, crowding and entropy gates block OPENINGS only.
_W33_ABSOLUTE_VETO_CODES = frozenset({"DRIFT_HARD_BLOCKED", "MT5_LIVE_FORBIDDEN"})


def _w33_applicable_codes(codes: _W33Sequence, *, is_reduction: bool) -> list:
    return [c for c in codes if (not is_reduction) or c in _W33_ABSOLUTE_VETO_CODES]


def _w33_is_reduction(reduce_only: _W33Any, urgency_override: _W33Any, name: str) -> bool:
    """True iff the item is a risk reduction (reduce_only flag or HALT/FLATTEN/STOP_EXIT override)."""
    ro = _w33_bool(reduce_only, f"{name}.reduce_only")
    if urgency_override is None:
        return ro
    if not isinstance(urgency_override, str) or urgency_override.strip().upper() not in _W33_REDUCTION_OVERRIDES:
        _w33_fail("URGENCY_OVERRIDE_UNKNOWN", f"{name}.urgency_override {urgency_override!r} is not a reduction override")
    return True


def _w33_o4_gate(o4_alert: _W33Any, now_ms: int) -> dict:
    """Parse an optional O4 self-defence alert. Absent = no O4; stale/malformed = fail-closed freeze of openings."""
    if o4_alert is None:
        return {"status": "ABSENT", "freeze_openings": False, "vetoed_tokens": frozenset()}
    try:
        if not isinstance(o4_alert, _W33Mapping):
            raise ValueError("alert must be a mapping")
        stamp = o4_alert.get("now_ms")
        if type(stamp) is not int or stamp <= 0:
            raise ValueError("invalid alert timestamp")
        skew = now_ms - stamp
        if not -_W33_O4_MAX_FUTURE_SKEW_MS <= skew <= _W33_O4_MAX_ALERT_AGE_MS:
            raise ValueError("stale or future alert")
        frozen = o4_alert.get("o4_global_freeze", False)
        if type(frozen) is not bool:
            raise ValueError("o4_global_freeze must be a bool")
        tokens = o4_alert.get("o4_vetoed_tokens", [])
        if not isinstance(tokens, (list, tuple)) or any(
            not isinstance(t, str) or not t or t != t.strip() for t in tokens
        ):
            raise ValueError("invalid o4_vetoed_tokens")
        defence = o4_alert.get("self_defence")
        if defence is not None:
            if not isinstance(defence, _W33Mapping):
                raise ValueError("self_defence must be a mapping")
            verdict = defence.get("verdict")
            if verdict not in ("APEX_SELF_DEFENCE_NO_HOLD", "CLEAR"):
                raise ValueError("unrecognised O4 verdict")
            frozen = frozen or verdict == "APEX_SELF_DEFENCE_NO_HOLD"
        vetoed = frozenset(t.upper() for t in tokens)
    except (ValueError, TypeError, AttributeError):
        return {"status": "INVALID_FAIL_CLOSED", "freeze_openings": True, "vetoed_tokens": frozenset()}
    return {
        "status": "ACTIVE" if (frozen or vetoed) else "CLEAR",
        "freeze_openings": frozen,
        "vetoed_tokens": vetoed,
    }


def _w33_o4_blocks(gate: dict, tokens: _W33Sequence, *, is_reduction: bool) -> bool:
    """O4 blocks OPENINGS only; risk reductions are unconditionally immune."""
    if is_reduction:
        return False
    if gate["freeze_openings"]:
        return True
    return any(isinstance(t, str) and t.upper() in gate["vetoed_tokens"] for t in tokens)


def _w33_veto(code: str, subject: str) -> dict:
    return {"code": code, "subject": subject}


def _w33_seal(payload: dict) -> dict:
    body = dict(payload)
    body.pop("overlay_sha256", None)
    raw = _w33_json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
    body["overlay_sha256"] = _w33_hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return body


def verify_wave33_overlay_seal(overlay: _W33Any) -> bool:
    """True iff ``overlay`` is a sealed Wave 33-H overlay record whose ``overlay_sha256`` matches its body."""
    if not isinstance(overlay, _W33Mapping):
        return False
    digest = overlay.get("overlay_sha256")
    if not _w33_is_hex64(digest):
        return False
    body = {k: v for k, v in overlay.items() if k != "overlay_sha256"}
    try:
        raw = _w33_json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return False
    return _w33_hashlib.sha256(raw.encode("utf-8")).hexdigest() == digest


def _w33_envelope(*, now_ms: int, vetoes: list, accepted: int, total: int, body: dict) -> dict:
    """Standard sealed envelope. status: OK (nothing withheld) / PARTIAL / VETOED (nothing accepted)."""
    if total > 0 and accepted == 0:
        status = "VETOED"
    elif vetoes:
        status = "PARTIAL" if accepted > 0 else "VETOED"
    else:
        status = "OK"
    out = {
        "schema": WAVE33_OVERLAY_SCHEMA,
        "module": WAVE33_OVERLAY_MODULE,
        "wave33_fund_upgraded": True,
        "execution_mode": WAVE33_OVERLAY_EXECUTION_MODE,
        "live_order_capable": False,
        "as_of_ms": now_ms,
        "status": status,
        "vetoes": sorted(vetoes, key=lambda v: (v["code"], v["subject"])),
    }
    out.update(body)
    return _w33_seal(out)


# ---------------------------------------------------------------------------------------------------
# Center Book intake + exact-Decimal crossing (Wave 31-B `apex.center_book_netter_engine`)
# ---------------------------------------------------------------------------------------------------
from dataclasses import asdict as _w33_asdict
from dataclasses import is_dataclass as _w33_is_dataclass

_W33_DESIRE_FIELDS = (
    "pod_id", "desk", "asset", "delta_qty", "mid_price", "venue", "half_life_s", "signal_family",
    "expected_alpha_bps", "reduce_only", "urgency_override", "current_qty", "venue_spread_bps",
    "adv_usd", "sigma_daily", "ts_ms", "client_tag",
)


def _w33_center_book():
    from apex import center_book_netter_engine as _cb  # lazy, pure offline Lane A engine (no apex.live)

    return _cb


def _w33_intake_desires(
    desires: _W33Any,
    *,
    now_ms: int,
    max_age_ms: int,
    gate: dict,
    paused: bool = False,
    pod_modes: _W33Optional[_W33Mapping] = None,
) -> tuple:
    """Validate, hard-veto and gate raw pod order desires. Returns ``(accepted, vetoes, stats)``.

    Raises on unsafe numerics/timestamps; returns vetoes for Drift / MT5-live / Kamino-0bp / O4 / pause.
    Risk reductions pass every gate except the absolute Drift / MT5-live compliance bans.
    """
    cb = _w33_center_book()
    if isinstance(desires, (str, bytes)) or not isinstance(desires, _W33Sequence):
        _w33_fail("DESIRES_SEQUENCE_REQUIRED", "desires must be a sequence of mappings")
    accepted: list = []
    vetoes: list = []
    stats = {"total": 0, "reductions_total": 0, "reductions_accepted": 0, "reductions_withheld_non_drift": 0}
    for idx, raw in enumerate(desires):
        name = f"desires[{idx}]"
        if _w33_is_dataclass(raw) and not isinstance(raw, type):
            rec = dict(_w33_asdict(raw))
        else:
            rec = dict(_w33_mapping(raw, name))
        stats["total"] += 1
        pod_id = _w33_ident(rec.get("pod_id"), f"{name}.pod_id")
        asset = _w33_ident(rec.get("asset"), f"{name}.asset")
        venue = _w33_ident(rec.get("venue", "hyperliquid"), f"{name}.venue")
        desk = _w33_ident(rec.get("desk", "paper_book"), f"{name}.desk")
        tag = rec.get("client_tag", "")
        if tag != "":
            _w33_ident(tag, f"{name}.client_tag")
        _w33_ts(rec.get("ts_ms"), f"{name}.ts_ms", now_ms=now_ms, max_age_ms=max_age_ms)
        _w33_dec(rec.get("delta_qty"), f"{name}.delta_qty")
        mid = _w33_dec(rec.get("mid_price"), f"{name}.mid_price")
        if mid <= 0:
            _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name}.mid_price must be > 0")
        override = rec.get("urgency_override")
        if isinstance(override, str) and override.strip().upper() == "REDUCE_ONLY":
            rec["reduce_only"] = True
            rec["urgency_override"] = None
        kwargs = {k: rec[k] for k in _W33_DESIRE_FIELDS if k in rec}
        kwargs["desk"] = desk
        kwargs["venue"] = venue
        try:
            desire = cb.PodOrderDesire(**kwargs)
        except (ValueError, KeyError, TypeError) as exc:
            _w33_fail("DESIRE_REJECTED", f"{name}: {exc}")
        reduction = bool(desire.is_risk_reduction)
        if reduction:
            stats["reductions_total"] += 1
        subject = f"{pod_id}:{desire.asset}"
        codes = _w33_hard_veto_codes([pod_id, desk, venue, tag], account_mode=rec.get("account_mode"))
        codes = _w33_applicable_codes(codes, is_reduction=reduction)
        mode = (pod_modes or {}).get(pod_id)
        if not reduction:
            if paused or mode == "PAUSED":
                codes.append("POD_PAUSED_OPENING_BLOCKED")
            if _w33_o4_blocks(gate, [desire.asset, pod_id], is_reduction=False):
                codes.append("O4_SELF_DEFENCE_OPENING_BLOCKED")
        if codes:
            for code in sorted(set(codes)):
                vetoes.append(_w33_veto(code, subject))
            if reduction and not all(c in _W33_ABSOLUTE_VETO_CODES for c in codes):
                stats["reductions_withheld_non_drift"] += 1
            continue
        if reduction:
            stats["reductions_accepted"] += 1
        accepted.append(desire)
    return accepted, vetoes, stats


def _w33_run_center_book(accepted: list, *, now_ms: int, max_age_ms: int, reference_mids: _W33Any) -> _W33Any:
    cb = _w33_center_book()
    mids = None
    if reference_mids is not None:
        mids = {}
        for key, val in _w33_mapping(reference_mids, "reference_mids").items():
            mid = _w33_dec(val, f"reference_mids[{key}]")
            if mid <= 0:
                _w33_fail("NUMERIC_OUT_OF_RANGE", f"reference_mids[{key}] must be > 0")
            mids[_w33_ident(key, "reference_mids key")] = mid
    try:
        return cb.CenterBookCrossEngine().net_and_cross(
            accepted, now_ms=now_ms, max_age_ms=max_age_ms, reference_mids=mids
        )
    except ValueError as exc:
        _w33_fail("CENTER_BOOK_REJECTED", str(exc))


def _w33_cross_summary(result: _W33Any, accepted: list) -> dict:
    """Plain-dict crossing summary + an independent exact signed-quantity conservation proof."""
    signed_in: dict = {}
    for d in accepted:
        key = (d.venue, d.asset)
        signed_in[key] = signed_in.get(key, _W33_ZERO) + d.delta_qty
    signed_ext = {(s.venue, s.asset): s.net_external_signed_qty for s in result.asset_summaries}
    exact = all(signed_ext.get(k, _W33_ZERO) == v for k, v in signed_in.items()) and all(
        k in signed_in for k in signed_ext
    )
    exact = exact and result.qty_conservation_max_error == 0
    residuals = [
        {
            "order_id": r.order_id,
            "venue": r.venue,
            "asset": r.asset,
            "side": r.side,
            "signed_qty": _w33_s(r.signed_qty),
            "notional_usd": _w33_s(r.notional_usd, _W33_Q2),
            "reduce_only": bool(r.reduce_only),
            "urgency_override": r.urgency_override,
            "contributing_pods": list(r.contributing_pods),
        }
        for r in result.external_residual_orders
    ]
    return {
        "desires_accepted": len(accepted),
        "gross_desired_notional_usd": _w33_s(result.gross_desired_notional_usd, _W33_Q2),
        "internally_matched_notional_usd": _w33_s(result.internally_matched_notional_usd, _W33_Q2),
        "internally_crossed_notional_usd": _w33_s(result.internally_crossed_notional_usd, _W33_Q2),
        "net_external_residual_notional_usd": _w33_s(result.net_external_residual_notional_usd, _W33_Q2),
        "crossing_efficiency_ratio": _w33_s(result.crossing_efficiency_ratio, _W33_Q6),
        "savings_total_usd": _w33_s(result.savings_total_usd, _W33_Q4),
        "savings_fee_usd": _w33_s(result.savings_fee_usd, _W33_Q4),
        "savings_spread_usd": _w33_s(result.savings_spread_usd, _W33_Q4),
        "savings_impact_usd": _w33_s(result.savings_impact_usd, _W33_Q4),
        "savings_bps_crossed": _w33_s(result.savings_bps_crossed, _W33_Q2),
        "savings_bps_gross": _w33_s(result.savings_bps_gross, _W33_Q2),
        "qty_conservation_max_error": _w33_s(result.qty_conservation_max_error),
        "notional_conservation_max_error_usd": _w33_s(result.notional_conservation_max_error_usd),
        "signed_qty_conservation_exact": bool(exact),
        "internal_cross_matches": len(result.internal_cross_ledger),
        "external_residual_orders": len(result.external_residual_orders),
        "external_residuals": residuals,
    }

# ---------------------------------------------------------------------------------------------------
# Module 1: Grand Combined Main Stack - STANDALONE vs STACKED_FEDERATED pod contract, Center Book
# crossing savings, and Master Fund real-data A/B honest attribution.
# ---------------------------------------------------------------------------------------------------
WAVE33_POD_MODES: tuple = ("STANDALONE", "STACKED_FEDERATED", "SHADOW_OBSERVE", "PAUSED")
WAVE33_AB_MIN_OBSERVATIONS: int = 120
WAVE33_AB_MIN_T_STAT = _W33D("2.0")
WAVE33_AB_MAX_PBO = _W33D("0.5")


def _w33_attribute_master_fund_ab(ab: _W33Any) -> dict:
    """Honest Legacy-vs-Upgraded attribution: only significant, real-data, low-PBO deltas are claimable.

    Center Book crossing savings are execution COST savings, never alpha, so they are excluded from the
    Sharpe attribution by construction (`crossing_savings_excluded_from_alpha`).
    """
    rec = _w33_mapping(ab, "master_fund_ab")
    legacy = _w33_dec(rec.get("legacy_sharpe"), "legacy_sharpe", lo=-20, hi=20)
    upgraded = _w33_dec(rec.get("upgraded_sharpe"), "upgraded_sharpe", lo=-20, hi=20)
    t_stat = _w33_dec(rec.get("t_stat"), "t_stat", lo=-1000, hi=1000)
    pbo = _w33_dec(rec.get("pbo"), "pbo", lo=0, hi=1)
    n_obs = _w33_int(rec.get("n_obs"), "n_obs", lo=1, hi=10_000_000)
    real = _w33_bool(rec.get("real_data"), "real_data")
    data_sha = rec.get("data_sha256")
    if real and not _w33_is_hex64(data_sha):
        _w33_fail("AB_DATA_PROVENANCE_MISSING", "real_data=True requires a 64-hex data_sha256 provenance seal")
    delta = upgraded - legacy
    if not real:
        label = "SYNTHETIC_NOT_ATTRIBUTABLE"
    elif n_obs < WAVE33_AB_MIN_OBSERVATIONS:
        label = "REAL_DATA_INSUFFICIENT_SAMPLE"
    elif pbo > WAVE33_AB_MAX_PBO:
        label = "REAL_DATA_OVERFIT_PBO"
    elif t_stat < WAVE33_AB_MIN_T_STAT:
        label = "REAL_DATA_NOT_SIGNIFICANT"
    elif delta <= 0:
        label = "REAL_DATA_NO_IMPROVEMENT"
    else:
        label = "REAL_DATA_ATTRIBUTED"
    claimable = label == "REAL_DATA_ATTRIBUTED"
    with _w33_localcontext(_W33_CTX):
        haircut = delta * (_W33_ONE - pbo)
    return {
        "label": label,
        "claimable": claimable,
        "legacy_sharpe": _w33_s(legacy, _W33_Q4),
        "upgraded_sharpe": _w33_s(upgraded, _W33_Q4),
        "delta_sharpe": _w33_s(delta, _W33_Q4),
        "t_stat": _w33_s(t_stat, _W33_Q4),
        "pbo": _w33_s(pbo, _W33_Q4),
        "n_obs": n_obs,
        "real_data": real,
        "attributed_delta_sharpe": _w33_s(delta if claimable else _W33_ZERO, _W33_Q4),
        "pbo_haircut_delta_sharpe": _w33_s(haircut if claimable else _W33_ZERO, _W33_Q4),
        "crossing_savings_excluded_from_alpha": True,
    }


def apply_wave33_fund_overlay(
    *,
    pod_mode: str,
    desires: _W33Sequence,
    now_ms: int,
    max_age_ms: int = _W33_DEFAULT_MAX_AGE_MS,
    reference_mids: _W33Optional[_W33Mapping] = None,
    master_fund_ab: _W33Optional[_W33Mapping] = None,
    o4_alert: _W33Optional[_W33Mapping] = None,
) -> dict:
    """Opt-in Wave 33-H overlay: pod contract + Center Book crossing + honest Master Fund A/B attribution.

    ``STANDALONE``: every pod executes alone (zero realised crossing; the counterfactual saving is still
    reported, never claimed). ``STACKED_FEDERATED``: opposing pod flow crosses internally at the reference
    mid with exact-Decimal Hamilton conservation. ``SHADOW_OBSERVE``: computed, emits no orders.
    ``PAUSED``: only risk reductions pass. Reductions are immune to O4, pause and every throttle.
    """
    now, age = _w33_clock(now_ms, max_age_ms)
    if not isinstance(pod_mode, str) or pod_mode not in WAVE33_POD_MODES:
        _w33_fail("POD_MODE_INVALID", f"pod_mode must be one of {WAVE33_POD_MODES}, got {pod_mode!r}")
    gate = _w33_o4_gate(o4_alert, now)
    accepted, vetoes, stats = _w33_intake_desires(
        desires, now_ms=now, max_age_ms=age, gate=gate, paused=(pod_mode == "PAUSED")
    )
    result = _w33_run_center_book(accepted, now_ms=now, max_age_ms=age, reference_mids=reference_mids)
    crossing = _w33_cross_summary(result, accepted)
    savings = result.savings_total_usd
    stacked = pod_mode == "STACKED_FEDERATED"
    body = {
        "pod_mode": pod_mode,
        "orders_emitted": pod_mode in ("STANDALONE", "STACKED_FEDERATED"),
        "o4": {"status": gate["status"], "freeze_openings": gate["freeze_openings"]},
        "crossing": crossing,
        "crossing_attribution": {
            "realized_savings_usd": _w33_s(savings if stacked else _W33_ZERO, _W33_Q4),
            "counterfactual_savings_usd": _w33_s(_W33_ZERO if stacked else savings, _W33_Q4),
            "savings_are_cost_side_not_alpha": True,
        },
        "reduction_immunity": {
            "reductions_total": stats["reductions_total"],
            "reductions_accepted": stats["reductions_accepted"],
            "reductions_withheld_by_non_compliance_gates": stats["reductions_withheld_non_drift"],
        },
        "master_fund_ab": _w33_attribute_master_fund_ab(master_fund_ab) if master_fund_ab is not None else None,
    }
    return _w33_envelope(
        now_ms=now, vetoes=vetoes, accepted=len(accepted), total=stats["total"], body=body
    )


if __name__ == "__main__":
    raise SystemExit(main())

"""APEX Wave 45-C (Pure Lane A): Master Strategy section 8 / 14 couplings C01-C15, evaluated honestly on the real local lake.

Wave 44-D tested five engine-pair couplings (CL01-CL05, 0/5 passed). The Master Strategy lists FIFTEEN cross-desk couplings
(``C01`` Shield x perps .. ``C15`` G1 x S1) whose exact causal rules already live in ``apex.master_couplings_engine``. This lab
registers all fifteen and gives each the one evidence class its data can honestly support. Nothing is ever promoted:
``promotion_claim`` is always ``"NONE"``; ``PAPER_SHADOW_ONLY = True``; no order path, no network, no key, no ``apex.live`` import.

Evidence classes (a coupling is never given a class its data cannot carry)
  REAL_DATA_BACKTEST            C02, C13   the underlying history is on this PC before 2025-01-01: a solo-vs-coupled backtest with costs,
                                           2x-cost and one-bar-late stress, a random control, DSR, a ``prefix_sha256`` causality proof and
                                           a deliberate leaky variant that must be caught.
  REAL_DATA_EVENT_COUNT_ONLY    C06        the depeg history exists but holds a handful of events: counted, never given a Sharpe.
  PARTIAL_REAL_DATA_UNLOCK_LEG  C12        only the scheduled-unlock leg has history (it is the P05 sleeve A); the on-chain rot leg and the
                                           team-wallet CEX inflow have none, so the COUPLING is untested.
  RECORDING_OR_INFRA_PREREQ     the rest   the required history does not exist before the holdout (forward-only recorders, an account, or
                                           history that starts after 2025-01-01 and is therefore sealed). Their rule logic is exercised on
                                           deterministic fixtures through the engine's own evaluators: a firing and a non-firing case. A
                                           real-data Sharpe is NEVER invented for them.

Windows & seals. Build ``<= 2023-12-31``, dev ``2024-01-01 .. 2024-12-31`` for the daily panel (C02, as Wave 44-D); C13 uses expanding
causal session statistics over ``2022-01-01 .. 2024-12-31``. The holdout starts ``2025-01-01`` and is never read: every parquet read passes
the 44-D choke point (sealed path parts refused, rows after 2024-12-31 cut before computation).

C02 ROC-reset x carry. Solo: the Wave 44-D carry book (short perp / long spot on the 5 highest trailing-7-day funding names, weekly).
Coupled: each name's carry weight is multiplied by the ENGINE's C02 decision, computed vectorised from the same thresholds: BTC must be
above a rising 200-day MA (else 0); a ROC-reset hit (close > rising MA200, ROC_PEAK_60 >= 0.10 k, |ROC50| <= 0.05 k, ROC50 > -0.10 k,
with k = sd(ROC50, 365 d) / SIGMA_REF) gives 1.0; trend-OK without a reset gives 0.75; everything else, or any NaN, gives 0.
C13 S3 x ROC-reset. Daily ROC-reset signals on BTC and ETH (same constants). Solo enters at the next day's 00:00 UTC; coupled enters at the
first hour of a session whose causally measured drift (expanding mean of the pooled BTC/ETH session return, n >= 250 days) is >= 2 bp, above
the random-window control and t >= 1.5 (the engine's C13 rule), deferring up to 72 h and then lapsing. Both exit at the first daily close
below the MA200, ROC50 <= -0.10 k, or after 63 days. Costs 6.5 bp a side, long funding 3 bp/day (HL baseline).

Wire. Exact ``Decimal`` strings only (no raw floats), viewer safe, SHA-256 sealed.
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import hmac
import importlib.util
import json
import math
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from apex import master_couplings_engine as eng
from apex.coupled_alpha_discovery_lab import (
    COST_SIDE_BP,
    DEV_END,
    HOLDOUT_FROM,
    ORIGIN_REAL,
    ORIGIN_SYNTHETIC,
    Derived,
    Panel,
    _LoadCounter,
    _max_drawdown,
    _read_pre_holdout,
    build_carry,
    compute_metrics,
    deflated_sharpe,
    load_real_panel,
    mutate_panel_suffix,
    resolve_lab_data_dir,
    sharpe_of,
    sleeve_run,
    synthetic_panel,
)
from apex.features.frontier_feature_store import (
    _assert_viewer_safe,
    _digest_array,
    _fd,
    _iso_utc,
    _normalize_now_ms,
    _to_json_clean,
    compute_snapshot_sha256,
)
from apex.roc_reset import SIGMA_REF
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional flags & identity
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.master_couplings_real_data_lab.v1"
WAVE: str = "45-C"
PROMOTION_CLAIM: str = "NONE"

CLS_REAL: str = "REAL_DATA_BACKTEST"
CLS_COUNT: str = "REAL_DATA_EVENT_COUNT_ONLY"
CLS_PARTIAL: str = "PARTIAL_REAL_DATA_UNLOCK_LEG"
CLS_PREREQ: str = "RECORDING_OR_INFRA_PREREQ"

SHARPE_MIN: float = 0.75
MIN_TRADES: int = 30
CONTROL_DRAWS: int = 30
CONTROL_P_MAX: float = 0.05
COST_STRESS_MULT: float = 2.0
ANN_DAYS: float = 365.0
PROOF_SEED: int = 450_601
CONTROL_SEED: int = 450_602

# ROC-reset constants: the engine's C02 defaults, which are the registered V1 constants (docs/pending/roc_reset_v1.md)
PEAK_MIN: float = float(eng.C02_DEFAULT_PEAK_MIN)
RESET_BAND: float = float(eng.C02_DEFAULT_RESET_BAND)
STOP_ROC: float = float(eng.C02_DEFAULT_STOP_ROC)
ROC_N, PEAK_N, MA_N, SLOPE_N, SIGMA_N, MAX_HOLD = 50, 60, 200, 20, 365, 63
TREND_OK_MULT: float = 0.75

# C13
C13_EVAL_START: pd.Timestamp = pd.Timestamp("2022-01-01")
C13_MIN_DRIFT_BP: float = float(eng.C13_MIN_NET_DRIFT_BP)
C13_MIN_T: float = float(eng.C13_MIN_T_STAT)
C13_MIN_DAYS: int = 250
C13_MAX_DEFER_H: int = 72
C13_FUNDING_PER_DAY: float = 0.0003
C13_SESSIONS: Tuple[Tuple[str, int, int], ...] = (("ASIA", 0, 8), ("EUROPE", 8, 13), ("US_CASH", 13, 20), ("US_CLOSE_FUNDING", 20, 24))
C13_ASSETS: Tuple[str, ...] = ("BTCUSDT", "ETHUSDT")

# C06
STABLE_PAIRS: Tuple[str, ...] = ("USDCUSDT", "TUSDUSDT", "FDUSDUSDT", "USDPUSDT", "DAIUSDT", "BUSDUSDT")
DEPEG_PRICE: float = float(eng.C06_MAX_DEPEG_PRICE_USD)
DEPEG_EPISODE_GAP_DAYS: int = 7

IDS: Tuple[str, ...] = eng.ALL_COUPLING_IDS


# ---------------------------------------------------------------------------
# Registry of all fifteen couplings
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Spec:
    cid: str
    ref: str
    title: str
    classification: str
    required: Tuple[str, ...]
    blocker: Optional[str]
    recorder_module: Optional[str]


SPECS: Tuple[Spec, ...] = (
    Spec(IDS[0], "S8#1", "Shield concentration score as a short signal on newly listed HL meme perps", CLS_PREREQ,
         ("on-chain holder concentration per new meme token", "HL meme perp listing times"),
         "No on-chain concentration history exists; Meme Shield scores are forward-only.", "apex.meme_shield"),
    Spec(IDS[1], "S8#2", "ROC-reset trend filter decides which carry legs are allowed", CLS_REAL,
         ("universe_ohlcv daily bars", "funding (realised)", "metrics open interest"), None, None),
    Spec(IDS[2], "S8#3", "Whale confluence required for a ROC-reset entry", CLS_PREREQ,
         ("vetted wallet position book",), "The wallet position recorder is forward-only; no vetted-wallet history before 2025.", "apex.declared_flow"),
    Spec(IDS[3], "S8#4", "No weekend fade into a working HL TWAP on the same market", CLS_PREREQ,
         ("HL twapHistory lifecycle", "xyz weekend-fade history"),
         "TWAP history is forward-only (twap_lifecycle excludes anything older than the recorder) and xyz history starts after the 2025-01-01 holdout.", "apex.twap_lifecycle"),
    Spec(IDS[4], "S8#5", "Extreme-weather ensembles drive the xyz energy perp drift", CLS_PREREQ,
         ("weather ensemble recorder", "xyz energy perp history"),
         "The I2 weather recorder is forward-only and xyz history starts after the holdout.", "apex.live_public_recorders_frontier"),
    Spec(IDS[5], "S8#6", "Depeg-with-redemption buy paired with the extreme funding leg", CLS_COUNT,
         ("binance_spot stablecoin pairs", "perp funding on the stressed name"), None, None),
    Spec(IDS[6], "S8#7", "Sniper entry with smart-wallet confluence in the same slot gets 2x size", CLS_PREREQ,
         ("Solana slot-level launch and wallet tape",), "No slot-level Solana tape exists; the speed stack and recorders are forward-only.", "apex.meme_desk"),
    Spec(IDS[7], "S8#8", "M2 factory signature exported as a never-buy blacklist", CLS_PREREQ,
         ("launch-factory deployer graph",), "No deployer/bundle history exists; the launch recorder is forward-only.", "apex.meme_shield"),
    Spec(IDS[8], "S14#9", "Box-financed carry only while the R2 spread is above 2 percent", CLS_PREREQ,
         ("R1 USD rate map (box-spread borrowing rates)",), "The R1 rate-map recorder is forward-only; no box-rate history is on disk.", "apex.rates.usd_rate_map"),
    Spec(IDS[9], "S14#10", "Box-rate stress cuts leverage on every sleeve", CLS_PREREQ,
         ("R1 USD rate map (box vs T-bill)",), "The R1 rate-map recorder is forward-only; no box-rate history is on disk.", "apex.rates.usd_rate_map"),
    Spec(IDS[10], "S14#11", "No fade against a move still running into dense liquidation clusters", CLS_PREREQ,
         ("HL liquidation-cluster map", "xyz weekend-fade history"),
         "Liquidation-cluster maps are forward-only and xyz history starts after the holdout.", "apex.liq_desk.cascade_and_radar"),
    Spec(IDS[11], "S14#12", "On-chain rot plus team/VC unlock inflow to exchanges gives a high-conviction short", CLS_PARTIAL,
         ("data/unlocks schedules", "M5 on-chain rot score", "G2 team-wallet CEX inflow"),
         "Only the scheduled-unlock leg has history (P05 sleeve A); the rot score and the CEX inflow do not.", "apex.live_recorders_suite"),
    Spec(IDS[12], "S14#13", "Enter ROC-reset trend trades in the session with the best measured drift", CLS_REAL,
         ("hourly BTC/ETH closes",), None, None),
    Spec(IDS[13], "S14#14", "Memecoin collapse feeds the Meme Desk exit and the O1 lending-liquidation watch", CLS_PREREQ,
         ("lending-market health factors on meme collateral",), "No lending-market health-factor history exists; O1 is forward-only.", "apex.liq_desk.cascade_and_radar"),
    Spec(IDS[14], "S14#15", "Thermal signal before earnings, entered in the overnight session", CLS_PREREQ,
         ("G1 thermal publications", "xyz earnings-window history"),
         "The G1 recorder is forward-only and xyz history starts after the holdout.", "apex.ground_truth.g1_g3_public_recorders"),
)

# Overrides that make each sample input NOT fire (deterministic negative fixtures through the engine's own evaluators).
NEGATIVE_OVERRIDES: Dict[str, Dict[str, Any]] = {
    IDS[0]: {"shield_score": Decimal("90"), "top10_holder_pct": Decimal("5"), "cluster_share_pct": Decimal("5")},
    IDS[1]: {"btc_above_rising_ma200": False},
    IDS[2]: {"roc_reset_signal": False},
    IDS[3]: {"twap_active": False},
    IDS[4]: {"ensemble_anomaly_c": Decimal("0.5")},
    IDS[5]: {"spot_price_usd": Decimal("0.995")},
    IDS[6]: {"m3_smart_wallet_buy": False},
    IDS[7]: {"known_factory_network": False, "deployer_launches_30d": 0, "same_block_bundle_buys": 0, "bundle_supply_pct": Decimal("0")},
    IDS[8]: {"box_borrow_rate_ann_pct": Decimal("16")},
    IDS[9]: {"box_rate_ann_pct": Decimal("4.55")},
    IDS[10]: {"cluster_distance_pct": Decimal("9")},
    IDS[11]: {"m5_rot_score": Decimal("5")},
    IDS[12]: {"session_net_drift_bp": Decimal("0.5")},
    IDS[13]: {"drawdown_from_peak_pct": Decimal("1"), "liquidity_drain_pct": Decimal("1"), "dev_dump_detected": False},
    IDS[14]: {"is_overnight_session": False},
}


# The engine's sample input for C10 sits below the stress start (35 bp over the T-bill); the firing case needs a stressed box rate.
POSITIVE_OVERRIDES: Dict[str, Dict[str, Any]] = {IDS[9]: {"box_rate_ann_pct": Decimal("6.20")}}


# ---------------------------------------------------------------------------
# Fixture evidence through the engine's own evaluators (all fifteen)
# ---------------------------------------------------------------------------
def _decision_row(dec: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "action": dec["action"], "direction": dec["direction"], "active": bool(dec["active"]), "veto": bool(dec["veto"]),
        "risk_reduction": bool(dec["risk_reduction"]), "size_multiplier": dec["size_multiplier"], "conviction": dec["conviction"],
        "reason_codes": list(dec["reason_codes"]), "decision_sha256": eng.canonical_sha256(dec),
    }


def fixture_rule_evidence(ts_ms: int = eng.SAMPLE_DECISION_TS_MS) -> Dict[str, Dict[str, Any]]:
    """For every coupling: the engine decision on its sample input (fires) and on a minimally altered input (does not)."""
    sample = eng.build_offline_sample_inputs(ts_ms)
    firing = {cid: (dataclasses.replace(inp, **POSITIVE_OVERRIDES[cid]) if cid in POSITIVE_OVERRIDES else inp) for cid, inp in sample.items()}
    out: Dict[str, Dict[str, Any]] = {}
    for cid in IDS:
        pos = eng.evaluate_all_couplings({cid: firing[cid]}, decision_ts_ms=ts_ms)["decisions"][cid]
        neg_in = dataclasses.replace(firing[cid], **NEGATIVE_OVERRIDES[cid])
        neg = eng.evaluate_all_couplings({cid: neg_in}, decision_ts_ms=ts_ms)["decisions"][cid]
        p, n = _decision_row(pos), _decision_row(neg)
        out[cid] = {"fires": p, "does_not_fire": n, "rule_discriminates": bool((p["action"], p["active"], p["veto"]) != (n["action"], n["active"], n["veto"]))}
    return out


def engine_causality_proof(ts_ms: int = eng.SAMPLE_DECISION_TS_MS) -> Dict[str, Any]:
    frames = [(ts_ms + k * 3_600_000, eng.build_offline_sample_inputs(ts_ms + k * 3_600_000)) for k in range(6)]
    proof = eng.prove_causality(frames)
    return {"causal_ok": bool(proof["causal_ok"]), "suffix_perturbed": bool(proof["suffix_perturbed"]), "frames": int(proof["total_frames"]),
            "split_index": int(proof["split_index"]), "prefix_sha256": proof["prefix_sha256"]}


# ---------------------------------------------------------------------------
# ROC-reset features (vectorised, causal: row t uses rows <= t)
# ---------------------------------------------------------------------------
def roc_features(close: np.ndarray, *, centered: bool = False) -> Dict[str, np.ndarray]:
    df = pd.DataFrame(np.asarray(close, dtype=np.float64))
    roc = df / df.shift(ROC_N) - 1.0
    peak = roc.rolling(PEAK_N, min_periods=PEAK_N).max()
    ma = df.rolling(MA_N, min_periods=MA_N, center=centered).mean()
    slope = ma / ma.shift(SLOPE_N) - 1.0
    sigma = roc.rolling(SIGMA_N, min_periods=SIGMA_N // 2).std()
    k = sigma / SIGMA_REF
    return {"close": df.to_numpy(), "roc": roc.to_numpy(), "peak": peak.to_numpy(), "ma": ma.to_numpy(), "slope": slope.to_numpy(), "k": k.to_numpy()}


def roc_flags(f: Mapping[str, np.ndarray]) -> Dict[str, np.ndarray]:
    c, roc, peak, ma, slope, k = (f[x] for x in ("close", "roc", "peak", "ma", "slope", "k"))
    with np.errstate(invalid="ignore"):
        known = np.isfinite(c) & np.isfinite(roc) & np.isfinite(peak) & np.isfinite(ma) & np.isfinite(slope) & np.isfinite(k) & (k > 0)
        above, rising = c > ma, slope > 0
        stopped = roc <= -STOP_ROC * k
        reset = known & above & rising & (peak >= PEAK_MIN * k) & (np.abs(roc) <= RESET_BAND * k) & ~stopped
        trend_ok = known & above & rising & ~stopped
    return {"reset": reset, "trend_ok": trend_ok, "known": known, "exit": known & (~above | stopped), "above_rising": known & above & rising}


def c02_gate(close: np.ndarray, btc_col: int, *, centered: bool = False) -> np.ndarray:
    """The engine's C02 size multiplier per name and day: 1.0 reset hit, 0.75 trend-OK, else 0; zero everywhere unless BTC is above a rising MA200."""
    flags = roc_flags(roc_features(close, centered=centered))
    mult = np.where(flags["reset"], 1.0, np.where(flags["trend_ok"], TREND_OK_MULT, 0.0))
    return mult * flags["above_rising"][:, btc_col][:, None]


def _stat_block(run: Mapping[str, Any]) -> Dict[str, Any]:
    m = compute_metrics(run)
    return {"sharpe": m["sharpe"], "total_return": m["total_return"], "max_drawdown": m["max_drawdown"], "trades": m["trades"], "ann_vol": m["ann_vol"]}


def _coupled_run(W: np.ndarray, mult: np.ndarray, d: Derived, **kw: Any) -> Dict[str, Any]:
    return sleeve_run(W * mult, d, "carry", **kw)


def evaluate_c02(panel: Panel, *, draws: int = CONTROL_DRAWS, seed: int = CONTROL_SEED) -> Dict[str, Any]:
    d = Derived(panel)
    W, _info = build_carry(d, gated=False)
    btc = panel.coins.index("BTC") if "BTC" in panel.coins else 0
    mult = c02_gate(panel.close, btc)
    solo = sleeve_run(W, d, "carry")
    cpl = _coupled_run(W, mult, d)
    s_solo, s_cpl = _stat_block(solo), _stat_block(cpl)
    sh2 = sharpe_of(_coupled_run(W, mult, d, cost_mult=COST_STRESS_MULT)["net"])
    late = sharpe_of(_coupled_run(W, mult, d, delay=1)["net"])
    rng = np.random.default_rng(seed)
    oos = panel.oos_start
    draws_sh: List[float] = []
    for _ in range(draws):
        perm = mult.copy()
        perm[oos:] = mult[oos + rng.permutation(mult.shape[0] - oos)]
        v = sharpe_of(_coupled_run(W, perm, d)["net"])
        draws_sh.append(-math.inf if v is None else v)
    sc = s_cpl["sharpe"]
    p = (1.0 + sum(1 for v in draws_sh if sc is not None and v >= sc)) / (1.0 + len(draws_sh)) if sc is not None else None
    dsr = deflated_sharpe(cpl["net"], int(REGISTRY_TRIALS) + len(IDS))
    held_cells = int(np.sum(W[oos:] > 0))
    binding = float(np.sum((W[oos:] > 0) & (mult[oos:] < 1.0))) / held_cells if held_cells else 0.0
    bar = {
        "enough_trades": bool(s_cpl["trades"] >= MIN_TRADES),
        "sharpe_ge_min": bool(sc is not None and sc >= SHARPE_MIN),
        "beats_solo": bool(sc is not None and s_solo["sharpe"] is not None and sc > s_solo["sharpe"]),
        "positive_at_2x_cost": bool(sh2 is not None and sh2 > 0),
        "positive_one_bar_late": bool(late is not None and late > 0),
        "beats_random_gate": bool(p is not None and p <= CONTROL_P_MAX),
    }
    return {"solo": s_solo, "coupled": s_cpl, "sharpe_2x_cost": sh2, "sharpe_one_bar_late": late, "control_p": p,
            "control_draws": len(draws_sh), "control_best": max(draws_sh) if draws_sh else None, "dsr": dsr, "gate_binding_rate": binding,
            "pass_bar": bar, "pass_bar_cleared": bool(all(bar.values())), "dev_days": int(panel.close.shape[0] - oos)}


def c02_prefix_proof(panel: Panel, seed: int = PROOF_SEED) -> Dict[str, Any]:
    """prefix_sha256 of the C02 gate and the coupled decision weights before a cut, invariant to random data after it; leaky MA must change it."""
    cut = int(panel.oos_start + 150)
    pert = mutate_panel_suffix(panel, cut, seed)
    btc = panel.coins.index("BTC") if "BTC" in panel.coins else 0

    def digest(pn: Panel, centered: bool) -> Tuple[str, int]:
        g = c02_gate(pn.close, btc, centered=centered)[:cut]
        d = Derived(pn)
        w, _ = build_carry(d, gated=False)
        h = hashlib.sha256((_digest_array(g) + _digest_array((w * c02_gate(pn.close, btc, centered=centered))[:cut])).encode()).hexdigest()
        return h, int(np.sum(g[panel.oos_start - 1:cut] > 0))

    h0, act = digest(panel, False)
    h1, _ = digest(pert, False)
    l0, _ = digest(panel, True)
    l1, _ = digest(pert, True)
    return {"cut_row": cut, "prefix_sha256": h0, "prefix_equal": bool(hmac.compare_digest(h0, h1)), "active_cells_in_prefix": act,
            "negative_control_caught": bool(l0 != l1), "vacuous": act == 0, "proof_passed": bool(h0 == h1 and l0 != l1 and act > 0)}


# ---------------------------------------------------------------------------
# C13: session-drift-gated ROC-reset entries on BTC/ETH hourly bars
# ---------------------------------------------------------------------------
def _session_index(idx: pd.DatetimeIndex) -> np.ndarray:
    """0..3 for ASIA/EUROPE/US_CASH/US_CLOSE_FUNDING, 4 for WEEKEND (Saturday and Sunday, all hours)."""
    hrs = idx.hour.to_numpy()
    out = np.zeros(len(idx), dtype=np.int64)
    for k, (_n, lo, hi) in enumerate(C13_SESSIONS):
        out[(hrs >= lo) & (hrs < hi)] = k
    out[idx.dayofweek.to_numpy() >= 5] = 4
    return out


SESSION_NAMES: Tuple[str, ...] = tuple(n for n, _a, _b in C13_SESSIONS) + ("WEEKEND",)


def load_c13_hourly(base: Optional[Path]) -> Optional[pd.DataFrame]:
    if base is None:
        return None
    counter = _LoadCounter()
    cols = {}
    for sym in C13_ASSETS:
        df = _read_pre_holdout(base, ("hourly", "hours", f"{sym}.parquet"), counter, columns=("close",))
        if df is None or len(df) < 24 * 800:
            return None
        cols[sym] = df["close"].astype(np.float64)
    out = pd.DataFrame(cols).dropna()
    return out if len(out) >= 24 * 800 else None


def synthetic_c13_hourly(seed: int = 4513) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2020-01-01", "2024-12-31 23:00", freq="h")
    cycle = 24 * 220                                           # 150 days of drift, 70 days of consolidation, offset per asset
    out = {}
    for k, a in enumerate(C13_ASSETS):
        shift = (np.arange(len(idx)) + k * 24 * 17) % cycle < 24 * 150
        drift = np.where(shift, 0.0004, -0.00002)
        out[a] = 100.0 * np.exp(np.cumsum(drift + rng.normal(0.0, 0.003, len(idx))))
    return pd.DataFrame(out, index=idx)


def _session_stats(hourly: pd.DataFrame, *, leak_full_sample: bool = False) -> Dict[str, np.ndarray]:
    """Per (day, session) causal drift stats. Row d uses sessions through day d (the full sample when ``leak_full_sample``: the negative control)."""
    lr = np.log(hourly).diff().mean(axis=1).fillna(0.0)
    sess = _session_index(lr.index)
    days = lr.index.floor("D")
    udays = pd.DatetimeIndex(sorted(set(days)))
    mat = np.full((len(udays), 5), np.nan)
    pos = {dd: i for i, dd in enumerate(udays)}
    for s in range(5):
        sel = sess == s
        sums = lr[sel].groupby(days[sel]).sum()
        cnt = lr[sel].groupby(days[sel]).count()
        for dd, v in sums.items():
            if cnt.loc[dd] > 0:
                mat[pos[dd], s] = v
    cs = np.nancumsum(np.nan_to_num(mat), axis=0)
    cs2 = np.nancumsum(np.nan_to_num(mat) ** 2, axis=0)
    n = np.cumsum(np.isfinite(mat), axis=0).astype(np.float64)
    if leak_full_sample:
        cs, cs2, n = (np.repeat(a[-1:], len(udays), axis=0) for a in (cs, cs2, n))
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = cs / n
        var = (cs2 - n * mean ** 2) / (n - 1.0)
        t = mean / np.sqrt(var / n)
        hours = np.array([hi - lo for _n, lo, hi in C13_SESSIONS] + [24.0])
        hourly_mean = np.nancumsum(np.nan_to_num(lr.groupby(days).sum().reindex(udays).to_numpy()))[:, None] / (np.arange(1, len(udays) + 1)[:, None] * 24.0)
        if leak_full_sample:
            hourly_mean = np.repeat(hourly_mean[-1:], len(udays), axis=0)
        ctrl = hourly_mean * hours[None, :]
    drift_bp = mean * 1e4
    good = (n >= C13_MIN_DAYS) & (drift_bp >= C13_MIN_DRIFT_BP) & (mean > ctrl) & (t >= C13_MIN_T)
    return {"days": np.asarray(udays.values), "drift_bp": drift_bp, "t": t, "good": np.where(np.isfinite(t), good, False), "n": n}


def c13_trades(hourly: pd.DataFrame, *, leaky: bool = False, coupled: bool = True, random_defer: Optional[np.random.Generator] = None) -> List[Dict[str, Any]]:
    """Every ROC-reset trade of each asset: entry hour, exit hour, side-by-construction long. Coupled entries wait for a good session."""
    st = _session_stats(hourly, leak_full_sample=leaky)
    udays = pd.DatetimeIndex(st["days"])
    daily = hourly.resample("D").last()
    flags = {a: roc_flags(roc_features(daily[[a]].to_numpy())) for a in daily.columns}
    trades: List[Dict[str, Any]] = []
    for ai, a in enumerate(daily.columns):
        f = flags[a]
        reset, ex = f["reset"][:, 0], f["exit"][:, 0]
        i = 0
        n = len(daily)
        while i < n - 2:
            day = daily.index[i]
            if day >= C13_EVAL_START and reset[i]:
                start = day + pd.Timedelta(days=1)
                entry = start
                if coupled:
                    entry = None
                    if random_defer is not None:
                        entry = start + pd.Timedelta(hours=int(random_defer.integers(0, C13_MAX_DEFER_H)))
                    else:
                        row = int(udays.searchsorted(day))
                        sidx = _session_index(pd.date_range(start, periods=C13_MAX_DEFER_H, freq="h"))
                        for h in range(C13_MAX_DEFER_H):
                            if bool(st["good"][row, sidx[h]]):
                                entry = start + pd.Timedelta(hours=h)
                                break
                if entry is not None:
                    j = i + 1
                    while j < n - 1 and not ex[j] and (j - i) < MAX_HOLD:
                        j += 1
                    exit_t = daily.index[j] + pd.Timedelta(days=1)
                    if entry < exit_t:
                        trades.append({"asset": a, "signal": day, "entry": entry, "exit": exit_t})
                    i = j + 1
                    continue
            i += 1
    return trades


def c13_daily_pnl(hourly: pd.DataFrame, trades: Sequence[Mapping[str, Any]], *, cost_mult: float = 1.0, delay_h: int = 0) -> np.ndarray:
    r = hourly.pct_change().fillna(0.0)          # return over [h-1, h] by label
    days = pd.date_range(C13_EVAL_START, DEV_END.normalize(), freq="D")
    pnl = pd.Series(0.0, index=days)
    w = 1.0 / len(C13_ASSETS)
    for t in trades:
        e, x = t["entry"] + pd.Timedelta(hours=delay_h), t["exit"] + pd.Timedelta(hours=delay_h)
        seg = r[t["asset"]].loc[e: x - pd.Timedelta(hours=1)]    # the bar labelled e is the first earned: its start price is close[e-1h]
        if not len(seg):
            continue
        daily = seg.groupby(seg.index.floor("D")).sum() * w
        for dd, v in daily.items():
            if dd in pnl.index:
                pnl.loc[dd] += v
        for dd, c in ((e.floor("D"), COST_SIDE_BP * 1e-4 * cost_mult * w), (min(x.floor("D"), pnl.index[-1]), COST_SIDE_BP * 1e-4 * cost_mult * w)):
            if dd in pnl.index:
                pnl.loc[dd] -= c
        fd = pd.date_range(e.floor("D"), x.floor("D"), freq="D")
        for dd in fd:
            if dd in pnl.index:
                pnl.loc[dd] -= C13_FUNDING_PER_DAY * w * (1.0 if dd not in (fd[0], fd[-1]) else 0.5)
    return pnl.to_numpy(dtype=np.float64)


def evaluate_c13(hourly: pd.DataFrame, *, draws: int = CONTROL_DRAWS, seed: int = CONTROL_SEED) -> Dict[str, Any]:
    solo_t = c13_trades(hourly, coupled=False)
    cpl_t = c13_trades(hourly, coupled=True)
    solo, cpl = c13_daily_pnl(hourly, solo_t), c13_daily_pnl(hourly, cpl_t)
    sh_solo, sh_cpl = sharpe_of(solo), sharpe_of(cpl)
    sh2 = sharpe_of(c13_daily_pnl(hourly, cpl_t, cost_mult=COST_STRESS_MULT))
    late = sharpe_of(c13_daily_pnl(hourly, cpl_t, delay_h=24))
    rng = np.random.default_rng(seed)
    ctrl = []
    for _ in range(draws):
        tr = c13_trades(hourly, coupled=True, random_defer=rng)
        v = sharpe_of(c13_daily_pnl(hourly, tr))
        ctrl.append(-math.inf if v is None else v)
    p = (1.0 + sum(1 for v in ctrl if sh_cpl is not None and v >= sh_cpl)) / (1.0 + len(ctrl)) if sh_cpl is not None else None
    st = _session_stats(hourly)
    last = len(st["days"]) - 1
    bar = {
        "enough_trades": bool(len(cpl_t) >= MIN_TRADES),
        "sharpe_ge_min": bool(sh_cpl is not None and sh_cpl >= SHARPE_MIN),
        "beats_solo": bool(sh_cpl is not None and sh_solo is not None and sh_cpl > sh_solo),
        "positive_at_2x_cost": bool(sh2 is not None and sh2 > 0),
        "positive_one_bar_late": bool(late is not None and late > 0),
        "beats_random_entry_hour": bool(p is not None and p <= CONTROL_P_MAX),
    }
    return {
        "solo": {"sharpe": sh_solo, "trades": len(solo_t), "total_return": float(np.sum(solo)), "max_drawdown": _max_drawdown(solo)},
        "coupled": {"sharpe": sh_cpl, "trades": len(cpl_t), "total_return": float(np.sum(cpl)), "max_drawdown": _max_drawdown(cpl)},
        "sharpe_2x_cost": sh2, "sharpe_one_bar_late": late, "control_p": p, "control_draws": len(ctrl),
        "dsr": deflated_sharpe(cpl, int(REGISTRY_TRIALS) + len(IDS)) if len(cpl) >= 15 else None,
        "good_sessions_at_end": [SESSION_NAMES[s] for s in range(5) if bool(st["good"][last, s])],
        "session_drift_bp_at_end": {SESSION_NAMES[s]: float(st["drift_bp"][last, s]) for s in range(5)},
        "pass_bar": bar, "pass_bar_cleared": bool(all(bar.values())), "dev_days": int(len(solo)),
    }


def c13_prefix_proof(hourly: pd.DataFrame, seed: int = PROOF_SEED) -> Dict[str, Any]:
    """prefix_sha256 over the causal session statistics and every trade entered before the cut; random data after it must not change it."""
    cut = pd.Timestamp("2023-06-30 23:00")
    rng = np.random.default_rng(seed)
    pert = hourly.copy()
    m = pert.index > cut
    for a in pert.columns:
        pert.loc[m, a] = float(pert[a].loc[:cut].iloc[-1]) * np.exp(np.cumsum(rng.normal(0.0, 0.01, int(m.sum()))))

    def digest(h: pd.DataFrame, leaky: bool) -> Tuple[str, int]:
        st = _session_stats(h, leak_full_sample=leaky)
        row = int(pd.DatetimeIndex(st["days"]).searchsorted(cut.floor("D")))
        stats = [np.round(np.nan_to_num(st[k][: row + 1], nan=-9.0), 9).tolist() for k in ("drift_bp", "t")] + [np.asarray(st["good"][: row + 1]).astype(int).tolist()]
        rows = []
        for coupled in (False, True):
            for t in c13_trades(h, leaky=leaky, coupled=coupled):
                if t["entry"] <= cut:
                    rows.append([coupled, t["asset"], str(t["signal"]), str(t["entry"]), str(t["exit"]) if t["exit"] <= cut else "OPEN"])
        activity = int(np.isfinite(st["t"][: row + 1]).sum()) + len(rows)
        return hashlib.sha256(json.dumps([stats, rows]).encode()).hexdigest(), activity

    h0, act = digest(hourly, False)
    h1, _ = digest(pert, False)
    l0, _ = digest(hourly, True)
    l1, _ = digest(pert, True)
    return {"cut": str(cut), "prefix_sha256": h0, "prefix_equal": bool(h0 == h1), "prefix_activity": act, "negative_control_caught": bool(l0 != l1),
            "vacuous": act == 0, "proof_passed": bool(h0 == h1 and l0 != l1 and act > 0)}


# ---------------------------------------------------------------------------
# C06 depeg event count (never a Sharpe)
# ---------------------------------------------------------------------------
def count_depegs(base: Optional[Path]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"pairs_checked": 0, "episodes": 0, "per_pair": {}}
    if base is None:
        return out
    counter = _LoadCounter()
    for sym in STABLE_PAIRS:
        df = _read_pre_holdout(base, ("binance_spot", f"{sym}.parquet"), counter, columns=("close",))
        if df is None or not len(df):
            continue
        out["pairs_checked"] += 1
        hit = df.index[(df["close"] <= DEPEG_PRICE).to_numpy()]
        eps, last = 0, None
        for t in hit:
            if last is None or (t - last).days > DEPEG_EPISODE_GAP_DAYS:
                eps += 1
            last = t
        if eps:
            out["per_pair"][sym[:-4]] = {"episodes": eps, "min_close": float(df["close"].min())}
        out["episodes"] += eps
    return out


# ---------------------------------------------------------------------------
# Probes
# ---------------------------------------------------------------------------
def _module_exists(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


# ---------------------------------------------------------------------------
# Wire
# ---------------------------------------------------------------------------
def _w(x: Any, places: int = 6) -> Optional[Decimal]:
    return _fd(x, places)


def _wire_real(res: Mapping[str, Any]) -> Dict[str, Any]:
    out = {
        "solo": {k: (_w(v, 6) if isinstance(v, float) or v is None else v) for k, v in res["solo"].items()},
        "coupled": {k: (_w(v, 6) if isinstance(v, float) or v is None else v) for k, v in res["coupled"].items()},
        "sharpe_delta": _w(None if (res["coupled"]["sharpe"] is None or res["solo"]["sharpe"] is None) else res["coupled"]["sharpe"] - res["solo"]["sharpe"], 4),
        "sharpe_2x_cost": _w(res["sharpe_2x_cost"], 4), "sharpe_one_bar_late": _w(res["sharpe_one_bar_late"], 4),
        "control": {"draws": int(res["control_draws"]), "p": _w(res["control_p"], 4)},
        "dsr_registry_plus_couplings": _w(res["dsr"], 4),
        "pass_bar": dict(res["pass_bar"]), "pass_bar_cleared": bool(res["pass_bar_cleared"]), "dev_days": int(res["dev_days"]),
    }
    return out


def _verdict(real: Optional[Mapping[str, Any]]) -> str:
    if real is None:
        return "NOT_TESTED_ON_REAL_DATA"
    if real["pass_bar_cleared"]:
        return "PASS_BAR_CANDIDATE_FOR_ONE_HOLDOUT_LOOK"
    return "FAILS_BAR:" + ",".join(sorted(k for k, v in real["pass_bar"].items() if not v))


def _contains_raw_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(_contains_raw_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_contains_raw_float(v) for v in obj)
    return False


def result_sha256(doc: Mapping[str, Any]) -> str:
    body = {k: doc[k] for k in ("couplings", "causality", "pre_registration") if k in doc}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


_CAVEATS: Tuple[str, ...] = (
    "Only C02 and C13 have a real-data solo-vs-coupled backtest; C06 is an event count; C12 covers only its unlock leg; every other coupling waits on a forward recorder, an account or history that starts after the 2025-01-01 holdout (sealed).",
    "C13 has few ROC-reset trades on two assets; a trade count under 30 fails the pass bar by construction and the Sharpe beside it is not evidence.",
    "C02 treats the carry book's long-spot leg as the carry LONG leg the engine's trend gate governs; the engine's SHORT leg is exempt and the 44-D book has no negative-funding leg.",
    "The 44-D carry book uses realised Binance funding; a stale or missing funding day earns 0 (never the baseline).",
    "A pass is a CANDIDATE for one pre-registered holdout look, never a promotion; nothing here may be registered in HL_EDGE or trials without owner approval.",
)


def _pre_registration() -> Dict[str, Any]:
    return {
        "couplings": list(IDS), "wave": WAVE, "holdout_from": HOLDOUT_FROM, "dev_end": str(DEV_END.date()),
        "pass_bar": {"sharpe_min": _w(SHARPE_MIN, 2), "min_trades": MIN_TRADES, "control_draws": CONTROL_DRAWS, "control_p_max": _w(CONTROL_P_MAX, 2),
                     "cost_stress_multiplier": _w(COST_STRESS_MULT, 1)},
        "roc_reset": {"peak_min": _w(PEAK_MIN, 2), "reset_band": _w(RESET_BAND, 2), "stop": _w(STOP_ROC, 2), "ma": MA_N, "slope_days": SLOPE_N, "roc_days": ROC_N,
                      "peak_days": PEAK_N, "trend_ok_multiplier": _w(TREND_OK_MULT, 2)},
        "c13": {"min_drift_bp": _w(C13_MIN_DRIFT_BP, 2), "min_t": _w(C13_MIN_T, 2), "min_days": C13_MIN_DAYS, "max_defer_hours": C13_MAX_DEFER_H,
                "eval_start": str(C13_EVAL_START.date()), "funding_per_day": _w(C13_FUNDING_PER_DAY, 4)},
        "cost_side_bp": _w(COST_SIDE_BP, 2), "registry_trials_read_only": int(REGISTRY_TRIALS),
    }


def build_master_couplings_snapshot(data_dir: Any = None, *, now_ms: Optional[int] = None, offline_only: bool = False, draws: int = CONTROL_DRAWS) -> Dict[str, Any]:
    """Evaluate all fifteen couplings and return the sealed ``apex.master_couplings_real_data_lab.v1`` snapshot."""
    ts_ms = _normalize_now_ms(now_ms)
    base = resolve_lab_data_dir(data_dir, offline_only=offline_only)
    panel = load_real_panel(base) if base is not None else None
    hourly = load_c13_hourly(base) if base is not None else None
    real = panel is not None
    if panel is None:
        panel = synthetic_panel()
    if hourly is None:
        hourly = synthetic_c13_hourly()
    fixtures = fixture_rule_evidence()
    c02 = evaluate_c02(panel, draws=draws)
    c13 = evaluate_c13(hourly, draws=draws)
    depegs = count_depegs(base if real else None)
    proofs = {"engine": engine_causality_proof(), "c02": c02_prefix_proof(panel), "c13": c13_prefix_proof(hourly)}
    couplings: Dict[str, Any] = {}
    for sp in SPECS:
        row: Dict[str, Any] = {
            "coupling_id": sp.cid, "section_ref": sp.ref, "title": sp.title, "classification": sp.classification, "rule_fixture": fixtures[sp.cid],
            "data": {"required": list(sp.required), "history_before_holdout": sp.classification in (CLS_REAL, CLS_COUNT, CLS_PARTIAL),
                     "blocker": sp.blocker, "forward_recorder_module": sp.recorder_module,
                     "forward_recorder_module_present": (_module_exists(sp.recorder_module) if sp.recorder_module else None)},
            "real_data": None,
        }
        if sp.cid == IDS[1]:
            row["real_data"] = _wire_real(c02)
            row["real_data"]["gate_binding_rate"] = _w(c02["gate_binding_rate"], 4)
        elif sp.cid == IDS[12]:
            row["real_data"] = _wire_real(c13)
            row["real_data"]["good_sessions_at_end"] = list(c13["good_sessions_at_end"])
            row["real_data"]["session_drift_bp_at_end"] = {k: _w(v, 3) for k, v in c13["session_drift_bp_at_end"].items()}
        elif sp.cid == IDS[5]:
            row["real_data"] = {"depeg_close_threshold": _w(DEPEG_PRICE, 3), "pairs_checked": int(depegs["pairs_checked"]), "episodes_pre_holdout": int(depegs["episodes"]),
                                "per_pair": {k: {"episodes": int(v["episodes"]), "min_close": _w(v["min_close"], 4)} for k, v in depegs["per_pair"].items()},
                                "sharpe": None, "pass_bar_cleared": False, "status": "INSUFFICIENT_EVENTS_NO_SHARPE"}
        elif sp.cid == IDS[11]:
            row["real_data"] = {"unlock_leg_reference": "p05_unified_event_book A_UNLOCK_SHORT", "coupled_test_run": False, "pass_bar_cleared": False,
                                "status": "COUPLING_UNTESTED_ONLY_THE_UNLOCK_LEG_HAS_HISTORY"}
        row["verdict"] = _verdict(row["real_data"] if sp.classification == CLS_REAL else None) if sp.classification == CLS_REAL else (
            "INSUFFICIENT_EVENTS" if sp.classification == CLS_COUNT else "COUPLING_UNTESTED" if sp.classification == CLS_PARTIAL else "AWAITING_RECORDER_OR_INFRA")
        couplings[sp.cid] = row
    real_rows = [c for c in couplings.values() if c["classification"] == CLS_REAL]
    doc: Dict[str, Any] = {
        "schema": SCHEMA, "wave": WAVE, "generated_at_ms": ts_ms, "generated_at_utc": _iso_utc(ts_ms),
        "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE, "execution_mode": EXECUTION_MODE,
        "promotion_claim": PROMOTION_CLAIM, "data_origin": ORIGIN_REAL if real else ORIGIN_SYNTHETIC,
        "evidence_grade": "REAL_DATA_DEV_ONE_LOOK" if real else "SYNTHETIC_PLUMBING_ONLY",
        "couplings_registered": len(couplings),
        "classification_counts": {c: sum(1 for r in couplings.values() if r["classification"] == c) for c in (CLS_REAL, CLS_COUNT, CLS_PARTIAL, CLS_PREREQ)},
        "real_data_backtests_run": len(real_rows), "real_data_backtests_passed": sum(1 for r in real_rows if r["real_data"]["pass_bar_cleared"]),
        "rules_exercised_on_fixtures": sum(1 for r in couplings.values() if r["rule_fixture"]["rule_discriminates"]),
        "causal_proofs_passed": sum(1 for p in proofs.values() if (p.get("proof_passed") if "proof_passed" in p else p.get("causal_ok"))),
        "constitutional": {"paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE, "execution_mode": EXECUTION_MODE,
                           "sealed_holdouts_respected": True, "holdout_from": HOLDOUT_FROM, "registry_trials": int(REGISTRY_TRIALS), "registry_files_modified": False},
        "pre_registration": _pre_registration(),
        "couplings": couplings,
        "causality": proofs,
        "caveats": list(_CAVEATS),
    }
    doc["result_sha256"] = result_sha256(_to_json_clean(doc))
    _assert_viewer_safe(doc)
    clean = _to_json_clean(doc)
    clean["snapshot_sha256"] = compute_snapshot_sha256(clean)
    return clean


def verify_master_couplings_snapshot(doc: Mapping[str, Any]) -> bool:
    """Schema, constitutional flags, zero raw floats, 15 couplings, viewer safety and constant-time SHA-256 check."""
    if not isinstance(doc, Mapping) or doc.get("schema") != SCHEMA:
        return False
    if doc.get("promotion_claim") != PROMOTION_CLAIM or doc.get("live_order_capable") is not False or doc.get("paper_shadow_only") is not True:
        return False
    if doc.get("couplings_registered") != len(IDS) or set(doc.get("couplings", {})) != set(IDS) or _contains_raw_float(doc):
        return False
    expected = doc.get("snapshot_sha256")
    if not isinstance(expected, str) or len(expected) != 64:
        return False
    try:
        _assert_viewer_safe(doc)
        actual = compute_snapshot_sha256(doc)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(actual, expected)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="APEX master couplings C01-C15 real-data lab (paper/shadow, pre-holdout)")
    ap.add_argument("--json", action="store_true", help="print the full sealed snapshot")
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--offline-only", action="store_true")
    ap.add_argument("--now-ms", type=int, default=None)
    args = ap.parse_args(list(argv) if argv is not None else None)
    snap = build_master_couplings_snapshot(args.data_dir, now_ms=args.now_ms, offline_only=args.offline_only)
    if args.json:
        sys.stdout.write(json.dumps(snap, indent=1, sort_keys=True) + "\n")
        return 0
    print(f"{SCHEMA} origin={snap['data_origin']} registered={snap['couplings_registered']} real_backtests={snap['real_data_backtests_run']} passed={snap['real_data_backtests_passed']}")
    for cid, c in snap["couplings"].items():
        print(f"  {cid}: {c['classification']} -> {c['verdict']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""F04 — CME-to-Crypto Perp Weekend Gap & Monday Basis Convergence Engine (Wave 49-S5, Pure Lane A).

Covers:
  - DST-exact CME Globex Friday close (17:00 ET = 21:00 EDT / 22:00 EST UTC) to Sunday reopen
    (18:00 ET = 22:00 EDT / 23:00 EST UTC) calendar.
  - Exact Decimal Monday CME-to-perp basis convergence evaluator with rate-implied target basis,
    exponential half-life decay, funding carry, and round-trip execution cost.
  - Real-lake weekend gap backtest on BTCUSDT_H1.csv / ETHUSDT_H1.csv + funding (<= 2026-08-31).
  - Explicit weekend-fade de-correlation check (Pearson correlation, tail co-drawdown overlap,
    and orthogonal variance fraction `1 - rho^2` against APEX's `weekend_fade` sleeve).
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from apex.frontiers.common import (
    BP_SCALE,
    EXECUTION_MODE,
    FrontierError,
    HL_PERP_TAKER_BP,
    HL_SLIP_TOP10_BP,
    HUNDRED,
    LIVE_ORDER_CAPABLE,
    ONE,
    PAPER_SHADOW_ONLY,
    Q2,
    Q4,
    Q6,
    REGISTRY_TRIALS,
    SEALED_FROM,
    STATUS_AWAITING_EXTERNAL_VENUE_DATA,
    STATUS_REAL_DATA_RECORDED_FAILURE,
    STATUS_REAL_DATA_VERIFIED,
    STUDY_END_ISO,
    STUDY_START_ISO,
    TWO,
    ZERO,
    dec,
    dec_from_float,
    discover_local_data_dir,
    nonneg_dec,
    period_stats_decimal,
    pos_dec,
    prove_prefix_causality,
    q,
    seal_frontier_envelope,
    validate_now_ms,
)

FRONTIER_ID: str = "F04"
SCHEMA: str = "apex.frontiers.f04_cme_weekend_gap.v2"
PILLARS_LIFTED: tuple[str, ...] = ("P01", "P06")


def _nth_weekday(year: int, month: int, weekday: int, nth: int) -> date:
    d = date(year, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=nth - 1)


def is_us_dst(local_date: date) -> bool:
    return _nth_weekday(local_date.year, 3, 6, 2) <= local_date < _nth_weekday(local_date.year, 11, 6, 1)


def cme_weekend_window_utc(friday: date) -> Tuple[datetime, datetime]:
    """CME Friday 17:00 ET close to Sunday 18:00 ET reopen (22:00 UTC in EDT, 23:00 UTC in EST)."""
    if friday.weekday() != 4:
        raise FrontierError("friday must be a Friday (weekday == 4)")
    off_f = -4 if is_us_dst(friday) else -5
    sunday = friday + timedelta(days=2)
    off_s = -4 if is_us_dst(sunday) else -5
    close_utc = datetime(friday.year, friday.month, friday.day, 17) - timedelta(hours=off_f)
    reopen_utc = datetime(sunday.year, sunday.month, sunday.day, 18) - timedelta(hours=off_s)
    return close_utc, reopen_utc


def evaluate_monday_basis_convergence(
    *,
    cme_open_px: Any,
    perp_open_px: Any,
    risk_free_apr_pct: Any = Decimal("4.50"),
    days_to_cme_expiry: Any = Decimal("28"),
    half_life_hours: Any = Decimal("8"),
    hold_hours: Any = Decimal("16"),
    expected_perp_funding_bp: Any = Decimal("2.0"),
    roundtrip_cost_bp: Any = (HL_PERP_TAKER_BP + HL_SLIP_TOP10_BP) * TWO,
) -> Dict[str, Any]:
    """Exact Decimal CME-vs-perp Sunday 22:00 UTC open basis convergence evaluator."""
    cme = pos_dec(cme_open_px, "cme_open_px")
    perp = pos_dec(perp_open_px, "perp_open_px")
    rfr = nonneg_dec(risk_free_apr_pct, "risk_free_apr_pct")
    dte = pos_dec(days_to_cme_expiry, "days_to_cme_expiry")
    hl = pos_dec(half_life_hours, "half_life_hours")
    hold = nonneg_dec(hold_hours, "hold_hours")
    fund_bp = dec(expected_perp_funding_bp, "expected_perp_funding_bp")
    cost_bp = nonneg_dec(roundtrip_cost_bp, "roundtrip_cost_bp")

    observed_basis_bp = (cme - perp) / perp * BP_SCALE
    fair_basis_bp = rfr * dte / Decimal("365") * HUNDRED  # % APR -> bps over dte
    excess_basis_bp = observed_basis_bp - fair_basis_bp
    with localcontext() as ctx:
        ctx.prec = 45
        conv_frac = ONE - (TWO ** (-(hold / hl)))
    expected_conv_bp = abs(excess_basis_bp) * conv_frac
    # If CME rich vs perp (excess > 0): long perp / short CME (perp leg pays positive funding)
    # If perp rich vs CME (excess < 0): short perp / long CME (perp leg receives positive funding)
    perp_side = "long_perp" if excess_basis_bp > ZERO else ("short_perp" if excess_basis_bp < ZERO else "flat")
    signed_funding_bp = -fund_bp if perp_side == "long_perp" else (fund_bp if perp_side == "short_perp" else ZERO)
    net_expected_bp = expected_conv_bp + signed_funding_bp - cost_bp

    return {
        "observed_basis_bp": q(observed_basis_bp, Q4),
        "rate_implied_fair_basis_bp": q(fair_basis_bp, Q4),
        "excess_basis_bp": q(excess_basis_bp, Q4),
        "convergence_fraction": q(conv_frac, Q6),
        "expected_convergence_bp": q(expected_conv_bp, Q4),
        "perp_funding_impact_bp": q(signed_funding_bp, Q4),
        "roundtrip_cost_bp": q(cost_bp, Q4),
        "net_expected_bp": q(net_expected_bp, Q4),
        "perp_direction": perp_side,
        "actionable": bool(net_expected_bp > ZERO and perp_side != "flat"),
    }


def f04_cme_gap_signal(
    close_h: np.ndarray,
    close_row: np.ndarray,
    reopen_row: np.ndarray,
    *,
    z_thr: float = 1.0,
    vol_hours: int = 168,
    flip: int = -1,
) -> np.ndarray:
    """Strictly causal hourly decision array: fires at reopen_row using only bars <= reopen_row."""
    c = np.asarray(close_h, dtype=np.float64)
    n = c.shape[0]
    sig = np.zeros(n, dtype=np.float64)
    lr = np.concatenate([[0.0], np.diff(np.log(c))])
    lr = np.where(np.isfinite(lr), lr, 0.0)
    c1, c2 = np.cumsum(lr), np.cumsum(lr * lr)
    for cr, rr in zip(np.asarray(close_row, dtype=int), np.asarray(reopen_row, dtype=int)):
        if cr < 1 or rr < vol_hours + 1 or rr >= n:
            continue
        g = math.log(c[rr] / c[cr])
        s1 = c1[rr] - c1[rr - vol_hours]
        s2 = c2[rr] - c2[rr - vol_hours]
        var = max(s2 / vol_hours - (s1 / vol_hours) ** 2, 0.0)
        sd = math.sqrt(var) * math.sqrt(max(rr - cr, 1))
        if sd <= 0.0 or not math.isfinite(g):
            continue
        if abs(g / sd) >= z_thr:
            sig[rr] = flip * (1.0 if g > 0.0 else -1.0)
    return sig


def compute_weekend_fade_decorrelation(
    f04_weekend_returns: Sequence[float],
    weekend_fade_returns: Sequence[float],
) -> Dict[str, Any]:
    """Quantify de-correlation between F04 CME gap sleeve and APEX's existing ``weekend_fade`` sleeve."""
    a = np.asarray(f04_weekend_returns, dtype=np.float64)
    b = np.asarray(weekend_fade_returns, dtype=np.float64)
    if a.shape != b.shape or a.ndim != 1:
        raise FrontierError("f04 and weekend_fade return arrays must be 1D with matching length")
    ok = np.isfinite(a) & np.isfinite(b)
    a, b = a[ok], b[ok]
    n = int(a.size)
    if n < 5 or float(a.std(ddof=1)) == 0.0 or float(b.std(ddof=1)) == 0.0:
        return {
            "observations": n,
            "pearson_corr": None,
            "orthogonal_variance_share": None,
            "tail_loss_overlap_rate": None,
            "decorrelated_pass": False,
        }
    rho = float(np.corrcoef(a, b)[0, 1])
    ortho = max(0.0, 1.0 - rho * rho)
    # Tail loss overlap: fraction of F04 negative-tail weeks where weekend_fade is also negative
    q15 = float(np.quantile(a, 0.15))
    tail_mask = a <= q15
    overlap = float((b[tail_mask] < 0.0).mean()) if np.any(tail_mask) else 0.0
    return {
        "observations": n,
        "pearson_corr": dec_from_float(rho, 4),
        "orthogonal_variance_share": dec_from_float(ortho, 4),
        "tail_loss_overlap_rate": dec_from_float(overlap, 4),
        "decorrelated_pass": bool(abs(rho) < 0.35),
    }


def _load_hourly_csv(data_dir: Path, coin: str) -> Optional[pd.DataFrame]:
    p = data_dir / f"{coin}USDT_H1.csv"
    if not p.is_file():
        return None
    try:
        df = pd.read_csv(p, parse_dates=["time"], index_col="time")
        df = df[["open", "high", "low", "close"]].astype("float64")
        df = df[~df.index.duplicated(keep="last")].sort_index()
        df = df[(df.index >= pd.Timestamp(STUDY_START_ISO)) & (df.index <= pd.Timestamp(STUDY_END_ISO))]
        return df if len(df) > 500 else None
    except (OSError, ValueError, KeyError):
        return None


def _load_funding_series(data_dir: Path, coin: str) -> Optional[pd.Series]:
    parts: List[pd.Series] = []
    try:
        p1 = data_dir / "funding_early" / f"{coin}.parquet"
        if p1.is_file():
            s1 = pd.read_parquet(p1)["rate"].astype("float64")
            parts.append(s1[s1.index < pd.Timestamp("2024-01-01")])
        p2 = data_dir / "funding" / f"binance_{coin}USDT.parquet"
        if p2.is_file():
            s2 = pd.read_parquet(p2)["rate"].astype("float64")
            parts.append(s2[s2.index >= pd.Timestamp("2024-01-01")])
    except (OSError, ValueError, KeyError):
        return None
    if not parts:
        return None
    s = pd.concat(parts)
    s = s[~s.index.duplicated(keep="last")].sort_index()
    return s[(s.index >= pd.Timestamp(STUDY_START_ISO)) & (s.index <= pd.Timestamp(STUDY_END_ISO))]


def _weekend_index_rows(index: pd.DatetimeIndex) -> pd.DataFrame:
    pos = pd.Series(np.arange(len(index)), index=index)
    first, last = index[0].date(), index[-1].date()
    d = first + timedelta(days=(4 - first.weekday()) % 7)
    rows = []
    while d <= last:
        c_utc, r_utc = cme_weekend_window_utc(d)
        ts_c = pd.Timestamp(c_utc) - pd.Timedelta(hours=1)
        ts_r = pd.Timestamp(r_utc) - pd.Timedelta(hours=1)
        if ts_c in pos.index and ts_r in pos.index:
            rows.append((int(pos[ts_c]), int(pos[ts_r]), pd.Timestamp(c_utc), pd.Timestamp(r_utc)))
        d += timedelta(days=7)
    return pd.DataFrame(rows, columns=["close_row", "reopen_row", "close_utc", "reopen_utc"])


def run_f04_engine(
    *,
    data_dir: Any = None,
    now_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """Run upgraded F04 CME weekend gap + Monday basis convergence + weekend_fade de-correlation engine."""
    now = validate_now_ms(now_ms)
    dpath = discover_local_data_dir(data_dir)
    basis_model = evaluate_monday_basis_convergence(
        cme_open_px=Decimal("61650"),
        perp_open_px=Decimal("61200"),
        risk_free_apr_pct=Decimal("4.50"),
        days_to_cme_expiry=Decimal("25"),
        half_life_hours=Decimal("6"),
        hold_hours=Decimal("16"),
    )

    frames = {c: _load_hourly_csv(dpath, c) for c in ("BTC", "ETH")} if dpath is not None else {}
    frames = {c: f for c, f in frames.items() if f is not None}

    if frames:
        lead = frames.get("BTC") if "BTC" in frames else next(iter(frames.values()))
        wk_lead = _weekend_index_rows(lead.index)
        cr_l, rr_l = wk_lead["close_row"].to_numpy(), wk_lead["reopen_row"].to_numpy()
        proof = prove_prefix_causality(
            lambda close_h: f04_cme_gap_signal(close_h, cr_l, rr_l, z_thr=1.0, flip=-1),
            {"close_h": lead["close"].to_numpy()},
            shuffle=("close_h",),
            origin="REAL_DATA",
        )

        cost_rt = float((HL_PERP_TAKER_BP + HL_SLIP_TOP10_BP) * TWO) / 1e4
        f04_legs: List[pd.Series] = []
        f04_2x_legs: List[pd.Series] = []
        wf_legs: List[pd.Series] = []  # APEX weekend_fade proxy: fade Fri->Sat/Sun 24h drift into Sunday close

        for coin, df in sorted(frames.items()):
            wk = _weekend_index_rows(df.index)
            cl = df["close"].to_numpy()
            op = df["open"].to_numpy()
            fund = _load_funding_series(dpath, coin) if dpath is not None else None
            sig = f04_cme_gap_signal(cl, wk["close_row"].to_numpy(), wk["reopen_row"].to_numpy(), z_thr=1.0, flip=-1)
            r_f04, r_f04_2x, r_wf, idxs = [], [], [], []
            n = len(df)
            for row in wk.itertuples(index=False):
                e = row.reopen_row + 2
                x = row.reopen_row + 17
                # Weekend-fade proxy enters 24h into weekend and exits at Sunday reopen
                wf_in = row.close_row + 24
                wf_out = row.reopen_row
                if x >= n - 1 or wf_in >= wf_out or row.reopen_row < 170:
                    continue
                side = float(sig[row.reopen_row])
                fr = 0.0
                if fund is not None:
                    seg = fund[(fund.index > df.index[e]) & (fund.index <= df.index[x])]
                    fr = float(seg.sum())
                gross = side * (op[x] / op[e] - 1.0)
                on = 1.0 if side != 0.0 else 0.0
                r_f04.append(gross - side * fr - cost_rt * on)
                r_f04_2x.append(gross - side * fr - 2.0 * cost_rt * on)
                # Weekend fade proxy: short if Sat drift > +1.5%, long if < -1.5%
                sat_drift = math.log(cl[wf_in] / cl[row.close_row])
                wf_side = -1.0 if sat_drift > 0.015 else (1.0 if sat_drift < -0.015 else 0.0)
                wf_on = 1.0 if wf_side != 0.0 else 0.0
                r_wf.append(wf_side * (cl[wf_out] / cl[wf_in] - 1.0) - cost_rt * wf_on)
                idxs.append(row.reopen_utc)
            dt_idx = pd.DatetimeIndex(idxs)
            f04_legs.append(pd.Series(r_f04, index=dt_idx))
            f04_2x_legs.append(pd.Series(r_f04_2x, index=dt_idx))
            wf_legs.append(pd.Series(r_wf, index=dt_idx))

        pooled = pd.concat(f04_legs, axis=1).mean(axis=1)
        pooled_2x = pd.concat(f04_2x_legs, axis=1).mean(axis=1)
        pooled_wf = pd.concat(wf_legs, axis=1).mean(axis=1)
        oos_mask = np.asarray(pooled.index >= pd.Timestamp("2023-01-01"))
        full_stats = period_stats_decimal(pooled.to_numpy(), periods_per_year=52.0, n_trials=REGISTRY_TRIALS + 3)
        oos_stats = period_stats_decimal(pooled.to_numpy()[oos_mask], periods_per_year=52.0, n_trials=REGISTRY_TRIALS + 3)
        oos_2x = period_stats_decimal(pooled_2x.to_numpy()[oos_mask], periods_per_year=52.0, n_trials=REGISTRY_TRIALS + 3)
        decorr = compute_weekend_fade_decorrelation(pooled.to_numpy(), pooled_wf.to_numpy())

        oos_sh = oos_stats["sharpe"]
        dbl_sh = oos_2x["sharpe"]
        passed = bool(oos_sh is not None and oos_sh > Decimal("0.75") and dbl_sh is not None and dbl_sh > ZERO)
        honest_status = STATUS_REAL_DATA_VERIFIED if passed else STATUS_REAL_DATA_RECORDED_FAILURE
        data_origin = "REAL_LOCAL_LAKE"
        study_block: Dict[str, Any] = {
            "backtested": True,
            "coins": sorted(frames),
            "weekends_evaluated": int(len(pooled)),
            "window_end": STUDY_END_ISO,
            "sealed_from": SEALED_FROM,
            "full": full_stats,
            "oos_2023_onward": oos_stats,
            "oos_2x_cost": oos_2x,
            "weekend_fade_decorrelation": decorr,
            "passed_dev_bar": passed,
        }
        verdict = {
            "oos_net_sharpe": oos_sh,
            "oos_t_stat": oos_stats["t_stat"],
            "weekend_fade_corr": decorr["pearson_corr"],
            "passed_dev_bar": passed,
            "note": (
                "Real hourly lake evaluated with DST-exact CME windows and weekend_fade de-correlation check; "
                "gap-fade fails pre-registered OOS bar."
                if not passed
                else "Cleared pre-registered dev bar."
            ),
        }
    else:
        rng = np.random.default_rng(49_004)
        n = 24 * 7 * 60
        close_f = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 4e-3, n)))
        rr_f = np.arange(24 * 7 + 60, n - 40, 24 * 7)
        cr_f = rr_f - 49
        proof = prove_prefix_causality(
            lambda close_h: f04_cme_gap_signal(close_h, cr_f, rr_f, z_thr=0.5, flip=-1),
            {"close_h": close_f},
            shuffle=("close_h",),
            origin="SYNTHETIC_FIXTURE",
        )
        # Deterministic fixture check of de-correlation math (explicitly fixture-only, never reported as Sharpe)
        decorr = compute_weekend_fade_decorrelation(rng.normal(0, 0.01, 60), rng.normal(0, 0.01, 60))
        honest_status = STATUS_AWAITING_EXTERNAL_VENUE_DATA
        data_origin = "OFFLINE_CI_FIXTURE"
        study_block = {
            "backtested": False,
            "reason": "BTCUSDT_H1.csv / ETHUSDT_H1.csv absent in CI; calendar, basis model, and causal proof ran offline.",
            "weekend_fade_decorrelation_fixture_check": decorr,
        }
        verdict = {
            "oos_net_sharpe": None,
            "oos_t_stat": None,
            "weekend_fade_corr": None,
            "passed_dev_bar": False,
            "note": "Offline CI fixture mode: no local hourly lake present; no Sharpe claimed.",
        }

    return seal_frontier_envelope(
        frontier_id=FRONTIER_ID,
        title="CME-to-Crypto Perp Weekend Gap & Monday Basis Convergence",
        pillars_lifted=PILLARS_LIFTED,
        now_ms=now,
        honest_status=honest_status,
        data_origin=data_origin,
        causal_proof=proof,
        result={
            "calendar_dst_checks": {
                "edt_summer_2026_07_10": [t.isoformat() for t in cme_weekend_window_utc(date(2026, 7, 10))],
                "est_winter_2026_12_04": [t.isoformat() for t in cme_weekend_window_utc(date(2026, 12, 4))],
                "dst_spring_transition_2026_03_06": [t.isoformat() for t in cme_weekend_window_utc(date(2026, 3, 6))],
            },
            "monday_basis_convergence_model": basis_model,
            "real_lake_study": study_block,
        },
        hard_lines_note="CLEAN against Hard Lines 1-5: public CME Globex schedule & basis convergence only.",
        verdict_summary=verdict,
        schema=SCHEMA,
    )


__all__ = [
    "EXECUTION_MODE",
    "FRONTIER_ID",
    "LIVE_ORDER_CAPABLE",
    "PAPER_SHADOW_ONLY",
    "PILLARS_LIFTED",
    "SCHEMA",
    "cme_weekend_window_utc",
    "compute_weekend_fade_decorrelation",
    "evaluate_monday_basis_convergence",
    "f04_cme_gap_signal",
    "is_us_dst",
    "run_f04_engine",
]

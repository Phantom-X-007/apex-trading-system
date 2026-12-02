"""APEX Wave 23 — 1-Click Client-Branded Monthly LP Statement & Fund Accounting Export.

Generates:
1. `render_monthly_lp_html(root)` -> Self-contained, zero-CDN, address-masked, print/PDF-ready
   Monthly LP Investor Statement styled 1:1 to `APEX_Private_Allocation_Brief.pdf` (matte carbon
   obsidian `#07080a` + molten signal orange `#ff6a2b` + crisp `@media print` sheet).
2. `build_monthly_lp_csv_rows(root)` -> Structured fund-administrator accounting reconciliation
   rows for `GET /export/monthly_lp_pack.csv` (strictly owner-only, CSV-injection safe).

Strictly read-only, zero secrets, zero raw wallet addresses, zero host paths, RFC-8259 safe.

Wave 41-D additions:
* Every dynamic string passes ``scrub_text``: ``0x`` addresses/keys are masked (first six + last four, as the portfolio
  page shows them), and ``state/`` paths, drive-letter paths, home-directory paths and ``<apex>`` roots become
  ``[path withheld]``. HTML text and CSV cells share the one scrubber.
* Honest provenance: ``REAL_PC_DATA`` (computed from market data stored on this PC), ``OFFLINE_MODEL`` (deterministic CI
  benchmark / sample figures, not market data), ``MIXED_REAL_AND_OFFLINE``, ``INSUFFICIENT_DATA`` or ``NOT_ON_DISK``.
  Neither real-PC nor offline-model figures are live funded trading.
* A "Causal Out-of-Sample Evidence" card (and ``OOS_EVIDENCE`` CSV rows) built from ``state/max_profit_cherry_pick.json``
  and ``state/strategy_performance_ledger.json`` through the viewer-safe allowlist loaders in ``apex.app.data``, ONLY when
  those files are on disk and valid. Nothing is estimated for a missing file; the on-disk NAV curve is sampled (about every
  ten days), so no monthly return table is printed: months are never interpolated or invented.
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import html
import io
import json
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import brand as BR


_ADDR_KEY_RE = re.compile(r"0[xX][0-9a-fA-F]{40,}")
_URL_RE = re.compile(r"https?://[^\s<>\"']+|javascript\s*:[^\s<>\"']*", re.IGNORECASE)
_SECRET_TOK_RE = re.compile(r"\b(?:Bearer\s+\S+|sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16})\b", re.IGNORECASE)
_HEX_ACCENT_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_CSV_NUMERIC_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?%?$")
_PATH_TAIL = r"[^\s<>\"']*"
_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]" + _PATH_TAIL)
_STATE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])(?:\.{0,2}[\\/])?(?i:state)[\\/]" + _PATH_TAIL)
_UNIX_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])/(?:Users|home|root|var|etc|tmp|opt|srv|mnt)/" + _PATH_TAIL)
_APEX_ROOT_RE = re.compile(r"<apex>" + _PATH_TAIL)
PATH_WITHHELD = "[path withheld]"


def _safe_hex_accent(raw: Any, fallback: str = "#ff6a2b") -> str:
    """Validate CSS accent hex strictly so untrusted brand config cannot inject CSS/URLs."""
    text = str(raw or "").strip()
    return text.lower() if _HEX_ACCENT_RE.fullmatch(text) else fallback


def scrub_text(val: Any) -> str:
    """Text safe for an LP document: 0x addresses/keys masked, secrets/URLs and internal paths withheld."""
    text = "" if val is None else str(val)
    text = _ADDR_KEY_RE.sub(lambda m: m.group(0)[:6] + "…" + m.group(0)[-4:], text)
    text = _SECRET_TOK_RE.sub("[redacted]", text)
    text = _URL_RE.sub("[url withheld]", text)
    for rx in (_APEX_ROOT_RE, _WIN_PATH_RE, _STATE_PATH_RE, _UNIX_PATH_RE):
        text = rx.sub(PATH_WITHHELD, text)
    return text


def sanitize_csv_cell(val: Any) -> str:
    """Scrub secrets/paths/addresses and neutralize spreadsheet formula injection (=, +, -, @, TAB, CR)."""
    text = scrub_text(val).replace("\r", " ").replace("\n", " ")
    if text and text[0] in ("=", "+", "-", "@", "\t") and not _CSV_NUMERIC_RE.fullmatch(text):
        text = "'" + text
    return text


def _esc(val: Any) -> str:
    return html.escape(scrub_text(val), quote=True)


def _fmt_usd(val: Any) -> str:
    try:
        n = float(val)
        return f"-${abs(n):,.2f}" if n < 0 else f"${n:,.2f}"
    except (TypeError, ValueError):
        return "—"


def _fmt_pct(val: Any, signed: bool = True) -> str:
    try:
        n = float(val)
        if signed:
            return f"{'+' if n > 0 else '-' if n < 0 else ''}{abs(n):.2f}%"
        return f"{abs(n):.2f}%"
    except (TypeError, ValueError):
        return "—"


def _num(val: Any) -> Optional[float]:
    """A finite number from val, or None. Booleans, None, blanks and non-numeric text are not numbers."""
    if isinstance(val, bool) or val is None:
        return None
    try:
        n = float(val)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def _txt(val: Any) -> str:
    """CSV cell text for a value that may be absent: absent stays empty, never a placeholder number."""
    return "" if val is None else scrub_text(val)


def _row(section: str, item: str, metric: str, value: Any, provenance: str, audit_hash: Any = "") -> Dict[str, Any]:
    """One accounting row. Provenance and audit hash describe the value's own source, and are empty when the value is absent."""
    v = _txt(value)
    present = v != ""
    return {
        "section": scrub_text(section),
        "item": scrub_text(item),                      # every text cell goes through the one scrubber, not just the value
        "metric": scrub_text(metric),
        "value": v,
        "provenance": scrub_text(provenance) if present else "",
        "audit_hash": _txt(audit_hash) if present else "",
    }


def _forward_book(gm: Dict[str, Any]) -> Dict[str, Any]:
    fpb = gm.get("forward_paper_book")
    return fpb if isinstance(fpb, dict) and fpb.get("available") is True else {}


# ------------------------------------------------------------------------------------------------ provenance & OOS evidence
PROV_REAL_PC = "REAL_PC_DATA"
PROV_OFFLINE_MODEL = "OFFLINE_MODEL"
PROV_MIXED = "MIXED_REAL_AND_OFFLINE"
PROV_INSUFFICIENT = "INSUFFICIENT_DATA"
PROV_NOT_ON_DISK = "NOT_ON_DISK"
PROV_UNCLASSIFIED = "UNCLASSIFIED"

_REAL_ORIGINS = frozenset({"LOCAL_REAL_PARQUET", "LOCAL_PARQUET", "local_verified", "live_public"})
_OFFLINE_ORIGINS = frozenset({"CI_DETERMINISTIC_BENCHMARK", "degraded_clean_ci", "offline_sample"})
_PROV_TEXT = {
    PROV_REAL_PC: "computed from market data stored on this PC (paper/shadow, not live funded trading)",
    PROV_OFFLINE_MODEL: "deterministic offline model or CI benchmark, not market data",
    PROV_MIXED: "part real-PC data, part offline model",
    PROV_INSUFFICIENT: "local data was insufficient; figures fail closed",
    PROV_NOT_ON_DISK: "evidence files are not on disk; nothing is shown or estimated",
    PROV_UNCLASSIFIED: "data origin could not be classified",
}
_OOS_PORTFOLIO_FIELDS = ("portfolio_id", "label", "oos_sharpe", "cagr_pct", "max_dd_pct", "cost_stress_2x_sharpe",
                         "tradeable_oos_verified", "in_sample_tag", "verdict")


def classify_origin(origin: Any) -> str:
    """Honest provenance class of a snapshot's ``data_origin`` (unknown origins are never promoted to real data)."""
    o = origin if isinstance(origin, str) else ""
    if o in _REAL_ORIGINS:
        return PROV_REAL_PC
    if o in _OFFLINE_ORIGINS:
        return PROV_OFFLINE_MODEL
    if o == "MIXED_LOCAL_REAL_AND_CI_BENCHMARK":
        return PROV_MIXED
    if o == "LOCAL_DATA_INSUFFICIENT_FAIL_CLOSED":
        return PROV_INSUFFICIENT
    return PROV_UNCLASSIFIED


def _combine_provenance(classes: List[str]) -> str:
    if not classes:
        return PROV_NOT_ON_DISK
    uniq = set(classes)
    if len(uniq) == 1:
        return classes[0]
    if uniq <= {PROV_REAL_PC, PROV_OFFLINE_MODEL, PROV_MIXED}:
        return PROV_MIXED
    return PROV_UNCLASSIFIED


def _iso_from_ms(ms: Any) -> Optional[str]:
    n = _num(ms)
    if n is None or n <= 0:
        return None
    try:
        return dt.datetime.fromtimestamp(n / 1000.0, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def _collect_oos_evidence(root: Path) -> Dict[str, Any]:
    """Causal OOS metrics from the two real-data snapshots, via the viewer-safe allowlist loaders; fail-closed.

    Missing, invalid, or live-capable files yield ``available = False`` for that source. Nothing is estimated.
    """
    empty_src: Dict[str, Any] = {"available": False, "status": PROV_NOT_ON_DISK}
    out: Dict[str, Any] = {"available": False, "provenance": PROV_NOT_ON_DISK, "cherry_pick": dict(empty_src), "ledger": dict(empty_src)}
    try:
        from . import data as D

        cp = D.max_profit_cherry_pick_snapshot(Path(root) / "state" / "max_profit_cherry_pick.json")
        sl = D.strategy_performance_ledger_snapshot(Path(root) / "state" / "strategy_performance_ledger.json")
    except Exception:
        return out

    classes: List[str] = []
    if isinstance(cp, dict) and cp.get("available") is True and cp.get("live_order_capable") is False:
        ports = cp.get("portfolios") if isinstance(cp.get("portfolios"), dict) else {}
        audit = cp.get("overfit_audit") if isinstance(cp.get("overfit_audit"), dict) else {}
        win = cp.get("window") if isinstance(cp.get("window"), dict) else {}
        cls = classify_origin(cp.get("data_origin"))
        classes.append(cls)
        out["cherry_pick"] = {
            "available": True,
            "status": str(cp.get("status") or ""),
            "provenance": cls,
            "data_origin": str(cp.get("data_origin") or ""),
            "as_of_utc": _iso_from_ms(cp.get("as_of_ms")),
            "sha12": cp.get("sha12") if cp.get("hashed") is True else None,
            "window": {k: win.get(k) for k in ("oos_start_utc", "oos_end_utc", "oos_days", "fold_count", "purge_days")},
            "portfolios": [{k: pf.get(k) for k in _OOS_PORTFOLIO_FIELDS} for pf in ports.values() if isinstance(pf, dict)],
            "overfit_audit": {k: audit.get(k) for k in ("honest_promotion_verdict", "firm_trial_dsr", "cscv_pbo",
                                                        "oos_retention_ratio", "effective_trials_total")},
        }
    if isinstance(sl, dict) and sl.get("available") is True and sl.get("live_order_capable") is False:
        summ = sl.get("summary") if isinstance(sl.get("summary"), dict) else {}
        cls = classify_origin(sl.get("data_origin"))
        classes.append(cls)
        out["ledger"] = {
            "available": True,
            "status": str(sl.get("status") or ""),
            "provenance": cls,
            "data_origin": str(sl.get("data_origin") or ""),
            "as_of_utc": _iso_from_ms(sl.get("as_of_ms")),
            "sha12": sl.get("sha12") if sl.get("hashed") is True else None,
            "row_count": summ.get("row_count"),
            "rows_with_numeric_sharpe": summ.get("rows_with_numeric_sharpe"),
            "by_data_provenance": dict(summ.get("by_data_provenance") or {}),
        }
    out["available"] = bool(classes)
    out["provenance"] = _combine_provenance(classes)
    return out


def _collect_lp_snapshot(root: Path) -> Dict[str, Any]:
    from . import apex2_data as A2

    br = BR.config(root / "state" / "app" / "brand.json")
    # Always load with viewer role so raw wallet addresses, host roots, and owner secrets are scrubbed
    gm = A2._load_grand_main_live_cockpit(root, role="viewer", total_system_wait_s=0.0)
    now = dt.datetime.now(dt.timezone.utc)
    month_label = now.strftime("%B %Y")
    snap = {
        "generated_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "statement_period": month_label,
        "brand": br,
        "grand_main": gm,
        "oos_evidence": _collect_oos_evidence(root),
    }
    digest = hashlib.sha256(
        json.dumps(snap, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
    snap["statement_sha256"] = digest
    return snap


def _oos_csv_rows(ev: Dict[str, Any]) -> List[Dict[str, Any]]:
    """OOS_EVIDENCE accounting rows: one status row, plus metric rows ONLY for data actually on disk."""
    prov = str(ev.get("provenance") or PROV_NOT_ON_DISK)
    cp = ev.get("cherry_pick") if isinstance(ev.get("cherry_pick"), dict) else {}
    rows: List[Dict[str, Any]] = [
        _row("OOS_EVIDENCE", "Causal OOS evidence files", "Provenance", prov, prov, cp.get("sha12") or ""),
    ]
    if cp.get("available") is not True:
        return rows
    tag = f"{cp.get('provenance') or PROV_UNCLASSIFIED}:{cp.get('data_origin') or ''}"
    sha = cp.get("sha12") or ""
    for pf in cp.get("portfolios") or []:
        label = str(pf.get("label") or pf.get("portfolio_id") or "")
        for metric, key in (("OOS Sharpe", "oos_sharpe"), ("CAGR (%)", "cagr_pct"), ("Max DD (%)", "max_dd_pct"),
                            ("2x-Cost Sharpe", "cost_stress_2x_sharpe")):
            rows.append(_row("OOS_EVIDENCE", label, metric, pf.get(key), tag, sha))
        rows.append(_row("OOS_EVIDENCE", label, "Tradeable OOS", "YES" if pf.get("tradeable_oos_verified") is True else "NO", tag, sha))
    aud = cp.get("overfit_audit") or {}
    for metric, key in (("Honest promotion verdict", "honest_promotion_verdict"), ("Firm-trial DSR", "firm_trial_dsr"),
                        ("CSCV PBO", "cscv_pbo"), ("OOS retention vs in-sample oracle", "oos_retention_ratio")):
        rows.append(_row("OOS_EVIDENCE", "Overfit audit", metric, aud.get(key), tag, sha))
    return rows


def build_monthly_lp_csv_rows(root: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Structured accounting reconciliation rows for fund administrators (Excel/CSV export)."""
    base = Path(root) if root is not None else Path(".")
    snap = _collect_lp_snapshot(base)
    gm = snap["grand_main"]
    vs = gm.get("verified_study") or {}
    ft = gm.get("forward_tick") or {}
    ims = gm.get("independent_multi_stack") or {}
    net = ims.get("same_account_netting") or {}
    roi = gm.get("execution_roi_monitor") or {}
    mvr = gm.get("multi_venue_router") or {}

    fwd = _forward_book(gm)
    sharpe, oos = vs.get("sharpe"), vs.get("oos_sharpe")
    rows: List[Dict[str, Any]] = [
        _row("SUMMARY", "Statement Period", snap["statement_period"], snap["generated_utc"],
             str(gm.get("provenance_tier") or "PAPER_SHADOW_ONLY"), snap["statement_sha256"][:16]),
        # The study's ending NAV only: a missing study value stays empty and is never filled from the forward tick or book.
        _row("PERFORMANCE", "Simulated Study Ending NAV (paper, real-PC data)", "Ending NAV (USD)", vs.get("ending_nav_usd"),
             "SIMULATED_STUDY_PAPER_NO_MID_FILLS"),
        # The forward paper book only when it is on disk; its audit hash is the forward ledger head that book is chained to.
        _row("PERFORMANCE", "Forward Paper Book NAV", "Paper NAV (USD)", fwd.get("nav_usd"),
             "LIVE_FORWARD_ON_DISK_PAPER", ft.get("ledger_head_sha16")),
        _row("PERFORMANCE", "Simulated Study CAGR (paper)", "CAGR (%)", vs.get("cagr_pct"), "SIMULATED_STUDY_PAPER"),
        _row("RISK", "Sharpe Ratio / 4-Fold OOS Sharpe (simulated study)", "Sharpe / OOS",
             f"{_txt(sharpe) or '—'} / {_txt(oos) or '—'}" if (sharpe is not None or oos is not None) else None,
             "SIMULATED_STUDY_PURGED_WALK_FORWARD"),
        _row("RISK", "Maximum Drawdown (simulated study)", "Max DD (%)", vs.get("max_dd_pct"), "SIMULATED_STUDY_PAPER"),
        _row("NETTING", "Same-Account Pre-Execution Netting Compression", "Crossing Eliminated (%)",
             net.get("netting_compression_pct"), "EXACT_DECIMAL_CONSERVATION"),
        _row("NETTING", "Annualized Crossing Friction Saved", "Savings (bps/yr)", net.get("annual_fee_saved_bps"),
             "SAME_ACCOUNT_NETTER"),
        _row("ROI", "Netting Break-Even AUM at $15k/mo License", "Break-Even AUM (USD)",
             (roi.get("license_pricing") or {}).get("netting_breakeven_aum_usd"), "EXECUTION_ROI_MONITOR"),
    ]

    for st in (ims.get("stacks") or []):
        if not isinstance(st, dict):
            continue
        pnl = st.get("scaled_pnl_usd") if st.get("scaled_pnl_usd") is not None else st.get("cumulative_pnl_usd")
        rows.append(_row(
            "POD_ATTRIBUTION",
            f"{st.get('code', '')} {st.get('name', '')}".strip(),
            f"Scale {_txt(st.get('pm_scale_str')) or '—'}x | SR {_txt(st.get('avg_sleeve_sharpe')) or '—'}",
            pnl,
            str(st.get("status") or "PAPER_SHADOW_ONLY"),
        ))

    for v in (mvr.get("venue_summary") or []):
        if not isinstance(v, dict):
            continue
        util, cap = _num(v.get("margin_util_pct")), _num(v.get("margin_cap_pct"))
        rows.append(_row(
            "VENUE_ROUTER",
            str(v.get("venue") or "").upper(),
            f"Margin {_txt(v.get('margin_util_pct')) if util is not None else '—'}% / {_txt(v.get('margin_cap_pct')) if cap is not None else '—'}% cap",
            v.get("planned_notional_usd"),
            "PAPER_SHADOW_DRY_RUN",
            str(mvr.get("plan_sha256") or "")[:16],
        ))

    rows.extend(_oos_csv_rows(snap.get("oos_evidence") or {}))
    return rows


_DASH = "—"


def _fmt_num(val: Any, nd: int = 2) -> str:
    n = _num(val)
    return f"{n:.{nd}f}" if n is not None else _DASH


def _or_dash(val: Any) -> str:
    return _esc(val if val is not None and val != "" else _DASH)


def _oos_card_html(ev: Dict[str, Any]) -> str:
    """Card 4: causal OOS evidence from real on-disk snapshots, or an explicit statement that none is on disk."""
    cp = ev.get("cherry_pick") if isinstance(ev.get("cherry_pick"), dict) else {}
    sl = ev.get("ledger") if isinstance(ev.get("ledger"), dict) else {}
    prov = str(ev.get("provenance") or PROV_NOT_ON_DISK)
    head = f"<h2>4. Causal Out-of-Sample Evidence &middot; Provenance: <span class='mono accent'>{_esc(prov)}</span></h2>"
    if cp.get("available") is not True and sl.get("available") is not True:
        return ("<section class='card' data-lp-oos='1'>" + head +
                "<div class='sub'>Causal out-of-sample evidence files are not on disk for this statement. "
                "No out-of-sample figures are shown and none are estimated.</div></section>")
    body = f"<div class='sub'>{_esc(_PROV_TEXT.get(prov, ''))}.</div>"
    if cp.get("available") is True:
        win = cp.get("window") or {}
        body += (
            "<div class='sub'>Window: "
            f"{_or_dash(win.get('oos_start_utc'))} to {_or_dash(win.get('oos_end_utc'))} &middot; "
            f"{_or_dash(win.get('oos_days'))} OOS days &middot; "
            f"{_or_dash(win.get('fold_count'))} purged walk-forward folds ({_or_dash(win.get('purge_days'))}d embargo) &middot; "
            f"source {_or_dash(cp.get('data_origin'))} &middot; as of {_or_dash(cp.get('as_of_utc'))} &middot; "
            f"hash {_or_dash(cp.get('sha12') or 'unhashed')}</div>"
        )
        rows = ""
        for pf in cp.get("portfolios") or []:
            if pf.get("in_sample_tag"):
                tradeable = "NO: in-sample upper bound"
            else:
                tradeable = "YES" if pf.get("tradeable_oos_verified") is True else "NO"
            dd = _num(pf.get("max_dd_pct"))
            dd_disp = ("-" + _fmt_pct(dd, signed=False)) if dd is not None else _DASH
            rows += (
                f"<tr><td><b>{_esc(pf.get('label') or pf.get('portfolio_id'))}</b></td>"
                f"<td class='n'>{_fmt_num(pf.get('oos_sharpe'), 2)}</td>"
                f"<td class='n'>{_fmt_pct(pf.get('cagr_pct'))}</td>"
                f"<td class='n'>{_esc(dd_disp)}</td>"
                f"<td class='n'>{_fmt_num(pf.get('cost_stress_2x_sharpe'), 2)}</td>"
                f"<td class='n mono'>{_esc(tradeable)}</td>"
                f"<td class='n mono'>{_or_dash(pf.get('verdict'))}</td></tr>"
            )
        body += (
            "<table><thead><tr><th>Portfolio</th><th class='n'>OOS Sharpe</th><th class='n'>CAGR</th><th class='n'>Max DD</th>"
            "<th class='n'>2x-Cost Sharpe</th><th class='n'>Tradeable OOS</th><th class='n'>Verdict</th></tr></thead>"
            f"<tbody>{rows}</tbody></table>"
        )
        aud = cp.get("overfit_audit") or {}
        body += (
            "<div class='sub'>Overfit audit: "
            f"{_or_dash(aud.get('honest_promotion_verdict'))} &middot; firm-trial DSR {_fmt_num(aud.get('firm_trial_dsr'), 4)} "
            f"&middot; CSCV PBO {_fmt_num(aud.get('cscv_pbo'), 4)} &middot; OOS retention vs in-sample oracle "
            f"{_fmt_num(aud.get('oos_retention_ratio'), 4)} &middot; {_or_dash(aud.get('effective_trials_total'))} effective trials</div>"
        )
    if sl.get("available") is True:
        prov_mix = ", ".join(f"{k} {v}" for k, v in sorted((sl.get("by_data_provenance") or {}).items()))
        body += (
            "<div class='sub'>Strategy performance ledger: "
            f"{_or_dash(sl.get('row_count'))} rows, {_or_dash(sl.get('rows_with_numeric_sharpe'))} with a numeric Sharpe &middot; "
            f"source {_or_dash(sl.get('data_origin'))} &middot; as of {_or_dash(sl.get('as_of_utc'))} &middot; "
            f"hash {_or_dash(sl.get('sha12') or 'unhashed')}"
            + (f" &middot; rows by provenance: {_esc(prov_mix)}" if prov_mix else "")
            + "</div>"
        )
    body += (
        "<div class='sub'>No monthly return table is printed: the on-disk NAV curves are sampled (about every ten days), "
        "so month boundaries would have to be interpolated. Months without data are left blank, never filled in.</div>"
    )
    return "<section class='card' data-lp-oos='1'>" + head + body + "</section>"


def render_monthly_lp_html(root: Optional[Path] = None) -> str:
    """Render self-contained, zero-CDN, print/PDF-ready Monthly LP Statement matching APEX Brand PDF."""
    base = Path(root) if root is not None else Path(".")
    snap = _collect_lp_snapshot(base)
    br = snap["brand"]
    gm = snap["grand_main"]
    vs = gm.get("verified_study") or {}
    ft = gm.get("forward_tick") or {}
    ims = gm.get("independent_multi_stack") or {}
    net = ims.get("same_account_netting") or {}
    roi = gm.get("execution_roi_monitor") or {}
    mvr = gm.get("multi_venue_router") or {}

    org = _esc(br.get("organization") or "APEX Systematic Trading")
    accent = _safe_hex_accent(br.get("accent"), fallback="#ff6a2b")
    period = _esc(snap["statement_period"])
    gen_utc = _esc(snap["generated_utc"])
    stmt_hash = _esc(snap["statement_sha256"])
    ev = snap.get("oos_evidence") if isinstance(snap.get("oos_evidence"), dict) else {}
    ev_prov = str(ev.get("provenance") or PROV_NOT_ON_DISK)
    study_real = vs.get("real_historical_market_data") is True
    study_origin_note = "no-mid-fill simulation on real-PC data" if study_real else "no-mid-fill simulation, data origin not confirmed as real-PC"

    stacks_rows = ""
    for st in (ims.get("stacks") or []):
        if not isinstance(st, dict):
            continue
        venues = ", ".join(str(x) for x in (st.get("venues") or [])[:4])
        stacks_rows += (
            f"<tr>"
            f"<td class='mono accent'>{_esc(st.get('code'))}</td>"
            f"<td><b>{_esc(st.get('name'))}</b><div class='sub'>{_esc(venues)}</div></td>"
            f"<td class='n'>{_esc(st.get('sleeve_count') if st.get('sleeve_count') is not None else '—')}</td>"
            f"<td class='n'>{_esc(st.get('avg_sleeve_sharpe') if st.get('avg_sleeve_sharpe') is not None else '—')}</td>"
            f"<td class='n'>{_fmt_usd(st.get('scaled_pnl_usd') if st.get('scaled_pnl_usd') is not None else st.get('cumulative_pnl_usd'))}</td>"
            f"<td class='n'>{(_esc(st.get('pm_scale_str')) + 'x') if st.get('pm_scale_str') else '—'}</td>"
            f"<td class='n mono'>{_esc(st.get('status'))}</td>"
            f"</tr>"
        )

    venue_rows = ""
    for v in (mvr.get("venue_summary") or gm.get("venue_split_100k") or []):
        if not isinstance(v, dict):
            continue
        vname = str(v.get("venue") or v.get("label") or "").upper()
        notional = _fmt_usd(v.get("planned_notional_usd") if v.get("planned_notional_usd") is not None else v.get("usd_at_100k"))
        util, cap, share = _num(v.get("margin_util_pct")), _num(v.get("margin_cap_pct")), _num(v.get("share_pct"))
        if util is not None:
            margin = f"{util:.1f}% / " + (f"{cap:.0f}%" if cap is not None else "—")
        elif share is not None:
            margin = f"{share:.1f}% slice"
        else:
            margin = "—"
        fee_flag = "VERIFIED" if v.get("fee_schedule_verified") else "UNVERIFIED (CONSERVATIVE)"
        venue_rows += (
            f"<tr><td><b>{_esc(vname)}</b></td>"
            f"<td class='n'>{notional}</td>"
            f"<td class='n'>{_esc(margin)}</td>"
            f"<td class='n mono'>{_esc(fee_flag)}</td>"
            f"<td class='n mono'>PAPER_SHADOW_ONLY</td></tr>"
        )

    roi_rows = ""
    for tier in (roi.get("aum_roi_ladder") or []):
        if not isinstance(tier, dict):
            continue
        roi_rows += (
            f"<tr><td><b>{_fmt_usd(tier.get('aum_usd'))}</b></td>"
            f"<td class='n up'>{_fmt_usd(tier.get('annual_netting_savings_usd'))}/yr</td>"
            f"<td class='n'>{_fmt_usd(tier.get('margin_capital_freed_usd'))}</td>"
            f"<td class='n'><b>{_esc(tier.get('pure_execution_roi_x'))}x</b></td></tr>"
        )

    fwd = _forward_book(gm)
    # Forward paper NAV comes from the forward paper book only. Without it the KPI says so: a study number is never relabelled.
    nav_disp = _fmt_usd(fwd.get("nav_usd")) if fwd else "—"
    if fwd:
        nav_note_parts = [f"Bar {fwd.get('latest_bar_date') or ft.get('latest_bar_date') or '—'}"]
        if fwd.get("exact_conservation") is True:
            nav_note_parts.append("$0.00 residual (exact conservation)")
        nav_note = " · ".join(nav_note_parts)
    else:
        nav_note = "Forward paper book not available"
    cagr_disp = _fmt_pct(vs.get("cagr_pct"))
    sr_disp = f"{vs.get('sharpe') if vs.get('sharpe') is not None else '—'} / OOS {vs.get('oos_sharpe') if vs.get('oos_sharpe') is not None else '—'}"
    dd_n = _num(vs.get("max_dd_pct"))
    dd_disp = f"-{abs(dd_n):.2f}%" if dd_n is not None else "—"
    comp = _num(net.get("netting_compression_pct"))
    net_disp = f"-{comp:.1f}%" if comp is not None else "—"
    armed = gm.get("mainnet_armed")
    mainnet_disp = "ARMED" if armed is True else ("DISARMED" if armed is False else "not reported")

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{org} · Monthly LP Statement · {period}</title>
<style>
  :root {{ --bg:#07080a; --card:#0d1016; --line:#1f242e; --text:#f4f5f7; --muted:#8e96a4; --accent:{accent}; --up:#34d399; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:32px; background:var(--bg); color:var(--text); font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; }}
  .wrap {{ max-width:980px; margin:0 auto; display:flex; flex-direction:column; gap:22px; }}
  .hdr {{ display:flex; justify-content:space-between; align-items:flex-end; border-bottom:1px solid var(--line); padding-bottom:18px; gap:16px; flex-wrap:wrap; }}
  .brand {{ display:flex; align-items:center; gap:12px; }}
  .brand svg {{ width:32px; height:32px; fill:var(--accent); }}
  .eyebrow {{ font:700 10.5px ui-monospace,Consolas,monospace; letter-spacing:.16em; text-transform:uppercase; color:var(--accent); }}
  h1 {{ margin:4px 0 0; font-size:26px; letter-spacing:-.02em; }}
  .meta {{ text-align:right; font:500 12px ui-monospace,Consolas,monospace; color:var(--muted); }}
  .kpis {{ display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:12px; }}
  .kpi {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:16px; }}
  .kpi .lbl {{ font:600 11px ui-monospace,Consolas,monospace; text-transform:uppercase; letter-spacing:.08em; color:var(--muted); }}
  .kpi .val {{ font-size:24px; font-weight:700; margin-top:6px; font-variant-numeric:tabular-nums; }}
  .kpi .val.accent {{ color:var(--accent); }}
  .kpi .note {{ font-size:12px; color:var(--muted); margin-top:4px; }}
  .card {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:18px 20px; }}
  .card h2 {{ margin:0 0 12px; font-size:14px; text-transform:uppercase; letter-spacing:.08em; color:#cfd4dc; }}
  table {{ width:100%; border-collapse:collapse; }}
  th {{ text-align:left; font:600 11px ui-monospace,Consolas,monospace; text-transform:uppercase; color:var(--muted); padding:8px 10px; border-bottom:1px solid var(--line); }}
  td {{ padding:10px; border-bottom:1px solid rgba(255,255,255,.05); font-size:13px; }}
  th.n, td.n {{ text-align:right; font-variant-numeric:tabular-nums; }}
  .sub {{ font-size:11.5px; color:var(--muted); }}
  .mono {{ font-family:ui-monospace,Consolas,monospace; font-size:12px; }}
  .accent {{ color:var(--accent); font-weight:700; }}
  .up {{ color:var(--up); font-weight:600; }}
  .disc {{ font-size:11.5px; color:var(--muted); border-top:1px solid var(--line); padding-top:14px; line-height:1.55; }}
  .print-btn {{ background:var(--accent); color:#fff; border:0; border-radius:8px; padding:8px 14px; font:600 12.5px inherit; cursor:pointer; }}
  @media print {{
    body {{ background:#fff; color:#111; padding:14px; }}
    .card, .kpi {{ background:#fff; border:1px solid #d1d5db; }}
    .print-btn {{ display:none; }}
    th, .sub, .meta, .kpi .lbl, .kpi .note, .disc {{ color:#4b5563; }}
  }}
  @media (max-width:720px) {{ .kpis {{ grid-template-columns:repeat(2,minmax(0,1fr)); }} }}
</style>
</head>
<body>
<div class="wrap">
  <header class="hdr">
    <div>
      <div class="brand">
        <svg viewBox="0 0 837 867" aria-hidden="true"><path d="M444.5 861.8C408.4 834.0 341.3 773.1 314.1 743.6C285.5 712.6 273.3 694.4 262.6 666.7C249.1 632.1 247.2 609.2 252.0 539.0C254.5 501.4 254.4 468.6 251.6 450.1C250.7 444.4 250.3 439.4 250.6 438.9C251.3 437.7 279.8 437.8 288.5 439.0C337.5 446.0 374.2 472.4 394.5 515.3C403.4 534.0 408.0 551.7 412.4 584.0C421.5 650.0 448.3 861.7 447.8 863.2C447.6 863.7 446.1 863.1 444.5 861.8ZM427.6 599.9C426.5 594.4 427.0 573.9 428.4 562.9C433.4 525.8 449.8 493.0 473.6 472.5C495.6 453.6 521.8 442.6 560.5 436.0C646.7 421.5 832.8 392.5 833.8 393.5C834.9 394.5 780.5 468.0 753.6 502.0C736.2 523.9 728.2 533.1 713.7 547.8C691.4 570.4 672.7 582.2 647.0 589.6C626.9 595.4 626.0 595.5 545.5 595.5C466.2 595.5 464.8 595.6 438.5 601.0C433.2 602.1 428.7 603.0 428.5 603.0C428.4 603.0 428.0 601.6 427.6 599.9ZM4.0 465.0C4.0 462.0 40.6 412.2 66.1 380.5C90.7 349.9 115.7 323.0 133.5 308.0C159.8 285.8 194.6 270.8 230.5 266.1C234.9 265.5 257.2 263.9 280.0 262.5C344.1 258.6 363.4 256.3 388.5 249.8C407.3 245.0 405.6 244.8 406.3 252.1C407.4 262.5 407.1 282.0 405.6 294.0C397.9 355.1 369.9 392.4 318.4 410.3C301.3 416.2 293.3 417.7 200.5 432.5C155.6 439.7 13.3 463.7 5.8 465.4C4.8 465.6 4.0 465.5 4.0 465.0ZM558.0 420.3C513.1 415.4 475.6 394.9 453.3 362.7C439.0 342.3 430.0 315.6 425.1 279.5C420.9 248.4 411.7 152.1 405.5 73.5C404.1 55.9 402.3 33.2 401.5 23.1C400.6 13.0 400.2 4.5 400.4 4.2C401.3 3.4 444.3 39.4 477.5 68.8C507.1 95.0 548.6 136.6 558.9 150.5C573.3 169.8 583.9 194.6 587.4 216.6C590.9 238.5 590.6 254.1 585.5 325.5C583.2 358.4 583.6 393.5 586.6 416.2L587.3 421.0L574.4 420.8C567.3 420.8 559.9 420.5 558.0 420.3Z"/></svg>
        <div>
          <div class="eyebrow">{org} · Monthly LP Statement</div>
          <h1>{period} Institutional Performance Pack</h1>
        </div>
      </div>
    </div>
    <div class="meta">
      <div>Generated: {gen_utc}</div>
      <div>Provenance: {_esc(gm.get('provenance_tier', 'PAPER_SHADOW_ONLY'))}</div>
      <div>Mainnet: {_esc(mainnet_disp)}</div>
      <div>Data provenance: {_esc(ev_prov)} (OOS files) · study: {_esc(PROV_REAL_PC if study_real else PROV_UNCLASSIFIED)}</div>
      <div style="margin-top:8px"><button class="print-btn" onclick="window.print()">Print / Save PDF</button></div>
    </div>
  </header>

  <section class="kpis">
    <div class="kpi"><div class="lbl">Forward Paper NAV</div><div class="val accent">{_esc(nav_disp)}</div><div class="note">{_esc(nav_note)}</div></div>
    <div class="kpi"><div class="lbl">Simulated Study CAGR (Paper)</div><div class="val">{_esc(cagr_disp)}</div><div class="note">{_esc(vs.get('days') if vs.get('days') is not None else '—')}d {_esc(study_origin_note)}</div></div>
    <div class="kpi"><div class="lbl">Sharpe / OOS / Max DD (Simulated)</div><div class="val">{_esc(sr_disp)}</div><div class="note">Max DD {_esc(dd_disp)} · simulated study</div></div>
    <div class="kpi"><div class="lbl">Same-Account Netting</div><div class="val up">{_esc(net_disp)}</div><div class="note">{_esc(net.get('gross_leverage_unnetted', '—'))}x &rarr; {_esc(net.get('net_leverage_market', '—'))}x net</div></div>
  </section>

  <section class="card">
    <h2>1. Six Independent Alpha Pods · Attribution &amp; Governance</h2>
    <table>
      <thead><tr><th>Pod</th><th>Strategy Stack &amp; Venues</th><th class="n">Sleeves</th><th class="n">Avg SR</th><th class="n">Attribution</th><th class="n">PM Scale</th><th class="n">Status</th></tr></thead>
      <tbody>{stacks_rows}</tbody>
    </table>
  </section>

  <section class="card">
    <h2>2. Same-Account Netting Execution Savings &amp; AUM Scaling</h2>
    <table>
      <thead><tr><th>Managed AUM</th><th class="n">Annual Crossing Saved</th><th class="n">Margin Capital Freed</th><th class="n">Pure Execution ROI vs $15k/mo</th></tr></thead>
      <tbody>{roi_rows}</tbody>
    </table>
  </section>

  <section class="card">
    <h2>3. Independent Multi-Venue Capital Allocation &amp; Margin Caps</h2>
    <table>
      <thead><tr><th>Venue (Zero Cross-Netting)</th><th class="n">Planned Notional</th><th class="n">Margin / Cap</th><th class="n">Fee Schedule</th><th class="n">Authority</th></tr></thead>
      <tbody>{venue_rows}</tbody>
    </table>
  </section>

  {_oos_card_html(ev)}

  <footer class="disc">
    <b>Cryptographic Attestation &amp; Provenance Notice:</b> Statement SHA-256: <span class="mono">{stmt_hash}</span> · Forward Ledger Head: <span class="mono">{_esc(ft.get('ledger_head_sha16') or 'uninitialized')}</span>.<br>
    All figures above strictly distinguish simulated (paper) studies and on-disk forward paper books (`PAPER_SHADOW_ONLY`, `live_order_capable = false`) from live funded trading. REAL_PC_DATA means computed from market data stored on this PC; OFFLINE_MODEL means a deterministic offline benchmark that is not market data; neither is live funded trading. Past simulated or paper performance is not indicative of future results. Zero private keys, account addresses, or sensitive operational secrets are embedded in this document.
  </footer>
</div>
</body>
</html>"""


CSV_COLUMNS = ("section", "item", "metric", "value", "provenance", "audit_hash")


def render_monthly_lp_csv(root: Optional[Path] = None) -> str:
    """Render RFC-4180 CSV of Monthly LP accounting rows with formula-injection & zero-leakage sanitization."""
    rows = build_monthly_lp_csv_rows(root)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for row in rows:
        writer.writerow([sanitize_csv_cell(row.get(col, "")) for col in CSV_COLUMNS])
    return buf.getvalue()

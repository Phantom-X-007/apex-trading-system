"""Deterministic read-only Operations Sentinel for APEX (no LLM on hot path, no keys, no orders).

Checks five operational and market-structure invariants in one repeatable sweep:
  1. Hyperliquid agent wallet expiry (`extraAgents.validUntil` within 7d warn / 48h critical / expired).
  2. Hyperliquid funding-cap pinning (`|funding_1h| >= 0.45%/h` near the measured +/-0.50%/h cap).
  3. HIP-3 off-hours mark-vs-oracle drift (`>= 50 bp` warn / `>= 150 bp` crit) and dead zero-OI listings.
  4. Forward hash-chained ledger freshness (`state/ledger` latest timestamp age).
  5. Account reconciliation breaks (`state/fund/ledger_verify.json` FLAG or stale status).

All network I/O goes through injectable `post(url, json=body, timeout=)` so tests run 100% offline.
"""
from __future__ import annotations

import argparse
import json
import math
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import requests

from apex.live.hl_core_exec import HL_MAINNET_INFO

ZERO = Decimal("0")
BP = Decimal("10000")

OK, WARN, CRIT = "OK", "WARN", "CRIT"
_SEV_RANK = {OK: 0, WARN: 1, CRIT: 2}

DEFAULT_AGENT_WARN_DAYS = Decimal("7")
DEFAULT_AGENT_CRIT_DAYS = Decimal("2")
DEFAULT_FUNDING_PIN_1H = Decimal("0.0045")         # 90% of measured +/-0.50%/h HL cap
DEFAULT_ORACLE_DRIFT_WARN_BP = Decimal("50")
DEFAULT_ORACLE_DRIFT_CRIT_BP = Decimal("150")
DEFAULT_LEDGER_MAX_AGE_H = Decimal("4")
DEFAULT_RECON_MAX_AGE_H = Decimal("26")
DEFAULT_HIP3_DEXES: Tuple[str, ...] = ("xyz", "io", "para")


@dataclass(frozen=True)
class Alert:
    check: str
    severity: str
    subject: str
    message: str
    value: Optional[str] = None


def _dec(val: Any) -> Optional[Decimal]:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, Decimal):
        return val if val.is_finite() else None
    if isinstance(val, (int, float)):
        if isinstance(val, float) and not math.isfinite(val):
            return None
        return Decimal(str(val))
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            d = Decimal(s)
        except InvalidOperation:
            return None
        return d if d.is_finite() else None
    return None


def _info(post: Callable, url: str, body: dict) -> Any:
    r = post(url, json=body, timeout=15)
    r.raise_for_status()
    return r.json()


def check_agent_expiry(
    address: str,
    *,
    post: Callable = requests.post,
    url: str = HL_MAINNET_INFO,
    now_ms: Optional[int] = None,
    warn_days: Decimal = DEFAULT_AGENT_WARN_DAYS,
    crit_days: Decimal = DEFAULT_AGENT_CRIT_DAYS,
    agent_address: Optional[str] = None,
) -> List[Alert]:
    """Check Hyperliquid `extraAgents` validUntil timestamps for upcoming or past expiry."""
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    rows = _info(post, url, {"type": "extraAgents", "user": address})
    if not isinstance(rows, list):
        return [Alert("agent_expiry", CRIT, "extraAgents", "malformed extraAgents payload")]
    alerts: List[Alert] = []
    wanted = agent_address.lower() if agent_address else None
    matched = False
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        addr = str(row.get("address") or "")
        if wanted and addr.lower() != wanted:
            continue
        matched = True
        name = str(row.get("name") or (addr[:10] if addr else "agent"))
        valid_until = _dec(row.get("validUntil"))
        if valid_until is None:
            alerts.append(Alert("agent_expiry", WARN, name, "agent missing validUntil timestamp"))
            continue
        rem_days = (valid_until - Decimal(now_ms)) / Decimal("86400000")
        q_days = rem_days.quantize(Decimal("0.01"))
        if rem_days <= ZERO:
            alerts.append(Alert("agent_expiry", CRIT, name, f"HL agent expired ({q_days}d remaining)", str(q_days)))
        elif rem_days <= crit_days:
            alerts.append(Alert("agent_expiry", CRIT, name, f"HL agent expires in {q_days}d (<= {crit_days}d)", str(q_days)))
        elif rem_days <= warn_days:
            alerts.append(Alert("agent_expiry", WARN, name, f"HL agent expires in {q_days}d (<= {warn_days}d)", str(q_days)))
    if wanted and not matched:
        alerts.append(Alert("agent_expiry", CRIT, wanted[:10], "configured agent wallet not registered in extraAgents"))
    return alerts


def check_funding_cap_pins(
    *,
    post: Callable = requests.post,
    url: str = HL_MAINNET_INFO,
    pin_threshold_1h: Decimal = DEFAULT_FUNDING_PIN_1H,
    min_oi_usd: Decimal = Decimal("1000000"),
) -> List[Alert]:
    """Flag liquid Hyperliquid core perps pinning near the measured +/-0.50%/h funding cap."""
    raw = _info(post, url, {"type": "metaAndAssetCtxs"})
    if not isinstance(raw, list) or len(raw) < 2:
        return [Alert("funding_cap", WARN, "metaAndAssetCtxs", "malformed metaAndAssetCtxs payload")]
    universe = (raw[0] or {}).get("universe") if isinstance(raw[0], Mapping) else None
    ctxs = raw[1] if isinstance(raw[1], list) else None
    if not isinstance(universe, list) or ctxs is None:
        return [Alert("funding_cap", WARN, "metaAndAssetCtxs", "missing universe or asset contexts")]
    alerts: List[Alert] = []
    for meta, ctx in zip(universe, ctxs):
        if not isinstance(meta, Mapping) or not isinstance(ctx, Mapping):
            continue
        coin = str(meta.get("name") or "")
        fr = _dec(ctx.get("funding"))
        oi = _dec(ctx.get("openInterest"))
        mark = _dec(ctx.get("markPx"))
        if fr is None or oi is None or mark is None or mark <= ZERO:
            continue
        oi_usd = oi * mark
        if oi_usd < min_oi_usd:
            continue
        if abs(fr) >= pin_threshold_1h:
            bp_h = (fr * BP).quantize(Decimal("0.01"))
            alerts.append(
                Alert(
                    "funding_cap",
                    WARN,
                    coin,
                    f"{coin} funding pinned at {bp_h} bp/h (OI ${(oi_usd / Decimal('1000000')).quantize(Decimal('0.1'))}M)",
                    str(bp_h),
                )
            )
    return alerts


def check_hip3_oracle_drift(
    dexes: Sequence[str] = DEFAULT_HIP3_DEXES,
    *,
    post: Callable = requests.post,
    url: str = HL_MAINNET_INFO,
    warn_bp: Decimal = DEFAULT_ORACLE_DRIFT_WARN_BP,
    crit_bp: Decimal = DEFAULT_ORACLE_DRIFT_CRIT_BP,
    min_oi_usd: Decimal = Decimal("500000"),
) -> List[Alert]:
    """Flag HIP-3 markets with wide mark-vs-oracle drift or dead zero-OI listings."""
    alerts: List[Alert] = []
    for dex in dexes:
        raw = _info(post, url, {"type": "metaAndAssetCtxs", "dex": dex})
        if not isinstance(raw, list) or len(raw) < 2:
            alerts.append(Alert("hip3_oracle", WARN, dex, f"malformed metaAndAssetCtxs for dex={dex}"))
            continue
        universe = (raw[0] or {}).get("universe") if isinstance(raw[0], Mapping) else None
        ctxs = raw[1] if isinstance(raw[1], list) else None
        if not isinstance(universe, list) or ctxs is None:
            continue
        dead_count = 0
        for meta, ctx in zip(universe, ctxs):
            if not isinstance(meta, Mapping) or not isinstance(ctx, Mapping):
                continue
            coin = str(meta.get("name") or "")
            mark = _dec(ctx.get("markPx"))
            oracle = _dec(ctx.get("oraclePx"))
            oi = _dec(ctx.get("openInterest"))
            if oi is None or oi <= ZERO:
                dead_count += 1
                continue
            if mark is None or oracle is None or oracle <= ZERO:
                alerts.append(Alert("hip3_oracle", CRIT, coin, f"{coin} missing/invalid mark or oracle price"))
                continue
            oi_usd = oi * mark
            if oi_usd < min_oi_usd:
                continue
            drift_bp = ((mark - oracle) / oracle * BP).quantize(Decimal("0.1"))
            if abs(drift_bp) >= crit_bp:
                alerts.append(Alert("hip3_oracle", CRIT, coin, f"{coin} mark-oracle drift {drift_bp} bp (OI ${(oi_usd / Decimal('1000000')).quantize(Decimal('0.1'))}M)", str(drift_bp)))
            elif abs(drift_bp) >= warn_bp:
                alerts.append(Alert("hip3_oracle", WARN, coin, f"{coin} mark-oracle drift {drift_bp} bp (OI ${(oi_usd / Decimal('1000000')).quantize(Decimal('0.1'))}M)", str(drift_bp)))
        if universe and dead_count == len(universe):
            alerts.append(Alert("hip3_oracle", WARN, dex, f"HIP-3 dex {dex!r} has 0 open interest across all {len(universe)} listings"))
    return alerts


def check_ledger_freshness(
    ledger_dir: Path,
    *,
    now_s: Optional[float] = None,
    max_age_h: Decimal = DEFAULT_LEDGER_MAX_AGE_H,
) -> List[Alert]:
    """Verify `state/ledger/ledger.jsonl` exists, is parseable, and has a recent tail timestamp."""
    now_s = time.time() if now_s is None else float(now_s)
    p = Path(ledger_dir) / "ledger.jsonl"
    if not p.is_file():
        return [Alert("ledger_freshness", CRIT, str(p), "forward ledger file missing")]
    lines = [ln for ln in p.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    if not lines:
        return [Alert("ledger_freshness", CRIT, str(p), "forward ledger is empty")]
    try:
        tail = json.loads(lines[-1])
    except ValueError:
        return [Alert("ledger_freshness", CRIT, str(p), "corrupt JSON on forward ledger tail line")]
    ts_raw = tail.get("t") or tail.get("at") or tail.get("ts") or tail.get("ran")
    if not isinstance(ts_raw, str):
        return [Alert("ledger_freshness", WARN, str(p), "forward ledger tail missing timestamp")]
    try:
        dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return [Alert("ledger_freshness", WARN, str(p), f"unparseable ledger timestamp {ts_raw!r}")]
    age_h = (Decimal(str(now_s)) - Decimal(str(dt.timestamp()))) / Decimal("3600")
    q_age = age_h.quantize(Decimal("0.01"))
    if age_h < Decimal("-0.25"):
        return [Alert("ledger_freshness", WARN, "state/ledger", f"ledger tail timestamp is {-q_age}h in the future (clock skew)", str(q_age))]
    if age_h > max_age_h * Decimal("3"):
        return [Alert("ledger_freshness", CRIT, "state/ledger", f"ledger tail is {q_age}h old (> {max_age_h * 3}h)", str(q_age))]
    if age_h > max_age_h:
        return [Alert("ledger_freshness", WARN, "state/ledger", f"ledger tail is {q_age}h old (> {max_age_h}h)", str(q_age))]
    return []


def check_recon_report(
    recon_path: Path,
    *,
    now_ms: Optional[int] = None,
    max_age_h: Decimal = DEFAULT_RECON_MAX_AGE_H,
) -> List[Alert]:
    """Triage `state/fund/ledger_verify.json` for FLAG breaks or stale checks."""
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    p = Path(recon_path)
    if not p.is_file():
        return [Alert("recon", WARN, str(p), "reconciliation report not found")]
    try:
        rep = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [Alert("recon", CRIT, str(p), "reconciliation report unreadable or corrupt")]
    if not isinstance(rep, Mapping):
        return [Alert("recon", CRIT, str(p), "reconciliation report is not a JSON object")]
    alerts: List[Alert] = []
    status = str(rep.get("status") or "UNKNOWN")
    if status == "FLAG":
        alerts.append(Alert("recon", CRIT, "ledger_recon", str(rep.get("line") or f"FLAG: {rep.get('flagged')}")))
    elif status == "UNKNOWN":
        alerts.append(Alert("recon", WARN, "ledger_recon", str(rep.get("line") or "reconciliation status UNKNOWN")))
    checked = _dec(rep.get("checked_at_ms"))
    if checked is not None:
        age_h = (Decimal(now_ms) - checked) / Decimal("3600000")
        if age_h > max_age_h:
            q_age = age_h.quantize(Decimal("0.1"))
            alerts.append(Alert("recon", WARN, "ledger_recon", f"reconciliation report is {q_age}h old (> {max_age_h}h)", str(q_age)))
    return alerts


def run_sentinel(
    *,
    address: Optional[str] = None,
    agent_address: Optional[str] = None,
    ledger_dir: Optional[Path] = Path("state/ledger"),
    recon_path: Optional[Path] = Path("state/fund/ledger_verify.json"),
    hip3_dexes: Sequence[str] = DEFAULT_HIP3_DEXES,
    post: Callable = requests.post,
    url: str = HL_MAINNET_INFO,
    now_ms: Optional[int] = None,
) -> dict:
    """Execute all deterministic read-only sentinel checks and return a structured report."""
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    alerts: List[Alert] = []
    errors: List[str] = []

    def _run(label: str, fn: Callable[[], List[Alert]]) -> None:
        try:
            alerts.extend(fn())
        except Exception as exc:
            errors.append(f"{label}: {type(exc).__name__}: {str(exc)[:160]}")

    if address:
        _run("agent_expiry", lambda: check_agent_expiry(address, post=post, url=url, now_ms=now_ms, agent_address=agent_address))
    _run("funding_cap", lambda: check_funding_cap_pins(post=post, url=url))
    if hip3_dexes:
        _run("hip3_oracle", lambda: check_hip3_oracle_drift(hip3_dexes, post=post, url=url))
    if ledger_dir is not None:
        _run("ledger_freshness", lambda: check_ledger_freshness(ledger_dir, now_s=now_ms / 1000.0))
    if recon_path is not None:
        _run("recon", lambda: check_recon_report(recon_path, now_ms=now_ms))

    worst = OK
    for a in alerts:
        if _SEV_RANK.get(a.severity, 0) > _SEV_RANK[worst]:
            worst = a.severity
    if errors and worst == OK:
        worst = WARN

    return {
        "schema": "apex.ops_sentinel.v1",
        "checked_at_ms": now_ms,
        "status": worst,
        "alert_count": len(alerts),
        "alerts": [asdict(a) for a in alerts],
        "errors": errors,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Deterministic read-only APEX Operations Sentinel.")
    ap.add_argument("--address", default="", help="Optional HL master address for agent expiry check")
    ap.add_argument("--agent", default="", help="Optional HL agent wallet address to verify")
    ap.add_argument("--ledger-dir", default="state/ledger")
    ap.add_argument("--recon-path", default="state/fund/ledger_verify.json")
    ap.add_argument("--json", action="store_true", help="Print full JSON report")
    args = ap.parse_args(argv)
    rep = run_sentinel(
        address=args.address or None,
        agent_address=args.agent or None,
        ledger_dir=Path(args.ledger_dir) if args.ledger_dir else None,
        recon_path=Path(args.recon_path) if args.recon_path else None,
    )
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        print(f"ops_sentinel: {rep['status']} ({rep['alert_count']} alert(s), {len(rep['errors'])} error(s))")
        for a in rep["alerts"]:
            print(f"  [{a['severity']}] {a['check']} {a['subject']}: {a['message']}")
    return 0 if rep["status"] != CRIT else 2


if __name__ == "__main__":
    raise SystemExit(main())

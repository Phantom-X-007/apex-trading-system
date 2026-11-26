"""Summarise one MEV keeper dry run on the real chain into the measured-capture ledger the Control Center reads.

The keeper (mev_bot/hyperevm_ws_keeper.mjs, kit v2) prices every candidate with the sealed contract's own simulation, then writes
ws_events.jsonl (one line per completed scan) and keeper_status.json (cumulative totals) to its state directory. This script turns
one such run into one session record and upserts it into state/paper/mev_measured/sessions.json. It reads files only: no key, no
wallet, no chain call. Nothing here is projected; the dashboard extrapolates only after 24 h of clean coverage.

    python scripts/mev_measured_capture.py --state-dir state/paper/mev_bot [--log keeper.log] [--rpc public|private] [--label TEXT]
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import statistics
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

SCHEMA = "apex.mev_measured_capture.v1"
GAP_CAP_S = 60.0                  # a gap between two good scans longer than this is an outage: it counts as 60 s of coverage, not more
MAX_PAIRS = 12
LEDGER_REL = Path("state") / "paper" / "mev_measured" / "sessions.json"


def _strict(text: str) -> Any:
    def _reject(c: str) -> Any:
        raise ValueError(f"non-finite JSON constant: {c}")
    return json.loads(text, parse_constant=_reject)


def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _ts(v: Any) -> Optional[datetime]:
    if not isinstance(v, str) or not v:
        return None
    try:
        t = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _pct(xs: List[float], q: float) -> Optional[float]:
    if not xs:
        return None
    s = sorted(xs)
    return s[min(len(s) - 1, int(q * len(s)))]


def summarize_session(events: Iterable[Dict[str, Any]], status: Optional[Dict[str, Any]] = None, log_text: str = "", *,
                      source: str = "", rpc: str = "unknown", label: str = "") -> Dict[str, Any]:
    """One session record from a keeper run. Pure: same inputs, same record."""
    evs = [e for e in events if isinstance(e, dict) and _ts(e.get("asOfUtc"))]
    evs.sort(key=lambda e: _ts(e["asOfUtc"]))
    st = status if isinstance(status, dict) else {}
    totals = st.get("totals") if isinstance(st.get("totals"), dict) else {}

    times = [_ts(e["asOfUtc"]) for e in evs]
    coverage_s = sum(min(GAP_CAP_S, max(0.0, (b - a).total_seconds())) for a, b in zip(times, times[1:]))
    lat = [x for x in (_num(e.get("latencyMs")) for e in evs) if x is not None and x >= 0]

    pairs: Dict[str, Dict[str, Any]] = {}
    hurdle_beats = 0
    best_over = None
    for e in evs:
        beat = False
        for p in e.get("pairSpreads") or []:
            if not isinstance(p, dict):
                continue
            sp, fee = _num(p.get("spreadBp")), _num(p.get("feeBp"))
            a, b = str(p.get("buy") or "?")[:48], str(p.get("sell") or "?")[:48]
            if sp is None or fee is None:
                continue
            key = " / ".join(sorted((a, b)))
            row = pairs.setdefault(key, {"pools": key, "pair": str(p.get("pair") or "?")[:24], "fee_bp": fee, "spreads": [], "beats": 0})
            row["fee_bp"] = max(row["fee_bp"], fee)
            row["spreads"].append(sp)
            if sp > fee:
                row["beats"] += 1
                beat = True
            over = sp - fee
            best_over = over if best_over is None else max(best_over, over)
        hurdle_beats += 1 if beat else 0

    pair_rows = []
    for row in pairs.values():
        sp = row.pop("spreads")
        row.update({"max_spread_bp": round(max(sp), 2), "median_spread_bp": round(statistics.median(sp), 2), "scans": len(sp),
                    "fee_bp": round(row["fee_bp"], 2)})
        pair_rows.append(row)
    pair_rows.sort(key=lambda r: (-(r["max_spread_bp"] / r["fee_bp"]) if r["fee_bp"] > 0 else 0.0, r["pools"]))

    priced = sum(1 for e in evs if isinstance(e.get("arbOpportunity"), dict) or isinstance(e.get("liquidationOpportunity"), dict))
    hfs = [x for x in (_num((e.get("closestBorrower") or {}).get("hf")) for e in evs if isinstance(e.get("closestBorrower"), dict)) if x is not None]
    failed = len(re.findall(r"^scan err\b", log_text or "", flags=re.M))
    would = _num(totals.get("wouldCaptureUsd"))
    return {
        "schema": SCHEMA,
        "session_id": f"{evs[0]['asOfUtc'] if evs else 'empty'}|{source}",
        "label": label[:80],
        "source": source[:160],
        "rpc": rpc if rpc in ("public", "private") else "unknown",
        "mode": str(st.get("mode") or (evs[-1].get("mode") if evs else "") or "")[:40],
        "kit_version": _num(st.get("kitVersion")),
        "virtual_executor": bool(st.get("virtualExecutor")),
        "armed": bool(st.get("armed")),
        "started_utc": evs[0]["asOfUtc"] if evs else None,
        "ended_utc": evs[-1]["asOfUtc"] if evs else None,
        "coverage_hours": round(coverage_s / 3600.0, 4),
        "scans_ok": len(evs),
        "scans_failed": failed,
        "pools": len(st.get("pools") or []),
        "borrowers_tracked": int(_num(st.get("borrowersTracked")) or 0),
        "latency_ms_p50": _pct(lat, 0.5),
        "latency_ms_p90": _pct(lat, 0.9),
        "hurdle_beat_scans": hurdle_beats,
        "best_over_hurdle_bp": None if best_over is None else round(best_over, 2),
        "opportunities_priced": max(priced, int(_num(totals.get("simulatedOpportunities")) or 0)),
        "would_capture_usd": round(would, 4) if would is not None else 0.0,
        "executed": int(_num(totals.get("executed")) or 0),
        "liquidatable_max": max([int(_num(e.get("liquidatableNow")) or 0) for e in evs] or [0]),
        "closest_hf_min": round(min(hfs), 4) if hfs else None,
        "pairs": pair_rows[:MAX_PAIRS],
    }


def _read_events(path: Path) -> List[Dict[str, Any]]:
    out = []
    if not path.is_file():
        return out
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = _strict(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                out.append(obj)
    return out


def upsert(ledger: Path, record: Dict[str, Any]) -> Dict[str, Any]:
    try:
        doc = _strict(ledger.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = {}
    sessions = [s for s in (doc.get("sessions") or []) if isinstance(s, dict) and s.get("session_id") != record["session_id"]]
    sessions.append(record)
    sessions.sort(key=lambda s: str(s.get("started_utc") or ""))
    doc = {"schema": SCHEMA, "updated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "sessions": sessions}
    ledger.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(ledger.parent), prefix=".sessions.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1, allow_nan=False)
    os.replace(tmp, ledger)
    return doc


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--state-dir", required=True, help="keeper state dir holding ws_events.jsonl and keeper_status.json")
    ap.add_argument("--log", help="keeper stdout log, for the failed-scan count")
    ap.add_argument("--rpc", default="unknown", choices=("public", "private", "unknown"))
    ap.add_argument("--label", default="")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    a = ap.parse_args(argv)
    sd = Path(a.state_dir)
    status = None
    try:
        status = _strict((sd / "keeper_status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        status = None
    log_text = Path(a.log).read_text(encoding="utf-8", errors="replace") if a.log else ""
    rec = summarize_session(_read_events(sd / "ws_events.jsonl"), status, log_text, source=sd.as_posix(), rpc=a.rpc, label=a.label)
    doc = upsert(Path(a.root) / LEDGER_REL, rec)
    print(json.dumps({k: rec[k] for k in ("session_id", "coverage_hours", "scans_ok", "scans_failed", "hurdle_beat_scans",
                                          "best_over_hurdle_bp", "opportunities_priced", "would_capture_usd")}, indent=1))
    print(f"ledger: {len(doc['sessions'])} session(s) in {LEDGER_REL.as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

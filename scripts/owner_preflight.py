"""Read-only owner preflight & dry-run summary for pending APEX operational approvals.

READ ONLY: never writes state/, ledger/, config files, keys, or uploads anything.
Never prints secrets, tokens, private URLs, or key paths.

Usage:
    python scripts/owner_preflight.py [--root .] [--json]
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

# Ensure repo root is importable when invoked as `python scripts/owner_preflight.py`
_REPO = Path(__file__).resolve().parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

SECRET_PATTERNS = (".env", "token", "viewers.json", "remote.json", "run.ps1", ".key", "secrets", "mainnet.env")


def inspect_ledger(root: Path, today: Optional[date] = None) -> Dict[str, Any]:
    """Inspect state/ledger/ledger.jsonl read-only to preview pilot registration & 26-week A5 end date."""
    today = today or date.today()
    a5_end = today + timedelta(weeks=26)
    ledger_dir = root / "state" / "ledger"
    ledger_file = ledger_dir / "ledger.jsonl"
    fills_flag = ledger_dir / "fills.json"
    fills_legacy = ledger_dir / "FILLS_ON"
    info: Dict[str, Any] = {
        "exists": ledger_file.exists(),
        "lines": 0,
        "registered_books": [],
        "pilot_registered": False,
        "fills_on": fills_flag.exists() or fills_legacy.exists(),
        "if_started_today_a5_end": a5_end.isoformat(),
        "next_step": "Register pilot book (3x carry, 2x gross, 5% cap) + run `python -m apex.fund.ledger fills-on`",
    }
    if not ledger_file.exists():
        return info
    import hashlib
    books: List[str] = []
    last_ts = None
    last_hash = None
    count = 0
    for raw in ledger_file.read_text(encoding="utf-8", errors="replace").splitlines():
        if not raw.strip():
            continue
        count += 1
        last_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if isinstance(row, dict):
            last_ts = row.get("t") or row.get("ts") or row.get("at") or last_ts
            reg_books = (row.get("registry") or {}).get("books") if isinstance(row.get("registry"), dict) else None
            if isinstance(reg_books, dict):
                for b in sorted(reg_books):
                    if b not in books:
                        books.append(b)
            if row.get("kind") in ("register", "registry") or row.get("type") == "register":
                ch = row.get("change") if isinstance(row.get("change"), dict) else None
                if ch and isinstance(ch.get("add_books"), dict):
                    for b in sorted(ch["add_books"]):
                        if b not in books:
                            books.append(b)
                b = str(row.get("book") or row.get("name") or "").strip()
                if b and b not in books:
                    books.append(b)
            elif "book" in row and row.get("book"):
                b = str(row["book"]).strip()
                if b and b not in books:
                    books.append(b)
    info["lines"] = count
    info["registered_books"] = books
    info["pilot_registered"] = any("pilot" in b or b == "stack_core" for b in books)
    info["last_ts"] = last_ts
    info["last_hash_prefix"] = str(last_hash)[:12] if last_hash else None
    return info


def inspect_data_hl_snapshot(root: Path) -> Dict[str, Any]:
    """Dry-run inventory of public `data/hl` for Nino's paper twin (strictly excluding tape raw bloat if desired, zero secrets)."""
    hl_dir = root / "data" / "hl"
    ml_model = root / "state" / "fund" / "hl_shadow" / "xs_ml_net.joblib"
    subdirs: Dict[str, Dict[str, Any]] = {}
    total_files = 0
    total_bytes = 0
    secret_hits: List[str] = []
    if hl_dir.is_dir():
        for p in hl_dir.rglob("*"):
            if not p.is_file():
                continue
            rel = p.relative_to(hl_dir).as_posix()
            low = rel.lower()
            if any(pat in low for pat in SECRET_PATTERNS):
                secret_hits.append(rel)
                continue
            sz = p.stat().st_size
            top = rel.split("/", 1)[0]
            bucket = subdirs.setdefault(top, {"files": 0, "mb": 0.0})
            bucket["files"] += 1
            bucket["mb"] = round(bucket["mb"] + sz / (1024 * 1024), 2)
            total_files += 1
            total_bytes += sz
    # Exclude high-volume raw tape/outcomes when estimating the lightweight history snapshot for paper scoring
    history_mb = round(sum(v["mb"] for k, v in subdirs.items() if k not in ("tape", "outcomes", "_before_compact")), 2)
    return {
        "exists": hl_dir.is_dir(),
        "total_files": total_files,
        "total_mb": round(total_bytes / (1024 * 1024), 2),
        "history_without_tape_mb": history_mb,
        "subdirs": subdirs,
        "secret_hits": secret_hits,
        "xs_ml_net_model_exists": ml_model.exists(),
        "xs_ml_net_model_mb": round(ml_model.stat().st_size / (1024 * 1024), 3) if ml_model.exists() else 0.0,
    }


def inspect_ops(root: Path) -> Dict[str, Any]:
    """Read-only ops readiness flags (booleans only — never returns URLs, tokens, or addresses)."""
    from apex import alert_config as ac
    alerts_file = root / "state" / "app" / "alerts.json"
    alert_url_set = bool(ac.alert_url(alerts_file)) if alerts_file.exists() else False
    heartbeat_set = bool(ac.heartbeat_url(alerts_file)) if alerts_file.exists() else False
    return {
        "alert_url_set": alert_url_set,
        "heartbeat_url_set": heartbeat_set,
        "drive_for_desktop_installed": Path(r"C:\Program Files\Google\Drive File Stream").exists(),
    }


def collect(root: Path = Path(".")) -> Dict[str, Any]:
    from apex.app import apex2_data as A2
    root = Path(root)
    return {
        "ledger": inspect_ledger(root),
        "data_hl": inspect_data_hl_snapshot(root),
        "switches": A2.oms_switches(mainnet_dir=root / "state" / "mainnet", ideas_dir=root / "state" / "fund" / "paper_ideas"),
        "evidence_sizing": A2.evidence_sizing(root=root, ttl_s=0.0),
        "ops": inspect_ops(root),
    }


def format_report(data: Dict[str, Any]) -> str:
    lg = data["ledger"]
    dh = data["data_hl"]
    sw = data["switches"]
    ops = data["ops"]
    subdirs_str = ", ".join(f"{k} ({v['mb']} MB)" for k, v in sorted(dh["subdirs"].items())) or "none"
    lines = [
        "=== APEX Owner Preflight (READ-ONLY DRY RUN) ===",
        "",
        "1. Pilot 26-Week Ledger Clock (Reality Check Point 1)",
        f"   Ledger file: {'present' if lg['exists'] else 'missing'} ({lg['lines']} lines, head={lg.get('last_hash_prefix') or 'none'})",
        f"   Books seen: {', '.join(lg['registered_books']) or 'none'}",
        f"   Pilot registered: {lg['pilot_registered']} | fills-on: {lg['fills_on']}",
        f"   If registered today -> 26-week A5 target: {lg['if_started_today_a5_end']}",
        "",
        "2. Paper-Only Forward Twins (Reality Check Point 3)",
        "   " + ", ".join(f"{k}={'ON' if v else 'off'}" for k, v in (sw.get("paper_ideas") or {}).items()),
        "   To enable pilot-cap netted twin: python -m apex.fund.paper_ideas enable netted_pilot_twin",
        "",
        "3. Read-Only data/hl Snapshot Inventory (Reality Check Point 4)",
        f"   data/hl: {dh['total_files']} files, {dh['total_mb']:.1f} MB total ({dh['history_without_tape_mb']:.1f} MB excluding tape/outcomes)",
        f"   Subdirs: {subdirs_str}",
        f"   Secret pattern hits: {len(dh['secret_hits'])} (must be 0)",
        f"   Optional frozen ML model (state/fund/hl_shadow/xs_ml_net.joblib): {'present' if dh['xs_ml_net_model_exists'] else 'absent'} ({dh['xs_ml_net_model_mb']} MB)",
        "",
        "4. Audit Safety Switches & Ops Readiness",
        f"   Live-path switches ON: {sw['on_count']} / {sw['total_count']} (oms_switches.py ships the owner's launch posture: 19 of 21 ON; a switch arms nothing)",
        f"   Alert URL set: {ops['alert_url_set']} | External heartbeat URL set: {ops['heartbeat_url_set']} | Drive for desktop installed: {ops['drive_for_desktop_installed']}",
    ]
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only APEX owner preflight dry-run.")
    ap.add_argument("--root", default=".", help="Repository root")
    ap.add_argument("--json", action="store_true", help="Output JSON")
    a = ap.parse_args(argv)
    data = collect(Path(a.root))
    if a.json:
        print(json.dumps(data, indent=2))
    else:
        print(format_report(data))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""One-shot read-only Operations Sentinel CLI writer for APEX (zero keys, zero orders).

Executes `apex.ops_sentinel.run_sentinel(...)` and writes the structured report
atomically to `state/ops_sentinel.json` (temp file + `os.replace`) so the Control
Center UI can display deterministic operational health without touching the network
inside request handlers.

Usage:
    python scripts/run_ops_sentinel.py
    python scripts/run_ops_sentinel.py --out state/ops_sentinel.json --json
    python scripts/run_ops_sentinel.py --address 0x... --agent 0x...

Exit codes:
    0 — status is OK or WARN (snapshot written cleanly)
    2 — status is CRIT (snapshot written cleanly, operator attention required)
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex import ops_sentinel as S  # noqa: E402

DEFAULT_OUT = Path("state/ops_sentinel.json")


def _resolve_path(raw: str, root: Path) -> Optional[Path]:
    s = (raw or "").strip()
    if not s:
        return None
    p = Path(s)
    return p if p.is_absolute() else (root / p)


def write_json_atomic(path: Path, payload: dict) -> Path:
    """Atomically write strict UTF-8 JSON to `path` via sibling temp file + `os.replace`."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(payload, indent=2, allow_nan=False) + "\n"
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return target


def run_and_write(
    *,
    out_path: Path = ROOT / DEFAULT_OUT,
    address: Optional[str] = None,
    agent_address: Optional[str] = None,
    ledger_dir: Optional[Path] = ROOT / "state" / "ledger",
    recon_path: Optional[Path] = ROOT / "state" / "fund" / "ledger_verify.json",
    hip3_dexes: Sequence[str] = S.DEFAULT_HIP3_DEXES,
    post: Optional[Callable] = None,
    url: str = S.HL_MAINNET_INFO,
    now_ms: Optional[int] = None,
) -> dict:
    """Run all read-only sentinel checks and atomically persist the JSON snapshot."""
    post_fn = post if post is not None else S.requests.post
    rep = S.run_sentinel(
        address=address or None,
        agent_address=agent_address or None,
        ledger_dir=ledger_dir,
        recon_path=recon_path,
        hip3_dexes=hip3_dexes,
        post=post_fn,
        url=url,
        now_ms=now_ms,
    )
    doc = {
        **rep,
        "written_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    write_json_atomic(out_path, doc)
    return doc


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Run APEX read-only Operations Sentinel and atomically write state/ops_sentinel.json."
    )
    ap.add_argument("--root", default=str(ROOT), help="Repository root directory for relative paths")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="Output JSON snapshot path (default: state/ops_sentinel.json)")
    ap.add_argument("--address", default="", help="Optional HL master address for agent expiry check")
    ap.add_argument("--agent", default="", help="Optional HL agent wallet address to verify")
    ap.add_argument("--ledger-dir", default="state/ledger", help="Forward ledger directory (empty to skip)")
    ap.add_argument("--recon-path", default="state/fund/ledger_verify.json", help="Reconciliation report path (empty to skip)")
    ap.add_argument(
        "--hip3-dexes",
        default=",".join(S.DEFAULT_HIP3_DEXES),
        help="Comma-separated HIP-3 dex names to scan (empty to skip)",
    )
    ap.add_argument("--url", default=S.HL_MAINNET_INFO, help="Hyperliquid read-only info endpoint URL")
    ap.add_argument("--json", action="store_true", help="Print full JSON snapshot to stdout")
    args = ap.parse_args(argv)

    root = Path(args.root).resolve()
    out_path = _resolve_path(args.out, root) or (root / DEFAULT_OUT)
    ledger_dir = _resolve_path(args.ledger_dir, root)
    recon_path = _resolve_path(args.recon_path, root)
    dexes = tuple(d.strip() for d in (args.hip3_dexes or "").split(",") if d.strip())

    doc = run_and_write(
        out_path=out_path,
        address=args.address or None,
        agent_address=args.agent or None,
        ledger_dir=ledger_dir,
        recon_path=recon_path,
        hip3_dexes=dexes,
        url=args.url,
    )
    if args.json:
        print(json.dumps(doc, indent=2, allow_nan=False))
    else:
        print(
            f"ops_sentinel: {doc['status']} ({doc['alert_count']} alert(s), "
            f"{len(doc['errors'])} error(s)) -> {out_path}"
        )
        for a in doc["alerts"]:
            print(f"  [{a['severity']}] {a['check']} {a['subject']}: {a['message']}")
    return 0 if doc["status"] != S.CRIT else 2


if __name__ == "__main__":
    raise SystemExit(main())

"""Tamper-evident hash-chained fills, funding, and equity ledger for live/testnet accounts (Audit Y11 & Y10).

Why (docs/audit/parts/system.md, Y11):
  apex/fund/ledger.py records two paper books (hl_core and full_stack_b). The testnet account and mainnet pilot
  lived only in mutable JSONL journals. This module provides a standalone, hash-chained append-only ledger of
  exchange-reported equity, positions, fills, funding settlements, and non-funding transfers, plus an offline
  verifier and external anchor-receipt generator (Audit Y10).

Read-only toward exchanges: accepts exchange snapshots/fills as data, holds no keys, places no orders, and never
modifies state/ledger/ledger.jsonl.

CLI:
  python -m apex.fund.live_ledger verify <ledger_dir>
  python -m apex.fund.live_ledger anchor <ledger_dir>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ZERO_HASH = "0" * 64
LEDGER_FILE = "live_ledger.jsonl"


def _canonical_bytes(record_without_hash: Dict[str, Any]) -> bytes:
    clean = {k: v for k, v in record_without_hash.items() if k != "sha256"}
    return json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str).encode("utf-8")


def record_hash(record: Dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_bytes(record)).hexdigest()


def _iso_utc(ts: Optional[str] = None) -> str:
    if ts:
        return str(ts)
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(ts: str) -> float:
    s = str(ts).strip().replace("Z", "+00:00")
    d = datetime.fromisoformat(s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


def _fill_key(fill: Dict[str, Any]) -> str:
    for k in ("tid", "fill_id", "hash", "id"):
        if fill.get(k) not in (None, ""):
            return f"{k}:{fill[k]}"
    return hashlib.sha256(json.dumps(fill, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:24]


def _append_durable(path: Path, record: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str) + "\n"
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass


def _read_lines(path: Path) -> Tuple[List[Dict[str, Any]], List[str]]:
    errors: List[str] = []
    rows: List[Dict[str, Any]] = []
    if not path.exists():
        return rows, ["ledger file does not exist"]
    raw_bytes = path.read_bytes()
    if raw_bytes and not raw_bytes.endswith(b"\n"):
        errors.append("torn tail: file does not end with newline")
    for idx, raw in enumerate(raw_bytes.splitlines()):
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            errors.append(f"line {idx}: invalid JSON ({type(e).__name__})")
            continue
        if not isinstance(obj, dict):
            errors.append(f"line {idx}: record is not a JSON object")
            continue
        rows.append(obj)
    return rows, errors


class LiveFillsLedger:
    """Append-only hash-chained ledger for one live or testnet account."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.path = self.folder / LEDGER_FILE

    def init_genesis(self, account: str, venue: str, book: str, created_at: Optional[str] = None,
                     note: str = "") -> Dict[str, Any]:
        if self.path.exists() and self.path.stat().st_size > 0:
            raise FileExistsError(f"genesis already exists at {self.path}")
        rec: Dict[str, Any] = {
            "kind": "genesis",
            "seq": 0,
            "prev": ZERO_HASH,
            "ts": _iso_utc(created_at),
            "account": str(account),
            "venue": str(venue),
            "book": str(book),
            "note": str(note),
        }
        rec["sha256"] = record_hash(rec)
        _append_durable(self.path, rec)
        return rec

    def _head_and_seen_fills(self) -> Tuple[Dict[str, Any], set]:
        rows, errs = _read_lines(self.path)
        if errs:
            raise RuntimeError(f"refusing to append to damaged ledger: {errs[0]}")
        if not rows:
            raise RuntimeError("ledger has no genesis line; call init_genesis() first")
        seen = set()
        for r in rows:
            for f in r.get("fills") or []:
                if isinstance(f, dict):
                    seen.add(_fill_key(f))
        return rows[-1], seen

    def append_snapshot(self, *, equity: float, positions: Dict[str, float],
                        fills: Sequence[Dict[str, Any]] = (),
                        funding: Sequence[Dict[str, Any]] = (),
                        transfers: Sequence[Dict[str, Any]] = (),
                        ts: Optional[str] = None,
                        source: str = "exchange_public_info") -> Dict[str, Any]:
        """Append one hourly snapshot of equity, positions, and deduplicated fills/funding/transfers."""
        head, seen_fills = self._head_and_seen_fills()
        stamp = _iso_utc(ts)
        if _parse_iso(stamp) < _parse_iso(str(head["ts"])):
            raise ValueError(f"non-monotonic timestamp {stamp!r} precedes head {head['ts']!r}")

        new_fills: List[Dict[str, Any]] = []
        for f in fills:
            fk = _fill_key(dict(f))
            if fk in seen_fills:
                continue
            seen_fills.add(fk)
            new_fills.append(dict(f))

        fees_usd = sum(float(f.get("fee") or 0.0) for f in new_fills)
        realized_usd = sum(float(f.get("closedPnl") or f.get("closed_pnl") or 0.0) for f in new_fills)
        funding_usd = sum(float(x.get("usdc") or x.get("amount") or 0.0) for x in funding)
        transfer_usd = sum(float(x.get("usdc") or x.get("amount") or 0.0) for x in transfers)
        prev_eq = head.get("equity")
        eq_delta = (float(equity) - float(prev_eq)) if isinstance(prev_eq, (int, float)) else None

        rec: Dict[str, Any] = {
            "kind": "hour",
            "seq": int(head["seq"]) + 1,
            "prev": str(head["sha256"]),
            "ts": stamp,
            "equity": round(float(equity), 6),
            "equity_delta_usd": None if eq_delta is None else round(eq_delta, 6),
            "positions": {str(k): round(float(v), 8) for k, v in sorted(positions.items()) if float(v) != 0.0},
            "fills": new_fills,
            "funding": [dict(x) for x in funding],
            "transfers": [dict(x) for x in transfers],
            "fees_usd": round(fees_usd, 6),
            "realized_pnl_usd": round(realized_usd, 6),
            "funding_usd": round(funding_usd, 6),
            "net_transfer_usd": round(transfer_usd, 6),
            "source": str(source),
        }
        rec["sha256"] = record_hash(rec)
        _append_durable(self.path, rec)
        return rec


def verify_chain(folder_or_file: Path, expected_genesis_hash: Optional[str] = None) -> Dict[str, Any]:
    """Verify hash-chain integrity, monotonic sequence/timestamps, fill uniqueness, and optional genesis pin."""
    p = Path(folder_or_file)
    path = p / LEDGER_FILE if p.is_dir() else p
    rows, errors = _read_lines(path)
    if not rows:
        return {"ok": False, "lines": 0, "genesis_hash": None, "head_hash": None, "head_seq": None,
                "total_fills": 0, "errors": errors or ["empty ledger"]}

    seen_fills = set()
    prev_hash = ZERO_HASH
    prev_ts: Optional[float] = None
    total_fills = 0

    for i, r in enumerate(rows):
        if i == 0:
            if r.get("kind") != "genesis":
                errors.append("line 0: expected kind='genesis'")
            if r.get("prev") != ZERO_HASH:
                errors.append("line 0: genesis prev must be 64 zeroes")
        else:
            if r.get("prev") != prev_hash:
                errors.append(f"line {i}: broken prev hash (expected {prev_hash[:12]}, got {str(r.get('prev'))[:12]})")
        if r.get("seq") != i:
            errors.append(f"line {i}: seq mismatch (expected {i}, got {r.get('seq')})")
        want = record_hash(r)
        if r.get("sha256") != want:
            errors.append(f"line {i}: sha256 mismatch (tampered record)")
        try:
            t = _parse_iso(str(r.get("ts") or ""))
            if prev_ts is not None and t < prev_ts:
                errors.append(f"line {i}: timestamp moved backward ({r.get('ts')})")
            prev_ts = t
        except ValueError:
            errors.append(f"line {i}: unreadable timestamp {r.get('ts')!r}")
        for f in r.get("fills") or []:
            if isinstance(f, dict):
                fk = _fill_key(f)
                if fk in seen_fills:
                    errors.append(f"line {i}: duplicate fill id {fk}")
                seen_fills.add(fk)
                total_fills += 1
        prev_hash = str(r.get("sha256") or "")

    genesis_hash = str(rows[0].get("sha256") or "")
    if expected_genesis_hash and genesis_hash != expected_genesis_hash:
        errors.append(f"genesis pin mismatch: expected {expected_genesis_hash[:12]}, got {genesis_hash[:12]}")

    return {
        "ok": len(errors) == 0,
        "lines": len(rows),
        "genesis_hash": genesis_hash,
        "head_hash": str(rows[-1].get("sha256") or ""),
        "head_seq": rows[-1].get("seq"),
        "head_ts": rows[-1].get("ts"),
        "head_equity": rows[-1].get("equity"),
        "total_fills": total_fills,
        "errors": errors,
    }


def anchor_receipt(folder_or_file: Path) -> Dict[str, Any]:
    """Generate a compact, secret-free external anchor receipt for outside-party retention (Audit Y10)."""
    res = verify_chain(folder_or_file)
    if not res["ok"]:
        raise ValueError(f"cannot anchor invalid ledger: {res['errors']}")
    return {
        "ledger_type": "apex_live_fills_v1",
        "lines": res["lines"],
        "genesis_hash": res["genesis_hash"],
        "head_seq": res["head_seq"],
        "head_hash": res["head_hash"],
        "head_ts": res["head_ts"],
        "head_equity": res["head_equity"],
        "total_fills": res["total_fills"],
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Verify or export an anchor receipt for an APEX live fills ledger.")
    ap.add_argument("cmd", choices=("verify", "anchor"))
    ap.add_argument("path", help="Ledger directory or live_ledger.jsonl file")
    ap.add_argument("--genesis", default=None, help="Optional pinned genesis sha256 (Audit Y10)")
    args = ap.parse_args(argv)
    if args.cmd == "verify":
        out = verify_chain(Path(args.path), expected_genesis_hash=args.genesis)
        print(json.dumps(out, indent=2))
        return 0 if out["ok"] else 1
    out = anchor_receipt(Path(args.path))
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

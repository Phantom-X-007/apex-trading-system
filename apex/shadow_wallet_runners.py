"""Wave 45-A unified forward shadow runner for the two wallet-tape books: copy_book (cluster 284) and whale_exit (cluster 281).

python -m apex.shadow_wallet_runners --offline-only --json     evaluate both books from the local wallet tape, write the sealed snapshot
python -m apex.shadow_wallet_runners --forward --json          also run each book's own recording pass first (public reads, no orders)

PAPER / SHADOW ONLY. It holds no venue, no order and no key, imports nothing from apex.live, and sends nothing. Both books keep their own
registered rules, constants and verdict bars; this module only reads the wallet tape they read (state/wallet_book and state/vault_book
snapshots, the clearinghouse positions of the ranked and big wallets, hourly) and reports where each book stands.

What it will not do:
  * It never invents a trade, a fill or a PnL. A book with no wallet tape reports WAITING_FOR_WALLET_TAPE; a copy_book with tape but no vet
    reports WAITING_FOR_FIRST_VET (a vet is a network job, copy_book's own); every number reported is read from a record the book keeps or
    recomputed by the book's own pure functions from the tape.
  * offline_only=True (the default) makes no network call and writes nothing but its own sealed snapshot. The books' own state is read,
    never written; whale_exit events not yet scanned are only previewed in memory (capped at MAX_PREVIEW_PAIRS) and never recorded here.
  * offline_only=False runs copy_book.run() (no network) and whale_exit.tick() (public hourly candles for scoring) first. They write only
    their own files, exactly as their own CLIs do; copy_book's weekly vet is not run from here.
  * Wallet and vault identifiers are never emitted: each is replaced by a short SHA-256 tag. Money and returns are exact Decimal strings.

The sealed snapshot is state/shadow_wallet_runners.json: sorted, no floats, a snapshot_sha256 over everything else, verified by
verify_shadow_wallet_snapshot() (schema, shadow flags, viewer safety, hash).
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import re
import sys
import tempfile
import time
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
SCHEMA = "apex.shadow_wallet_runners.v1"
WAVE = "45-A"
OUTPUT_NAME = "shadow_wallet_runners.json"
COPY_BOOK_CLUSTER = 284
WHALE_EXIT_CLUSTER = 281
MAX_PREVIEW_PAIRS = 48                      # newest unscanned snapshot pairs a whale_exit preview reads (each pair is two parquet files)
MAX_LISTED = 10                             # rows of any list in the snapshot (events, followed accounts, stops)
_FORBIDDEN_PARTS = frozenset({"mainnet", "testnet", ".git"})
_ID_SALT = b"apex.shadow_wallet_runners.v1:"

STATUSES = frozenset({"OK", "PARTIAL", "WAITING_FOR_WALLET_TAPE", "DEGRADED"})
BOOK_STATUSES = frozenset({"OK", "WAITING_FOR_WALLET_TAPE", "WAITING_FOR_FIRST_VET", "WAITING_FOR_POST_VET_SNAPSHOTS", "ERROR_READING_RECORD"})

_ADDRESS_RE = re.compile(r"0x[0-9a-fA-F]{8,}")
_URL_RE = re.compile(r"(?:https?|wss?|ftp)://", re.IGNORECASE)
_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\|/(?:Users|home|root|var|tmp|etc|opt|srv|mnt)/)")
_SHA_RE = re.compile(r"[0-9a-f]{64}")


# ---------------------------------------------------------------------------
# Identity masking, exact numbers and canonical JSON
# ---------------------------------------------------------------------------
def mask_wallet(identifier: Any) -> str:
    """A stable short tag for a wallet or vault id; the id itself (a 0x address) is never emitted."""
    text = str(identifier or "")
    return "wid_" + hashlib.sha256(_ID_SALT + text.encode("utf-8")).hexdigest()[:12]


def _dec(value: Any, places: int = 6) -> Optional[str]:
    """A finite number as an exact fixed-point Decimal string, or None. Floats never reach the wire."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(repr(float(value))) if not isinstance(value, (int, Decimal)) else Decimal(value)
    except (TypeError, ValueError, InvalidOperation):
        return None
    if not number.is_finite():
        return None
    # Explicit rounding: ccxt's precision helpers leave the calling thread's Decimal context at ROUND_HALF_UP, so a quantize that
    # read the ambient context printed 1.005 as "1.01" or "1.00" depending on what else had run in the process.
    return format(number.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN), "f")


def _int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if math.isfinite(number) and number == int(number) else None


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _has_float(value: Any) -> bool:
    if isinstance(value, float):
        return True
    if isinstance(value, Mapping):
        return any(_has_float(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_float(v) for v in value)
    return False


def _assert_viewer_safe(doc: Any) -> None:
    """No address, URL, host path or float anywhere in the document, keys included."""
    if _has_float(doc):
        raise ValueError("float on the wire")
    text = canonical_json(doc)
    for pattern, what in ((_ADDRESS_RE, "a wallet address"), (_URL_RE, "a URL"), (_PATH_RE, "a host path")):
        if pattern.search(text):
            raise ValueError(f"viewer-unsafe: {what}")


def _seal(body: Mapping[str, Any]) -> Dict[str, Any]:
    doc = {k: v for k, v in body.items() if k != "snapshot_sha256"}
    doc["snapshot_sha256"] = hashlib.sha256(canonical_json(doc).encode("utf-8")).hexdigest()
    return doc


def verify_shadow_wallet_snapshot(doc: Any) -> bool:
    """True only for an untampered snapshot of this schema. Accepts a mapping or a path. Never raises."""
    try:
        if isinstance(doc, (str, os.PathLike)):
            doc = json.loads(Path(doc).read_text(encoding="utf-8"))
        if not isinstance(doc, Mapping) or doc.get("schema") != SCHEMA:
            return False
        if (doc.get("paper_shadow_only") is not True or doc.get("live_order_capable") is not False
                or doc.get("execution_mode") != EXECUTION_MODE or doc.get("viewer_safe") is not True
                or doc.get("status") not in STATUSES):
            return False
        for name in ("copy_book", "whale_exit"):
            book = doc.get(name)
            if not isinstance(book, Mapping) or book.get("status") not in BOOK_STATUSES or book.get("order_count") != 0:
                return False
        claimed = doc.get("snapshot_sha256")
        if not isinstance(claimed, str) or not _SHA_RE.fullmatch(claimed):
            return False
        body = {k: v for k, v in doc.items() if k != "snapshot_sha256"}
        if not hmac.compare_digest(hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest(), claimed):
            return False
        _assert_viewer_safe(doc)
        return True
    except Exception:  # noqa: BLE001 - verification fails closed and never raises
        return False


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
def _safe_dir(path: Any, what: str) -> Path:
    p = Path(path)
    if any(part in _FORBIDDEN_PARTS for part in p.parts):
        raise ValueError(f"{what} may not be inside mainnet, testnet or .git")
    return p


def default_state_dir() -> Path:
    """APEX_STATE_DIR, else this checkout's state/, else (inside a git worktree) the main checkout's state/."""
    env = os.environ.get("APEX_STATE_DIR")
    if env:
        return Path(env)
    root = Path(__file__).resolve().parent.parent
    if (root / "state").is_dir():
        return root / "state"
    marker = root / ".git"
    try:
        if marker.is_file():
            text = marker.read_text(encoding="utf-8", errors="replace").strip()
            if text.startswith("gitdir:"):
                gitdir = Path(text.split(":", 1)[1].strip())
                if gitdir.parent.name == "worktrees" and (gitdir.parent.parent.parent / "state").is_dir():
                    return gitdir.parent.parent.parent / "state"
    except OSError:
        pass
    return root / "state"


# ---------------------------------------------------------------------------
# The wallet tape
# ---------------------------------------------------------------------------
def _hours_in(book: Path) -> List[Any]:
    import pandas as pd
    return sorted(pd.Timestamp(f"{p.parent.name} {p.stem}:00") for p in (Path(book) / "snaps").glob("*/*.parquet"))


def _tape_summary(book: Path) -> Dict[str, Any]:
    hours = _hours_in(book)
    out: Dict[str, Any] = {"present": bool(hours), "hours": len(hours), "first_hour": str(hours[0]) if hours else None,
                           "last_hour": str(hours[-1]) if hours else None, "wallets_last_hour": None, "positions_last_hour": None}
    if hours:
        try:
            import pandas as pd
            last = pd.read_parquet(Path(book) / "snaps" / f"{hours[-1]:%Y-%m-%d}" / f"{hours[-1]:%H}.parquet")
            key = "wallet" if "wallet" in last.columns else ("vault" if "vault" in last.columns else None)
            out["wallets_last_hour"] = int(last[key].nunique()) if key else None
            out["positions_last_hour"] = int((last["coin"] != "").sum()) if "coin" in last.columns else None
        except Exception:  # noqa: BLE001 - a half-written newest file does not stop the report
            out["last_file_readable"] = False
    return out


def _data_lake_summary(data_dir: Path) -> Dict[str, Any]:
    hl = Path(data_dir) / "hl"
    fills = hl / "wallet_fills"
    return {"wallets_roster_present": (hl / "wallets.jsonl").is_file(), "vaults_roster_present": (hl / "vaults.jsonl").is_file(),
            "wallet_fill_files": sum(1 for _ in fills.glob("*")) if fills.is_dir() else 0}


# ---------------------------------------------------------------------------
# copy_book (cluster 284)
# ---------------------------------------------------------------------------
def _book_header(name: str, cluster: int) -> Dict[str, Any]:
    return {"book": name, "cluster": cluster, "paper_only": True, "order_count": 0, "fabricated_trades": 0}


def _copy_book_section(state: Path, now, forward: bool, errors: List[str]) -> Dict[str, Any]:
    from apex import copy_book as cb
    wallets, vaults = state / "wallet_book", state / "vault_book"
    cstate, shadow = state / "copy_book", state / "fund" / "hl_shadow"
    out = _book_header(cb.NAME, COPY_BOOK_CLUSTER)
    out.update(registered_bar={"weeks": cb.WEEKS, "t_bar": _dec(cb.T_BAR, 2), "min_scored_share": _dec(cb.MIN_SCORED_SHARE, 2)},
               forward_run=None, vet_due=None, status="WAITING_FOR_WALLET_TAPE")
    hours = sorted(set(_hours_in(wallets)) | set(_hours_in(vaults)))
    if not hours:
        out["note"] = "no wallet or vault snapshot has been recorded: nothing to follow, nothing to score"
        return out
    try:
        if forward:
            out["forward_run"] = str(cb.run(now, cstate, wallets, vaults, shadow).get("status"))
        vets = cb.load_vets(cstate)
        out["vet_due"] = bool(cb.vet_due(cstate, now))
        out["vets_recorded"] = len(vets)
        if not vets:
            out["status"] = "WAITING_FOR_FIRST_VET"
            out["note"] = "snapshots are recorded; the book starts at its first vet (python -m apex.copy_book vet, a read-only network job)"
            return out
        built = cb.build(cstate, wallets, vaults)
        last = vets[-1]
        out.update(vet_stamp=str(last["stamp"]), universe=len(last.get("universe") or []), followed=len(last.get("followed") or []),
                   control_draws=len(last.get("random") or []))
        out["followed_accounts"] = [{"id": mask_wallet(a), "kind": str((last.get("kind") or {}).get(a, "unknown"))}
                                    for a in (last.get("followed") or [])[:MAX_LISTED]]
        if built is None:
            out["status"] = "WAITING_FOR_POST_VET_SNAPSHOTS"
            out["note"] = "a vet exists but no hourly snapshot after it has been recorded yet"
            return out
        verdict = cb.verdict(built["copy"], built["control"], built["first"], now)
        out["status"] = "OK"
        out["first_scored_day"] = str(built["first"].date())
        out["last_snapshot_hour"] = str(built["last_hour"])
        out["days_scored"] = _int(verdict.get("days"))
        out["weeks"] = _int(verdict.get("weeks"))
        out["verdict"] = str(verdict.get("verdict"))
        if verdict.get("note"):
            out["verdict_note"] = re.sub(r"[^A-Za-z0-9 .,:;%()/+-]", "", str(verdict["note"]))[:200]
        out["mean_diff_bp"] = _dec(verdict.get("mean_diff_bp"), 2)
        out["t_stat"] = _dec(verdict.get("t"), 2)
        out["total_copy_return"] = _dec(verdict.get("total_copy"), 6)
        out["total_control_return"] = _dec(verdict.get("total_control"), 6)
        out["auto_stops"] = [{"t": str(s.get("t")), "id": mask_wallet(s.get("acct")), "live_return": _dec(s.get("live"), 4),
                              "record_pace_return": _dec(s.get("record"), 4)} for s in (built["stops"] or [])[:MAX_LISTED]]
        out["auto_stop_count"] = len(built["stops"] or [])
        out["funding"] = "not charged (the snapshots carry none)"
    except Exception as exc:  # noqa: BLE001 - one unreadable record stops this book's report, not the other book's
        out["status"] = "ERROR_READING_RECORD"
        out["error_type"] = type(exc).__name__
        errors.append(f"copy_book:{type(exc).__name__}")
    return out


# ---------------------------------------------------------------------------
# whale_exit (cluster 281)
# ---------------------------------------------------------------------------
def _preview_unscanned(we, state: Path, wallets: Path, hours: List[Any]) -> Dict[str, Any]:
    """Events the wallet tape holds that whale_exit has not scanned yet, found by its own detect() in memory and recorded nowhere."""
    import pandas as pd
    mark = state / "scan.json"
    try:
        done = pd.Timestamp(json.loads(mark.read_text(encoding="utf-8"))["through"])
    except (OSError, ValueError, KeyError):
        done = None
    last_event: Dict[str, Any] = {}
    for e in we._jsonl(state / "events.jsonl"):
        last_event[e["coin"]] = max(last_event.get(e["coin"], pd.Timestamp.min), pd.Timestamp(e["h"]))
    have = set(hours)
    pairs = [h for h in hours if h >= we.START and (done is None or h > done) and h - we.HOUR in have]
    skipped = max(len(pairs) - MAX_PREVIEW_PAIRS, 0)
    found: List[Dict[str, Any]] = []
    for h in pairs[skipped:]:
        prev = pd.read_parquet(we.wallet_book.snap_path(wallets, h - we.HOUR))
        cur = pd.read_parquet(we.wallet_book.snap_path(wallets, h))
        found += we.detect(prev, cur, h, last_event)
    return {"unscanned_pairs": len(pairs), "pairs_read": len(pairs) - skipped, "pairs_skipped_over_cap": skipped,
            "preview_events": len(found),
            "preview_event_rows": [{"hour": e["h"], "coin": str(e["coin"]), "side": int(e["side"]), "holders": int(e["holders"])}
                                   for e in found[:MAX_LISTED]],
            "recorded_by_this_module": False}


def _whale_exit_section(state: Path, now, forward: bool, post: Optional[Callable], errors: List[str]) -> Dict[str, Any]:
    from apex import whale_exit as we
    wallets, wstate, core = state / "wallet_book", state / "whale_exit", state / "hl_core_exec" / "stack_core"
    out = _book_header(we.NAME, WHALE_EXIT_CLUSTER)
    out.update(registered_bar={"weeks": we.WEEKS, "t_bar": _dec(we.T_BAR, 2), "hold_hours": we.HOLD_H, "cut": _dec(we.CUT, 2)},
               forward_run=None, status="WAITING_FOR_WALLET_TAPE")
    hours = sorted(_hours_in(wallets))
    if not hours:
        out["note"] = "no wallet snapshot has been recorded: no ranked-wallet cut can be read"
        return out
    try:
        if forward:
            out["forward_run"] = we.tick(now, wstate, wallets, core, post if post is not None else we._default_post)
            out["forward_run"] = {k: (v if isinstance(v, (bool, int, str)) or v is None else str(v)) for k, v in out["forward_run"].items()}
        events = we._jsonl(wstate / "events.jsonl")
        scores = we._jsonl(wstate / "scores.jsonl")
        legs = we._jsonl(wstate / "legs.jsonl")
        verdict = we.verdict(scores, now)
        out["status"] = "OK"
        out["events_recorded"] = len(events)
        out["events_scored"] = _int(verdict.get("events_scored"))
        out["weeks"] = _int(verdict.get("weeks"))
        out["verdict"] = str(verdict.get("verdict"))
        out["a_events"] = _int(verdict.get("a_events"))
        out["a_mean_bp"] = _dec(verdict.get("a_mean_bp"), 2)
        out["b_events"] = _int(verdict.get("b_events"))
        out["b_mean_bp"] = _dec(verdict.get("b_mean_bp"), 2)
        out["b_t_stat"] = _dec(verdict.get("b_t"), 2)
        out["b_total_return"] = _dec(verdict.get("b_total"), 6)
        out["latest_events"] = [{"hour": str(e.get("h")), "coin": str(e.get("coin")), "side": _int(e.get("side")), "holders": _int(e.get("holders"))}
                                for e in events[-MAX_LISTED:]]
        out["legs_records"] = len(legs)
        out["legs_last_recorded"] = str(legs[-1].get("t")) if legs else None
        out["wallet_snapshot_hours"] = len(hours)
        out.update(_preview_unscanned(we, wstate, wallets, hours))
        if not events:
            out["note"] = "the wallet tape is recorded but whale_exit has found no event yet (python -m apex.whale_exit tick records them)"
    except Exception as exc:  # noqa: BLE001
        out["status"] = "ERROR_READING_RECORD"
        out["error_type"] = type(exc).__name__
        errors.append(f"whale_exit:{type(exc).__name__}")
    return out


# ---------------------------------------------------------------------------
# The runner
# ---------------------------------------------------------------------------
def build_wallet_shadow_snapshot(state_dir: Any, data_dir: Any = None, *, offline_only: bool = True, now_ms: Optional[int] = None,
                                 post: Optional[Callable] = None) -> Dict[str, Any]:
    """Evaluate both books and return the sealed snapshot. Writes nothing (the books' own forward passes aside, when offline_only=False)."""
    import pandas as pd
    if not isinstance(offline_only, bool):
        raise ValueError("offline_only must be a strict bool")
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or not 0 <= now_ms <= 4_102_444_800_000:
        raise ValueError("now_ms must be an epoch-ms integer")
    state = _safe_dir(state_dir, "state_dir")
    data = _safe_dir(data_dir if data_dir is not None else state.parent / "data", "data_dir")
    now = pd.Timestamp(now_ms, unit="ms")                      # naive UTC, as both books keep their clocks
    errors: List[str] = []
    copy_section = _copy_book_section(state, now, not offline_only, errors)
    whale_section = _whale_exit_section(state, now, not offline_only, post, errors)
    waiting = [s["status"] == "WAITING_FOR_WALLET_TAPE" for s in (copy_section, whale_section)]
    if errors:
        status = "DEGRADED"
    elif all(waiting):
        status = "WAITING_FOR_WALLET_TAPE"
    elif any(s["status"] != "OK" for s in (copy_section, whale_section)):
        status = "PARTIAL"
    else:
        status = "OK"
    doc = {
        "schema": SCHEMA, "wave": WAVE, "generated_at_ms": now_ms, "status": status, "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE, "viewer_safe": True,
        "offline_only": offline_only, "network_allowed": not offline_only,
        "wallet_tape": {"wallet_book": _tape_summary(state / "wallet_book"), "vault_book": _tape_summary(state / "vault_book"),
                        "data_lake": _data_lake_summary(data)},
        "copy_book": copy_section, "whale_exit": whale_section,
        "errors": errors,
        "honesty": {
            "no_fabricated_trades_or_pnl": True,
            "wallet_ids": "every wallet or vault id is replaced by a short SHA-256 tag; none is emitted",
            "numbers": "exact Decimal strings read from the books' own records or recomputed by their own pure functions",
            "forward_only": "each book scores only days after its registration; nothing here is a backtest",
            "candidate_changes_nothing": "a CANDIDATE verdict changes nothing by itself: any traded copy or overlay is a new registration and the owner's decision"},
    }
    _assert_viewer_safe(doc)
    return _seal(doc)


def write_wallet_shadow_snapshot(doc: Mapping[str, Any], state_dir: Any) -> Path:
    """Atomic write of a verified snapshot to <state_dir>/shadow_wallet_runners.json (temp file in the same folder, fsync, replace)."""
    if not verify_shadow_wallet_snapshot(doc):
        raise ValueError("refusing to write a snapshot that does not verify")
    folder = _safe_dir(state_dir, "state_dir")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / OUTPUT_NAME
    handle, tmp_name = tempfile.mkstemp(prefix=OUTPUT_NAME + ".", suffix=".tmp", dir=str(folder))
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as tmp:
            tmp.write(json.dumps(doc, sort_keys=True, indent=1, ensure_ascii=True, allow_nan=False) + "\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def run_wallet_shadow_runners(state_dir: Any, data_dir: Any = None, *, offline_only: bool = True, now_ms: Optional[int] = None,
                              write: bool = True, post: Optional[Callable] = None) -> Dict[str, Any]:
    """Evaluate copy_book (#284) and whale_exit (#281) against the local wallet tape and write the sealed snapshot."""
    doc = build_wallet_shadow_snapshot(state_dir, data_dir, offline_only=offline_only, now_ms=now_ms, post=post)
    if write:
        write_wallet_shadow_snapshot(doc, state_dir)
    return doc


def main(argv: Optional[Iterable[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="APEX Wave 45-A forward shadow runner for copy_book (284) and whale_exit (281); paper only")
    ap.add_argument("--state-dir", default=None, help="state directory (default: APEX_STATE_DIR, this checkout's state, or the main checkout's)")
    ap.add_argument("--data-dir", default=None, help="data directory (default: <state-dir>/../data)")
    ap.add_argument("--offline-only", action="store_true", help="no network, nothing written but the sealed snapshot (the default)")
    ap.add_argument("--forward", action="store_true", help="run each book's own recording pass first (copy_book.run, whale_exit.tick)")
    ap.add_argument("--no-write", action="store_true", help="print only; do not write state/shadow_wallet_runners.json")
    ap.add_argument("--now-ms", type=int, default=None, help="decision clock in epoch ms (default: wall clock)")
    ap.add_argument("--json", action="store_true", help="print the whole snapshot as JSON")
    args = ap.parse_args(list(argv) if argv is not None else None)
    if args.forward and args.offline_only:
        ap.error("--forward and --offline-only are opposites")
    state = Path(args.state_dir) if args.state_dir else default_state_dir()
    doc = run_wallet_shadow_runners(state, args.data_dir, offline_only=not args.forward, now_ms=args.now_ms, write=not args.no_write)
    if args.json:
        print(json.dumps(doc, sort_keys=True, indent=1, ensure_ascii=True, allow_nan=False))
    else:
        print(f"{doc['status']}: copy_book {doc['copy_book']['status']}, whale_exit {doc['whale_exit']['status']}, "
              f"sha256 {doc['snapshot_sha256'][:12]}, verified {verify_shadow_wallet_snapshot(doc)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

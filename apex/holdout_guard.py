"""Sealed holdout DATE WINDOWS and the one guard every reader of them goes through (W62 F6, GROUND_TRUTH section 5).

Why: holdouts are opened once, recorded before they are read (``apex/validation/holdout.open_once`` writes
``reports/holdout_openings.jsonl``). Refusing a folder by NAME is not enough: ``master_fund_ab_v2_upgrade`` refused ``y2026`` but read
data/hl/d1 through 2026-09-30, the same dates as the HL holdout, and ``max_profit_cherry_pick_allocator`` read data/lab/y2026 outright.
A holdout is a span of DATES of a DATASET, so the guard works on dates:

- ``SEALED_WINDOWS``: each registered window - the data folders it seals (paths under ``data/``), its first and last day (inclusive; an
  open end means "to the end of the folder") and the registration it comes from.
- ``guard_frame(df, purpose, dataset=...)`` / ``assert_no_holdout_rows(index, purpose, dataset=...)`` raise ``HoldoutGuardError`` when
  rows fall inside a window that seals ``dataset``, unless an ``open_once`` record exists for that purpose AND that window
  (``open_once(..., windows=(window_id,))``). A study that registered the holdout passes; anything else is refused.
- ``development_mask`` / ``clip_to_development``: what a non-study reader (an allocator, a fund simulator) does instead - drop every sealed
  row before any number is computed, then assert none is left.

Windows whose dataset scope or end is not stated anywhere in the repo are NOT registered here (no guessing); they are listed in
``AMBIGUOUS_WINDOWS`` and docs/pending/W62_HOLDOUT_GUARD_REMAINING.md for the owner to settle.
Research only: no order, no live file, no network. Reads only the openings record.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Sequence, Tuple

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RECORDS = REPO_ROOT / "reports" / "holdout_openings.jsonl"


class HoldoutGuardError(RuntimeError):
    """Rows of a sealed holdout window reached a reader without an open_once record for that window and purpose."""


@dataclass(frozen=True)
class SealedWindow:
    window_id: str
    datasets: Tuple[str, ...]          # path prefixes under data/ ("lab/y2026" seals data/lab/y2026/*; "funding/binance_" a file prefix)
    start: str                         # first sealed UTC day, inclusive
    end: Optional[str]                 # last sealed UTC day, inclusive; None = to the end of the folder
    source: str


SEALED_WINDOWS: Tuple[SealedWindow, ...] = (
    SealedWindow(
        "lab_y2026", ("lab/y2026", "lab/y2026_ext"), "2026-01-01", None,
        "docs/HL_EDGE.md 'The holdout, locked. 2026 (data/lab/y2026, 20 coins, scored from 2026-01-01 ...)' (rebalance_clock) and every "
        "lab study's 'held: data/lab/y2026 (2026-01..10)'; apex/strat_lab.py WARM (scored from 2026-01-01); GROUND_TRUTH section 3",
    ),
    SealedWindow(
        "hl_native_holdout", ("hl/d1", "funding/hyperliquid_"), "2025-07-01", "2026-09-30",
        "docs/HL_EDGE.md cluster 38 'Locked holdout 2025-07-01 to 2026-04-03' and later HL clusters 'holdout 2025-07-01 to 2026-09-30'; "
        "apex/hl_edge.py HOLDOUT_START / BULK_END; GROUND_TRUTH section 5. End = 2026-09-30, the end most HL clusters "
        "registered; cluster 52 runs to the latest close and cluster 269 to 2026-10-31 (AMBIGUOUS_WINDOWS: the owner settles the end)",
    ),
    SealedWindow(
        "binance_858_holdout", ("universe", "funding/binance_"), "2025-01-01", "2026-09-30",
        "docs/HL_EDGE.md '858 Binance perps ... development 2022-03-01 to 2024-12-31, holdout 2025-01-01 to 2026-09-30' "
        "(apex/broad.py data/universe); GROUND_TRUTH section 5",
    ),
    SealedWindow(
        "xyz_holdout", ("hl/xyz",), "2026-07-01", "2026-11-06",
        "apex/hl_xyz.py DEV_END, HOLD_START, HOLD_END = 2026-06-30, 2026-07-01, 2026-11-06; GROUND_TRUTH section 5",
    ),
)

# Seen in the repo but not registrable without guessing a scope or an end: listed for the owner, never enforced here.
AMBIGUOUS_WINDOWS: Tuple[Dict[str, str], ...] = (
    {"window": "frontier SEALED_FROM 2026-09-01", "source": "apex/frontiers/common.py:39, apex/features/frontier_feature_store.py:74, "
     "apex/missed_frontiers_f01_f08_engine.py:63, apex/data_catalog.py:411; docs/pending/WAVE40B_EIGHT_FRONTIERS_F01_F08_PROPOSAL.md:31 "
     "(F02/F04 study window to 2026-08-31 on data/m1, data/depth and the BTC/ETH H1 files; '2026-09-01 onward ... never read')",
     "why": "stated only in a pending proposal (no HL_EDGE registration) and with no end day; the 2026-09-01..2026-11-22 end seen for the "
     "Shizu lab is in an archived handoff only (docs/archive/AGENT_HANDOFF_2026-11-12_to_25.md:1185), not a registration"},
    {"window": "hl_native_holdout end 2026-09-30", "source": "docs/HL_EDGE.md:50 and :185 (clusters 38, 47-49: to 2026-04-03), :1026, "
     ":1105, :3850, :5849 (to 2026-09-30), :3257 (cluster 269 hl_inflow: to 2026-10-31), :323 (cluster 52 hype_flow: 'to the latest close')",
     "why": "the registered end is not one date: the union of the registrations is open-ended (cluster 52), not 2026-09-30. Extending the "
     "window seals the hl/d1 rows after 2026-09-30 that the cherry-pick allocator reads for PAXG, so it is the owner's call"},
)

# Holdouts that the registration text settles as belonging to ONE registration, not to a dataset: never a firm-wide window here (a
# global window would seal other studies' development data). Each is guarded by its study's own opening record.
REGISTRATION_SCOPED_HOLDOUTS: Tuple[Dict[str, str], ...] = (
    {"holdout": "HL_EDGE 141 shock_cross_section: 2024-01-01 to the end of data/lab/y2026, on data/lab/build + data/lab/y2026",
     "source": "docs/HL_EDGE.md section 141 'The holdout (2024-01-01 to the end of `data/lab/y2026`, `data/lab/build` and `y2026`, opened "
     "once)' and 'Holdout data (clarification). data/lab/build and data/lab/y2026 joined per coin; the period ends at their last bar'",
     "guard": "apex/shock_cross.py OPENED = reports/shock_cross_holdout_opened.txt (refuses a second opening); the y2026 part is also "
     "the firm-wide lab_y2026 window. data/lab/build is the development set of every other lab study, so it stays unsealed"},
)

# open_once records written before windows were recorded (they name a purpose only). Mapped only where the study's own code states the
# window it opened; everything else must record windows=(...) to pass the guard.
LEGACY_RECORD_WINDOWS: Dict[str, Tuple[str, ...]] = {
    "buy_the_breakers": ("lab_y2026",),        # apex/buy_the_breakers.py:8, 311: holdout to the end of data/lab/y2026
}

_WINDOWS_BY_ID: Dict[str, SealedWindow] = {w.window_id: w for w in SEALED_WINDOWS}


def _norm_dataset(dataset: str) -> str:
    d = str(dataset).replace("\\", "/").strip().lstrip("./")
    if d.startswith("data/"):
        d = d[len("data/"):]
    marker = "/data/"
    if marker in "/" + d:                       # an absolute path: keep what follows the last data/
        d = ("/" + d).rsplit(marker, 1)[1]
    return d


def windows_for(dataset: str) -> Tuple[SealedWindow, ...]:
    """The registered windows that seal ``dataset`` (a path under data/, relative or absolute)."""
    d = _norm_dataset(dataset)
    out = []
    for w in SEALED_WINDOWS:
        for pref in w.datasets:
            if d == pref or d.startswith(pref.rstrip("/") + "/") or (pref.endswith("_") and "/" in pref and d.startswith(pref)):
                out.append(w)
                break
    return tuple(out)


def dataset_of(path: Any, root: Any = None) -> str:
    """The dataset name of a file a reader opened: its path relative to ``root`` (the data folder the reader was given) when it lies
    under it, else what follows the last ``data/``. When neither names a sealed folder, the longest tail of the path that does is used,
    so a lake copied to a folder not called ``data`` (a fixture, a mirror) is still recognised. Over-matching only refuses more."""
    p = Path(str(path))
    if root is not None:
        try:
            rel = p.resolve().relative_to(Path(str(root)).resolve()).as_posix()
            if windows_for(rel):
                return rel
        except (OSError, ValueError):
            pass
    d = _norm_dataset(str(p))
    if windows_for(d):
        return d
    parts = d.split("/")
    for i in range(1, len(parts)):
        tail = "/".join(parts[i:])
        if windows_for(tail):
            return tail
    return d


def _days(index: Iterable[Any]) -> pd.Series:
    idx = pd.DatetimeIndex(pd.to_datetime(index if isinstance(index, pd.Index) else list(index)))
    if idx.tz is not None:
        idx = idx.tz_convert("UTC").tz_localize(None)
    return pd.Series(idx.strftime("%Y-%m-%d"), dtype=object)


def _in_window(days: pd.Series, w: SealedWindow) -> pd.Series:
    m = days >= w.start
    if w.end is not None:
        m &= days <= w.end
    return m


def holdout_rows(index: Iterable[Any], *, dataset: str) -> Dict[str, int]:
    """{window_id: rows of ``index`` inside it} for the windows sealing ``dataset`` (only windows with rows)."""
    wins = windows_for(dataset)
    if not wins:
        return {}
    days = _days(index)
    out: Dict[str, int] = {}
    for w in wins:
        n = int(_in_window(days, w).sum())
        if n:
            out[w.window_id] = n
    return out


def development_mask(index: Iterable[Any], *, dataset: str) -> pd.Series:
    """True for rows outside every window that seals ``dataset`` (aligned to ``index`` order, plain boolean values)."""
    days = _days(index)
    keep = pd.Series(True, index=days.index)
    for w in windows_for(dataset):
        keep &= ~_in_window(days, w)
    return keep


def clip_to_development(df: Any, *, dataset: str) -> Any:
    """``df`` (DataFrame or Series indexed by time) without its sealed rows. Non-study readers call this before computing anything."""
    if len(df) == 0 or not windows_for(dataset):
        return df
    return df[development_mask(df.index, dataset=dataset).to_numpy()]


def _records(records: Optional[Path]) -> Sequence[Dict[str, Any]]:
    path = Path(records) if records is not None else DEFAULT_RECORDS
    if not path.is_file():
        return ()
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def has_opening(purpose: str, window_id: str, *, records: Optional[Path] = None) -> bool:
    """An open_once record exists for ``purpose`` that names ``window_id`` (or a legacy record mapped in ``LEGACY_RECORD_WINDOWS``)."""
    for rec in _records(records):
        if rec.get("name") != purpose:
            continue
        wins = rec.get("windows")
        if isinstance(wins, list) and window_id in wins:
            return True
        if wins is None and window_id in LEGACY_RECORD_WINDOWS.get(purpose, ()):
            return True
    return False


def assert_no_holdout_rows(index: Iterable[Any], purpose: str, *, dataset: str, records: Optional[Path] = None) -> None:
    """Raise ``HoldoutGuardError`` if ``index`` has rows in a window sealing ``dataset`` without an open_once record for that window and
    ``purpose``. Rows outside every window, or a dataset no window seals, pass."""
    if not purpose or not isinstance(purpose, str):
        raise ValueError("purpose must name the registration (the open_once name) or the reader")
    hits = holdout_rows(index, dataset=dataset)
    refused = {wid: n for wid, n in hits.items() if not has_opening(purpose, wid, records=records)}
    if refused:
        detail = ", ".join(f"{wid} ({n} rows, {_WINDOWS_BY_ID[wid].start}..{_WINDOWS_BY_ID[wid].end or 'end of folder'})"
                           for wid, n in sorted(refused.items()))
        raise HoldoutGuardError(
            f"REFUSED: {purpose!r} reached sealed holdout rows of {_norm_dataset(dataset)!r}: {detail}. Open it once through "
            f"apex.validation.holdout.open_once(name={purpose!r}, ..., windows=(...)) under a registration, or clip_to_development first."
        )


def guard_frame(df: Any, purpose: str, *, dataset: str, records: Optional[Path] = None) -> Any:
    """``assert_no_holdout_rows`` on ``df.index``; returns ``df`` unchanged when it passes."""
    assert_no_holdout_rows(df.index, purpose, dataset=dataset, records=records)
    return df


def guard_read(df: Any, purpose: str, path: Any, *, root: Any = None, index: Any = None, records: Optional[Path] = None) -> Any:
    """``guard_frame`` for a frame just read from ``path`` (dataset ``dataset_of(path, root)``); ``index`` overrides ``df.index`` when the
    time is a column. A file no window seals costs nothing. Returns ``df`` unchanged when it passes."""
    if not purpose or not isinstance(purpose, str):
        raise ValueError("purpose must name the registration (the open_once name) or the reader")
    ds = dataset_of(path, root)
    if windows_for(ds) and len(df):
        assert_no_holdout_rows(df.index if index is None else index, purpose, dataset=ds, records=records)
    return df


def last_development_day(dataset: str, default: str) -> str:
    """The day before the earliest window sealing ``dataset`` (or ``default`` if none is earlier): where a non-study reader stops."""
    starts = [w.start for w in windows_for(dataset)]
    if not starts:
        return default
    cut = (pd.Timestamp(min(starts)) - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    return min(cut, default)

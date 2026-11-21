"""Institutional hedge-fund & trade-desk strategy engines (pure signal logic separated from I/O).

Every module in this package adheres to docs/GROUND_TRUTH.md sections 0 & 6:
  - Mathematical specification first (units, sign conventions, timestamp semantics, cost model).
  - Strictly causal signal generation (verified via `assert_no_lookahead` future-perturbation tests).
  - Realistic execution frictions (spread, taker/maker fees, slippage, funding, rounding, delisting).
  - Holdout-once file guard (`HoldoutGuard`) refusing any second holdout open under the same registration.
  - Pure functions for signals and simulation; no live orders, no key access, no ambient I/O.
"""
from __future__ import annotations

import datetime as dt
import hashlib
from pathlib import Path
from typing import Callable

import numpy as np
import pandas as pd


class HoldoutAlreadyOpened(RuntimeError):
    """Raised when a study attempts to open a holdout period a second time."""


class HoldoutGuard:
    """Enforces single-use holdout discipline on disk (write-before-read, refuse second open)."""

    def __init__(self, marker_path: Path, study_name: str):
        self.path = Path(marker_path)
        self.study_name = str(study_name)

    def open_once(self, dev_passed: bool, now_iso: str | None = None) -> Path:
        if not dev_passed:
            raise PermissionError(f"{self.study_name}: cannot open holdout before development passes")
        if self.path.exists():
            raise HoldoutAlreadyOpened(
                f"{self.study_name}: holdout already opened ({self.path.read_text(encoding='utf-8').strip()})"
            )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stamp = now_iso or dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        self.path.write_text(f"{self.study_name} {stamp}\n", encoding="utf-8")
        return self.path


def assert_no_lookahead(
    signal_fn: Callable[[pd.DataFrame], pd.DataFrame],
    data: pd.DataFrame,
    cutoff_idx: int,
    *,
    seed: int = 20261121,
) -> None:
    """Lookahead Shuffling Test: mutates all rows strictly after `cutoff_idx` and asserts
    that every output row at index <= `cutoff_idx` remains bit-for-bit identical."""
    base = signal_fn(data)
    mutated = data.copy(deep=True)
    rng = np.random.default_rng(seed)
    tail_len = len(mutated) - (cutoff_idx + 1)
    if tail_len <= 0:
        raise ValueError("cutoff_idx must leave at least one future row to mutate")
    for col in mutated.columns:
        if pd.api.types.is_numeric_dtype(mutated[col]):
            scale = rng.uniform(0.25, 3.5, size=tail_len)
            mutated.iloc[cutoff_idx + 1 :, mutated.columns.get_loc(col)] = (
                mutated.iloc[cutoff_idx + 1 :, mutated.columns.get_loc(col)].to_numpy(dtype=float) * scale
                + rng.normal(0.0, 0.05, size=tail_len)
            )
    after = signal_fn(mutated)
    lhs = base.iloc[: cutoff_idx + 1]
    rhs = after.iloc[: cutoff_idx + 1]
    pd.testing.assert_frame_equal(lhs, rhs, check_exact=True)


def deterministic_perm_seed(tag: str, draw: int) -> int:
    digest = hashlib.sha256(f"{tag}|{draw}".encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big")

"""Objective "dead at 24 h" label for recorded mints, and the Meme Shield calibration gate.

Master strategy §2 asks: "on 1,000 recorded mints, the share dead at 24 h falls as the
score rises". The W61 audit (B1c) found no outcome labeller and no 1,000-mint floor.
This module adds both, as pure functions over what the recorder already stores.

Label rule ``dead_at_24h.v1`` (fixed before any real-data run; thresholds are not tuned):

* Clocks. ``T0`` is the launch's source time (``launch.at.ms``). The horizon is
  ``H = T0 + 24 h``. An observation may be used only if it was *received* by ``H``
  (``event.available.ms <= H``: the receipt watermark when the producer stamped one,
  else the source time). Nothing received after ``H`` can change the label, and the
  label is not computed at all before the caller's ``as_of_ms`` reaches ``H``.
* Reference state: the last ``Liquidity`` observation available by ``T0 + 120 s`` (the
  recorder's first-window, the same window the shield's first score is cut from).
  FDV is price x fixed supply, so an FDV ratio is a price ratio.
* Terminal state: the last ``Liquidity`` observation available by ``H`` whose source time
  is within the last hour (``at.ms >= H - 1 h``). Holders: the last ``Holders`` snapshot
  under the same rule (optional).
* ``DEAD`` if any of:
    - ``LIQUIDITY_DRAINED``: terminal real liquidity <= 10 % of reference real liquidity
      (or zero);
    - ``PRICE_COLLAPSE``: terminal FDV <= 10 % of reference FDV (price down >= 90 %);
    - ``HOLDERS_GONE``: a terminal holder snapshot exists and fewer than 10 wallets hold
      a non-zero balance (pool and burn wallets in ``excluded`` do not count);
    - ``NO_TRADES_6H``: only when the producer asserts a gapless trade tape
      (``tape_complete=True``): no buy or sell with source time in ``(H - 6 h, H]``.
* ``ALIVE`` if none fires. ``UNDETERMINED`` (never counted towards calibration) when the
  horizon has not been reached, there is no reference or terminal liquidity, or the
  reference FDV is zero. A dead token often stops producing events, so the producer must
  poll pool state near ``H`` (``docs/pending/W61_MEME_LANE_B_GAPS.md``); a missing terminal
  snapshot is reported, not guessed.

Calibration gate: fewer than ``MIN_CALIBRATION_MINTS`` (1,000) determinate labels returns
``INSUFFICIENT_SAMPLE`` and withholds every band rate. At or above the floor: each band needs
30 mints, death rate must fall from low to high score band
(``meme_shield.calibrate_survival_monotonicity``), and a 200-draw seeded label permutation must
give p <= 0.05 for the low-minus-high gap. Anything else is ``FAIL``.

Paper only: ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``; no network, no keys.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import random
from pathlib import Path
from typing import Iterable, Sequence

from apex import meme_shield as shield
from apex.meme_desk.recorder import Recorder, ScoredSnapshot

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
SCHEMA = "apex.meme_desk.shield_outcomes.v1"
LABEL_RULE = "dead_at_24h.v1"

HORIZON_MS = 24 * 3_600_000
REFERENCE_WINDOW_MS = 120_000
TERMINAL_FRESHNESS_MS = 3_600_000
NO_TRADE_WINDOW_MS = 6 * 3_600_000
COLLAPSE_FRACTION = Decimal("0.10")
MIN_LIVE_HOLDERS = 10
MIN_CALIBRATION_MINTS = 1000
MIN_BAND_MINTS = 30
PERMUTATION_DRAWS = 200
PERMUTATION_SEED = 20261204
MAX_PERMUTATION_P = Decimal("0.05")

DEAD, ALIVE, UNDETERMINED = "DEAD", "ALIVE", "UNDETERMINED"


@dataclass(frozen=True)
class OutcomeLabel:
    asset: str
    launch_ref: str
    launch_ms: int
    horizon_ms: int
    status: str
    reasons: tuple[str, ...]
    metrics: dict[str, str]
    evidence: tuple[str, ...]
    rule: str
    label_sha256: str

    @property
    def dead(self) -> bool | None:
        return None if self.status == UNDETERMINED else self.status == DEAD


def _unique_tape(tape: Iterable[shield.Observation]) -> list[shield.Observation]:
    """Deduplicate identical rows (snapshots repeat events); refuse two different rows under one key."""
    seen: dict[tuple, shield.Observation] = {}
    for event in tape:
        if not isinstance(event, shield.Observation):
            raise ValueError("tape rows must be shield observations")
        key = (type(event).__name__, event.at, event.ref)
        if key in seen and seen[key] != event:
            raise ValueError(f"conflicting observations share one identity: {event.ref}")
        seen[key] = event
    return [seen[k] for k in sorted(seen, key=lambda k: (k[1], k[2], k[0]))]


def _latest(events: Sequence[shield.Observation], kind: type, *, by_ms: int, from_ms: int | None = None):
    rows = [e for e in events if isinstance(e, kind) and e.available.ms <= by_ms
            and (from_ms is None or e.at.ms >= from_ms)]
    if not rows:
        return None
    return max(rows, key=lambda e: (e.available.ms, e.at, e.ref))


def label_dead_at_24h(launch: shield.Launch, tape: Iterable[shield.Observation], *, as_of_ms: int,
                      tape_complete: bool = False) -> OutcomeLabel:
    """Label one mint under rule ``dead_at_24h.v1``; deterministic and causal at the horizon."""
    if not isinstance(launch, shield.Launch):
        raise ValueError("launch must be a shield.Launch")
    if type(as_of_ms) is not int or as_of_ms < 0 or type(tape_complete) is not bool:
        raise ValueError("as_of_ms must be a non-negative int and tape_complete a bool")
    t0 = launch.at.ms
    horizon = t0 + HORIZON_MS
    events = [e for e in _unique_tape(tape) if e.available.ms <= horizon]
    reasons: list[str] = []
    metrics: dict[str, str] = {}
    evidence: list[str] = []
    status = UNDETERMINED
    if as_of_ms < horizon:
        reasons.append("HORIZON_NOT_REACHED")
    else:
        ref = _latest(events, shield.Liquidity, by_ms=t0 + REFERENCE_WINDOW_MS)
        term = _latest(events, shield.Liquidity, by_ms=horizon, from_ms=horizon - TERMINAL_FRESHNESS_MS)
        if ref is None:
            reasons.append("NO_REFERENCE_LIQUIDITY")
        elif ref.fdv <= 0:
            reasons.append("ZERO_REFERENCE_FDV")
        if term is None:
            reasons.append("NO_TERMINAL_LIQUIDITY")
        if not reasons:
            evidence += [ref.ref, term.ref]
            metrics.update(reference_fdv=str(ref.fdv), reference_real_liquidity=str(ref.real_liquidity),
                           terminal_fdv=str(term.fdv), terminal_real_liquidity=str(term.real_liquidity),
                           price_ratio=str(term.fdv / ref.fdv))
            if term.real_liquidity == 0 or (ref.real_liquidity > 0 and
                                            term.real_liquidity <= COLLAPSE_FRACTION * ref.real_liquidity):
                reasons.append("LIQUIDITY_DRAINED")
            if term.fdv <= COLLAPSE_FRACTION * ref.fdv:
                reasons.append("PRICE_COLLAPSE")
            holders = _latest(events, shield.Holders, by_ms=horizon, from_ms=horizon - TERMINAL_FRESHNESS_MS)
            if holders is not None:
                count = len(holders.ranked())
                metrics["terminal_holders"] = str(count)
                evidence.append(holders.ref)
                if count < MIN_LIVE_HOLDERS:
                    reasons.append("HOLDERS_GONE")
            if tape_complete:
                recent = [e for e in events if isinstance(e, (shield.Buy, shield.Sell))
                          and horizon - NO_TRADE_WINDOW_MS < e.at.ms <= horizon]
                metrics["trades_last_6h"] = str(len(recent))
                if not recent:
                    reasons.append("NO_TRADES_6H")
            status = DEAD if reasons else ALIVE
    body = {"rule": LABEL_RULE, "asset": launch.asset, "launch_ref": launch.ref, "launch_ms": t0,
            "horizon_ms": horizon, "status": status, "reasons": tuple(reasons), "metrics": metrics,
            "evidence": tuple(evidence), "tape_complete": tape_complete}
    return OutcomeLabel(launch.asset, launch.ref, t0, horizon, status, tuple(reasons), metrics,
                        tuple(evidence), LABEL_RULE, shield.digest(body))


@dataclass(frozen=True)
class CalibrationRow:
    asset: str
    launch_ref: str
    score: int | None
    score_decision_ms: int | None
    label: OutcomeLabel


def _read_scored(path: str | Path) -> tuple[list[ScoredSnapshot], bool]:
    """All complete ``ScoredSnapshot`` rows; a torn last line (write in progress) is skipped and reported."""
    rows: list[ScoredSnapshot] = []
    torn = False
    iterator = iter(Recorder(path))
    while True:
        try:
            record = next(iterator)
        except StopIteration:
            break
        except ValueError as exc:
            if "partial row" in str(exc):
                torn = True
                break
            raise
        if isinstance(record, ScoredSnapshot):
            rows.append(record)
    return rows, torn


def calibration_rows_from_recorder(path: str | Path, *, as_of_ms: int, tape_complete: bool = False,
                                   ) -> tuple[list[CalibrationRow], dict]:
    """Pair each recorded mint's first-window shield score with its 24 h label.

    The score is the last ``ScoredSnapshot`` decided within ``T0 + 120 s``; the label's tape is
    the union of every recorded snapshot's events for that launch (cut at the horizon inside
    ``label_dead_at_24h``).
    """
    scored, torn = _read_scored(path)
    by_launch: dict[tuple[str, str], list[ScoredSnapshot]] = {}
    launches: dict[tuple[str, str], shield.Launch] = {}
    for row in scored:
        launch = row.view.launch
        key = (launch.asset, launch.ref)
        if key in launches and launches[key] != launch:
            raise ValueError(f"conflicting launch rows for {launch.asset}")
        launches[key] = launch
        by_launch.setdefault(key, []).append(row)
    out: list[CalibrationRow] = []
    for key in sorted(by_launch):
        launch = launches[key]
        window = [r for r in by_launch[key] if r.view.decision.ms <= launch.at.ms + REFERENCE_WINDOW_MS]
        first = max(window, key=lambda r: r.view.decision) if window else None
        tape = [e for r in by_launch[key] for e in r.view.events]
        label = label_dead_at_24h(launch, tape, as_of_ms=as_of_ms, tape_complete=tape_complete)
        out.append(CalibrationRow(launch.asset, launch.ref, first.report.score if first else None,
                                  first.view.decision.ms if first else None, label))
    return out, {"torn_tail_skipped": torn, "snapshots_read": len(scored)}


def _band_gap(pairs: Sequence[tuple[int, bool]]) -> Decimal | None:
    low = [d for s, d in pairs if s <= 7]
    high = [d for s, d in pairs if s >= 11]
    if not low or not high:
        return None
    return Decimal(sum(low)) / Decimal(len(low)) - Decimal(sum(high)) / Decimal(len(high))


def calibrate_dead_at_24h(rows: Sequence[CalibrationRow], *, min_mints: int = MIN_CALIBRATION_MINTS,
                          draws: int = PERMUTATION_DRAWS, seed: int = PERMUTATION_SEED) -> dict:
    """Calibration verdict with the 1,000-mint floor; band rates are withheld below the floor."""
    if type(min_mints) is not int or min_mints < MIN_CALIBRATION_MINTS:
        raise ValueError(f"min_mints cannot be set below the registered floor of {MIN_CALIBRATION_MINTS}")
    pairs = [(r.score, r.label.dead) for r in rows if r.score is not None and r.label.dead is not None]
    counts = {
        "rows": len(rows),
        "determinate": len(pairs),
        "undetermined": sum(1 for r in rows if r.label.dead is None),
        "no_first_window_score": sum(1 for r in rows if r.score is None),
    }
    base = {"schema": SCHEMA, "rule": LABEL_RULE, "min_mints": min_mints, "counts": counts,
            "paper_shadow_only": PAPER_SHADOW_ONLY}
    if len(pairs) < min_mints:
        return {**base, "verdict": "INSUFFICIENT_SAMPLE", "death_rate_by_band": None, "permutation_p": None,
                "mints_needed": min_mints - len(pairs)}
    mono = shield.calibrate_survival_monotonicity(pairs, min_mints=min_mints)
    observed = _band_gap(pairs)
    p_value = None
    if observed is not None:
        rng = random.Random(seed)
        scores = [s for s, _ in pairs]
        labels = [d for _, d in pairs]
        hits = 0
        for _ in range(draws):
            rng.shuffle(labels)
            gap = _band_gap(list(zip(scores, labels)))
            if gap is not None and gap >= observed:
                hits += 1
        p_value = Decimal(hits + 1) / Decimal(draws + 1)
    if min(mono["band_counts"].values()) < MIN_BAND_MINTS:
        verdict = "INSUFFICIENT_BAND_SAMPLE"
    elif mono["monotonic_death_fall"] and p_value is not None and p_value <= MAX_PERMUTATION_P:
        verdict = "PASS"
    else:
        verdict = "FAIL"
    return {**base, "verdict": verdict, "band_counts": mono["band_counts"],
            "death_rate_by_band": mono["death_rate_by_band"],
            "monotonic_death_fall": mono["monotonic_death_fall"],
            "low_minus_high_death_rate": None if observed is None else str(observed),
            "permutation_p": None if p_value is None else str(p_value), "permutation_draws": draws}


def prove_label_causality(launch: shield.Launch, tape: Sequence[shield.Observation], *, as_of_ms: int,
                          seed: int = 20261204) -> dict:
    """Appending, mutating or reordering rows received after the horizon leaves the label unchanged."""
    horizon = launch.at.ms + HORIZON_MS
    base = label_dead_at_24h(launch, tape, as_of_ms=as_of_ms)
    late_at = shield.Stamp(10**12, horizon + 1, 0)
    poison = (
        shield.Liquidity(late_at, "poison_liq_after_horizon", Decimal("0"), Decimal("0")),
        shield.Holders(late_at, "poison_holders_after_horizon", ()),
        shield.Sell(late_at, "poison_sell_after_horizon", "x", Decimal("1")),
    )
    # A row sourced before the horizon but received after it is also invisible.
    late_receipt = shield.Liquidity(shield.Stamp(0, horizon - 1, 0), "late_receipt_liq", Decimal("0"),
                                    Decimal("0"), seen=late_at)
    shuffled = [*tape, *poison, late_receipt]
    random.Random(seed).shuffle(shuffled)
    perturbed = label_dead_at_24h(launch, shuffled, as_of_ms=as_of_ms)
    reordered = label_dead_at_24h(launch, list(reversed(list(tape))), as_of_ms=as_of_ms)
    return {"passed": base.label_sha256 == perturbed.label_sha256 == reordered.label_sha256,
            "label_sha256": base.label_sha256, "perturbed_sha256": perturbed.label_sha256,
            "reordered_sha256": reordered.label_sha256, "status": base.status}

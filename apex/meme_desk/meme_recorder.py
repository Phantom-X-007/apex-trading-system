"""Standalone append-only multi-launchpad mint + first-120s tape recorder.

Covers ``pump.fun``, ``letsbonk`` (``bonk.fun``), ``Zora`` (Base), ``Clanker``
(Base), and ``four.meme`` (BSC) with a canonical data contract, strict
point-in-time slot stamping (zero future info), tamper-evident SHA-256 hash
chaining, and exact ``Decimal`` canonical JSONL persistence.

Pure offline / paper-shadow Lane A recorder:
``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``,
``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``, ``MEME_DESK_LIVE_ARMED = False``.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
import json
import os
from pathlib import Path
import random
from typing import Any, Iterator, Mapping, Sequence

from apex import meme_shield as shield
from apex.meme_desk.deployer_graph import DeployerReputationDB
from apex.meme_desk.sniper_engine import LAUNCHPADS, normalize_launchpad, w33_is_drift_reference

# ---------------------------------------------------------------------------
# Constitutional safety flags & canonical data contract
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
MEME_DESK_LIVE_ARMED: bool = False
SCHEMA: str = "apex.meme_desk.meme_recorder.v1"
FIRST_120S_WINDOW_MS: int = 120_000
GENESIS_ROW_SHA256: str = "0" * 64

DATA_CONTRACT: Mapping[str, Any] = {
    "schema": SCHEMA,
    "paper_shadow_only": True,
    "live_order_capable": False,
    "supported_launchpads": sorted(f"{c}:{v}" for c, v in LAUNCHPADS),
    "first_window_ms": FIRST_120S_WINDOW_MS,
    "clock_domains": {
        "source_event": "Stamp(slot, ms, index) — chain/block event time",
        "receipt_watermark": "seen: Stamp(slot, ms, index) — local receipt watermark (>= at)",
        "causality_rule": "Observation visible at decision D iff (seen or at).available_by(D)",
    },
    "wire_rules": {
        "floats_forbidden": True,
        "decimal_encoding": "tagged {'$decimal': '<exact>'}",
        "tamper_evident_chain": "prev_row_sha256 -> row_sha256 (SHA-256 over canonical row)",
        "durability": "append-only O_APPEND binary write + flush + os.fsync",
    },
    "record_kinds": ("mint_create", "tape_event", "shield_checkpoint"),
}

_TAPE_EVENT_TYPES = {
    cls.__name__: cls
    for cls in (
        shield.Stamp,
        shield.Instrument,
        shield.Launch,
        shield.LaunchHistory,
        shield.FundingLink,
        shield.Buy,
        shield.Sell,
        shield.Transfer,
        shield.Holders,
        shield.Liquidity,
        shield.Authority,
        shield.Social,
        shield.ShieldSnapshot,
        shield.ShieldReport,
    )
}


class MemeRecorderError(ValueError):
    """Fail-closed validation, causality, or chain-integrity error in MemeRecorder."""


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _check_not_drift(*values: Any) -> None:
    for val in values:
        if isinstance(val, str) and w33_is_drift_reference(val):
            raise MemeRecorderError(f"DRIFT_PROTOCOL_HARD_BLOCKED: refused Drift reference {val!r}")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise MemeRecorderError("duplicate JSON key in recorder row")
    return out


def _forbid_float(token: str) -> Any:
    raise MemeRecorderError(f"raw float or non-finite constant forbidden: {token!r}")


def _decode_typed(value: Any) -> Any:
    if isinstance(value, list):
        return tuple(_decode_typed(item) for item in value)
    if not isinstance(value, dict):
        return value
    if "$decimal" in value:
        if set(value) != {"$decimal"} or not isinstance(value["$decimal"], str):
            raise MemeRecorderError("invalid tagged $decimal object")
        try:
            dec = Decimal(value["$decimal"])
        except (InvalidOperation, ValueError) as exc:
            raise MemeRecorderError("unparseable Decimal in recorder row") from exc
        if not dec.is_finite():
            raise MemeRecorderError("non-finite Decimal in recorder row")
        return dec
    if "$type" in value:
        klass = _TAPE_EVENT_TYPES.get(value["$type"])
        if klass is None:
            raise MemeRecorderError(f"unknown typed object in recorder row: {value['$type']}")
        return klass(**{k: _decode_typed(v) for k, v in value.items() if k != "$type"})
    return {k: _decode_typed(v) for k, v in value.items()}


@dataclass(frozen=True)
class RecordedRow:
    seq: int
    kind: str
    mint_asset: str
    recorded_at: shield.Stamp
    payload: Any
    prev_row_sha256: str
    row_sha256: str


@dataclass(frozen=True)
class MintTapeSummary:
    launch: shield.Launch
    tape_events: tuple[shield.ShieldEvent, ...]
    fast_gate_report: shield.ShieldReport
    latest_exit_report: shield.ShieldReport
    window_end_ms: int
    tape_sha256: str


class MemeRecorder:
    """Append-only multi-launchpad mint & first-120s tape recorder with hash chaining.

    Enforces:
      1. Canonical launchpad normalization (``pump.fun``, ``letsbonk``, ``zora``,
         ``clanker``, ``four.meme``).
      2. Strict point-in-time causality: ``recorded_at`` watermark >= event ``available``
         stamp; zero future info may be logged against an earlier decision slot.
      3. Strict first-120s window (``0 <= event.at.ms - launch.at.ms <= 120_000``) for
         token lifecycle events (``Buy``, ``Sell``, ``Transfer``, ``Holders``,
         ``Liquidity``, ``Authority``).
      4. Tamper-evident SHA-256 chain (``prev_row_sha256 -> row_sha256``) and
         fail-closed replay rejecting torn rows, floats, or broken hashes.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._seq: int = 0
        self._last_row_sha: str = GENESIS_ROW_SHA256
        self._launches: dict[str, shield.Launch] = {}
        self._events: dict[str, list[shield.ShieldEvent]] = {}
        self._event_refs: dict[str, set[str]] = {}
        self._max_watermark: dict[str, shield.Stamp] = {}
        if self.path.exists() and self.path.stat().st_size > 0:
            self._hydrate_from_disk()

    def _hydrate_from_disk(self) -> None:
        for row in self.iter_rows(verify_hashes=True):
            self._seq = row.seq
            self._last_row_sha = row.row_sha256
            if row.kind == "mint_create" and isinstance(row.payload, shield.Launch):
                self._launches[row.mint_asset] = row.payload
                self._events.setdefault(row.mint_asset, [])
                self._event_refs.setdefault(row.mint_asset, {row.payload.ref})
                self._max_watermark[row.mint_asset] = row.recorded_at
            elif row.kind == "tape_event":
                self._events.setdefault(row.mint_asset, []).append(row.payload)
                self._event_refs.setdefault(row.mint_asset, set()).add(row.payload.ref)
                prev = self._max_watermark.get(row.mint_asset)
                if prev is None or prev.available_by(row.recorded_at):
                    self._max_watermark[row.mint_asset] = row.recorded_at

    @property
    def chain_head_sha256(self) -> str:
        return self._last_row_sha

    @property
    def row_count(self) -> int:
        return self._seq

    @property
    def mint_assets(self) -> tuple[str, ...]:
        return tuple(sorted(self._launches.keys()))

    def _append_row(self, kind: str, mint_asset: str, recorded_at: shield.Stamp, payload: Any) -> RecordedRow:
        if not isinstance(recorded_at, shield.Stamp):
            raise MemeRecorderError("recorded_at must be a Stamp")
        next_seq = self._seq + 1
        body = {
            "schema": SCHEMA,
            "seq": next_seq,
            "kind": kind,
            "mint_asset": mint_asset,
            "recorded_at": recorded_at,
            "payload": payload,
            "prev_row_sha256": self._last_row_sha,
        }
        canonical_body = shield.canonical_json(body)
        row_sha = _sha256_text(canonical_body)
        wire = shield.canonical_json({**body, "row_sha256": row_sha})
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("ab") as handle:
            handle.write((wire + "\n").encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        self._seq = next_seq
        self._last_row_sha = row_sha
        return RecordedRow(next_seq, kind, mint_asset, recorded_at, payload, body["prev_row_sha256"], row_sha)

    def record_mint(
        self,
        launch: shield.Launch,
        *,
        recorded_at: shield.Stamp | None = None,
        initial_events: Sequence[shield.ShieldEvent] = (),
        factory_seeds: Sequence[str] = (),
        complete: bool = False,
    ) -> tuple[shield.Launch, shield.ShieldReport]:
        """Normalize and append a new launchpad mint plus optional creation-slot events."""
        if not isinstance(launch, shield.Launch):
            raise MemeRecorderError("launch must be a shield.Launch")
        _check_not_drift(launch.chain, launch.venue, launch.asset, launch.deployer)
        chain, venue = normalize_launchpad(launch.chain, launch.venue)
        norm_launch = replace(launch, chain=chain, venue=venue)
        if norm_launch.asset in self._launches:
            raise MemeRecorderError(f"duplicate mint already recorded: {norm_launch.asset}")
        decision = recorded_at or norm_launch.available
        shield.require_causal(decision, norm_launch)

        # Validate initial events strictly BEFORE writing anything (atomic-on-validation)
        seen_refs = {norm_launch.ref}
        for ev in initial_events:
            self._validate_event_for_launch(norm_launch, ev, decision, seen_refs, window_enforce=True)
            seen_refs.add(ev.ref)

        # Verify causal Shield fast-gate passes schema validation before persisting
        view = shield.ShieldSnapshot(
            norm_launch, decision, tuple(initial_events), tuple(sorted(set(factory_seeds))), complete
        )
        fast_report = shield.evaluate_fast_gate(view)

        self._append_row("mint_create", norm_launch.asset, decision, norm_launch)
        self._launches[norm_launch.asset] = norm_launch
        self._events[norm_launch.asset] = []
        self._event_refs[norm_launch.asset] = {norm_launch.ref}
        self._max_watermark[norm_launch.asset] = decision

        for ev in initial_events:
            self._append_row("tape_event", norm_launch.asset, decision, ev)
            self._events[norm_launch.asset].append(ev)
            self._event_refs[norm_launch.asset].add(ev.ref)

        self._append_row("shield_checkpoint", norm_launch.asset, decision, fast_report)
        return norm_launch, fast_report

    def _validate_event_for_launch(
        self,
        launch: shield.Launch,
        event: shield.ShieldEvent,
        decision: shield.Stamp,
        existing_refs: set[str],
        *,
        window_enforce: bool,
    ) -> None:
        if not isinstance(event, shield.Observation) or type(event).__name__ not in _TAPE_EVENT_TYPES:
            raise MemeRecorderError(f"unsupported tape event type: {type(event).__name__}")
        if event.ref in existing_refs:
            raise MemeRecorderError(f"duplicate event ref for mint {launch.asset}: {event.ref}")
        shield.require_causal(decision, event)
        # Token-lifecycle events belong to the first-120s tape window after mint create
        if isinstance(event, (shield.Buy, shield.Sell, shield.Transfer, shield.Holders, shield.Liquidity, shield.Authority)):
            if not launch.at.available_by(event.at):
                raise MemeRecorderError(f"token event predates launch: {event.ref}")
            if window_enforce and event.at.ms - launch.at.ms > FIRST_120S_WINDOW_MS:
                raise MemeRecorderError(
                    f"tape event outside first-120s window ({event.at.ms - launch.at.ms}ms > {FIRST_120S_WINDOW_MS}ms): {event.ref}"
                )
        if isinstance(event, shield.Buy):
            _check_not_drift(event.buyer)
        elif isinstance(event, shield.Sell):
            _check_not_drift(event.seller)
        elif isinstance(event, shield.Transfer):
            _check_not_drift(event.sender, event.recipient)
        elif isinstance(event, shield.FundingLink):
            _check_not_drift(event.sender, event.recipient)

    def record_tape_event(
        self,
        mint_asset: str,
        event: shield.ShieldEvent,
        *,
        recorded_at: shield.Stamp | None = None,
        window_enforce: bool = True,
    ) -> RecordedRow:
        """Append one point-in-time event to a mint's first-120s tape."""
        launch = self._launches.get(mint_asset)
        if launch is None:
            raise MemeRecorderError(f"unknown mint_asset (call record_mint first): {mint_asset!r}")
        decision = recorded_at or event.available
        prev_wm = self._max_watermark[mint_asset]
        if not prev_wm.available_by(decision):
            raise MemeRecorderError("non-monotonic recorder watermark for mint tape")
        self._validate_event_for_launch(
            launch, event, decision, self._event_refs[mint_asset], window_enforce=window_enforce
        )
        row = self._append_row("tape_event", mint_asset, decision, event)
        self._events[mint_asset].append(event)
        self._event_refs[mint_asset].add(event.ref)
        self._max_watermark[mint_asset] = decision
        return row

    def snapshot_mint_at(
        self,
        mint_asset: str,
        decision: shield.Stamp,
        *,
        factory_seeds: Sequence[str] = (),
        deployer_db: DeployerReputationDB | None = None,
        complete: bool = False,
    ) -> shield.ShieldSnapshot:
        """Build a strictly causal ``ShieldSnapshot`` as-of ``decision`` (zero future info)."""
        launch = self._launches.get(mint_asset)
        if launch is None:
            raise MemeRecorderError(f"unknown mint_asset: {mint_asset!r}")
        if not isinstance(decision, shield.Stamp):
            raise MemeRecorderError("decision must be a Stamp")
        shield.require_causal(decision, launch)

        causal_events = [
            ev for ev in self._events.get(mint_asset, ()) if ev.available.available_by(decision)
        ]
        seeds = set(factory_seeds)
        if deployer_db is not None:
            db_links, db_history, db_seeds = deployer_db.shield_inputs_for_wallet(launch.deployer, decision)
            existing_refs = {launch.ref, *(ev.ref for ev in causal_events)}
            for extra in (*db_links, *db_history):
                if extra.ref not in existing_refs and extra.available.available_by(decision):
                    causal_events.append(extra)
                    existing_refs.add(extra.ref)
            seeds.update(db_seeds)

        return shield.ShieldSnapshot(
            launch=launch,
            decision=decision,
            events=tuple(causal_events),
            factory_seeds=tuple(sorted(seeds)),
            complete=complete,
        )

    def summarize_mint(
        self,
        mint_asset: str,
        decision: shield.Stamp,
        *,
        factory_seeds: Sequence[str] = (),
        deployer_db: DeployerReputationDB | None = None,
        complete: bool = False,
    ) -> MintTapeSummary:
        """Produce both fast-gate and continuous exit-trigger Shield reports for a recorded mint."""
        view = self.snapshot_mint_at(
            mint_asset, decision, factory_seeds=factory_seeds, deployer_db=deployer_db, complete=complete
        )
        fast = shield.evaluate_fast_gate(view)
        cont = shield.evaluate_exit_triggers(view)
        return MintTapeSummary(
            launch=view.launch,
            tape_events=view.events,
            fast_gate_report=fast,
            latest_exit_report=cont,
            window_end_ms=view.launch.at.ms + FIRST_120S_WINDOW_MS,
            tape_sha256=shield.digest((view.launch, decision, fast.snapshot_sha256, cont.snapshot_sha256)),
        )

    def iter_rows(self, *, verify_hashes: bool = True) -> Iterator[RecordedRow]:
        """Replay every JSONL row strictly, rejecting torn rows, raw floats, or broken hashes."""
        if not self.path.exists():
            return
        expected_prev = GENESIS_ROW_SHA256
        expected_seq = 1
        with self.path.open("rb") as handle:
            for lineno, raw in enumerate(handle, 1):
                if not raw.endswith(b"\n"):
                    raise MemeRecorderError(f"torn recorder row at line {lineno}")
                try:
                    doc = json.loads(
                        raw,
                        object_pairs_hook=_no_duplicate_keys,
                        parse_float=_forbid_float,
                        parse_constant=_forbid_float,
                    )
                except (ValueError, TypeError) as exc:
                    raise MemeRecorderError(f"corrupt JSON at line {lineno}: {exc}") from exc
                required_keys = {"schema", "seq", "kind", "mint_asset", "recorded_at", "payload", "prev_row_sha256", "row_sha256"}
                if not isinstance(doc, dict) or set(doc.keys()) != required_keys or doc["schema"] != SCHEMA:
                    raise MemeRecorderError(f"invalid schema or keys at line {lineno}")
                if doc["seq"] != expected_seq:
                    raise MemeRecorderError(f"sequence gap at line {lineno}: expected {expected_seq}, got {doc['seq']}")
                if verify_hashes:
                    if not hmac.compare_digest(str(doc["prev_row_sha256"]), expected_prev):
                        raise MemeRecorderError(f"broken hash chain prev_row_sha256 at line {lineno}")
                    body_without_hash = {k: v for k, v in doc.items() if k != "row_sha256"}
                    recomputed = _sha256_text(json.dumps(body_without_hash, sort_keys=True, separators=(",", ":"), allow_nan=False))
                    if not hmac.compare_digest(str(doc["row_sha256"]), recomputed):
                        raise MemeRecorderError(f"tampered row_sha256 at line {lineno}")
                recorded_at = _decode_typed(doc["recorded_at"])
                payload = _decode_typed(doc["payload"])
                if not isinstance(recorded_at, shield.Stamp):
                    raise MemeRecorderError(f"invalid recorded_at stamp at line {lineno}")
                expected_prev = str(doc["row_sha256"])
                expected_seq += 1
                yield RecordedRow(
                    seq=doc["seq"],
                    kind=doc["kind"],
                    mint_asset=doc["mint_asset"],
                    recorded_at=recorded_at,
                    payload=payload,
                    prev_row_sha256=doc["prev_row_sha256"],
                    row_sha256=doc["row_sha256"],
                )

    def verify_chain(self) -> dict[str, Any]:
        """Verify complete append-only file integrity and return summary digest."""
        rows = list(self.iter_rows(verify_hashes=True))
        head = rows[-1].row_sha256 if rows else GENESIS_ROW_SHA256
        return {
            "schema": SCHEMA,
            "verified": True,
            "row_count": len(rows),
            "head_row_sha256": head,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }


def prove_recorder_causality(
    tmp_dir: str | Path,
    launch: shield.Launch,
    tape_events: Sequence[shield.ShieldEvent],
    decision_stamps: Sequence[shield.Stamp],
    *,
    cutoff_index: int,
    factory_seeds: Sequence[str] = (),
    seed: int = 20261202,
) -> dict[str, Any]:
    """Prove bit-for-bit ``prefix_sha256`` invariance when future tape events are mutated/shuffled."""
    if len(decision_stamps) < 2 or not 1 <= cutoff_index < len(decision_stamps):
        raise MemeRecorderError("invalid decision_stamps or cutoff_index")
    cutoff = decision_stamps[cutoff_index - 1]
    base_dir = Path(tmp_dir)
    base_dir.mkdir(parents=True, exist_ok=True)

    def _run(tag: str, events: Sequence[shield.ShieldEvent]) -> tuple[str, str]:
        rec_path = base_dir / f"proof_{tag}.jsonl"
        if rec_path.exists():
            rec_path.unlink()
        rec = MemeRecorder(rec_path)
        rec.record_mint(launch, factory_seeds=factory_seeds)
        for ev in sorted(events, key=lambda e: (e.available, e.ref)):
            rec.record_tape_event(launch.asset, ev)
        prefix_hashes = [
            rec.summarize_mint(launch.asset, st, factory_seeds=factory_seeds).tape_sha256
            for st in decision_stamps[:cutoff_index]
        ]
        suffix_hashes = [
            rec.summarize_mint(launch.asset, st, factory_seeds=factory_seeds).tape_sha256
            for st in decision_stamps[cutoff_index:]
        ]
        return shield.digest(prefix_hashes), shield.digest(suffix_hashes)

    orig_prefix, orig_suffix = _run("orig", tape_events)
    prefix_events = [ev for ev in tape_events if ev.available.available_by(cutoff)]
    trunc_prefix, _ = _run("trunc", prefix_events)

    # Inject an adversarial post-cutoff dump + handoff strictly after cutoff
    after_stamp = shield.Stamp(cutoff.slot + 2, cutoff.ms + 500, 0)
    poison_events = [
        shield.Sell(after_stamp, "poison_future_dump", launch.deployer, launch.supply * Decimal("0.10")),
        shield.Transfer(after_stamp, "poison_future_handoff", launch.deployer, "insider_sink", launch.supply * Decimal("0.50")),
    ]
    rng = random.Random(seed)
    mut_events = [*prefix_events, *poison_events]
    rng.shuffle(mut_events)
    mut_prefix, mut_suffix = _run("mut", mut_events)

    passed = hmac.compare_digest(orig_prefix, trunc_prefix) and hmac.compare_digest(orig_prefix, mut_prefix)
    return {
        "passed": passed,
        "cutoff_slot": cutoff.slot,
        "cutoff_ms": cutoff.ms,
        "prefix_count": cutoff_index,
        "prefix_sha256": orig_prefix,
        "truncated_prefix_sha256": trunc_prefix,
        "perturbed_prefix_sha256": mut_prefix,
        "suffix_changed": not hmac.compare_digest(orig_suffix, mut_suffix),
    }


__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "EXECUTION_MODE",
    "MEME_DESK_LIVE_ARMED",
    "SCHEMA",
    "FIRST_120S_WINDOW_MS",
    "GENESIS_ROW_SHA256",
    "DATA_CONTRACT",
    "MemeRecorderError",
    "RecordedRow",
    "MintTapeSummary",
    "MemeRecorder",
    "prove_recorder_causality",
]

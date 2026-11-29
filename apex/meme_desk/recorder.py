"""Append and replay normalized public launch and market observations as JSONL."""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
import json
import os
from pathlib import Path

from apex import meme_shield as shield
from apex.meme_desk import copy_grad_rot as flow
from apex.meme_desk import shadow_runner as shadow
from apex.meme_desk import sniper_engine as sniper

_SCHEMA = "apex.meme_desk.v1"


@dataclass(frozen=True)
class ScoredSnapshot:
    view: shield.ShieldSnapshot
    report: shield.ShieldReport


_RECORD_TYPES = {
    record.__name__: record for record in (
        shield.Stamp, shield.Observation, shield.Instrument, shield.Launch,
        shield.LaunchHistory, shield.FundingLink, shield.Buy, shield.Sell, shield.Transfer,
        shield.Holders, shield.Liquidity, shield.Authority, shield.Social, shield.ShieldSnapshot,
        shield.ShieldReport, shield.WashTrade, shield.WashWindow, shield.WashStatus, shield.WashReport,
        shield.BundlerProjection, shield.BundlerReport,
        sniper.TipFloor, sniper.FactoryLatency, sniper.TradeSignal,
        flow.FollowTrade, flow.KOLRoster, flow.Migration, flow.PerpListing, flow.RotEvidence,
        flow.ListingAnnouncement, flow.UnlockSchedule, flow.ExchangeFlow,
        shadow.ExecutableQuote, shadow.FundingCashflow, shadow.MarketTick, shadow.ReplayBatch,
        shadow.PaperFill, shadow.ClosedTrade, ScoredSnapshot,
    )
}


def normalize_launch(launch: shield.Launch) -> shield.Launch:
    """Normalize decoded events from pump.fun, Bonk.fun, Zora, Clanker or four.meme."""
    chain, venue = sniper.normalize_launchpad(launch.chain, launch.venue)
    return replace(launch, chain=chain, venue=venue)


def _pairs(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate JSON key")
    return result


def _invalid_number(value: str):
    raise ValueError(f"expected tagged Decimal, got {value}")


def _decode(value):
    if isinstance(value, list):
        return tuple(_decode(item) for item in value)
    if not isinstance(value, dict):
        return value
    if "$decimal" in value:
        if set(value) != {"$decimal"} or not isinstance(value["$decimal"], str):
            raise ValueError("invalid Decimal record")
        amount = Decimal(value["$decimal"])
        if not amount.is_finite():
            raise ValueError("nonfinite Decimal record")
        return amount
    if "$type" in value:
        record = _RECORD_TYPES.get(value["$type"])
        if record is None:
            raise ValueError("unknown record type")
        return record(**{key: _decode(item) for key, item in value.items() if key != "$type"})
    return {key: _decode(item) for key, item in value.items()}


class Recorder:
    """One owner appends to each file. Readers refuse corrupt or torn rows."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def append(self, record) -> None:
        if _RECORD_TYPES.get(type(record).__name__) is not type(record):
            raise TypeError("unsupported Meme Desk record")
        if isinstance(record, shield.ShieldSnapshot):
            shield.evaluate_fast_gate(record)
        row = shield.canonical_json({"schema": _SCHEMA, "record": record})
        with self.path.open("ab") as handle:
            handle.write((row + "\n").encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())

    def record_snapshot(self, view: shield.ShieldSnapshot) -> shield.ShieldReport:
        """Write the causal input and continuous score together."""
        report = shield.evaluate_exit_triggers(view)
        self.append(ScoredSnapshot(view, report))
        return report

    def __iter__(self):
        with self.path.open("rb") as handle:
            for line_no, raw in enumerate(handle, 1):
                try:
                    if not raw.endswith(b"\n"):
                        raise ValueError("partial row")
                    row = json.loads(raw, object_pairs_hook=_pairs, parse_float=_invalid_number,
                                     parse_constant=_invalid_number)
                    if set(row) != {"schema", "record"} or row["schema"] != _SCHEMA:
                        raise ValueError("invalid schema")
                    record = _decode(row["record"])
                    if _RECORD_TYPES.get(type(record).__name__) is not type(record):
                        raise ValueError("unsupported record")
                except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
                    raise ValueError(f"invalid recorder row {line_no}: {exc}") from exc
                yield record

    def batches(self):
        return (row for row in self if isinstance(row, shadow.ReplayBatch))

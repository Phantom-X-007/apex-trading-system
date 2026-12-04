"""Read-only bridge: relay ``feed.jsonl`` frames -> Python Meme Shield views and scored recorder rows.

Wave 61 A7 (Pure Lane A). ``deploy/solana_laserstream_relay.mjs`` writes one decoded launch frame per
line in the exact ``meme_jito_bot`` ``feed.jsonl`` contract (integers or decimal strings only, camelCase
fields, lamport/base-unit amounts). Until now only the JavaScript shadow runner could read that tape; the
Python ``apex.meme_shield`` gate, ``apex.meme_desk.recorder.Recorder`` and ``shadow_runner`` had no
producer, so the section 2 build note ("the recorder logs every new mint, its first 120 s and the shield
score") could not run on the real stream. This module is that producer adapter.

Contract (mirrors ``validateAndNormalizeMemeFrame`` / ``normalizeEventFrame``):

* A line is ``{provider, launch, decision, events[], complete, quote?, factorySeeds?, seedEvidence?}``.
* ``launch``/``events[]`` carry ``kind``, ``ref``, ``at`` (source ``{slot, ms, index}``) and optional
  ``seen`` (receipt). Source and receipt clocks are never mixed: an event is usable only when its receipt
  (``seen`` or, if absent, ``at``) is available by the frame decision. A future event fails the frame
  closed instead of being silently cut, because the relay already guarantees the watermark.
* Amounts are exact: JSON integers (safe-integer literals only) or ``^[0-9]+$`` strings. Float, exponent,
  NaN/Inf and duplicate keys are rejected. Lamports become SOL with ``Decimal.scaleb(-9)`` (exact).
* Drift identifiers are refused fail-closed, as in the JavaScript normalizer.

``PAPER_SHADOW_ONLY = True`` / ``LIVE_ORDER_CAPABLE = False``. Zero network I/O, zero keys, zero
``apex.live`` imports. Reading the tape never writes to it; the only write is the optional
``Recorder`` append owned by the caller.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, localcontext
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Iterator, Mapping

from apex import meme_shield as shield
from apex.meme_desk.recorder import Recorder
from apex.meme_desk.shadow_runner import ExecutableQuote
from apex.meme_desk.sniper_engine import normalize_launchpad, w33_is_drift_reference

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
MEME_DESK_LIVE_ARMED = False
SCHEMA = "apex.meme_desk.feed_frame_bridge.v1"

PROVIDERS = frozenset({"yellowstone", "helius-laserstream", "relay"})
EVENT_KINDS = frozenset({
    "history", "funding", "buy", "sell", "transfer", "holders", "liquidity", "authority", "social",
})
SOCIAL_SIGNALS = frozenset({"matching_viral", "influencer"})
MAX_SAFE_INTEGER = 2**53 - 1
MAX_LINE_BYTES = 4 * 1024 * 1024
_DIGITS = re.compile(r"[0-9]+")
_IDENTIFIER_KEYS = re.compile(
    r"^(address|pubkey|asset|mint|deployer|owner|programs?|programIds?|protocols?|venue|buyer|seller|"
    r"sender|recipient|bundle|accountKeys|loadedAddresses|writable|readonly|factorySeeds)$",
    re.IGNORECASE,
)


class FeedFrameError(ValueError):
    """A feed line or frame violates the relay contract (fail closed)."""


# ----------------------------------------------------------------------------- strict parsing
def _reject_float(token: str):
    raise FeedFrameError(f"non-integer feed literal: {token}")


def _strict_int(token: str) -> int:
    value = int(token)
    if abs(value) > MAX_SAFE_INTEGER:
        raise FeedFrameError("use decimal strings for large feed integers")
    return value


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(items)
    if len(out) != len(items):
        raise FeedFrameError("duplicate JSON key in feed frame")
    return out


def parse_feed_line(raw: bytes | str) -> dict[str, Any]:
    """Parse one ``feed.jsonl`` line with the relay's exactness rules."""
    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
    if len(text.encode("utf-8")) > MAX_LINE_BYTES:
        raise FeedFrameError("decoded feed frame exceeds byte limit")
    try:
        frame = json.loads(text, object_pairs_hook=_pairs, parse_float=_reject_float,
                           parse_int=_strict_int, parse_constant=_reject_float)
    except FeedFrameError:
        raise
    except ValueError as exc:
        raise FeedFrameError(f"malformed feed JSON: {exc}") from exc
    if not isinstance(frame, dict):
        raise FeedFrameError("feed frame must be a JSON object")
    _reject_drift(frame)
    return frame


def _reject_drift(value: Any, key: str = "frame") -> None:
    stack = [(value, key)]
    while stack:
        item, field = stack.pop()
        if isinstance(item, str):
            if _IDENTIFIER_KEYS.match(field) and w33_is_drift_reference(item):
                raise FeedFrameError(f"blocked protocol reference in {field}")
        elif isinstance(item, dict):
            stack.extend((child, name) for name, child in item.items())
        elif isinstance(item, list):
            stack.extend((child, field) for child in item)


def _stamp(value: Any, name: str) -> shield.Stamp:
    if not isinstance(value, Mapping):
        raise FeedFrameError(f"{name} must be a {{slot, ms, index}} object")
    unknown = set(value) - {"slot", "ms", "index"}
    if unknown:
        raise FeedFrameError(f"{name} has unknown fields {sorted(unknown)}")
    parts = []
    for part in ("slot", "ms", "index"):
        raw = value.get(part, 0 if part == "index" else None)
        if isinstance(raw, str) and _DIGITS.fullmatch(raw):
            raw = int(raw)
        if type(raw) is not int or raw < 0:
            raise FeedFrameError(f"{name}.{part} must be a non-negative integer")
        parts.append(raw)
    return shield.Stamp(*parts)


def _amount(value: Any, name: str, *, positive: bool = False) -> Decimal:
    if type(value) is int:
        if value < 0:
            raise FeedFrameError(f"{name} must be non-negative")
        amount = Decimal(value)
    elif isinstance(value, str) and _DIGITS.fullmatch(value):
        amount = Decimal(value)
    else:
        raise FeedFrameError(f"{name} must be an integer or decimal-integer string")
    if positive and not amount:
        raise FeedFrameError(f"{name} must be positive")
    return amount


def _canon(value: Decimal) -> Decimal:
    """Exact value, canonical form: integers without exponent, fractions without trailing zeros."""
    if value == value.to_integral_value():
        return value.quantize(Decimal(1))
    return value.normalize()


def _lamports_to_sol(value: Any, name: str, *, positive: bool = False) -> Decimal:
    return _canon(_amount(value, name, positive=positive).scaleb(-9))


def _ident(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise FeedFrameError(f"{name} must be a non-empty identifier")
    if w33_is_drift_reference(value):
        raise FeedFrameError(f"blocked protocol reference in {name}")
    return value


def _flag(value: Any, name: str, *, default: bool | None = None) -> bool:
    if value is None and default is not None:
        return default
    if type(value) is not bool:
        raise FeedFrameError(f"{name} must be an observed boolean")
    return value


def _identity(event: Mapping[str, Any], name: str) -> dict[str, Any]:
    at = _stamp(event.get("at"), f"{name}.at")
    seen = _stamp(event["seen"], f"{name}.seen") if event.get("seen") is not None else None
    if seen is not None and not at.available_by(seen):
        raise FeedFrameError(f"{name} receipt precedes its source stamp")
    return {"at": at, "ref": _ident(event.get("ref"), f"{name}.ref"), "seen": seen}


# ----------------------------------------------------------------------------- decoding
def decode_launch(launch: Mapping[str, Any]) -> shield.Launch:
    if not isinstance(launch, Mapping) or launch.get("kind", "launch") != "launch":
        raise FeedFrameError("launch must be a launch observation")
    try:
        chain, venue = normalize_launchpad(str(launch.get("chain", "")), str(launch.get("venue", "")))
    except ValueError as exc:
        raise FeedFrameError("unsupported launchpad") from exc
    metadata_bps = _amount(launch.get("metadataBps", 0), "launch.metadataBps")
    if metadata_bps > 10_000:
        raise FeedFrameError("launch.metadataBps exceeds 10000")
    bundle = launch.get("bundle") or ""
    return shield.Launch(
        **_identity(launch, "launch"),
        asset=_ident(launch.get("asset"), "launch.asset"),
        deployer=_ident(launch.get("deployer"), "launch.deployer"),
        supply=_amount(launch.get("supply"), "launch.supply", positive=True),
        venue=venue, chain=chain,
        earlier_success=_flag(launch.get("earlierSuccess"), "launch.earlierSuccess", default=False),
        metadata_quality=_canon(metadata_bps.scaleb(-4)),
        socials_present=_flag(launch.get("socialsPresent"), "launch.socialsPresent", default=False),
        bundle=_ident(bundle, "launch.bundle") if bundle else "",
    )


def decode_event(event: Mapping[str, Any]) -> shield.ShieldEvent:
    if not isinstance(event, Mapping):
        raise FeedFrameError("event must be an object")
    kind = event.get("kind")
    if kind not in EVENT_KINDS:
        raise FeedFrameError(f"unknown shield observation kind: {kind!r}")
    base = _identity(event, f"event[{kind}]")
    if kind == "history":
        return shield.LaunchHistory(**base, deployer=_ident(event.get("deployer"), "history.deployer"))
    if kind == "funding":
        return shield.FundingLink(**base, sender=_ident(event.get("sender"), "funding.sender"),
                                  recipient=_ident(event.get("recipient"), "funding.recipient"))
    if kind == "buy":
        bundle = event.get("bundle") or ""
        return shield.Buy(
            **base, buyer=_ident(event.get("buyer"), "buy.buyer"),
            quantity=_amount(event.get("quantity"), "buy.quantity", positive=True),
            bundle=_ident(bundle, "buy.bundle") if bundle else "",
            sniper=_flag(event.get("sniper"), "buy.sniper", default=False),
            own_fill=_flag(event.get("ownFill"), "buy.ownFill", default=False),
        )
    if kind == "sell":
        return shield.Sell(**base, seller=_ident(event.get("seller"), "sell.seller"),
                           quantity=_amount(event.get("quantity"), "sell.quantity", positive=True))
    if kind == "transfer":
        return shield.Transfer(**base, sender=_ident(event.get("sender"), "transfer.sender"),
                               recipient=_ident(event.get("recipient"), "transfer.recipient"),
                               quantity=_amount(event.get("quantity"), "transfer.quantity", positive=True))
    if kind == "holders":
        balances = event.get("balances")
        if not isinstance(balances, list):
            raise FeedFrameError("holders.balances must be a list of [wallet, quantity]")
        rows = []
        for row in balances:
            if not isinstance(row, list) or len(row) != 2:
                raise FeedFrameError("holders.balances rows must be [wallet, quantity]")
            rows.append((_ident(row[0], "holders.wallet"), _amount(row[1], "holders.balance")))
        excluded = event.get("excluded") or []
        if not isinstance(excluded, list):
            raise FeedFrameError("holders.excluded must be a list")
        return shield.Holders(**base, balances=tuple(rows),
                              excluded=tuple(_ident(item, "holders.excluded") for item in excluded))
    if kind == "liquidity":
        return shield.Liquidity(**base, fdv=_lamports_to_sol(event.get("fdvLamports"), "liquidity.fdvLamports"),
                                real_liquidity=_lamports_to_sol(event.get("realLamports"), "liquidity.realLamports"))
    if kind == "authority":
        return shield.Authority(**base, mint_live=_flag(event.get("mintLive"), "authority.mintLive"),
                                freeze_live=_flag(event.get("freezeLive"), "authority.freezeLive"),
                                lp_locked=_flag(event.get("lpLocked"), "authority.lpLocked"))
    signal = event.get("signal")
    if signal not in SOCIAL_SIGNALS:
        raise FeedFrameError("social.signal must be matching_viral or influencer")
    return shield.Social(**base, kind=signal)


def decode_quote(quote: Mapping[str, Any]) -> ExecutableQuote:
    """Relay quote -> paper ``ExecutableQuote`` in SOL per token base unit (exact Decimal)."""
    if not isinstance(quote, Mapping):
        raise FeedFrameError("quote must be an object")
    at = _stamp(quote.get("at"), "quote.at")
    price_units = _amount(quote.get("priceUnits"), "quote.priceUnits", positive=True)
    ask = _amount(quote.get("askLamports"), "quote.askLamports", positive=True)
    bid = _amount(quote.get("bidLamports"), "quote.bidLamports", positive=True)
    fee_bps = _amount(quote.get("feeBps"), "quote.feeBps")
    if bid > ask:
        raise FeedFrameError("quote bid exceeds ask")
    if fee_bps >= 10_000:
        raise FeedFrameError("quote feeBps must be below 10000")
    with localcontext() as ctx:
        ctx.prec = 60
        ask_sol = _canon(ask.scaleb(-9) / price_units)
        bid_sol = _canon(bid.scaleb(-9) / price_units)
    try:
        return ExecutableQuote(
            at=at, ref=_ident(quote.get("ref"), "quote.ref"),
            bid=bid_sol, ask=ask_sol,
            bid_depth=_amount(quote.get("bidDepthUnits"), "quote.bidDepthUnits"),
            ask_depth=_amount(quote.get("askDepthUnits"), "quote.askDepthUnits"),
            lot_size=_amount(quote.get("lotUnits"), "quote.lotUnits", positive=True),
            priority_fee_sol=_lamports_to_sol(quote.get("networkFeeLamports"), "quote.networkFeeLamports"),
            jito_tip_sol=_lamports_to_sol(quote.get("tipLamports"), "quote.tipLamports"),
            venue_fee_fraction=_canon(fee_bps.scaleb(-4)),
        )
    except ValueError as exc:
        raise FeedFrameError(f"invalid executable quote: {exc}") from exc


@dataclass(frozen=True)
class FeedFrame:
    provider: str
    market: shield.Instrument
    view: shield.ShieldSnapshot
    quote: ExecutableQuote | None
    line_sha256: str


def decode_frame(frame: Mapping[str, Any], *, line_sha256: str = "") -> FeedFrame:
    """Decode one parsed relay frame into a strict, causal ``ShieldSnapshot``."""
    provider = frame.get("provider")
    if provider not in PROVIDERS:
        raise FeedFrameError("unsupported feed provider")
    decision = _stamp(frame.get("decision"), "decision")
    launch = decode_launch(frame.get("launch"))
    raw_events = frame.get("events")
    if not isinstance(raw_events, list):
        raise FeedFrameError("frame requires an events array")
    events = tuple(decode_event(item) for item in raw_events)
    seeds_raw = frame.get("factorySeeds") or []
    if not isinstance(seeds_raw, list):
        raise FeedFrameError("factorySeeds must be a list")
    seeds = tuple(sorted({_ident(item, "factorySeeds") for item in seeds_raw}))
    seed_evidence = None
    if frame.get("seedEvidence") is not None:
        seed_evidence = shield.Observation(**_identity(frame["seedEvidence"], "seedEvidence"))
    for item in (launch, *events, *((seed_evidence,) if seed_evidence else ())):
        if not item.available.available_by(decision):
            raise FeedFrameError(f"future observation at frame decision: {item.ref}")
    quote = None
    if frame.get("quote") is not None:
        quote = decode_quote(frame["quote"])
        if not quote.at.available_by(decision) or not launch.at.available_by(quote.at):
            raise FeedFrameError("quote outside launch..decision watermark")
    view = shield.ShieldSnapshot(launch, decision, events, seeds, _flag(frame.get("complete"), "complete",
                                                                         default=False), seed_evidence)
    return FeedFrame(provider, launch.instrument, view, quote, line_sha256)


# ----------------------------------------------------------------------------- inverse encoder (replay tapes)
def _wire_int(value: Decimal, name: str) -> int | str:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0 or value != value.to_integral_value():
        raise FeedFrameError(f"{name} is not an exact non-negative integer amount")
    out = int(value)
    return out if out <= MAX_SAFE_INTEGER else str(out)


def _wire_stamp(stamp: shield.Stamp) -> dict[str, int]:
    return {"slot": stamp.slot, "ms": stamp.ms, "index": stamp.index}


def _wire_identity(event: shield.Observation, kind: str) -> dict[str, Any]:
    out: dict[str, Any] = {"kind": kind, "ref": event.ref, "at": _wire_stamp(event.at)}
    if event.seen is not None:
        out["seen"] = _wire_stamp(event.seen)
    return out


def encode_event(event: shield.ShieldEvent) -> dict[str, Any]:
    """Python observation -> relay ``feed.jsonl`` event (exact inverse of ``decode_event``)."""
    if isinstance(event, shield.LaunchHistory):
        return {**_wire_identity(event, "history"), "deployer": event.deployer}
    if isinstance(event, shield.FundingLink):
        return {**_wire_identity(event, "funding"), "sender": event.sender, "recipient": event.recipient}
    if isinstance(event, shield.Buy):
        out = {**_wire_identity(event, "buy"), "buyer": event.buyer, "quantity": _wire_int(event.quantity, "quantity"),
               "sniper": event.sniper, "ownFill": event.own_fill}
        if event.bundle:
            out["bundle"] = event.bundle
        return out
    if isinstance(event, shield.Sell):
        return {**_wire_identity(event, "sell"), "seller": event.seller, "quantity": _wire_int(event.quantity, "quantity")}
    if isinstance(event, shield.Transfer):
        return {**_wire_identity(event, "transfer"), "sender": event.sender, "recipient": event.recipient,
                "quantity": _wire_int(event.quantity, "quantity")}
    if isinstance(event, shield.Holders):
        return {**_wire_identity(event, "holders"),
                "balances": [[wallet, _wire_int(qty, "balance")] for wallet, qty in event.balances],
                "excluded": list(event.excluded)}
    if isinstance(event, shield.Liquidity):
        return {**_wire_identity(event, "liquidity"), "fdvLamports": _wire_int(event.fdv.scaleb(9), "fdv"),
                "realLamports": _wire_int(event.real_liquidity.scaleb(9), "real_liquidity")}
    if isinstance(event, shield.Authority):
        return {**_wire_identity(event, "authority"), "mintLive": event.mint_live,
                "freezeLive": event.freeze_live, "lpLocked": event.lp_locked}
    if isinstance(event, shield.Social):
        return {**_wire_identity(event, "social"), "signal": event.kind}
    raise FeedFrameError(f"unsupported shield observation: {type(event).__name__}")


def encode_frame(view: shield.ShieldSnapshot, *, provider: str = "relay") -> dict[str, Any]:
    """Python ``ShieldSnapshot`` -> relay frame, so recorded fixtures replay through the same contract."""
    if provider not in PROVIDERS:
        raise FeedFrameError("unsupported feed provider")
    launch = view.launch
    out: dict[str, Any] = {
        "provider": provider,
        "launch": {**_wire_identity(launch, "launch"), "chain": launch.chain, "venue": launch.venue,
                   "asset": launch.asset, "deployer": launch.deployer,
                   "supply": _wire_int(launch.supply, "supply"),
                   "metadataBps": _wire_int(launch.metadata_quality.scaleb(4), "metadata_quality"),
                   "earlierSuccess": launch.earlier_success, "socialsPresent": launch.socials_present},
        "decision": _wire_stamp(view.decision),
        "events": [encode_event(event) for event in view.events],
        "complete": view.complete,
        "factorySeeds": list(view.factory_seeds),
    }
    if launch.bundle:
        out["launch"]["bundle"] = launch.bundle
    if view.seed_evidence is not None:
        out["seedEvidence"] = {"ref": view.seed_evidence.ref, "at": _wire_stamp(view.seed_evidence.at),
                               **({"seen": _wire_stamp(view.seed_evidence.seen)} if view.seed_evidence.seen else {})}
    return out


def encode_feed_line(view: shield.ShieldSnapshot, *, provider: str = "relay") -> str:
    return json.dumps(encode_frame(view, provider=provider), sort_keys=True, separators=(",", ":")) + "\n"


# ----------------------------------------------------------------------------- tape reading and scoring
@dataclass(frozen=True)
class FeedRead:
    frames: tuple[FeedFrame, ...]
    next_offset: int
    torn_tail_bytes: int


def read_feed(path: str | Path, *, start_offset: int = 0, max_frames: int | None = None) -> FeedRead:
    """Decode complete lines from ``start_offset``. A trailing partial line is left unread (the relay may
    be mid-append); a malformed complete line fails the read closed with its line offset."""
    if type(start_offset) is not int or start_offset < 0:
        raise FeedFrameError("start_offset must be a non-negative int")
    data = Path(path).read_bytes()
    if start_offset > len(data):
        raise FeedFrameError("feed truncated before the cursor")
    frames: list[FeedFrame] = []
    offset = start_offset
    while max_frames is None or len(frames) < max_frames:
        newline = data.find(b"\n", offset)
        if newline < 0:
            break
        raw = data[offset:newline]
        if raw.strip():
            try:
                frame = decode_frame(parse_feed_line(raw), line_sha256=hashlib.sha256(raw).hexdigest())
            except (FeedFrameError, ValueError, TypeError) as exc:
                raise FeedFrameError(f"invalid feed line at byte {offset}: {exc}") from exc
            frames.append(frame)
        offset = newline + 1
    return FeedRead(tuple(frames), offset, len(data) - offset if data.find(b"\n", offset) < 0 else 0)


@dataclass(frozen=True)
class FeedScoreRow:
    market: shield.Instrument
    decision: shield.Stamp
    line_sha256: str
    gate_allowed: bool
    gate_flags: tuple[str, ...]
    exit_required: bool
    exit_flags: tuple[str, ...]
    gate_sha256: str
    exit_sha256: str


@dataclass(frozen=True)
class FeedScoreRun:
    rows: tuple[FeedScoreRow, ...]
    next_offset: int
    torn_tail_bytes: int
    markets: int
    allowed: int
    exit_required: int
    flag_counts: tuple[tuple[str, int], ...]
    run_sha256: str
    paper_shadow_only: bool = PAPER_SHADOW_ONLY
    live_order_capable: bool = LIVE_ORDER_CAPABLE


def score_feed(path: str | Path, *, recorder: Recorder | None = None, start_offset: int = 0,
               max_frames: int | None = None) -> FeedScoreRun:
    """Run the instant gate and the continuous exit triggers on every frame; optionally append the
    causal input plus continuous score to ``recorder`` (the documented replay path)."""
    read = read_feed(path, start_offset=start_offset, max_frames=max_frames)
    rows = []
    for frame in read.frames:
        gate = shield.evaluate_fast_gate(frame.view)
        exit_report = recorder.record_snapshot(frame.view) if recorder else shield.evaluate_exit_triggers(frame.view)
        rows.append(FeedScoreRow(
            frame.market, frame.view.decision, frame.line_sha256, gate.allowed, gate.flags,
            exit_report.exit_required, exit_report.flags, gate.snapshot_sha256, exit_report.snapshot_sha256,
        ))
    flags = Counter(flag for row in rows for flag in row.exit_flags)
    body = (SCHEMA, tuple(rows), read.next_offset)
    return FeedScoreRun(
        tuple(rows), read.next_offset, read.torn_tail_bytes, len({row.market for row in rows}),
        sum(row.gate_allowed for row in rows), sum(row.exit_required for row in rows),
        tuple(sorted(flags.items())), shield.digest(body),
    )


def iter_views(path: str | Path) -> Iterator[shield.ShieldSnapshot]:
    """Convenience generator over complete frames as ``ShieldSnapshot`` views."""
    yield from (frame.view for frame in read_feed(path).frames)

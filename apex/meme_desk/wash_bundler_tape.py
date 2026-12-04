"""H1 wash-volume and H2 bundler-unload features straight from the raw tape (Wave 61 A7, Pure Lane A).

``docs/APEX_MASTER_STRATEGY.md`` 14B / Track E #1. Two scorers already existed and did not meet:

* ``apex.meme_shield.score_wash_volume`` reads a raw trade/transfer window but returns booleans only,
  checks A->B->A round trips on token *transfers* and never on the trade tape itself (a wallet pair
  trading back and forth, or a self-trade, is the textbook wash print), and needs an externally supplied
  ``WashStatus.ceased``.
* ``apex.detective_file_h1_h16_engine`` (``H1``/``H2``) scores pre-aggregated ratios
  (``circular_flow_ratio``, ``shared_funder_ratio`` ...; ``cluster_balance`` ...) that nothing computed.
* ``apex.meme_shield.track_bundler_overhang`` counts only the original bundle buyers in the latest holder
  frame: no unload velocity, no exit projection (``BundlerProjection`` had to be supplied), and a bundler
  that hands its stack to a fresh wallet (the V4 ``$KIMCHI`` pattern) silently drops out of the overhang.

This module computes those quantities from the tape, so the existing scorers run on recorded data:

* ``extract_wash_features`` -> exact ratios + the engine ``H1`` input mapping (``to_engine_h1_inputs``).
* ``detect_wash_cessation`` -> a tape-derived ``WashStatus`` (fake volume stopped) for ``score_wash_volume``.
* ``track_bundler_unload`` -> bundle cluster (buyers + transitive hand-off recipients), remaining-share
  series, unload velocity, a causal ``BundlerProjection`` and the engine ``H2`` input mapping.
* ``prove_tape_causality`` -> ``prefix_sha256`` invariance when post-cutoff events are appended, mutated
  or shuffled.

Hard line 1: these features detect and trade *against* fake volume and bundled supply. Nothing here
creates volume, bundles a launch or coordinates a dump. ``PAPER_SHADOW_ONLY = True``,
``LIVE_ORDER_CAPABLE = False``; zero network I/O, zero keys, zero ``apex.live`` imports.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from decimal import ROUND_CEILING, Decimal, localcontext
import random
from typing import Any, Mapping, Sequence

from apex import meme_shield as shield

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
MEME_DESK_LIVE_ARMED = False
HARD_LINE_1_CLEAN = True
SCHEMA = "apex.meme_desk.wash_bundler_tape.v1"

D = Decimal
ZERO, ONE = D(0), D(1)
HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
_RATIO_Q = D("1e-12")
# Flag thresholds on the tape ratios (fixed here, before any real-data run; see the W61 audit doc).
CIRCULAR_FLAG_RATIO = D("0.20")
SHARED_FUNDER_FLAG_RATIO = D("0.50")
ROUND_REPEAT_FLAG_RATIO = D("0.50")
VOLUME_PER_TRADER_FLAG_SOL = D("10")
ROUND_REPEAT_MIN_COUNT = 3


class TapeError(ValueError):
    """Tape input violates the causal or exactness contract (fail closed)."""


def _ratio(num: Decimal, den: Decimal) -> Decimal:
    if not den:
        return ZERO
    with localcontext() as ctx:
        ctx.prec = 40
        return (num / den).quantize(_RATIO_Q)


# ----------------------------------------------------------------------------- H1 windows
def wash_window_from_tape(
    tape: Sequence[shield.WashTrade | shield.Transfer], *, start_ms: int, end: shield.Stamp,
    holder_count: int, ref: str,
) -> shield.WashWindow:
    """Cut an untrusted tape to ``(start_ms, end.ms]`` events whose receipt is available by ``end``."""
    if type(start_ms) is not int or not 0 <= start_ms < end.ms:
        raise TapeError("window start must precede its end")
    kept = [event for event in tape
            if start_ms < event.at.ms <= end.ms and event.available.available_by(end)]
    trades = tuple(sorted((e for e in kept if isinstance(e, shield.WashTrade)), key=lambda e: (e.at, e.ref)))
    moves = tuple(sorted((e for e in kept if isinstance(e, shield.Transfer)), key=lambda e: (e.at, e.ref)))
    if len(trades) + len(moves) != len(kept):
        raise TapeError("wash tape holds only WashTrade and Transfer events")
    return shield.WashWindow(at=end, ref=ref, start_ms=start_ms, holder_count=holder_count,
                             trades=trades, transfers=moves)


@dataclass(frozen=True)
class WashTapeFeatures:
    decision: shield.Stamp
    volume_sol: Decimal
    prior_volume_sol: Decimal
    trade_count: int
    unique_traders: int
    volume_per_trader_sol: Decimal
    self_trade_ratio: Decimal
    circular_flow_ratio: Decimal
    shared_funder_ratio: Decimal
    round_repeat_ratio: Decimal
    volume_multiple: Decimal
    holder_growth_ratio: Decimal
    flags: tuple[str, ...]
    snapshot_sha256: str


def _validate_window(window: shield.WashWindow) -> None:
    if not isinstance(window, shield.WashWindow):
        raise TapeError("expected WashWindow")
    if not 0 <= window.start_ms < window.at.ms or type(window.holder_count) is not int or window.holder_count < 0:
        raise TapeError("invalid wash window")
    tape = (*window.trades, *window.transfers)
    if len({event.ref for event in tape}) != len(tape):
        raise TapeError("duplicate wash event ref")
    for event in tape:
        if not window.start_ms < event.at.ms <= window.at.ms or not event.available.available_by(window.available):
            raise TapeError(f"out-of-window or future wash event: {event.ref}")
    for trade in window.trades:
        shield.number(trade.notional_sol, positive=True)
    for move in window.transfers:
        shield.number(move.quantity, positive=True)


def extract_wash_features(
    decision: shield.Stamp, previous: shield.WashWindow, current: shield.WashWindow,
    funding: Sequence[shield.FundingLink] = (),
) -> WashTapeFeatures:
    """Exact H1 ratios from two adjacent raw windows plus point-in-time funding links."""
    for window in (previous, current):
        _validate_window(window)
    if previous.at.ms != current.start_ms:
        raise TapeError("wash windows must be adjacent")
    shield.require_causal(decision, previous, current, *funding)

    trades = current.trades
    volume = sum((trade.notional_sol for trade in trades), ZERO)
    prior = sum((trade.notional_sol for trade in previous.trades), ZERO)
    traders = {wallet for trade in trades for wallet in (trade.buyer, trade.seller)}
    buyers = {trade.buyer for trade in trades}

    # Token flows seller -> buyer (trades) and sender -> recipient (transfers). A trade is circular when
    # it is a self-trade or its wallet pair also moved tokens the other way inside the same window.
    edges = {(trade.seller, trade.buyer) for trade in trades}
    edges |= {(move.sender, move.recipient) for move in current.transfers}
    self_notional = sum((t.notional_sol for t in trades if t.buyer == t.seller), ZERO)
    circular_notional = sum((t.notional_sol for t in trades
                             if t.buyer == t.seller or (t.buyer, t.seller) in edges), ZERO)

    funded = defaultdict(set)
    for link in funding:
        if link.recipient in buyers and link.sender != link.recipient:
            funded[link.sender].add(link.recipient)
    shared_buyers = set().union(*(peers for peers in funded.values() if len(peers) >= 2)) if funded else set()

    sizes = Counter(trade.notional_sol.normalize() for trade in trades)
    repeated = sum(count for count in sizes.values() if count >= ROUND_REPEAT_MIN_COUNT)

    if prior:
        multiple = _ratio(volume, prior)
    else:
        multiple = ONE  # no prior volume: neutral, never a manufactured surge
    if previous.holder_count:
        growth = _ratio(D(current.holder_count - previous.holder_count), D(previous.holder_count))
    else:
        growth = ONE if current.holder_count else ZERO

    per_trader = _ratio(volume, D(len(traders))) if traders else ZERO
    features = {
        "self_trade_ratio": _ratio(self_notional, volume),
        "circular_flow_ratio": _ratio(circular_notional, volume),
        "shared_funder_ratio": _ratio(D(len(shared_buyers)), D(len(buyers))),
        "round_repeat_ratio": _ratio(D(repeated), D(len(trades))),
    }
    observed = {
        "volume_per_trader": per_trader >= VOLUME_PER_TRADER_FLAG_SOL,
        "circular_flows": features["circular_flow_ratio"] >= CIRCULAR_FLAG_RATIO,
        "self_trades": features["self_trade_ratio"] > ZERO,
        "shared_funder": features["shared_funder_ratio"] >= SHARED_FUNDER_FLAG_RATIO,
        "flat_holders_rising_volume": volume > prior and current.holder_count <= previous.holder_count,
        "round_size_repeat": features["round_repeat_ratio"] >= ROUND_REPEAT_FLAG_RATIO,
    }
    flags = tuple(name for name, hit in observed.items() if hit)
    signature = shield.digest((SCHEMA, "H1", decision, previous, current,
                               tuple(sorted(funding, key=lambda e: (e.at, e.ref)))))
    return WashTapeFeatures(
        decision, volume, prior, len(trades), len(traders), per_trader,
        features["self_trade_ratio"], features["circular_flow_ratio"], features["shared_funder_ratio"],
        features["round_repeat_ratio"], multiple, growth, flags, signature,
    )


def to_engine_h1_inputs(
    features: WashTapeFeatures, *, sol_usd: Decimal, baseline_volume_per_trader_usd: Decimal,
    perp_listed: bool, enforcement_published_ms: int | None = None,
) -> dict[str, Any]:
    """Map tape features onto ``detective_file_h1_h16_engine`` ``H1`` inputs (USD via a causal SOL rate)."""
    shield.number(sol_usd, positive=True)
    shield.number(baseline_volume_per_trader_usd, positive=True)
    if type(perp_listed) is not bool:
        raise TapeError("perp_listed must be a bool")
    if features.unique_traders < 1:
        raise TapeError("H1 needs at least one trader in the window")
    if enforcement_published_ms is not None and (
            type(enforcement_published_ms) is not int or enforcement_published_ms > features.decision.ms):
        raise TapeError("enforcement publication must be an int no later than the decision")
    out = {
        "volume_usd": features.volume_sol * sol_usd,
        "unique_traders": features.unique_traders,
        "baseline_volume_per_trader_usd": baseline_volume_per_trader_usd,
        "circular_flow_ratio": features.circular_flow_ratio,
        "shared_funder_ratio": features.shared_funder_ratio,
        "volume_multiple": features.volume_multiple,
        "holder_growth_ratio": features.holder_growth_ratio,
        "round_repeat_ratio": features.round_repeat_ratio,
        "perp_listed": perp_listed,
        "observed_ms": features.decision.ms,
    }
    if enforcement_published_ms is not None:
        out["enforcement_published_ms"] = enforcement_published_ms
    return out


def evaluate_h1_from_tape(features: WashTapeFeatures, **mapping: Any) -> dict[str, Any]:
    """Score tape features through the existing Detective File ``H1`` model (paper only)."""
    from apex import detective_h1_h16 as detective  # heavy import, kept lazy
    return detective.evaluate_hole("H1", to_engine_h1_inputs(features, **mapping), now_ms=features.decision.ms)


@dataclass(frozen=True)
class WashCessation:
    status: shield.WashStatus
    flagged_windows: int
    flagged_mean_volume_sol: Decimal
    current_volume_sol: Decimal


def detect_wash_cessation(
    history: Sequence[WashTapeFeatures], current: WashTapeFeatures, *,
    min_flagged: int = 2, min_flags: int = 3, collapse_fraction: Decimal = D("0.25"),
) -> WashCessation:
    """Fake volume stopped: >= ``min_flagged`` earlier windows were blacklist-grade (>= ``min_flags``
    flags) and the current window's volume fell to <= ``collapse_fraction`` of their mean while its own
    circular share fell below the flag line. Emits a causal ``WashStatus`` stamped at the decision."""
    shield.number(collapse_fraction, positive=True)
    if any(item.decision.ms >= current.decision.ms or not item.decision.available_by(current.decision)
           for item in history):
        raise TapeError("cessation history must precede the current decision")
    flagged = [item for item in history if len(item.flags) >= min_flags]
    mean = _ratio(sum((item.volume_sol for item in flagged), ZERO), D(len(flagged))) if flagged else ZERO
    ceased = (len(flagged) >= min_flagged and current.volume_sol <= mean * collapse_fraction
              and current.circular_flow_ratio < CIRCULAR_FLAG_RATIO)
    status = shield.WashStatus(at=current.decision, ref=f"tape-cessation:{current.snapshot_sha256[:20]}",
                               ceased=ceased, busted_market_maker=False)
    return WashCessation(status, len(flagged), mean, current.volume_sol)


# ----------------------------------------------------------------------------- H2 bundler unload
@dataclass(frozen=True)
class BundlerUnloadReport:
    decision: shield.Stamp
    bundle_buyers: tuple[str, ...]
    cluster: tuple[str, ...]
    series: tuple[tuple[int, Decimal], ...]  # (holder-frame source ms, cluster remaining share of supply)
    remaining_share: Decimal
    largest_wallet_share: Decimal
    unload_share_per_hour: Decimal
    projection: shield.BundlerProjection | None
    engine_h2_inputs: dict[str, Any] | None
    snapshot_sha256: str


def _cluster_at(bundle: set[str], transfers: Sequence[shield.Transfer], cut: shield.Stamp,
                excluded: set[str]) -> set[str]:
    cluster = set(bundle)
    moves = sorted((m for m in transfers if m.available.available_by(cut)), key=lambda m: (m.at, m.ref))
    changed = True
    while changed:
        changed = False
        for move in moves:
            if move.sender in cluster and move.recipient not in cluster and move.recipient not in excluded:
                cluster.add(move.recipient)
                changed = True
    return cluster


def track_bundler_unload(view: shield.ShieldSnapshot, *, perp_listed: bool = False,
                         short_open: bool = False) -> BundlerUnloadReport:
    """Remaining bundle-cluster balance over every holder frame in ``view`` (receipt-causal)."""
    shield.require_causal(view.decision, view.launch, *view.events)
    launch = view.launch
    supply = shield.number(launch.supply, positive=True)
    if type(perp_listed) is not bool or type(short_open) is not bool:
        raise TapeError("perp_listed and short_open must be bools")
    frames = sorted((e for e in view.events if isinstance(e, shield.Holders)), key=lambda e: (e.at, e.ref))
    if not frames:
        raise TapeError("missing bundler holder observation")
    buys = [e for e in view.events if isinstance(e, shield.Buy) and not e.own_fill and e.bundle
            and (e.at.slot == launch.at.slot or e.bundle == launch.bundle)]
    transfers = [e for e in view.events if isinstance(e, shield.Transfer)]
    absolute = []  # (source ms, cluster remaining, largest single cluster wallet)
    cluster: set[str] = set()
    for frame in frames:
        cut = frame.available
        bundle = {b.buyer for b in buys if b.available.available_by(cut)}
        cluster = _cluster_at(bundle, transfers, cut, set(frame.excluded))
        balances = dict(frame.ranked())
        if sum(balances.values(), ZERO) > supply:
            raise TapeError("holder balances exceed supply")
        held = [balances.get(wallet, ZERO) for wallet in cluster]
        absolute.append((frame.at.ms, sum(held, ZERO), max(held, default=ZERO)))
    series = tuple((ms, _ratio(remaining, supply)) for ms, remaining, _ in absolute)
    bundle_buyers = tuple(sorted({b.buyer for b in buys if b.available.available_by(frames[-1].available)}))
    last_ms, last_abs, last_max = absolute[-1]
    largest = _ratio(last_max, last_abs)

    velocity = ZERO
    projection = None
    engine = None
    if len(absolute) >= 2:
        prev_ms, prev_abs, _ = absolute[-2]
        elapsed = last_ms - prev_ms
        if elapsed <= 0:
            raise TapeError("holder frames must advance in source time")
        unloaded = max(ZERO, prev_abs - last_abs)
        velocity = _ratio(unloaded * HOUR_MS, supply * elapsed)
        if unloaded and last_abs:
            with localcontext() as ctx:
                ctx.prec = 40
                eta = (last_abs * elapsed / unloaded).to_integral_value(rounding=ROUND_CEILING)
            last = frames[-1]
            projection = shield.BundlerProjection(at=last.at, ref=f"tape-bundler-exit:{last.ref}", seen=last.seen,
                                                  estimated_exit_ms=last.at.ms + int(eta))
        if elapsed <= DAY_MS:
            engine = {
                "total_supply": supply,
                "prev_cluster_balance": prev_abs,
                "cluster_balance": last_abs,
                "largest_wallet_balance": last_max,
                "previous_ms": prev_ms,
                "observed_ms": last_ms,
                "perp_listed": perp_listed,
                "short_open": short_open,
            }
    signature = shield.digest((SCHEMA, "H2", view.decision, series, tuple(sorted(cluster)), projection))
    return BundlerUnloadReport(view.decision, bundle_buyers, tuple(sorted(cluster)), series,
                               series[-1][1], largest, velocity, projection, engine, signature)


def evaluate_h2_from_tape(report: BundlerUnloadReport) -> dict[str, Any]:
    """Score the tape-derived bundle cluster through the Detective File ``H2`` model (paper only)."""
    if report.engine_h2_inputs is None:
        raise TapeError("H2 engine needs two holder frames at most one day apart")
    from apex import detective_h1_h16 as detective  # heavy import, kept lazy
    return detective.evaluate_hole("H2", report.engine_h2_inputs, now_ms=report.decision.ms)


# ----------------------------------------------------------------------------- causal proof
def _h1_series(tape, holder_counts: Mapping[int, int], funding, decisions, window_ms):
    out = []
    for decision in decisions:
        cur_start = decision.ms - window_ms
        prev_end = shield.Stamp(decision.slot, cur_start, decision.index)
        prev = wash_window_from_tape(tape, start_ms=cur_start - window_ms, end=prev_end,
                                     holder_count=holder_counts.get(cur_start, 0), ref=f"w:{cur_start}")
        cur = wash_window_from_tape(tape, start_ms=cur_start, end=decision,
                                    holder_count=holder_counts.get(decision.ms, 0), ref=f"w:{decision.ms}")
        links = tuple(link for link in funding if link.available.available_by(decision))
        out.append(extract_wash_features(decision, prev, cur, links).snapshot_sha256)
    return shield.digest(tuple(out))


def prove_tape_causality(
    tape: Sequence[shield.WashTrade | shield.Transfer], *, funding: Sequence[shield.FundingLink],
    holder_counts: Mapping[int, int], decisions: Sequence[shield.Stamp], cutoff: shield.Stamp,
    window_ms: int = 60_000, seed: int = 20261204,
) -> dict[str, Any]:
    """H1 features at every decision <= ``cutoff`` are bit-identical when post-cutoff tape is dropped,
    appended, mutated or shuffled (``prefix_sha256`` lookahead proof)."""
    prefix_decisions = tuple(d for d in decisions if d.available_by(cutoff))
    if not prefix_decisions:
        raise TapeError("at least one decision at or before the cutoff is required")
    visible = [e for e in tape if e.available.available_by(cutoff)]
    future = [e for e in tape if not e.available.available_by(cutoff)]
    rng = random.Random(seed)
    poison = [replace(e, notional_sol=e.notional_sol * 7) if isinstance(e, shield.WashTrade)
              else replace(e, quantity=e.quantity * 7) for e in future]
    extra_at = shield.Stamp(cutoff.slot + 1, cutoff.ms + 1)
    poison.append(shield.WashTrade(at=extra_at, ref="poison:self", buyer="x", seller="x", notional_sol=D("999")))
    mutated = visible + poison
    rng.shuffle(mutated)
    late_links = [shield.FundingLink(at=extra_at, ref="poison:link", sender="hub", recipient="x")]
    base = _h1_series(tape, holder_counts, funding, prefix_decisions, window_ms)
    trunc = _h1_series(visible, holder_counts, funding, prefix_decisions, window_ms)
    mut = _h1_series(mutated, holder_counts, [*funding, *late_links], prefix_decisions, window_ms)
    return {"passed": base == trunc == mut, "prefix_decisions": len(prefix_decisions),
            "prefix_sha256": base, "truncated_prefix_sha256": trunc, "perturbed_prefix_sha256": mut}

"""Causal launch screening and position protection over normalized public data."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field, fields, is_dataclass
from decimal import Decimal
from hashlib import sha256
from importlib.util import find_spec
import json
import os
import sys

D = Decimal
ZERO = D(0)
PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
_MS_DAY = 86_400_000

# --- Wave 45-A: the instant gate's share/authority comparisons run on the compiled speed-stack kernel when it is built --------------
# apex.core_bridge.fast_meme_shield_eval (Rust `eval_meme_shield_bitmask` when apex_core is importable, APEX_RUST_CORE is not "0", the
# build's contract matches and a parity canary agrees; its exact integer Python twin otherwise). The kernel compares integer basis
# points against fixed caps, so a Decimal share is turned into the exact CEILING of its basis points (ceil(x) > cap <=> x > cap for an
# integer cap): the decision is the same as `quantity > supply * cap` on every input, whichever engine answers. Without the kernel the
# original Decimal comparisons run untouched (the Python route IS the old code). Everything the kernel has no counterpart for (sniper
# share, deployer history, funding graph, FDV, social timing, dump clock) stays plain Decimal Python on both routes.
RUST_KERNEL = "eval_meme_shield_bitmask"
RUST_SWITCH = "APEX_RUST_CORE"                       # "0" forces the Python twin, as in apex.core_bridge
_BPS = 10_000
_FAIL_MINT, _FAIL_FREEZE, _FAIL_LP = 1 << 0, 1 << 1, 1 << 2
_FAIL_TOP10, _FAIL_DEV, _FAIL_BUNDLER = 1 << 3, 1 << 4, 1 << 5
_FAIL_INVALID = 1 << 31
_SLOTS = {                                           # slot: (kernel fail bit, the cap the kernel carries, in basis points)
    "top10": (_FAIL_TOP10, 3_000),                   # concentration and cluster share: a 30 % cap of supply
    "dev": (_FAIL_DEV, 2_000),                       # deployer self-buy: a 20 % cap
    "bundler": (_FAIL_BUNDLER, 1_000),               # same-block bundle: a 10 % cap
}
_NEUTRAL_LIQUIDITY_CENTS = 100_000                   # exactly the kernel's floor, so its liquidity bit never fires here
_EXACT_DIGITS = 60                                   # a Decimal wider than this keeps the plain Decimal comparison

_bridge_cache = [None]                               # [the apex.core_bridge module, or False when it cannot be used]
_canary_cache: dict = {}                             # id of a compiled kernel -> (the kernel, whether it agreed with the Python twin)


def number(value: Decimal, *, positive: bool = False) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("expected a finite Decimal")
    if value < ZERO or (positive and not value):
        raise ValueError("invalid Decimal magnitude")
    return value


@dataclass(frozen=True, order=True)
class Stamp:
    slot: int
    ms: int
    index: int = 0

    def __post_init__(self):
        if any(type(value) is not int or value < 0 for value in (self.slot, self.ms, self.index)):
            raise ValueError("invalid slot, timestamp, or index")

    def available_by(self, decision: Stamp) -> bool:
        return self.slot <= decision.slot and (self.ms, self.index) <= (decision.ms, decision.index)


@dataclass(frozen=True, order=True)
class Instrument:
    chain: str
    venue: str
    asset: str


@dataclass(frozen=True)
class Observation:
    at: Stamp
    ref: str
    seen: Stamp | None = field(default=None, kw_only=True)

    # Keep source and receipt separate. An omitted receipt means synchronous ingestion.
    def __post_init__(self):
        if not isinstance(self.at, Stamp) or not isinstance(self.ref, str) or not self.ref:
            raise ValueError("invalid observation identity or source watermark")
        if self.seen is not None and (not isinstance(self.seen, Stamp) or not self.at.available_by(self.seen)):
            raise ValueError("invalid observation identity or receipt watermark")

    @property
    def available(self) -> Stamp:
        return self.seen or self.at


def require_causal(decision: Stamp, *events: Observation) -> None:
    for event in events:
        if not event.available.available_by(decision):
            raise ValueError(f"future observation at decision: {event.ref}")


def _canonical(value):
    if is_dataclass(value):
        return {"$type": type(value).__name__, **{
            field.name: _canonical(getattr(value, field.name)) for field in fields(value)
        }}
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("expected a finite Decimal")
        return {"$decimal": str(value)}
    if isinstance(value, dict):
        return {key: _canonical(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_canonical(item) for item in value]
    return value


def canonical_json(value) -> str:
    return json.dumps(_canonical(value), sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value) -> str:
    return sha256(canonical_json(value).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Launch(Observation):
    asset: str
    deployer: str
    supply: Decimal
    venue: str = "pump.fun"
    chain: str = "solana"
    earlier_success: bool = False
    metadata_quality: Decimal = ZERO
    socials_present: bool = False
    bundle: str = ""

    @property
    def instrument(self) -> Instrument:
        return Instrument(self.chain, self.venue, self.asset)


@dataclass(frozen=True)
class LaunchHistory(Observation):
    deployer: str


@dataclass(frozen=True)
class FundingLink(Observation):
    sender: str
    recipient: str


@dataclass(frozen=True)
class Buy(Observation):
    buyer: str
    quantity: Decimal
    bundle: str = ""
    sniper: bool = False
    own_fill: bool = False


@dataclass(frozen=True)
class Sell(Observation):
    seller: str
    quantity: Decimal


@dataclass(frozen=True)
class Transfer(Observation):
    sender: str
    recipient: str
    quantity: Decimal


@dataclass(frozen=True)
class Holders(Observation):
    balances: tuple[tuple[str, Decimal], ...]
    excluded: tuple[str, ...] = ()

    def ranked(self) -> tuple[tuple[str, Decimal], ...]:
        accounts = {}
        excluded = set(self.excluded)
        for wallet, balance in self.balances:
            number(balance)
            if not wallet or wallet in accounts:
                raise ValueError("missing or duplicate holder identity")
            accounts[wallet] = balance
        return tuple(sorted(
            ((wallet, balance) for wallet, balance in accounts.items() if balance and wallet not in excluded),
            key=lambda item: (-item[1], item[0]),
        ))


@dataclass(frozen=True)
class Liquidity(Observation):
    fdv: Decimal
    real_liquidity: Decimal


@dataclass(frozen=True)
class Authority(Observation):
    mint_live: bool
    freeze_live: bool
    lp_locked: bool

    def __post_init__(self):
        super().__post_init__()
        if any(type(value) is not bool for value in (self.mint_live, self.freeze_live, self.lp_locked)):
            raise ValueError("authority flags must be observed booleans")


@dataclass(frozen=True)
class Social(Observation):
    kind: str  # matching_viral or influencer, independently verified by the producer


ShieldEvent = LaunchHistory | FundingLink | Buy | Sell | Transfer | Holders | Liquidity | Authority | Social


@dataclass(frozen=True)
class ShieldSnapshot:
    launch: Launch
    decision: Stamp
    events: tuple[ShieldEvent, ...] = ()
    factory_seeds: tuple[str, ...] = ()
    complete: bool = False
    # A new snapshot may retain old identity evidence. The seed set is as-of the decision.
    seed_evidence: Observation | None = None


def _event_key(event: Observation):
    return event.at, event.ref


def snapshot_at(
    launch: Launch, decision: Stamp, tape: tuple[ShieldEvent, ...], *,
    factory_seeds: tuple[str, ...] = (), complete: bool = False,
    seed_evidence: Observation | None = None,
) -> ShieldSnapshot:
    """Cut an untrusted full tape before giving it to a strict signal function."""
    events = tuple(event for event in tape if event.available.available_by(decision))
    return ShieldSnapshot(launch, decision, events, factory_seeds, complete, seed_evidence)


@dataclass(frozen=True)
class ShieldReport:
    decision: Stamp
    flags: tuple[str, ...]
    evidence: dict[str, tuple[str, ...]]
    metrics: dict[str, Decimal]
    snapshot_sha256: str
    score: int
    allowed: bool
    exit_required: bool


def _py_gate_mask(mint_ok: bool, freeze_ok: bool, lp_ok: bool, top10: int, dev: int, bundler: int) -> int:
    """The kernel's rule for the six checks used here, in plain integers (its exact Python twin: core_bridge._meme_shield_py)."""
    return ((0 if mint_ok else _FAIL_MINT) | (0 if freeze_ok else _FAIL_FREEZE) | (0 if lp_ok else _FAIL_LP)
            | (_FAIL_TOP10 if top10 > _SLOTS["top10"][1] else 0) | (_FAIL_DEV if dev > _SLOTS["dev"][1] else 0)
            | (_FAIL_BUNDLER if bundler > _SLOTS["bundler"][1] else 0))


def _core_bridge():
    """apex.core_bridge, imported only when apex_core is installed (the bridge pulls in numpy and pandas), else None."""
    module = sys.modules.get("apex.core_bridge")
    if module is not None:
        return module
    if _bridge_cache[0] is None:
        try:
            if find_spec("apex_core") is None:
                _bridge_cache[0] = False
            else:
                from apex import core_bridge
                _bridge_cache[0] = core_bridge
        except Exception:                            # a broken wheel or a half-built core never blocks the Python twin
            _bridge_cache[0] = False
    return _bridge_cache[0] or None


def _canary_vectors():
    for mint_ok in (True, False):
        for freeze_ok in (True, False):
            for lp_ok in (True, False):
                for top10 in (0, 2_999, 3_000, 3_001, _BPS):
                    for dev in (0, 2_000, 2_001):
                        for bundler in (0, 1_000, 1_001):
                            yield mint_ok, freeze_ok, lp_ok, top10, dev, bundler


def _kernel_agrees(fn) -> bool:
    """One parity pass of the compiled kernel against the twin over every boundary of the six checks; cached per kernel."""
    cached = _canary_cache.get(id(fn))
    if cached is not None and cached[0] is fn:                # the entry holds the function, so its id cannot be reused while cached
        return cached[1]
    try:
        agreed = True
        for vector in _canary_vectors():
            expected = _py_gate_mask(*vector)
            if tuple(fn(*vector, _NEUTRAL_LIQUIDITY_CENTS, 0, False, False)) != (expected == 0, expected):
                agreed = False
                break
    except Exception:
        agreed = False
    _canary_cache[id(fn)] = (fn, agreed)
    return agreed


def _resolve_route() -> tuple:
    """(the compiled kernel or None, status). The route, the build's contract check and the switch are apex.core_bridge's own."""
    if os.environ.get(RUST_SWITCH, "1") == "0":
        return None, {"engine": "python", "rust_kernel_used": False, "rust_kernel_name": "", "reason": f"switched off ({RUST_SWITCH}=0)"}
    bridge = _core_bridge()
    if bridge is None:
        return None, {"engine": "python", "rust_kernel_used": False, "rust_kernel_name": "", "reason": "apex_core is not importable"}
    try:
        fn, why = bridge._speed_route("meme_shield")
        if fn is not None and not _kernel_agrees(fn):
            fn, why = None, "python: the compiled kernel disagreed with its twin on the parity canary"
    except Exception as exc:
        fn, why = None, f"python: the kernel route is unreadable ({type(exc).__name__})"
    used = fn is not None
    return fn, {"engine": "rust" if used else "python", "rust_kernel_used": used, "rust_kernel_name": RUST_KERNEL if used else "",
                "reason": "rust" if used else why}


def gate_engine_status() -> dict:
    """Which engine decides the instant gate right now, and why not the Rust where it is not. Reports facts, decides nothing."""
    return _resolve_route()[1]


class _GateEngine:
    """One evaluation's use of the kernel: resolves the engine once, counts its calls, and ORs together every mask it saw. Without a
    kernel it makes no calls at all and the original comparisons decide."""
    __slots__ = ("fn", "status", "calls", "rust_calls", "seen")

    def __init__(self):
        self.fn, self.status = _resolve_route()       # no kernel (not built, switched off, stale contract, failed canary): the local twin decides
        self.calls = self.rust_calls = self.seen = 0

    def mask(self, mint_ok: bool = True, freeze_ok: bool = True, lp_ok: bool = True, top10: int = 0, dev: int = 0, bundler: int = 0) -> int:
        """The kernel's fail bits for these six checks. The inputs here are bools and ints in range by construction, so the compiled
        function is called directly (apex.core_bridge.fast_meme_shield_eval re-validates them, which costs ten times the kernel)."""
        self.calls += 1
        mask = None
        if self.fn is not None:
            try:
                passed, raw = self.fn(mint_ok, freeze_ok, lp_ok, top10, dev, bundler, _NEUTRAL_LIQUIDITY_CENTS, 0, False, False)
            except Exception:                          # a kernel that raises is not trusted: the twin answers this call
                raw = None
            if raw is not None:
                if raw & _FAIL_INVALID or bool(passed) != (raw == 0):
                    raise ValueError("meme shield kernel refused its inputs")  # fail closed: never read a bit off a refused call
                mask = raw
                self.rust_calls += 1
        if mask is None:
            mask = _py_gate_mask(mint_ok, freeze_ok, lp_ok, top10, dev, bundler)
        self.seen |= mask
        return mask

    def authorities_unsafe(self, auth: Authority) -> bool:
        if self.fn is None:                          # the Python route is the original comparison, unchanged
            return auth.mint_live or auth.freeze_live or not auth.lp_locked
        return bool(self.mask(not auth.mint_live, not auth.freeze_live, auth.lp_locked) & (_FAIL_MINT | _FAIL_FREEZE | _FAIL_LP))

    def over(self, slot: str, quantity: Decimal, supply: Decimal, cap: Decimal) -> bool:
        """quantity > supply * cap, decided by the kernel when the cap is the slot's own and both sides are exact integers' worth."""
        if self.fn is None:                          # the Python route is the original comparison, unchanged
            return quantity > supply * cap
        bit, cap_bps = _SLOTS[slot]
        bps = _share_bps(quantity, supply)
        if bps is None or cap != D(cap_bps) / _BPS:
            return quantity > supply * cap
        return bool(self.mask(**{slot: bps}) & bit)


def _share_bps(quantity: Decimal, supply: Decimal) -> int | None:
    """ceil(quantity / supply in basis points), at most 10,000, from exact integer ratios; None when a magnitude is out of range."""
    if not (-_EXACT_DIGITS <= quantity.adjusted() <= _EXACT_DIGITS and -_EXACT_DIGITS <= supply.adjusted() <= _EXACT_DIGITS) or supply <= ZERO:
        return None
    (qn, qd), (sn, sd) = quantity.as_integer_ratio(), supply.as_integer_ratio()
    return min(-(-(qn * sd * _BPS) // (qd * sn)), _BPS)


def _graph(links: list[FundingLink], *, incoming: bool = False):
    edges = defaultdict(list)
    for link in links:
        if not link.sender or not link.recipient or link.sender == link.recipient:
            raise ValueError("invalid funding edge")
        edges[link.recipient].append((link.sender, link.ref))
        if not incoming:
            edges[link.sender].append((link.recipient, link.ref))
    return edges


def _neighborhood(wallets, graph):
    reached = set(wallets)
    frontier = reached.copy()
    refs = set()
    for _ in range(3):
        next_frontier = set()
        for wallet in frontier:
            for peer, ref in graph.get(wallet, ()):
                refs.add(ref)
                next_frontier.add(peer)
        frontier = next_frontier - reached
        reached.update(frontier)
        if not frontier:
            break
    return reached, refs


def _evaluate(view: ShieldSnapshot, *, continuous: bool, engine: _GateEngine | None = None) -> ShieldReport:
    engine = engine or _GateEngine()
    launch = view.launch
    require_causal(view.decision, launch, *view.events)
    if view.seed_evidence is not None:
        require_causal(view.decision, view.seed_evidence)
    supply = number(launch.supply, positive=True)
    buckets = defaultdict(list)
    references = {launch.ref}
    for event in view.events:
        if event.ref in references:
            raise ValueError(f"duplicate observation: {event.ref}")
        references.add(event.ref)
        if isinstance(event, (Buy, Sell, Transfer)):
            number(event.quantity, positive=True)
            if not launch.at.available_by(event.at) or event.quantity > supply:
                raise ValueError("invalid token event time or quantity")
        buckets[type(event)].append(event)
    for series in (Liquidity, Authority, Holders):
        buckets[series].sort(key=_event_key)
        if buckets[series] and not launch.at.available_by(buckets[series][-1].at):
            raise ValueError("market observation predates launch")

    flags = {}
    metrics = {}

    def flag(name, refs):
        flags[name] = tuple(sorted(set(refs)))

    def share(name, quantity, threshold, refs, slot=None):
        metrics[name] = quantity / supply
        if (engine.over(slot, quantity, supply, threshold) if slot else quantity > supply * threshold):
            flag(name, refs)

    links = buckets[FundingLink]
    graph = _graph(links)
    neighbors, network_refs = _neighborhood((launch.deployer,), graph)
    ancestors, parent_refs = _neighborhood((launch.deployer,), _graph(links, incoming=True))
    window_start = view.decision.ms - 30 * _MS_DAY
    counts = defaultdict(list)
    for prior in buckets[LaunchHistory]:
        if window_start <= prior.at.ms and prior.at < launch.at and prior.deployer in ancestors:
            counts[prior.deployer].append(prior.ref)
    factory_creates = max(map(len, counts.values()), default=0)
    metrics["deployer_history"] = D(factory_creates)
    if factory_creates >= 20:
        flag("deployer_history", parent_refs | {
            ref for refs in counts.values() if len(refs) >= 20 for ref in refs
        })
    factory_neighbors = neighbors.intersection(view.factory_seeds)
    if factory_neighbors:
        seed_refs = (view.seed_evidence.ref,) if view.seed_evidence is not None else ()
        flag("network_membership", (*factory_neighbors, *network_refs, *seed_refs))

    buys = buckets[Buy]
    same_slot = [buy for buy in buys if not buy.own_fill and buy.at.slot == launch.at.slot]
    bundle = [
        buy for buy in buys if not buy.own_fill and buy.bundle and (
            buy.at.slot == launch.at.slot or buy.bundle == launch.bundle
        )
    ]
    bundle_size = sum((buy.quantity for buy in bundle), ZERO)
    metrics["same_block_bundle"] = bundle_size / supply
    peer_buys = [buy for buy in same_slot if buy.buyer != launch.deployer]
    if peer_buys or engine.over("bundler", bundle_size, supply, D(".10")):
        flag("same_block_bundle", (buy.ref for buy in (*bundle, *peer_buys)))

    snipers = defaultdict(lambda: ZERO)
    sniper_refs = []
    for event in sorted((*buys, *buckets[Sell]), key=_event_key):
        if isinstance(event, Sell):
            if event.seller in snipers:
                snipers[event.seller] = max(ZERO, snipers[event.seller] - event.quantity)
            continue
        buy = event
        if buy.sniper and buy.at.slot <= launch.at.slot + 2:
            snipers[buy.buyer] += buy.quantity
            sniper_refs.append(buy.ref)
    share("sniper_share", sum((max(ZERO, qty) for qty in snipers.values()), ZERO), D(".10"), sniper_refs)

    self_buys = [buy for buy in buys if buy.buyer in neighbors and buy.at.ms - launch.at.ms <= 1_000]
    share("deployer_self_buy", sum((buy.quantity for buy in self_buys), ZERO), D(".20"),
          (buy.ref for buy in self_buys), "dev")

    if buckets[Liquidity]:
        liquidity = buckets[Liquidity][-1]
        fdv, real = number(liquidity.fdv), number(liquidity.real_liquidity)
        if real:
            metrics["fdv_to_real_liq"] = fdv / real
        if not real or fdv > real * 15:
            flag("fdv_to_real_liq", (liquidity.ref,))
    if buckets[Authority]:
        auth = buckets[Authority][-1]
        if engine.authorities_unsafe(auth):
            flag("authorities", (auth.ref,))

    social = [
        item.ref for item in buckets[Social] if (
            item.kind == "matching_viral" and 0 <= launch.at.ms - item.at.ms <= 60_000
        ) or (
            item.kind == "influencer" and 0 <= item.at.ms - launch.at.ms <= 10_000
        )
    ]
    if social:
        flag("social_timing", social)

    if continuous:
        handoffs = defaultdict(list)
        for transfer in buckets[Transfer]:
            if (transfer.sender == launch.deployer and transfer.recipient != launch.deployer
                    and transfer.at.ms - launch.at.ms <= 120_000):
                handoffs[transfer.recipient].append(transfer)
        risk_transfers = [
            event.ref for transfers in handoffs.values()
            if sum((event.quantity for event in transfers), ZERO) > supply * D(".25")
            for event in transfers
        ]
        if risk_transfers:
            flag("supply_handoff", risk_transfers)
        if buckets[Holders]:
            frame = buckets[Holders][-1]
            holders = dict(frame.ranked())
            if sum(holders.values(), ZERO) > supply:
                raise ValueError("holder balances exceed supply")
            share("concentration", sum(list(holders.values())[:10], ZERO), D(".30"), (frame.ref,), "top10")
            # Only identified funding links contribute to a cluster, even if a single whale is large.
            largest = ZERO
            cluster_refs = ()
            for wallet in sorted(holders.keys() & graph.keys()):
                cluster, refs = _neighborhood((wallet,), graph)
                members = cluster & holders.keys()
                if len(members) > 1:
                    size = sum((holders[member] for member in members), ZERO)
                    if size > largest:
                        largest, cluster_refs = size, (frame.ref, *refs)
            share("cluster_share", largest, D(".30"), cluster_refs, "top10")
        dumps = [
            sell.ref for sell in buckets[Sell]
            if sell.seller == launch.deployer and sell.at.ms - launch.at.ms <= 60_000
        ]
        if dumps:
            flag("dump_clock", dumps)

    risks = flags.keys() - {"social_timing"}
    complete = view.complete and bool(buckets[Authority])
    normalized = (
        launch, view.decision, tuple(sorted(view.events, key=_event_key)),
        tuple(sorted(set(view.factory_seeds))), view.complete, view.seed_evidence,
    )
    return ShieldReport(view.decision, tuple(sorted(flags)), flags, metrics, digest(normalized),
                        12 - len(risks), complete and not risks, bool(risks))


def evaluate_fast_gate(view: ShieldSnapshot) -> ShieldReport:
    """Entry checks over cached memory. Holder clustering is post-entry work."""
    return _evaluate(view, continuous=False)


def evaluate_exit_triggers(view: ShieldSnapshot) -> ShieldReport:
    """Evaluate all observable red flags, including slow post-entry checks."""
    return _evaluate(view, continuous=True)


TOKEN_SCORE_SCHEMA = "apex.meme_shield.token_score.v1"


@dataclass(frozen=True)
class TokenScore:
    """A ShieldReport plus honest telemetry about which engine answered the kernel-backed checks. ShieldReport itself is unchanged, so
    recorded rows, digests and equality between engines are unaffected; this wrapper is never recorded."""
    report: ShieldReport
    rust_kernel_used: bool            # True only when the compiled kernel (after its parity canary) answered the kernel-backed checks
    rust_kernel_name: str             # the compiled kernel's name when used, else ""
    engine: str                       # "rust" or "python"
    engine_reason: str                # "rust", or why the Python twin decided
    kernel_calls: int                 # how many kernel decisions this evaluation made
    gate_mask: int                    # every kernel fail bit seen, ORed (informational; the report's flags are the decision)
    rust_kernel_calls: int = 0        # how many of those the compiled kernel answered (any other fell to the Python twin)
    schema: str = TOKEN_SCORE_SCHEMA
    paper_shadow_only: bool = PAPER_SHADOW_ONLY
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    @property
    def snapshot_sha256(self) -> str:
        return self.report.snapshot_sha256

    @property
    def allowed(self) -> bool:
        return self.report.allowed

    def to_dict(self) -> dict:
        return {"schema": self.schema, "snapshot_sha256": self.snapshot_sha256, "score": self.report.score, "allowed": self.report.allowed,
                "exit_required": self.report.exit_required, "flags": list(self.report.flags),
                "metrics": {key: str(value) for key, value in sorted(self.report.metrics.items())},
                "rust_kernel_used": self.rust_kernel_used, "rust_kernel_name": self.rust_kernel_name, "engine": self.engine,
                "engine_reason": self.engine_reason, "kernel_calls": self.kernel_calls, "rust_kernel_calls": self.rust_kernel_calls,
                "gate_mask": self.gate_mask,
                "paper_shadow_only": self.paper_shadow_only, "live_order_capable": self.live_order_capable}


def score_token_fast(view: ShieldSnapshot, *, continuous: bool = False) -> TokenScore:
    """The instant gate (continuous=False: entry checks over cached memory) or the full post-entry score (continuous=True: concentration
    and cluster share too), with telemetry on whether the compiled Rust speed-stack kernel decided. The report is exactly what
    evaluate_fast_gate / evaluate_exit_triggers return for the same snapshot, whichever engine answers."""
    engine = _GateEngine()
    report = _evaluate(view, continuous=continuous, engine=engine)
    status = engine.status
    used = engine.rust_calls > 0                                   # a kernel that answered nothing did not decide anything
    if used:
        reason = "rust" if engine.rust_calls == engine.calls else "rust (some calls fell to the Python twin)"
    else:
        reason = status["reason"] if not status["rust_kernel_used"] else "python: no kernel-backed check ran or the kernel raised"
    return TokenScore(report, used, RUST_KERNEL if used else "", "rust" if used else "python", reason, engine.calls, engine.seen,
                      engine.rust_calls)


def factory_identities(view: ShieldSnapshot) -> frozenset[str]:
    require_causal(view.decision, view.launch, *view.events)
    if view.seed_evidence is not None:
        require_causal(view.decision, view.seed_evidence)
    graph = _graph([event for event in view.events if isinstance(event, FundingLink)])
    identities, _ = _neighborhood((view.launch.deployer, *view.factory_seeds), graph)
    return frozenset(identities)


def _launch_bundle_buys(view: ShieldSnapshot) -> tuple[Buy, ...]:
    launch = view.launch
    return tuple(
        event for event in view.events if isinstance(event, Buy) and not event.own_fill
        and event.bundle and (event.at.slot == launch.at.slot or event.bundle == launch.bundle)
    )


def copy_excluded_wallets(view: ShieldSnapshot) -> frozenset[str]:
    """Wallets with known factory affiliation or an observed launch bundle."""
    require_causal(view.decision, view.launch, *view.events)
    if view.seed_evidence is not None:
        require_causal(view.decision, view.seed_evidence)
    graph = _graph([event for event in view.events if isinstance(event, FundingLink)])
    identities, _ = _neighborhood(view.factory_seeds, graph)
    return frozenset(identities | {event.buyer for event in _launch_bundle_buys(view)})


@dataclass(frozen=True)
class WashTrade(Observation):
    buyer: str
    seller: str
    notional_sol: Decimal


@dataclass(frozen=True)
class WashWindow(Observation):
    start_ms: int
    holder_count: int
    trades: tuple[WashTrade, ...] = ()
    transfers: tuple[Transfer, ...] = ()


@dataclass(frozen=True)
class WashStatus(Observation):
    ceased: bool = False
    busted_market_maker: bool = False


@dataclass(frozen=True)
class WashReport:
    decision: Stamp
    flags: tuple[str, ...]
    volume_per_trader: Decimal
    blacklist: bool
    short_signal: bool
    snapshot_sha256: str


def score_wash_volume(
    decision: Stamp, previous: WashWindow, current: WashWindow,
    funding: tuple[FundingLink, ...] = (), status: WashStatus | None = None,
    *, perp_listed: bool = False,
) -> WashReport:
    windows = (previous, current)
    require_causal(decision, *windows, *funding, *((status,) if status else ()))
    if previous.at.ms != current.start_ms:
        raise ValueError("wash windows must be adjacent")
    for window in windows:
        if not 0 <= window.start_ms < window.at.ms or window.holder_count < 0:
            raise ValueError("invalid wash window")
        tape = (*window.trades, *window.transfers)
        require_causal(window.available, *tape)
        if len({event.ref for event in tape}) != len(tape) or any(
            not window.start_ms < event.at.ms <= window.at.ms for event in tape
        ):
            raise ValueError("duplicate or out-of-window wash event")
    volume = sum((number(trade.notional_sol, positive=True) for trade in current.trades), ZERO)
    prior_volume = sum((number(trade.notional_sol, positive=True) for trade in previous.trades), ZERO)
    traders = {wallet for trade in current.trades for wallet in (trade.buyer, trade.seller)}
    buyers = {trade.buyer for trade in current.trades}
    per_trader = volume / len(traders) if traders else ZERO
    pairs = {
        (move.sender, move.recipient) for move in current.transfers
        if move.sender != move.recipient and number(move.quantity, positive=True)
    }
    funders = defaultdict(set)
    for link in funding:
        if link.recipient in buyers:
            funders[link.sender].add(link.recipient)
    round_sizes = Counter(
        trade.notional_sol for trade in current.trades
        if trade.notional_sol == trade.notional_sol.to_integral_value()
    )
    observations = {
        "volume_per_trader": per_trader >= 10,
        "circular_flows": any((b, a) in pairs for a, b in pairs),
        "shared_funder": any(len(peers) >= 2 and 2 * len(peers) >= len(buyers) for peers in funders.values()),
        "flat_holders_rising_volume": volume > prior_volume and current.holder_count <= previous.holder_count,
        "round_size_repeat": max(round_sizes.values(), default=0) >= 3,
    }
    flags = tuple(name for name, flagged in observations.items() if flagged)
    enforcement = bool(status and status.busted_market_maker)
    blacklist = len(flags) >= 3 or enforcement
    if enforcement:
        flags += ("busted_market_maker",)
    signature = digest((decision, windows, tuple(sorted(funding, key=_event_key)), status, perp_listed))
    return WashReport(decision, flags, per_trader, blacklist,
                      blacklist and perp_listed and bool(status and (status.ceased or enforcement)),
                      signature)


@dataclass(frozen=True)
class BundlerProjection(Observation):
    estimated_exit_ms: int


@dataclass(frozen=True)
class BundlerReport:
    decision: Stamp
    remaining_share: Decimal
    wallets: tuple[str, ...]
    short_signal: bool
    cover_signal: bool
    estimated_exit_ms: int | None
    snapshot_sha256: str


def track_bundler_overhang(
    view: ShieldSnapshot, projection: BundlerProjection | None = None, *, perp_listed: bool = False,
) -> BundlerReport:
    shield = evaluate_fast_gate(view)
    if projection is not None:
        require_causal(view.decision, projection)
        if projection.estimated_exit_ms < projection.at.ms:
            raise ValueError("projection predates its publication")
    frames = [event for event in view.events if isinstance(event, Holders)]
    if not frames:
        raise ValueError("missing bundler holder observation")
    launch = view.launch
    frame = max(frames, key=_event_key)
    bundle = {buy.buyer for buy in _launch_bundle_buys(view) if buy.at.available_by(frame.at)}
    balances = dict(frame.ranked())
    if sum(balances.values(), ZERO) > launch.supply:
        raise ValueError("holder balances exceed supply")
    remaining = sum((balances.get(wallet, ZERO) for wallet in bundle), ZERO) / launch.supply
    until_exit = projection.estimated_exit_ms - view.decision.ms if projection else None
    return BundlerReport(
        view.decision, remaining, tuple(sorted(bundle)),
        perp_listed and remaining > D(".10") and until_exit is not None and 0 < until_exit <= 60_000,
        remaining <= D(".10") or (until_exit is not None and until_exit <= 0),
        projection.estimated_exit_ms if projection else None,
        digest((shield.snapshot_sha256, projection, perp_listed)),
    )


# ---------------------------------------------------------------------------
# Wave 49-W2B additive extensions: <50 ms timed gatekeeper, exact Decimal
# Solana/bonding-curve cost model, and $KIMCHI / V2 Factory / $LIBRA calibration
# ---------------------------------------------------------------------------
FAST_GATE_BUDGET_MS: Decimal = D("50")
DEFAULT_PUMPFUN_FEE_BP: Decimal = D("100")  # 1.00% pump.fun bonding-curve trading fee
POST_ENTRY_EXIT_THRESHOLDS: dict[str, Decimal] = {
    "cluster_share": D("0.30"),
    "concentration_top10": D("0.30"),
    "supply_handoff": D("0.25"),
    "fdv_to_real_liq": D("15"),
    "dump_clock_ms": D("60000"),
}


@dataclass(frozen=True)
class FastGateDecision:
    """Instant <50 ms gatekeeper output combining TokenScore with metadata/dev-buy filters."""

    token_score: TokenScore
    instant_allowed: bool
    instant_reject_reasons: tuple[str, ...]
    elapsed_ms: Decimal
    within_50ms_budget: bool
    paper_shadow_only: bool = PAPER_SHADOW_ONLY
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    @property
    def report(self) -> ShieldReport:
        return self.token_score.report

    @property
    def snapshot_sha256(self) -> str:
        return self.token_score.snapshot_sha256

    def to_dict(self) -> dict:
        return {
            **self.token_score.to_dict(),
            "instant_allowed": self.instant_allowed,
            "instant_reject_reasons": list(self.instant_reject_reasons),
            "elapsed_ms": str(self.elapsed_ms),
            "within_50ms_budget": self.within_50ms_budget,
        }


def evaluate_fast_gate_timed(
    view: ShieldSnapshot,
    *,
    min_metadata_quality: Decimal = D("0.70"),
    max_dev_buy_share: Decimal = D("0.08"),
    require_socials: bool = True,
) -> FastGateDecision:
    """Run the instant entry gate (<50 ms budget) over deployer history, funding parent,
    dev buy size, authorities, and metadata quality. Timing is informational only and
    never enters ``snapshot_sha256``."""
    from time import perf_counter_ns

    number(min_metadata_quality)
    number(max_dev_buy_share)
    if type(require_socials) is not bool:
        raise ValueError("require_socials must be a strict bool")

    # Warm the one-time engine route / parity canary outside the per-launch decision timer
    # so cold-process imports (e.g. apex.core_bridge -> numpy/pandas) do not skew hot-path SLA.
    _resolve_route()
    t0_ns = perf_counter_ns()
    ts = score_token_fast(view, continuous=False)
    reasons: list[str] = []
    if not ts.report.allowed:
        if not view.complete:
            reasons.append("INCOMPLETE_SNAPSHOT")
        if not any(isinstance(ev, Authority) for ev in view.events):
            reasons.append("MISSING_AUTHORITY_STATE")
        for flag_name in ts.report.flags:
            if flag_name != "social_timing":
                reasons.append(f"SHIELD_FLAG:{flag_name}")
    dev_share = ts.report.metrics.get("deployer_self_buy", ZERO)
    if dev_share > max_dev_buy_share:
        reasons.append("DEV_BUY_ABOVE_INSTANT_CAP")
    if number(view.launch.metadata_quality) < min_metadata_quality:
        reasons.append("METADATA_QUALITY_BELOW_MIN")
    if require_socials and not view.launch.socials_present:
        reasons.append("MISSING_SOCIALS")
    elapsed_ms = D(perf_counter_ns() - t0_ns) / D("1000000")
    return FastGateDecision(
        token_score=ts,
        instant_allowed=not reasons,
        instant_reject_reasons=tuple(reasons),
        elapsed_ms=elapsed_ms,
        within_50ms_budget=elapsed_ms < FAST_GATE_BUDGET_MS,
    )


@dataclass(frozen=True)
class SolanaMemeCostBreakdown:
    """Exact Decimal Solana/bonding-curve execution cost model (priority fee, Jito tip,
    constant-product curve price impact, and launchpad fee)."""

    side: str
    order_sol: Decimal
    launchpad_fee_sol: Decimal
    priority_fee_sol: Decimal
    jito_tip_sol: Decimal
    curve_impact_sol: Decimal
    curve_impact_bp: Decimal
    launchpad_fee_bp: Decimal
    total_cost_sol: Decimal
    total_cost_bp: Decimal
    tokens_received_or_sold: Decimal
    spot_price_sol_per_token: Decimal
    effective_price_sol_per_token: Decimal
    cost_sha256: str


def compute_solana_meme_cost(
    *,
    side: str,
    order_sol: Decimal,
    virtual_sol_reserves: Decimal,
    virtual_token_reserves: Decimal,
    priority_fee_sol: Decimal = D("0.0005"),
    jito_tip_sol: Decimal = D("0.005"),
    launchpad_fee_bp: Decimal = DEFAULT_PUMPFUN_FEE_BP,
) -> SolanaMemeCostBreakdown:
    """Exact Decimal constant-product bonding-curve + Solana fee/tip cost model."""
    side_norm = str(side).strip().lower()
    if side_norm not in ("buy", "sell"):
        raise ValueError("side must be 'buy' or 'sell'")
    notional = number(order_sol, positive=True)
    v_sol = number(virtual_sol_reserves, positive=True)
    v_tok = number(virtual_token_reserves, positive=True)
    prio = number(priority_fee_sol)
    tip = number(jito_tip_sol)
    fee_bp = number(launchpad_fee_bp)
    if fee_bp >= D("10000"):
        raise ValueError("launchpad_fee_bp must be < 10000")

    fee_frac = fee_bp / D("10000")
    spot_px = v_sol / v_tok
    lp_fee_sol = notional * fee_frac

    if side_norm == "buy":
        sol_into_curve = notional - lp_fee_sol
        if sol_into_curve <= ZERO:
            raise ValueError("order_sol exhausted by launchpad fee")
        # Constant product k = v_sol * v_tok => tokens_out = v_tok * sol_in / (v_sol + sol_in)
        tokens_qty = (v_tok * sol_into_curve) / (v_sol + sol_into_curve)
        ideal_tokens = sol_into_curve / spot_px
        impact_sol = max(ZERO, (ideal_tokens - tokens_qty) * spot_px)
        effective_px = (notional + prio + tip) / tokens_qty
    else:
        # Selling `tokens_qty` worth `notional` at current spot price into the curve
        tokens_qty = notional / spot_px
        gross_sol_out = (v_sol * tokens_qty) / (v_tok + tokens_qty)
        impact_sol = max(ZERO, notional - gross_sol_out)
        lp_fee_sol = gross_sol_out * fee_frac
        net_sol_out = gross_sol_out - lp_fee_sol - prio - tip
        effective_px = max(ZERO, net_sol_out) / tokens_qty

    impact_bp = (impact_sol / notional) * D("10000")
    total_cost_sol = lp_fee_sol + prio + tip + impact_sol
    total_cost_bp = (total_cost_sol / notional) * D("10000")
    payload = {
        "side": side_norm,
        "order_sol": notional,
        "launchpad_fee_sol": lp_fee_sol,
        "priority_fee_sol": prio,
        "jito_tip_sol": tip,
        "curve_impact_sol": impact_sol,
        "curve_impact_bp": impact_bp,
        "launchpad_fee_bp": fee_bp,
        "total_cost_sol": total_cost_sol,
        "total_cost_bp": total_cost_bp,
        "tokens_received_or_sold": tokens_qty,
        "spot_price_sol_per_token": spot_px,
        "effective_price_sol_per_token": effective_px,
    }
    return SolanaMemeCostBreakdown(**payload, cost_sha256=digest(payload))


def build_kimchi_fixture(*, base_ms: int = 1_792_537_215_000, base_slot: int = 300_000_000) -> ShieldSnapshot:
    """Canonical V4 $KIMCHI fixture (79% same-sec self-buy, 75% 57s handoff, $21.5M vs $1.3M liq)."""
    t0 = Stamp(base_slot, base_ms, 0)
    launch = Launch(t0, "kimchi_create", "KIMCHI", "v4_kimchi_deployer_3h", D("1000000000"),
                    venue="pump.fun", chain="solana", metadata_quality=D("0.50"), socials_present=True)
    events = (
        Authority(Stamp(base_slot, base_ms, 1), "kimchi_auth", False, False, True),
        Buy(Stamp(base_slot, base_ms + 200, 2), "kimchi_self_buy", "v4_kimchi_deployer_3h", D("790000000")),
        Social(Stamp(base_slot + 15, base_ms + 6_000, 0), "kimchi_influencer_post", "influencer"),
        Transfer(Stamp(base_slot + 142, base_ms + 57_000, 0), "kimchi_handoff_75pct",
                 "v4_kimchi_deployer_3h", "v4_kimchi_recipient_75pct", D("750000000")),
        Liquidity(Stamp(base_slot + 142, base_ms + 57_000, 1), "kimchi_pool_liq", D("21500000"), D("1300000")),
        Holders(Stamp(base_slot + 142, base_ms + 57_000, 2), "kimchi_holders",
                (("v4_kimchi_recipient_75pct", D("750000000")), ("v4_kimchi_deployer_3h", D("40000000")))),
    )
    decision = Stamp(base_slot + 142, base_ms + 57_000, 2)
    return ShieldSnapshot(launch, decision, events, ("v4_kimchi_deployer_3h",), complete=True)


def build_v2_factory_fixture(
    *, base_ms: int = 1_793_145_600_000, base_slot: int = 301_000_000, include_3s_dump: bool = False
) -> ShieldSnapshot:
    """Canonical V2 43-wallet factory fixture (30 creates/day, 3 same-block bundle buys, 3 s dump)."""
    t0 = Stamp(base_slot, base_ms, 0)
    issuer = "v2_factory_issuer_01"
    launch = Launch(t0, "v2_create", "V2FACTORYCOIN", issuer, D("1000000000"),
                    venue="pump.fun", chain="solana", bundle="v2_bundle_01",
                    metadata_quality=D("0.40"), socials_present=False)
    events: list[ShieldEvent] = [
        Authority(Stamp(base_slot, base_ms, 1), "v2_auth", False, False, True),
        FundingLink(Stamp(base_slot - 100, base_ms - 40_000, 0), "v2_edge_vault_relay", "v2_factory_vault_01", "v2_factory_relay_01"),
        FundingLink(Stamp(base_slot - 50, base_ms - 20_000, 0), "v2_edge_relay_issuer", "v2_factory_relay_01", issuer),
        *(LaunchHistory(Stamp(base_slot - 10_000 + i, base_ms - 86_400_000 + i * 1_000, 0), f"v2_hist_{i}", issuer) for i in range(30)),
        Buy(Stamp(base_slot, base_ms + 100, 2), "v2_bundle_buy_1", "v2_factory_bundler_01", D("60000000"), bundle="v2_bundle_01"),
        Buy(Stamp(base_slot, base_ms + 100, 3), "v2_bundle_buy_2", "v2_factory_bundler_02", D("60000000"), bundle="v2_bundle_01"),
        Buy(Stamp(base_slot, base_ms + 100, 4), "v2_bundle_buy_3", "v2_factory_bundler_03", D("60000000"), bundle="v2_bundle_01"),
        Social(Stamp(base_slot - 20, base_ms - 8_000, 0), "v2_viral_tweet", "matching_viral"),
    ]
    decision = Stamp(base_slot, base_ms + 200, 5)
    if include_3s_dump:
        dump = Sell(Stamp(base_slot + 7, base_ms + 3_000, 0), "v2_dump_3s", issuer, D("150000000"))
        events.append(dump)
        decision = dump.at
    return ShieldSnapshot(launch, decision, tuple(events), ("v2_factory_vault_01",), complete=True)


def build_libra_fixture(*, base_ms: int = 1_793_500_000_000, base_slot: int = 302_000_000) -> ShieldSnapshot:
    """Canonical $LIBRA fixture (same-block insider bundle + >30% linked cluster + sniper share)."""
    t0 = Stamp(base_slot, base_ms, 0)
    launch = Launch(t0, "libra_create", "LIBRA", "libra_deployer", D("1000000000"),
                    venue="pump.fun", chain="solana", bundle="libra_bundle_01",
                    metadata_quality=D("0.80"), socials_present=True)
    events = (
        Authority(Stamp(base_slot, base_ms, 1), "libra_auth", False, False, True),
        FundingLink(Stamp(base_slot - 20, base_ms - 8_000, 0), "libra_f1", "v3_libra_funding_root", "v3_libra_insider_01"),
        FundingLink(Stamp(base_slot - 20, base_ms - 8_000, 1), "libra_f2", "v3_libra_funding_root", "v3_libra_insider_02"),
        Buy(Stamp(base_slot, base_ms + 150, 2), "libra_bundle_buy", "v3_libra_insider_01", D("180000000"), bundle="libra_bundle_01"),
        Buy(Stamp(base_slot + 1, base_ms + 450, 0), "libra_sniper_buy", "banana_gun_router", D("130000000"), sniper=True),
        Holders(Stamp(base_slot + 2, base_ms + 900, 0), "libra_holders",
                (("v3_libra_insider_01", D("180000000")), ("v3_libra_insider_02", D("170000000")))),
    )
    return ShieldSnapshot(launch, Stamp(base_slot + 2, base_ms + 900, 1), events, ("v3_libra_funding_root",), complete=True)


def build_clean_launch_fixture(*, base_ms: int = 1_794_000_000_000, base_slot: int = 303_000_000) -> ShieldSnapshot:
    """Clean control launch passing both <50 ms instant gate and continuous exit checks."""
    t0 = Stamp(base_slot, base_ms, 0)
    launch = Launch(t0, "clean_create", "CLEANMEME", "clean_deployer_01", D("1000000000"),
                    venue="pump.fun", chain="solana", earlier_success=True,
                    metadata_quality=D("0.92"), socials_present=True)
    events = (
        Authority(Stamp(base_slot, base_ms, 1), "clean_auth", False, False, True),
        Buy(Stamp(base_slot, base_ms + 100, 2), "clean_dev_buy", "clean_deployer_01", D("40000000")),
        Liquidity(Stamp(base_slot + 1, base_ms + 450, 0), "clean_liq", D("450000"), D("60000")),
        Holders(Stamp(base_slot + 1, base_ms + 450, 1), "clean_holders",
                (("clean_deployer_01", D("40000000")), ("organic_1", D("25000000")), ("organic_2", D("20000000")))),
    )
    return ShieldSnapshot(launch, Stamp(base_slot + 1, base_ms + 450, 2), events, (), complete=True)


def run_shield_calibration_suite() -> dict:
    """Verify Meme Shield catches $KIMCHI, V2 43-wallet factory (pre-dump + 3s dump),
    and $LIBRA while passing clean launches within the <50 ms instant gate budget."""
    kimchi_view = build_kimchi_fixture()
    v2_pre_view = build_v2_factory_fixture(include_3s_dump=False)
    v2_dump_view = build_v2_factory_fixture(include_3s_dump=True)
    libra_view = build_libra_fixture()
    clean_view = build_clean_launch_fixture()

    kimchi_fast = evaluate_fast_gate_timed(kimchi_view)
    kimchi_exit = evaluate_exit_triggers(kimchi_view)
    v2_fast = evaluate_fast_gate_timed(v2_pre_view)
    v2_dump_exit = evaluate_exit_triggers(v2_dump_view)
    libra_fast = evaluate_fast_gate_timed(libra_view)
    libra_exit = evaluate_exit_triggers(libra_view)
    clean_fast = evaluate_fast_gate_timed(clean_view)
    clean_exit = evaluate_exit_triggers(clean_view)

    checks = {
        "kimchi_caught_before_dump": (
            not kimchi_fast.instant_allowed
            and {"deployer_self_buy", "supply_handoff", "fdv_to_real_liq"} <= set(kimchi_exit.flags)
            and "dump_clock" not in kimchi_exit.flags
            and kimchi_exit.exit_required
        ),
        "v2_factory_caught_before_3s_dump": (
            not v2_fast.instant_allowed
            and {"deployer_history", "network_membership", "same_block_bundle"} <= set(v2_fast.report.flags)
            and "dump_clock" in v2_dump_exit.flags
        ),
        "libra_caught_before_dump": (
            not libra_fast.instant_allowed
            and {"same_block_bundle", "sniper_share", "cluster_share"} <= set(libra_exit.flags)
            and libra_exit.exit_required
        ),
        "clean_control_allowed": clean_fast.instant_allowed and clean_exit.allowed and not clean_exit.exit_required,
        "all_fast_gates_under_50ms": all(
            d.within_50ms_budget for d in (kimchi_fast, v2_fast, libra_fast, clean_fast)
        ),
    }
    return {
        "schema": "apex.meme_shield.calibration.v1",
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "all_passed": all(checks.values()),
        "checks": checks,
        "fixtures": {
            "kimchi": {"flags": list(kimchi_exit.flags), "score": kimchi_exit.score, "snapshot_sha256": kimchi_exit.snapshot_sha256},
            "v2_factory_pre_dump": {"flags": list(v2_fast.report.flags), "score": v2_fast.report.score, "snapshot_sha256": v2_fast.snapshot_sha256},
            "v2_factory_at_dump": {"flags": list(v2_dump_exit.flags), "score": v2_dump_exit.score, "snapshot_sha256": v2_dump_exit.snapshot_sha256},
            "libra": {"flags": list(libra_exit.flags), "score": libra_exit.score, "snapshot_sha256": libra_exit.snapshot_sha256},
            "clean_control": {"flags": list(clean_exit.flags), "score": clean_exit.score, "snapshot_sha256": clean_exit.snapshot_sha256},
        },
    }


CALIBRATION_MIN_MINTS = 1000  # master strategy §2: "on 1,000 recorded mints"


def calibrate_survival_monotonicity(
    recorded_outcomes: tuple[tuple[int, bool], ...] | list[tuple[int, bool]],
    *,
    min_mints: int = CALIBRATION_MIN_MINTS,
) -> dict:
    """Verify Master Strategy §2 calibration: 24h death share falls as Meme Shield score rises.

    Input items are ``(shield_score_0_12, dead_at_24h_bool)``. Groups into three bands
    (low: 0..7, mid: 8..10, high: 11..12) and checks strict non-increasing death rates.
    ``monotonic_death_fall`` is descriptive only; ``verdict`` is the calibration verdict and
    stays ``INSUFFICIENT_SAMPLE`` below ``min_mints`` (never lower than 1,000). Labels come
    from ``apex.meme_desk.shield_outcomes`` (rule ``dead_at_24h.v1``), which also adds the
    permutation control used for the full gate.
    """
    if type(min_mints) is not int or min_mints < CALIBRATION_MIN_MINTS:
        raise ValueError(f"min_mints cannot be below the registered floor of {CALIBRATION_MIN_MINTS}")
    if not recorded_outcomes:
        raise ValueError("recorded_outcomes must be non-empty")
    bands: dict[str, list[bool]] = {"low_0_7": [], "mid_8_10": [], "high_11_12": []}
    for score, dead in recorded_outcomes:
        if type(score) is not int or not 0 <= score <= 12 or type(dead) is not bool:
            raise ValueError("each outcome must be (int score in 0..12, bool dead_at_24h)")
        if score <= 7:
            bands["low_0_7"].append(dead)
        elif score <= 10:
            bands["mid_8_10"].append(dead)
        else:
            bands["high_11_12"].append(dead)
    death_rates: dict[str, str | None] = {}
    ordered_rates: list[Decimal] = []
    for name in ("low_0_7", "mid_8_10", "high_11_12"):
        vals = bands[name]
        if vals:
            rate = D(sum(1 for x in vals if x)) / D(len(vals))
            death_rates[name] = str(rate)
            ordered_rates.append(rate)
        else:
            death_rates[name] = None
    monotonic = all(ordered_rates[i] >= ordered_rates[i + 1] for i in range(len(ordered_rates) - 1)) and (
        len(ordered_rates) >= 2 and ordered_rates[0] > ordered_rates[-1]
    )
    eligible = len(recorded_outcomes) >= min_mints
    return {
        "sample_count": len(recorded_outcomes),
        "band_counts": {k: len(v) for k, v in bands.items()},
        "death_rate_by_band": death_rates,
        "monotonic_death_fall": monotonic,
        "min_mints": min_mints,
        "verdict_eligible": eligible,
        "verdict": ("PASS" if monotonic else "FAIL") if eligible else "INSUFFICIENT_SAMPLE",
    }

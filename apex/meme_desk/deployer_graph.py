"""Cross-chain 3-hop funding-graph cluster & factory-network reputation database.

Pure offline / paper-shadow Lane A engine:
``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``, ``MEME_DESK_LIVE_ARMED = False``.
Zero ``apex.live`` imports, zero network I/O, zero key/signing imports, exact ``Decimal``.

Seeded with the documented adversarial clusters from ``docs/APEX_MASTER_STRATEGY.md`` §2:
  - **V2 43-Wallet Factory Network** (mintyscans / The Smart Ape, 27 Oct 2026:
    1,727 coins in 59 days; 992 predecessor; 6,855+ YTD; 43 linked wallets across
    issuers, relays, bundlers, collectors & vault; 3 s median creator dump;
    $1.06M USDC across 188 inbound transfers and 0 outbound).
  - **V4 ``$KIMCHI`` Signature** (kazscales / The Defiant: 3-hour-old deployer,
    79% supply same-second self-buy for ~86 SOL, 75% hand-off at 57 s,
    $21.5M paper cap vs $1.3M real pool liquidity = 16.54x > 15x).
  - **V3 ``$LIBRA`` Insider Bundle Signature** (same-block insider bundle +
    linked cluster > 30% + sniper routers + 40-minute dump).

Expands dynamically across chains and launchpads (``pump.fun``, ``letsbonk``,
``raydium_launchlab``, ``moonshot``, ``believe_meteora_dbc``, ``zora``,
``clanker``, ``four.meme``) using strictly point-in-time observations
(``available_by(decision)``) with ``prefix_sha256`` causal lookahead verification.
"""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
import hashlib
import hmac
import json
from pathlib import Path
import random
from typing import Any, Iterable, Mapping, Sequence

from apex.meme_desk.sniper_engine import w33_is_drift_reference
from apex.meme_shield import (
    D,
    ZERO,
    FundingLink,
    LaunchHistory,
    Observation,
    Stamp,
    canonical_json,
    digest,
    number,
    require_causal,
)

# ---------------------------------------------------------------------------
# Constitutional safety flags & constants
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
MEME_DESK_LIVE_ARMED: bool = False
SCHEMA: str = "apex.meme_desk.deployer_graph.v1"

_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_ONE = D("1")
_HUNDRED = D("100")
_MS_DAY = 86_400_000
MAX_HOPS_DEFAULT: int = 3
FACTORY_30D_LAUNCH_THRESHOLD: int = 20

SUPPORTED_CHAINS: frozenset[str] = frozenset({"solana", "base", "bsc"})
SUPPORTED_LAUNCHPADS: frozenset[tuple[str, str]] = frozenset({
    ("solana", "pump.fun"),
    ("solana", "letsbonk"),
    ("solana", "raydium_launchlab"),
    ("solana", "moonshot"),
    ("solana", "believe_meteora_dbc"),
    ("base", "zora"),
    ("base", "clanker"),
    ("bsc", "four.meme"),
})
_VENUE_ALIASES: Mapping[str, str] = {
    "pump": "pump.fun",
    "pumpfun": "pump.fun",
    "pump.fun": "pump.fun",
    "bonk.fun": "letsbonk",
    "letsbonk": "letsbonk",
    "letsbonk.fun": "letsbonk",
    "raydium": "raydium_launchlab",
    "raydium_launchlab": "raydium_launchlab",
    "moonshot": "moonshot",
    "believe": "believe_meteora_dbc",
    "meteora_dbc": "believe_meteora_dbc",
    "believe_meteora_dbc": "believe_meteora_dbc",
    "zora": "zora",
    "zora.co": "zora",
    "clanker": "clanker",
    "four.meme": "four.meme",
    "fourmeme": "four.meme",
}


class DeployerGraphError(ValueError):
    """Fail-closed validation or causality error in the deployer reputation graph."""


# ---------------------------------------------------------------------------
# Strict helpers (zero raw floats, Drift hard-blocked)
# ---------------------------------------------------------------------------
def _require_nonempty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DeployerGraphError(f"{name} must be a non-empty string")
    cleaned = value.strip()
    if w33_is_drift_reference(cleaned):
        raise DeployerGraphError(f"DRIFT_PROTOCOL_HARD_BLOCKED: refused Drift reference in {name}")
    return cleaned


def _require_decimal(value: Any, name: str, *, allow_zero: bool = True) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (Decimal, int, str)):
        raise DeployerGraphError(f"{name} must be a finite Decimal/int/str (floats/bools forbidden)")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise DeployerGraphError(f"invalid Decimal for {name}: {value!r}") from exc
    if not dec.is_finite():
        raise DeployerGraphError(f"non-finite Decimal for {name}")
    if dec < ZERO or (not allow_zero and dec == ZERO):
        raise DeployerGraphError(f"invalid magnitude for {name}: {dec}")
    return ZERO if dec == ZERO else dec


def normalize_chain_venue(chain: str, venue: str) -> tuple[str, str]:
    c = _require_nonempty_str(chain, "chain").lower()
    v_raw = _require_nonempty_str(venue, "venue").lower()
    v = _VENUE_ALIASES.get(v_raw, v_raw)
    if (c, v) not in SUPPORTED_LAUNCHPADS:
        raise DeployerGraphError(f"unsupported launchpad pair: ({c!r}, {v!r})")
    return c, v


def _wire_decimal(val: Decimal) -> str:
    with localcontext(_CTX):
        if val == ZERO:
            return "0"
        text = format(val.normalize(), "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return "0" if text in ("", "-0") else text


def _canonical_wire(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise DeployerGraphError("non-finite Decimal in wire output")
        return _wire_decimal(obj)
    if obj is None or type(obj) in (bool, int, str):
        return obj
    if isinstance(obj, float):
        raise DeployerGraphError("raw float forbidden in deployer_graph wire output")
    if isinstance(obj, Mapping):
        return {str(k): _canonical_wire(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_canonical_wire(item) for item in obj]
    raise DeployerGraphError(f"unsupported wire type: {type(obj).__name__}")


def _sha256_obj(obj: Any) -> str:
    raw = json.dumps(_canonical_wire(obj), sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


# ---------------------------------------------------------------------------
# Seeded V2 43-Wallet Factory, V4 $KIMCHI, and V3 $LIBRA Signatures
# ---------------------------------------------------------------------------
SEED_EPOCH_STAMP = Stamp(slot=1, ms=1_793_145_600_000, index=0)  # 2026-10-27T00:00:00Z


@dataclass(frozen=True)
class FactorySeedEntry:
    wallet: str
    cluster_id: str
    role: str  # issuer | relay | bundler | collector | vault | insider | self_buyer
    chain: str
    signature_tag: str
    at: Stamp = SEED_EPOCH_STAMP
    ref: str = ""

    def __post_init__(self) -> None:
        _require_nonempty_str(self.wallet, "wallet")
        _require_nonempty_str(self.cluster_id, "cluster_id")
        _require_nonempty_str(self.role, "role")
        c = _require_nonempty_str(self.chain, "chain").lower()
        if c not in SUPPORTED_CHAINS:
            raise DeployerGraphError(f"unsupported chain: {c!r}")
        if not isinstance(self.at, Stamp):
            raise DeployerGraphError("at must be a Stamp")


def _build_v2_43_wallet_seeds() -> tuple[FactorySeedEntry, ...]:
    """Build the exact 43-wallet V2 factory network topology (vault + collectors + bundlers + relays + issuers)."""
    entries: list[FactorySeedEntry] = [
        FactorySeedEntry("v2_factory_vault_01", "V2_FACTORY_43", "vault", "solana", "V2_43_WALLET_FACTORY", ref="seed:v2:vault:01"),
        FactorySeedEntry("v2_factory_collector_01", "V2_FACTORY_43", "collector", "solana", "V2_43_WALLET_FACTORY", ref="seed:v2:collector:01"),
        FactorySeedEntry("v2_factory_collector_02", "V2_FACTORY_43", "collector", "solana", "V2_43_WALLET_FACTORY", ref="seed:v2:collector:02"),
    ]
    for i in range(1, 4):
        entries.append(
            FactorySeedEntry(f"v2_factory_bundler_{i:02d}", "V2_FACTORY_43", "bundler", "solana", "V2_43_WALLET_FACTORY", ref=f"seed:v2:bundler:{i:02d}")
        )
    for i in range(1, 9):
        entries.append(
            FactorySeedEntry(f"v2_factory_relay_{i:02d}", "V2_FACTORY_43", "relay", "solana", "V2_43_WALLET_FACTORY", ref=f"seed:v2:relay:{i:02d}")
        )
    # Remaining 29 dedicated issuer nodes bring total unique wallets in the cluster to exactly 43
    # (the 3 bundlers also act as dual-role issuers in V2's 32-issuer count: 29 + 3 = 32 issuers, 43 unique wallets).
    for i in range(1, 30):
        entries.append(
            FactorySeedEntry(f"v2_factory_issuer_{i:02d}", "V2_FACTORY_43", "issuer", "solana", "V2_43_WALLET_FACTORY", ref=f"seed:v2:issuer:{i:02d}")
        )
    assert len(entries) == 43
    return tuple(entries)


V2_FACTORY_43_SEEDS: tuple[FactorySeedEntry, ...] = _build_v2_43_wallet_seeds()

V2_FACTORY_SIGNATURE_PROFILE: Mapping[str, Any] = {
    "cluster_id": "V2_FACTORY_43",
    "unique_wallets": 43,
    "issuers_active": 32,
    "relays": 8,
    "bundlers": 3,
    "collectors": 2,
    "vaults": 1,
    "coins_launched_59d": 1727,
    "predecessor_launched": 992,
    "ytd_launched": 6855,
    "same_block_bundle_buys": 3,
    "median_creator_dump_ms": 3_000,
    "collector_usdc": D("1060000"),
    "collector_transfers_in": 188,
    "collector_transfers_out": 0,
}

V4_KIMCHI_SEEDS: tuple[FactorySeedEntry, ...] = (
    FactorySeedEntry("v4_kimchi_deployer_3h", "V4_KIMCHI_PATTERN", "self_buyer", "solana", "V4_KIMCHI_79PCT_SELFBUY", ref="seed:v4:kimchi:deployer"),
    FactorySeedEntry("v4_kimchi_recipient_75pct", "V4_KIMCHI_PATTERN", "insider", "solana", "V4_KIMCHI_75PCT_HANDOFF", ref="seed:v4:kimchi:recipient"),
)

V4_KIMCHI_SIGNATURE_PROFILE: Mapping[str, Any] = {
    "cluster_id": "V4_KIMCHI_PATTERN",
    "deployer_age_hours": D("3"),
    "same_second_self_buy_share": D("0.79"),
    "self_buy_sol": D("86"),
    "handoff_delay_ms": 57_000,
    "handoff_supply_share": D("0.75"),
    "influencer_post_delay_ms": 6_000,
    "ad_post_delay_ms": 77_900,
    "paper_cap_usd": D("21500000"),
    "real_pool_liquidity_usd": D("1300000"),
    "fdv_to_real_liq_ratio": D("21500000") / D("1300000"),
}

V3_LIBRA_SEEDS: tuple[FactorySeedEntry, ...] = (
    FactorySeedEntry("v3_libra_funding_root", "V3_LIBRA_INSIDER", "vault", "solana", "V3_LIBRA_CLUSTER", ref="seed:v3:libra:root"),
    FactorySeedEntry("v3_libra_insider_01", "V3_LIBRA_INSIDER", "bundler", "solana", "V3_LIBRA_CLUSTER", ref="seed:v3:libra:insider1"),
    FactorySeedEntry("v3_libra_insider_02", "V3_LIBRA_INSIDER", "insider", "solana", "V3_LIBRA_CLUSTER", ref="seed:v3:libra:insider2"),
)

DEFAULT_FACTORY_SEEDS: tuple[FactorySeedEntry, ...] = (
    *V2_FACTORY_43_SEEDS,
    *V4_KIMCHI_SEEDS,
    *V3_LIBRA_SEEDS,
)


# ---------------------------------------------------------------------------
# Point-in-time graph records (zero future info)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class GraphFundingEdge(Observation):
    sender: str
    recipient: str
    amount: Decimal
    asset: str = "SOL"
    chain: str = "solana"

    def __post_init__(self) -> None:
        super().__post_init__()
        s = _require_nonempty_str(self.sender, "sender")
        r = _require_nonempty_str(self.recipient, "recipient")
        if s == r:
            raise DeployerGraphError("self-loop funding edge forbidden")
        _require_decimal(self.amount, "amount", allow_zero=False)
        _require_nonempty_str(self.asset, "asset")
        c = _require_nonempty_str(self.chain, "chain").lower()
        if c not in SUPPORTED_CHAINS:
            raise DeployerGraphError(f"unsupported chain: {c!r}")

    def to_funding_link(self) -> FundingLink:
        return FundingLink(self.at, self.ref, self.sender, self.recipient, seen=self.seen)


@dataclass(frozen=True)
class CrossChainBridgeLink(Observation):
    """Links two wallets across chains via a verified public bridge/CEX-deposit-address match."""

    source_wallet: str
    source_chain: str
    dest_wallet: str
    dest_chain: str
    bridge_protocol: str
    amount_usd: Decimal

    def __post_init__(self) -> None:
        super().__post_init__()
        sw = _require_nonempty_str(self.source_wallet, "source_wallet")
        dw = _require_nonempty_str(self.dest_wallet, "dest_wallet")
        sc = _require_nonempty_str(self.source_chain, "source_chain").lower()
        dc = _require_nonempty_str(self.dest_chain, "dest_chain").lower()
        if sc not in SUPPORTED_CHAINS or dc not in SUPPORTED_CHAINS:
            raise DeployerGraphError("unsupported chain in CrossChainBridgeLink")
        if sc == dc and sw == dw:
            raise DeployerGraphError("degenerate identical CrossChainBridgeLink")
        _require_nonempty_str(self.bridge_protocol, "bridge_protocol")
        _require_decimal(self.amount_usd, "amount_usd", allow_zero=False)


@dataclass(frozen=True)
class DeployerLaunchRecord(Observation):
    deployer: str
    asset: str
    chain: str = "solana"
    venue: str = "pump.fun"
    graduated: bool = False
    survived_24h: bool = False
    rug_flagged: bool = False
    creator_dump_ms: int | None = None
    self_buy_share: Decimal = ZERO
    handoff_share: Decimal = ZERO

    def __post_init__(self) -> None:
        super().__post_init__()
        _require_nonempty_str(self.deployer, "deployer")
        _require_nonempty_str(self.asset, "asset")
        normalize_chain_venue(self.chain, self.venue)
        for flag_name, flag_val in (
            ("graduated", self.graduated),
            ("survived_24h", self.survived_24h),
            ("rug_flagged", self.rug_flagged),
        ):
            if type(flag_val) is not bool:
                raise DeployerGraphError(f"{flag_name} must be a strict bool")
        if self.creator_dump_ms is not None and (type(self.creator_dump_ms) is not int or self.creator_dump_ms < 0):
            raise DeployerGraphError("creator_dump_ms must be a non-negative int or None")
        s_buy = _require_decimal(self.self_buy_share, "self_buy_share")
        h_share = _require_decimal(self.handoff_share, "handoff_share")
        if s_buy > _ONE or h_share > _ONE:
            raise DeployerGraphError("supply shares cannot exceed 1")

    def to_launch_history(self) -> LaunchHistory:
        return LaunchHistory(self.at, self.ref, self.deployer, seen=self.seen)


@dataclass(frozen=True)
class ClusterExpansion:
    origin_wallet: str
    decision: Stamp
    max_hops: int
    members: frozenset[str]
    hop_distances: Mapping[str, int]
    chains_touched: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    matched_seeds: tuple[str, ...]
    matched_clusters: tuple[str, ...]
    nearest_seed_hops: int | None


@dataclass(frozen=True)
class DeployerReputation:
    wallet: str
    decision: Stamp
    reputation_score_0_100: Decimal
    launches_30d: int
    ancestor_max_launches_30d: int
    total_launches: int
    graduated_count: int
    survived_24h_count: int
    rug_count: int
    fast_dump_count: int
    is_factory: bool
    is_kimchi_pattern: bool
    network_member: bool
    cluster_size: int
    nearest_seed_hops: int | None
    matched_clusters: tuple[str, ...]
    matched_seeds: tuple[str, ...]
    cross_chain_venues: tuple[str, ...]
    risk_reasons: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    snapshot_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return _canonical_wire({
            "wallet": self.wallet,
            "decision_slot": self.decision.slot,
            "decision_ms": self.decision.ms,
            "reputation_score_0_100": self.reputation_score_0_100,
            "launches_30d": self.launches_30d,
            "ancestor_max_launches_30d": self.ancestor_max_launches_30d,
            "total_launches": self.total_launches,
            "graduated_count": self.graduated_count,
            "survived_24h_count": self.survived_24h_count,
            "rug_count": self.rug_count,
            "fast_dump_count": self.fast_dump_count,
            "is_factory": self.is_factory,
            "is_kimchi_pattern": self.is_kimchi_pattern,
            "network_member": self.network_member,
            "cluster_size": self.cluster_size,
            "nearest_seed_hops": self.nearest_seed_hops,
            "matched_clusters": list(self.matched_clusters),
            "matched_seeds": list(self.matched_seeds),
            "cross_chain_venues": list(self.cross_chain_venues),
            "risk_reasons": list(self.risk_reasons),
            "evidence_refs": list(self.evidence_refs),
            "snapshot_sha256": self.snapshot_sha256,
        })


# ---------------------------------------------------------------------------
# Cross-Chain 3-Hop Deployer & Factory Reputation Database
# ---------------------------------------------------------------------------
def _default_v2_seed_edges() -> tuple[GraphFundingEdge, ...]:
    """Internal structural edges connecting the seeded V2 43-wallet hierarchy (vault -> collectors -> relays -> bundlers/issuers)."""
    edges: list[GraphFundingEdge] = []
    # Vault <-> Collectors
    edges.append(GraphFundingEdge(SEED_EPOCH_STAMP, "seed_edge:v2:c1", "v2_factory_collector_01", "v2_factory_vault_01", D("530000"), "USDC", "solana"))
    edges.append(GraphFundingEdge(SEED_EPOCH_STAMP, "seed_edge:v2:c2", "v2_factory_collector_02", "v2_factory_vault_01", D("530000"), "USDC", "solana"))
    # Collectors -> Relays (8 relays)
    for i in range(1, 9):
        parent = "v2_factory_collector_01" if i <= 4 else "v2_factory_collector_02"
        edges.append(GraphFundingEdge(SEED_EPOCH_STAMP, f"seed_edge:v2:r{i:02d}", parent, f"v2_factory_relay_{i:02d}", D("25"), "SOL", "solana"))
    # Relays -> Bundlers (3 bundlers) & Issuers (29 issuers)
    for i in range(1, 4):
        edges.append(GraphFundingEdge(SEED_EPOCH_STAMP, f"seed_edge:v2:b{i:02d}", f"v2_factory_relay_{i:02d}", f"v2_factory_bundler_{i:02d}", D("10"), "SOL", "solana"))
    for i in range(1, 30):
        relay_idx = ((i - 1) % 8) + 1
        edges.append(GraphFundingEdge(SEED_EPOCH_STAMP, f"seed_edge:v2:i{i:02d}", f"v2_factory_relay_{relay_idx:02d}", f"v2_factory_issuer_{i:02d}", D("2"), "SOL", "solana"))
    # V4 $KIMCHI handoff link
    edges.append(GraphFundingEdge(SEED_EPOCH_STAMP, "seed_edge:v4:kimchi", "v4_kimchi_deployer_3h", "v4_kimchi_recipient_75pct", D("86"), "SOL", "solana"))
    # V3 $LIBRA funding links
    edges.append(GraphFundingEdge(SEED_EPOCH_STAMP, "seed_edge:v3:libra1", "v3_libra_funding_root", "v3_libra_insider_01", D("15000"), "SOL", "solana"))
    edges.append(GraphFundingEdge(SEED_EPOCH_STAMP, "seed_edge:v3:libra2", "v3_libra_funding_root", "v3_libra_insider_02", D("15000"), "SOL", "solana"))
    return tuple(edges)


class DeployerReputationDB:
    """Point-in-time cross-chain 3-hop funding graph & factory reputation store.

    Every query takes an explicit ``decision: Stamp`` and strictly ignores any
    edge, bridge link, launch record, or seed with ``available > decision`` so
    future information can never contaminate a historical decision.
    """

    def __init__(self, *, load_default_seeds: bool = True) -> None:
        self._seeds: dict[str, FactorySeedEntry] = {}
        self._edges: list[GraphFundingEdge] = []
        self._bridge_links: list[CrossChainBridgeLink] = []
        self._launches: list[DeployerLaunchRecord] = []
        self._refs: set[str] = set()
        if load_default_seeds:
            for seed in DEFAULT_FACTORY_SEEDS:
                self.add_factory_seed(seed)
            for edge in _default_v2_seed_edges():
                self.ingest_funding_edge(edge)

    @property
    def seed_count(self) -> int:
        return len(self._seeds)

    @property
    def edge_count(self) -> int:
        return len(self._edges)

    @property
    def bridge_link_count(self) -> int:
        return len(self._bridge_links)

    @property
    def launch_count(self) -> int:
        return len(self._launches)

    def add_factory_seed(self, seed: FactorySeedEntry) -> None:
        if not isinstance(seed, FactorySeedEntry):
            raise DeployerGraphError("expected FactorySeedEntry")
        self._seeds[seed.wallet] = seed

    def ingest_funding_edge(self, edge: GraphFundingEdge) -> None:
        if not isinstance(edge, GraphFundingEdge):
            raise DeployerGraphError("expected GraphFundingEdge")
        if edge.ref in self._refs:
            raise DeployerGraphError(f"duplicate observation ref: {edge.ref}")
        self._refs.add(edge.ref)
        self._edges.append(edge)

    def ingest_cross_chain_link(self, link: CrossChainBridgeLink) -> None:
        if not isinstance(link, CrossChainBridgeLink):
            raise DeployerGraphError("expected CrossChainBridgeLink")
        if link.ref in self._refs:
            raise DeployerGraphError(f"duplicate observation ref: {link.ref}")
        self._refs.add(link.ref)
        self._bridge_links.append(link)

    def ingest_launch(self, record: DeployerLaunchRecord) -> None:
        if not isinstance(record, DeployerLaunchRecord):
            raise DeployerGraphError("expected DeployerLaunchRecord")
        if record.ref in self._refs:
            raise DeployerGraphError(f"duplicate observation ref: {record.ref}")
        self._refs.add(record.ref)
        self._launches.append(record)

    def _causal_seeds(self, decision: Stamp) -> dict[str, FactorySeedEntry]:
        return {w: s for w, s in self._seeds.items() if s.at.available_by(decision)}

    def _causal_edges(self, decision: Stamp) -> list[GraphFundingEdge]:
        return [e for e in self._edges if e.available.available_by(decision)]

    def _causal_bridges(self, decision: Stamp) -> list[CrossChainBridgeLink]:
        return [b for b in self._bridge_links if b.available.available_by(decision)]

    def _causal_launches(self, decision: Stamp) -> list[DeployerLaunchRecord]:
        return [r for r in self._launches if r.available.available_by(decision)]

    def _adjacency(
        self, decision: Stamp, *, incoming_only: bool = False
    ) -> dict[str, list[tuple[str, str, str]]]:
        adj: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        for edge in self._causal_edges(decision):
            adj[edge.recipient].append((edge.sender, edge.ref, edge.chain))
            if not incoming_only:
                adj[edge.sender].append((edge.recipient, edge.ref, edge.chain))
        for link in self._causal_bridges(decision):
            adj[link.dest_wallet].append((link.source_wallet, link.ref, link.source_chain))
            if not incoming_only:
                adj[link.source_wallet].append((link.dest_wallet, link.ref, link.dest_chain))
        return adj

    def expand_3hop_cluster(
        self,
        wallet: str,
        decision: Stamp,
        *,
        max_hops: int = MAX_HOPS_DEFAULT,
        incoming_only: bool = False,
    ) -> ClusterExpansion:
        """Strictly causal BFS up to ``max_hops`` (default 3) across funding + bridge edges."""
        origin = _require_nonempty_str(wallet, "wallet")
        if not isinstance(decision, Stamp):
            raise DeployerGraphError("decision must be a Stamp")
        if type(max_hops) is not int or not 1 <= max_hops <= 6:
            raise DeployerGraphError("max_hops must be an int in [1, 6]")

        adj = self._adjacency(decision, incoming_only=incoming_only)
        seeds = self._causal_seeds(decision)
        distances: dict[str, int] = {origin: 0}
        queue: deque[tuple[str, int]] = deque([(origin, 0)])
        evidence: set[str] = set()
        chains: set[str] = set()
        if origin in seeds:
            chains.add(seeds[origin].chain)

        while queue:
            cur, depth = queue.popleft()
            if depth >= max_hops:
                continue
            for peer, ref, chain in sorted(adj.get(cur, ())):
                evidence.add(ref)
                chains.add(chain)
                if peer not in distances:
                    distances[peer] = depth + 1
                    queue.append((peer, depth + 1))

        matched_seeds = tuple(sorted(w for w in distances if w in seeds))
        matched_clusters = tuple(sorted({seeds[w].cluster_id for w in matched_seeds}))
        nearest_hops = min((distances[w] for w in matched_seeds), default=None)
        for w in matched_seeds:
            if seeds[w].ref:
                evidence.add(seeds[w].ref)

        return ClusterExpansion(
            origin_wallet=origin,
            decision=decision,
            max_hops=max_hops,
            members=frozenset(distances.keys()),
            hop_distances=distances,
            chains_touched=tuple(sorted(chains)),
            evidence_refs=tuple(sorted(evidence)),
            matched_seeds=matched_seeds,
            matched_clusters=matched_clusters,
            nearest_seed_hops=nearest_hops,
        )

    def factory_seeds_at(self, decision: Stamp) -> tuple[str, ...]:
        """Return all known factory wallets as-of ``decision`` (seeded + dynamically discovered >= 20/30d)."""
        if not isinstance(decision, Stamp):
            raise DeployerGraphError("decision must be a Stamp")
        seeds = set(self._causal_seeds(decision).keys())
        window_start = decision.ms - 30 * _MS_DAY
        counts: dict[str, int] = defaultdict(int)
        for rec in self._causal_launches(decision):
            if window_start <= rec.at.ms <= decision.ms:
                counts[rec.deployer] += 1
        for wallet, cnt in counts.items():
            if cnt >= FACTORY_30D_LAUNCH_THRESHOLD:
                seeds.add(wallet)
        return tuple(sorted(seeds))

    def shield_inputs_for_wallet(
        self, wallet: str, decision: Stamp
    ) -> tuple[tuple[FundingLink, ...], tuple[LaunchHistory, ...], tuple[str, ...]]:
        """Export causal ``FundingLink``, ``LaunchHistory``, and ``factory_seeds`` for ``apex.meme_shield``."""
        cluster = self.expand_3hop_cluster(wallet, decision, max_hops=MAX_HOPS_DEFAULT)
        members = cluster.members
        links = tuple(
            e.to_funding_link()
            for e in self._causal_edges(decision)
            if e.sender in members or e.recipient in members
        )
        # Include cross-chain bridge links as FundingLink edges so meme_shield's 3-hop graph traverses chains too
        bridge_as_links = tuple(
            FundingLink(b.at, b.ref, b.source_wallet, b.dest_wallet, seen=b.seen)
            for b in self._causal_bridges(decision)
            if b.source_wallet in members or b.dest_wallet in members
        )
        history = tuple(
            rec.to_launch_history()
            for rec in self._causal_launches(decision)
            if rec.deployer in members
        )
        return (*links, *bridge_as_links), history, self.factory_seeds_at(decision)

    def score_deployer(self, wallet: str, decision: Stamp, *, max_hops: int = MAX_HOPS_DEFAULT) -> DeployerReputation:
        """Compute point-in-time cross-chain deployer reputation score (0..100) and factory classification."""
        origin = _require_nonempty_str(wallet, "wallet")
        cluster = self.expand_3hop_cluster(origin, decision, max_hops=max_hops, incoming_only=False)
        ancestors = self.expand_3hop_cluster(origin, decision, max_hops=max_hops, incoming_only=True)
        launches = self._causal_launches(decision)
        window_start = decision.ms - 30 * _MS_DAY

        own_launches = [r for r in launches if r.deployer == origin]
        own_30d = [r for r in own_launches if window_start <= r.at.ms <= decision.ms]
        ancestor_30d_counts: dict[str, int] = defaultdict(int)
        ancestor_refs: list[str] = []
        venues: set[str] = set()

        for rec in launches:
            if rec.deployer in cluster.members:
                c, v = normalize_chain_venue(rec.chain, rec.venue)
                venues.add(f"{c}:{v}")
            if rec.deployer in ancestors.members and window_start <= rec.at.ms <= decision.ms:
                ancestor_30d_counts[rec.deployer] += 1
                ancestor_refs.append(rec.ref)

        ancestor_max_30d = max(ancestor_30d_counts.values(), default=0)
        graduated = sum(1 for r in own_launches if r.graduated)
        survived = sum(1 for r in own_launches if r.survived_24h)
        rugs = sum(1 for r in own_launches if r.rug_flagged)
        fast_dumps = sum(1 for r in own_launches if r.creator_dump_ms is not None and r.creator_dump_ms <= 60_000)
        kimchi_pattern = (
            "V4_KIMCHI_PATTERN" in cluster.matched_clusters
            or any(r.self_buy_share > D("0.20") and r.handoff_share > D("0.25") for r in own_launches)
        )
        network_member = bool(cluster.matched_seeds)
        is_factory = network_member or len(own_30d) >= FACTORY_30D_LAUNCH_THRESHOLD or ancestor_max_30d >= FACTORY_30D_LAUNCH_THRESHOLD

        reasons: list[str] = []
        if network_member:
            reasons.append("KNOWN_FACTORY_OR_INSIDER_NETWORK_3HOP")
        if len(own_30d) >= FACTORY_30D_LAUNCH_THRESHOLD:
            reasons.append("DEPLOYER_30D_FACTORY_THRESHOLD")
        if ancestor_max_30d >= FACTORY_30D_LAUNCH_THRESHOLD:
            reasons.append("FUNDING_PARENT_30D_FACTORY_THRESHOLD")
        if kimchi_pattern:
            reasons.append("V4_KIMCHI_SELFBUY_HANDOFF_SIGNATURE")
        if rugs > 0:
            reasons.append("PRIOR_RUG_HISTORY")
        if fast_dumps > 0:
            reasons.append("FAST_DUMP_CLOCK_UNDER_60S")

        with localcontext(_CTX):
            # Neutral prior = 50; reward survival/graduations; severely penalize factory/rug/dump patterns
            score = D("50")
            score += D(min(graduated, 5)) * D("8")
            score += D(min(survived, 5)) * D("4")
            score -= D(rugs) * D("30")
            score -= D(fast_dumps) * D("20")
            if is_factory:
                score = min(score, D("10"))
            if kimchi_pattern:
                score = min(score, D("5"))
            score = max(ZERO, min(_HUNDRED, score))

        evidence_refs = tuple(sorted(set(cluster.evidence_refs) | set(ancestor_refs) | {r.ref for r in own_launches}))
        payload = {
            "wallet": origin,
            "decision_slot": decision.slot,
            "decision_ms": decision.ms,
            "reputation_score_0_100": score,
            "launches_30d": len(own_30d),
            "ancestor_max_launches_30d": ancestor_max_30d,
            "total_launches": len(own_launches),
            "graduated_count": graduated,
            "survived_24h_count": survived,
            "rug_count": rugs,
            "fast_dump_count": fast_dumps,
            "is_factory": is_factory,
            "is_kimchi_pattern": kimchi_pattern,
            "network_member": network_member,
            "cluster_size": len(cluster.members),
            "nearest_seed_hops": cluster.nearest_seed_hops,
            "matched_clusters": list(cluster.matched_clusters),
            "matched_seeds": list(cluster.matched_seeds),
            "cross_chain_venues": sorted(venues),
            "risk_reasons": reasons,
            "evidence_refs": list(evidence_refs),
        }
        return DeployerReputation(
            wallet=origin,
            decision=decision,
            reputation_score_0_100=score,
            launches_30d=len(own_30d),
            ancestor_max_launches_30d=ancestor_max_30d,
            total_launches=len(own_launches),
            graduated_count=graduated,
            survived_24h_count=survived,
            rug_count=rugs,
            fast_dump_count=fast_dumps,
            is_factory=is_factory,
            is_kimchi_pattern=kimchi_pattern,
            network_member=network_member,
            cluster_size=len(cluster.members),
            nearest_seed_hops=cluster.nearest_seed_hops,
            matched_clusters=cluster.matched_clusters,
            matched_seeds=cluster.matched_seeds,
            cross_chain_venues=tuple(sorted(venues)),
            risk_reasons=tuple(reasons),
            evidence_refs=evidence_refs,
            snapshot_sha256=_sha256_obj(payload),
        )

    def build_snapshot(self, decision: Stamp, wallets: Sequence[str] = ()) -> dict[str, Any]:
        """Build a viewer-safe, zero-float, cryptographically sealed snapshot of the graph DB."""
        if not isinstance(decision, Stamp):
            raise DeployerGraphError("decision must be a Stamp")
        scored = {w: self.score_deployer(w, decision).to_dict() for w in sorted(set(wallets))}
        seeds = self._causal_seeds(decision)
        contents = _canonical_wire({
            "schema": SCHEMA,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "execution_mode": EXECUTION_MODE,
            "meme_desk_live_armed": MEME_DESK_LIVE_ARMED,
            "decision_slot": decision.slot,
            "decision_ms": decision.ms,
            "seed_clusters": sorted({s.cluster_id for s in seeds.values()}),
            "seed_wallet_count": len(seeds),
            "v2_factory_wallet_count": sum(1 for s in seeds.values() if s.cluster_id == "V2_FACTORY_43"),
            "causal_edge_count": len(self._causal_edges(decision)),
            "causal_bridge_link_count": len(self._causal_bridges(decision)),
            "causal_launch_count": len(self._causal_launches(decision)),
            "scored_wallets": scored,
        })
        content_sha = _sha256_obj(contents)
        envelope = {**contents, "content_sha256": content_sha}
        return {**envelope, "snapshot_sha256": _sha256_obj(envelope)}

    def export_jsonl(self, path: str | Path) -> int:
        """Persist edges, bridge links, and launches canonically (tagged Decimals, zero floats)."""
        target = Path(path)
        rows = [
            *({"kind": "edge", "payload": e} for e in self._edges),
            *({"kind": "bridge", "payload": b} for b in self._bridge_links),
            *({"kind": "launch", "payload": r} for r in self._launches),
        ]
        with target.open("wb") as handle:
            for item in rows:
                handle.write((canonical_json({"schema": SCHEMA, **item}) + "\n").encode("utf-8"))
        return len(rows)

    @classmethod
    def import_jsonl(cls, path: str | Path, *, load_default_seeds: bool = True) -> "DeployerReputationDB":
        """Reload persisted JSONL strictly (fail-closed on floats, duplicate keys, torn rows)."""
        db = cls(load_default_seeds=False)
        if load_default_seeds:
            for seed in DEFAULT_FACTORY_SEEDS:
                db.add_factory_seed(seed)

        def _no_dups(pairs):
            d = dict(pairs)
            if len(d) != len(pairs):
                raise DeployerGraphError("duplicate JSON key")
            return d

        def _reject_float(val: str):
            raise DeployerGraphError(f"raw float forbidden in JSONL: {val}")

        def _decode(val: Any) -> Any:
            if isinstance(val, list):
                return tuple(_decode(x) for x in val)
            if not isinstance(val, dict):
                return val
            if "$decimal" in val:
                return _require_decimal(val["$decimal"], "$decimal")
            if "$type" in val:
                cls_map = {
                    "Stamp": Stamp,
                    "GraphFundingEdge": GraphFundingEdge,
                    "CrossChainBridgeLink": CrossChainBridgeLink,
                    "DeployerLaunchRecord": DeployerLaunchRecord,
                }
                klass = cls_map.get(val["$type"])
                if klass is None:
                    raise DeployerGraphError(f"unknown record type: {val['$type']}")
                return klass(**{k: _decode(v) for k, v in val.items() if k != "$type"})
            return {k: _decode(v) for k, v in val.items()}

        with Path(path).open("rb") as handle:
            for lineno, raw in enumerate(handle, 1):
                if not raw.endswith(b"\n"):
                    raise DeployerGraphError(f"torn JSONL row at line {lineno}")
                obj = json.loads(raw, object_pairs_hook=_no_dups, parse_float=_reject_float, parse_constant=_reject_float)
                if obj.get("schema") != SCHEMA:
                    raise DeployerGraphError(f"invalid schema at line {lineno}")
                rec = _decode(obj.get("payload"))
                kind = obj.get("kind")
                if kind == "edge" and isinstance(rec, GraphFundingEdge):
                    db.ingest_funding_edge(rec)
                elif kind == "bridge" and isinstance(rec, CrossChainBridgeLink):
                    db.ingest_cross_chain_link(rec)
                elif kind == "launch" and isinstance(rec, DeployerLaunchRecord):
                    db.ingest_launch(rec)
                else:
                    raise DeployerGraphError(f"mismatched kind/payload at line {lineno}")
        return db


def verify_deployer_graph_snapshot(doc: Mapping[str, Any]) -> bool:
    """Verify canonical ``content_sha256`` and ``snapshot_sha256`` in constant time."""
    try:
        if (
            not isinstance(doc, Mapping)
            or doc.get("schema") != SCHEMA
            or doc.get("paper_shadow_only") is not True
            or doc.get("live_order_capable") is not False
            or doc.get("meme_desk_live_armed") is not False
        ):
            return False
        snap_sha = doc.get("snapshot_sha256")
        cont_sha = doc.get("content_sha256")
        if not (isinstance(snap_sha, str) and len(snap_sha) == 64 and isinstance(cont_sha, str) and len(cont_sha) == 64):
            return False
        envelope = {k: v for k, v in doc.items() if k != "snapshot_sha256"}
        contents = {k: v for k, v in envelope.items() if k != "content_sha256"}
        if _canonical_wire(envelope) != envelope:
            return False
        return (
            hmac.compare_digest(_sha256_obj(contents), cont_sha)
            and hmac.compare_digest(_sha256_obj(envelope), snap_sha)
        )
    except Exception:
        return False


def prove_deployer_graph_causality(
    *,
    wallet: str,
    decision_stamps: Sequence[Stamp],
    cutoff_index: int,
    edges: Sequence[GraphFundingEdge],
    bridges: Sequence[CrossChainBridgeLink] = (),
    launches: Sequence[DeployerLaunchRecord] = (),
    seed: int = 20261202,
) -> dict[str, Any]:
    """Prove bit-for-bit ``prefix_sha256`` invariance when future edges/launches are mutated & shuffled."""
    if len(decision_stamps) < 2:
        raise DeployerGraphError("at least 2 decision stamps required")
    if not 1 <= cutoff_index < len(decision_stamps):
        raise DeployerGraphError("cutoff_index out of bounds")
    cutoff = decision_stamps[cutoff_index - 1]

    def _run(ed_seq, br_seq, ln_seq) -> tuple[str, str]:
        db = DeployerReputationDB(load_default_seeds=True)
        for e in ed_seq:
            db.ingest_funding_edge(e)
        for b in br_seq:
            db.ingest_cross_chain_link(b)
        for r in ln_seq:
            db.ingest_launch(r)
        prefix_out = [db.score_deployer(wallet, st).to_dict() for st in decision_stamps[:cutoff_index]]
        suffix_out = [db.score_deployer(wallet, st).to_dict() for st in decision_stamps[cutoff_index:]]
        return _sha256_obj(prefix_out), _sha256_obj(suffix_out)

    base_prefix, base_suffix = _run(edges, bridges, launches)

    # Truncated (drop all observations available strictly after cutoff)
    trunc_edges = [e for e in edges if e.available.available_by(cutoff)]
    trunc_bridges = [b for b in bridges if b.available.available_by(cutoff)]
    trunc_launches = [r for r in launches if r.available.available_by(cutoff)]
    trunc_prefix, _ = _run(trunc_edges, trunc_bridges, trunc_launches)

    # Mutated & shuffled future suffix: inject a factory-link & rug launch strictly after cutoff
    # stamped at the first suffix decision so suffix outputs genuinely diverge while prefix stays invariant.
    first_suffix = decision_stamps[cutoff_index]
    if first_suffix.available_by(cutoff):
        raise DeployerGraphError("suffix decision stamp must strictly follow cutoff")
    future_stamp = first_suffix
    poison_edge = GraphFundingEdge(future_stamp, "poison_future_factory_link", "v2_factory_vault_01", wallet, D("50"), "SOL", "solana")
    poison_launch = DeployerLaunchRecord(future_stamp, "poison_future_rug", wallet, "POISON_RUG", "solana", "pump.fun", rug_flagged=True, creator_dump_ms=2_000)
    rng = random.Random(seed)
    mut_edges = [*trunc_edges, poison_edge]
    mut_launches = [*trunc_launches, poison_launch]
    rng.shuffle(mut_edges)
    rng.shuffle(mut_launches)
    mut_prefix, mut_suffix = _run(mut_edges, trunc_bridges, mut_launches)

    passed = (
        hmac.compare_digest(base_prefix, trunc_prefix)
        and hmac.compare_digest(base_prefix, mut_prefix)
    )
    return {
        "passed": passed,
        "cutoff_slot": cutoff.slot,
        "cutoff_ms": cutoff.ms,
        "prefix_count": cutoff_index,
        "prefix_sha256": base_prefix,
        "truncated_prefix_sha256": trunc_prefix,
        "perturbed_prefix_sha256": mut_prefix,
        "suffix_changed": not hmac.compare_digest(base_suffix, mut_suffix),
    }


__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "EXECUTION_MODE",
    "MEME_DESK_LIVE_ARMED",
    "SCHEMA",
    "MAX_HOPS_DEFAULT",
    "FACTORY_30D_LAUNCH_THRESHOLD",
    "SUPPORTED_CHAINS",
    "SUPPORTED_LAUNCHPADS",
    "SEED_EPOCH_STAMP",
    "V2_FACTORY_43_SEEDS",
    "V2_FACTORY_SIGNATURE_PROFILE",
    "V4_KIMCHI_SEEDS",
    "V4_KIMCHI_SIGNATURE_PROFILE",
    "V3_LIBRA_SEEDS",
    "DEFAULT_FACTORY_SEEDS",
    "DeployerGraphError",
    "FactorySeedEntry",
    "GraphFundingEdge",
    "CrossChainBridgeLink",
    "DeployerLaunchRecord",
    "ClusterExpansion",
    "DeployerReputation",
    "DeployerReputationDB",
    "normalize_chain_venue",
    "verify_deployer_graph_snapshot",
    "prove_deployer_graph_causality",
]

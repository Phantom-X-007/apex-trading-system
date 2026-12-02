"""Wave 51-3 (Lane B): flashloan / MEV bundle coordinator. DISARMED BY DEFAULT.

One pre-broadcast gate for the 11 zero-cap standalone bots and the 6 atomic flashloan vectors (V1_ATOMIC_DEX_ARB ..
V6_CROSS_DOMAIN_SOLVER) across HyperEVM, Ethereum, Arbitrum, Base, Optimism, Solana (Jito) and Sui. The coordinator
decides and journals; it never signs and never talks to an RPC or relay. A pluggable transport does any sending, and
the default transport is a no-op that broadcasts nothing. It does not touch the sealed mev_bot/ or contracts/ kits and
nothing in the live entry points imports it today.

State transitions:
    submit_bundle: RECEIVED -> gates (all must pass, fail closed) -> REJECTED (journaled best effort, nothing sent)
                   | atomic bundle_id lookup + INTENT write-ahead under one lock (append_if_absent)
                     -> DUPLICATE_LOOKUP_REQUIRED (nothing sent) | a failed write rejects
                     | halt re-checked -> ABORTED_HALT | transport -> RESULT
    cancel_bundle / halt_all: never gated. halt_all latches in-process first, then writes the GLOBAL_HALT flag file,
                   journals best effort and hands HALT to the transport; a failure in any later step never undoes the latch.

Pre-broadcast gates (every one must pass):
    armed (APEX_FLASHLOAN_MEV_LIVE_ARMED == "1" exactly), no GLOBAL_HALT (flag file or latch), journal verifies,
    known source (bot or vector) on a chain it runs on, private channel valid for the chain (public_mempool is refused
    unconditionally), safety_gates_passed == 8 and safety_gates_blocked == 0, onchain_atomic_revert_check is True,
    hard line 1 declarations (frontruns_user_tx is False, pushes_oracle_source_price is False), Decimal economics
    gross - gas - flashloan fee - builder tip > min_net_profit_usd (a caller's own net figure must match exactly),
    gas wallet >= gas floor before and after this bundle's gas, quote age within policy, intent_key and target block.

Invariants:
    I1  no bundle is handed over unless armed and every gate passes; public_mempool never is
    I2  every money number is decimal.Decimal; float input is refused and NaN/Inf/missing fail closed
    I3  the same (source, chain, intent_key, target block) always yields the same bundle_id, and a journaled (or
        cancelled) bundle_id is never handed over again, even by concurrent threads (lookup first, never blindly resend)
    I4  cancel and halt are never blocked: not by arming, gates, GLOBAL_HALT, or a tampered/unreadable journal
    I5  the journal is hash-chained and never written over a file it cannot verify

Failure modes:
    crash between INTENT and RESULT -> bundle_id journaled with no RESULT -> resubmits return DUPLICATE_LOOKUP_REQUIRED
    relay/transport raises -> RESULT TRANSPORT_ERROR, broadcast UNKNOWN; same lookup rule
    halt arrives while a bundle is between gate and transport -> re-checked after the write-ahead, bundle ABORTED_HALT
    stale quote -> quote_age_s above max_quote_age_s (coordinator policy, default 5 s) rejects
    gas wallet drained -> below the floor rejects every new bundle; cancel/halt still go through
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal, DecimalException, localcontext
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from ..fsutil import write_durable
from .defi_yield_clmm_exec import (
    DEFAULT_GLOBAL_HALT_PATH,
    EXACT_CONTEXT,
    DisarmedNoopTransport,
    FieldError,
    HashChainJournal,
    JournalError,
    pc_utc_ms,
    arm_flag_on,
    call_transport,
    check_ref,
    deterministic_id,
    global_halt_active,
    jsonable,
    to_decimal,
    to_int,
)

# Not reachable from any live entry point and the default transport is a no-op (see module docstring).
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "DISARMED_LIVE_RAIL"

RAIL_ID = "flashloan_mev_coordinator/1"
ARM_ENV = "APEX_FLASHLOAN_MEV_LIVE_ARMED"

CHAINS: Tuple[str, ...] = ("hyperevm", "ethereum", "arbitrum", "base", "optimism", "solana", "sui")
EVM_CHAINS: frozenset = frozenset({"hyperevm", "ethereum", "arbitrum", "base", "optimism"})
ALL_CHAINS: frozenset = frozenset(CHAINS)

FLASHLOAN_VECTORS: Tuple[str, ...] = (
    "V1_ATOMIC_DEX_ARB",
    "V2_OEV_LIQUIDATION",
    "V3_PEG_MINT_REDEEM",
    "V4_ATOMIC_REFI_LOOP",
    "V5_JIT_LIQUIDITY",
    "V6_CROSS_DOMAIN_SOLVER",
)

# The 11 standalone zero-cap bots (same set as apex/estate_full_telemetry_harvester.py STANDALONE_BOT_DIRS) and the
# chains each one runs on, read from the bot's own directory and runner names.
BOT_CHAINS: Mapping[str, frozenset] = {
    "mev_bot": frozenset({"hyperevm"}),
    "sui_mev_bot": frozenset({"sui"}),
    "keepers_evm": EVM_CHAINS,
    "evm_hidden_edges_bot": EVM_CHAINS,
    "univ4_fluid_bot": EVM_CHAINS,
    "oracle_rebase_bot": EVM_CHAINS,
    "pga_gas_optimizer": EVM_CHAINS,
    "sol_jito_bot": frozenset({"solana"}),
    "meme_jito_bot": frozenset({"solana"}),
    "stablecoin_depeg_bot": ALL_CHAINS,
    "hypercore_evm_arb": frozenset({"hyperevm"}),
}
STANDALONE_BOTS: Tuple[str, ...] = tuple(BOT_CHAINS)
SOURCE_CHAINS: Mapping[str, frozenset] = {**{v: ALL_CHAINS for v in FLASHLOAN_VECTORS}, **BOT_CHAINS}

CHANNEL_PUBLIC_MEMPOOL = "public_mempool"
BLOCKED_CHANNELS: frozenset = frozenset({CHANNEL_PUBLIC_MEMPOOL})
PRIVATE_CHANNELS: frozenset = frozenset({"private_relay", "jito_bundle", "oev_auction", "atomic_ptb"})
CHAIN_CHANNELS: Mapping[str, frozenset] = {
    **{c: frozenset({"private_relay", "oev_auction"}) for c in sorted(EVM_CHAINS)},
    "solana": frozenset({"jito_bundle"}),
    "sui": frozenset({"atomic_ptb"}),
}

REQUIRED_SAFETY_GATES = 8
DEFAULT_MAX_QUOTE_AGE_S = Decimal("5")
BUNDLE_LOOKUP_KINDS: frozenset = frozenset({"INTENT", "RESULT", "CANCEL_INTENT"})


@dataclass(frozen=True)
class BundleDecision:
    """kind: BUNDLE, CANCEL or HALT. verdict: REJECTED, DUPLICATE_LOOKUP_REQUIRED, ABORTED_HALT or HANDED_TO_TRANSPORT."""

    allowed: bool
    verdict: str
    kind: str
    bundle_id: str
    reasons: Tuple[str, ...] = ()
    warnings: Tuple[str, ...] = ()
    gates: Mapping[str, bool] = field(default_factory=dict)
    intent: Mapping[str, Any] = field(default_factory=dict)
    transport_result: Mapping[str, Any] = field(default_factory=dict)
    handed_to_transport: bool = False

    @property
    def cloid(self) -> str:
        return self.bundle_id


def coverage_matrix() -> Dict[str, Any]:
    """What the coordinator covers, for the desk and the tests: 7 chains, 6 vectors, 11 bots, channel policy."""
    return {
        "rail": RAIL_ID,
        "chains": list(CHAINS),
        "vectors": list(FLASHLOAN_VECTORS),
        "bots": list(STANDALONE_BOTS),
        "source_chains": {s: sorted(c) for s, c in SOURCE_CHAINS.items()},
        "chain_channels": {c: sorted(ch) for c, ch in CHAIN_CHANNELS.items()},
        "blocked_channels": sorted(BLOCKED_CHANNELS),
        "required_safety_gates": REQUIRED_SAFETY_GATES,
        "arm_env": ARM_ENV,
    }


def bundle_id_for(source: str, chain: str, intent_key: str, target_block: int) -> str:
    """Deterministic pre-send id. Channel and economics are not part of it: re-pricing or re-routing the same
    opportunity must not mint a second id for it."""
    return deterministic_id("b-", {"rail": RAIL_ID, "source": source, "chain": chain, "intent_key": intent_key,
                                   "target_block": int(target_block)})


class FlashloanMevCoordinator:
    """Owner-armed pre-broadcast coordinator. evaluate() is side-effect free; submit_bundle() journals and hands over."""

    def __init__(
        self,
        journal_path: Path,
        *,
        transport: Any = None,
        env: Optional[Mapping[str, str]] = None,
        halt_path: Optional[Path] = DEFAULT_GLOBAL_HALT_PATH,
        max_quote_age_s: Any = DEFAULT_MAX_QUOTE_AGE_S,
        clock_ms: Optional[Callable[[], int]] = None,
        notify: Optional[Callable[[str], object]] = None,
    ) -> None:
        age = to_decimal(max_quote_age_s, "max_quote_age_s")
        if age <= 0:
            raise ValueError("max_quote_age_s must be > 0")
        self.max_quote_age_s = age
        self.transport = transport if transport is not None else DisarmedNoopTransport()
        self._env = env
        self.halt_path = Path(halt_path) if halt_path is not None else None
        self._clock_ms = clock_ms or pc_utc_ms
        self.journal = HashChainJournal(Path(journal_path), clock_ms=self._clock_ms, notify=notify)
        self._halt_latched = False

    # -- state
    def armed(self) -> bool:
        return arm_flag_on(ARM_ENV, self._env)

    def halted(self) -> Tuple[bool, str]:
        if self._halt_latched:
            return True, "HALT_LATCHED_IN_PROCESS"
        return global_halt_active(self.halt_path)

    def clear_halt_latch(self) -> None:
        """Owner act: release the in-process latch. A GLOBAL_HALT flag file, if present, still blocks new bundles."""
        self._halt_latched = False

    # -- evaluation
    def evaluate(self, req: Mapping[str, Any]) -> BundleDecision:
        try:
            with localcontext(EXACT_CONTEXT):                # net = gross - gas - fee - tip, bal - gas: exact or reject
                return self._evaluate(req)
        except DecimalException as exc:                      # unreachable within the input bounds; fail closed
            return BundleDecision(False, "REJECTED", "BUNDLE", "", (f"ARITHMETIC_NOT_EXACT:{type(exc).__name__}",),
                                  (), {"exact_arithmetic": False})

    def _evaluate(self, req: Mapping[str, Any]) -> BundleDecision:
        reasons: List[str] = []
        gates: Dict[str, bool] = {}

        def gate(name: str, ok: bool, why: str = "") -> bool:
            gates[name] = bool(ok)
            if not ok:
                reasons.append(why or name)
            return bool(ok)

        def dec(name: str) -> Optional[Decimal]:
            try:
                return to_decimal(req.get(name), name)
            except FieldError as exc:
                reasons.append(str(exc))
                gates[name] = False
                return None

        def low(name: str) -> str:
            v = req.get(name)
            return v.strip().lower() if isinstance(v, str) else ""

        gate("armed", self.armed(), f"DISARMED:{ARM_ENV}!=1")
        halted, why_halt = self.halted()
        gate("no_global_halt", not halted, f"GLOBAL_HALT_ACTIVE:{why_halt}")
        gate("journal_ok", self.journal.state == "OK", f"JOURNAL_{self.journal.state}")

        source = req.get("source").strip() if isinstance(req.get("source"), str) else ""
        chain, channel = low("chain"), low("channel")
        src_ok = gate("source_known", source in SOURCE_CHAINS, f"SOURCE_UNKNOWN:{source!r}")
        chain_ok = gate("chain_known", chain in ALL_CHAINS, f"CHAIN_UNKNOWN:{chain!r}")
        if src_ok and chain_ok:
            gate("source_on_chain", chain in SOURCE_CHAINS[source], f"SOURCE_NOT_ON_CHAIN:{source}@{chain}")
        if gate("not_public_mempool", channel not in BLOCKED_CHANNELS, "PUBLIC_MEMPOOL_BLOCKED"):
            if gate("channel_private", channel in PRIVATE_CHANNELS, f"CHANNEL_UNKNOWN:{channel!r}") and chain_ok:
                gate("channel_for_chain", channel in CHAIN_CHANNELS[chain], f"CHANNEL_CHAIN_MISMATCH:{channel}@{chain}")

        try:
            passed, blocked = to_int(req.get("safety_gates_passed"), "safety_gates_passed"), \
                to_int(req.get("safety_gates_blocked"), "safety_gates_blocked")
            gate("safety_gates_8_of_8", passed == REQUIRED_SAFETY_GATES and blocked == 0,
                 f"SAFETY_GATES:{passed}/{REQUIRED_SAFETY_GATES}_passed_{blocked}_blocked")
        except FieldError as exc:
            gate("safety_gates_8_of_8", False, f"SAFETY_GATES:{exc}")
        gate("atomic_revert_check", req.get("onchain_atomic_revert_check") is True, "ATOMIC_REVERT_CHECK_NOT_TRUE")
        gate("hard_line_1_no_frontrun", req.get("frontruns_user_tx") is False,
             "HARD_LINE_1:frontruns_user_tx_must_be_declared_False")
        gate("hard_line_1_no_oracle_push", req.get("pushes_oracle_source_price") is False,
             "HARD_LINE_1:pushes_oracle_source_price_must_be_declared_False")

        econ: Dict[str, Any] = {}
        gross, gas, fee, tip, min_net = (dec(n) for n in ("gross_profit_usd", "gas_cost_usd", "flashloan_fee_usd",
                                                          "builder_tip_usd", "min_net_profit_usd"))
        if None not in (gross, gas, fee, tip, min_net):
            gate("costs_non_negative", gas >= 0 and fee >= 0 and tip >= 0 and min_net >= 0, "NEGATIVE_COST_OR_MIN")
            net = gross - gas - fee - tip
            gate("net_profit_above_min", net > min_net, f"NET_PROFIT_NOT_ABOVE_MIN:{net}<={min_net}")
            if req.get("expected_net_profit_usd") is not None:
                claimed = dec("expected_net_profit_usd")
                if claimed is not None:
                    gate("net_profit_matches_claim", claimed == net, f"NET_PROFIT_CLAIM_MISMATCH:{claimed}!={net}")
            econ = {"gross_profit_usd": gross, "gas_cost_usd": gas, "flashloan_fee_usd": fee, "builder_tip_usd": tip,
                    "min_net_profit_usd": min_net, "expected_net_profit_usd": net}
        else:
            gates["net_profit_above_min"] = False

        bal, floor = dec("gas_wallet_balance_usd"), dec("min_gas_floor_usd")
        if bal is not None and floor is not None:
            if gate("gas_floor_positive", floor > 0, "GAS_FLOOR_NOT_POSITIVE"):
                gate("gas_floor", bal >= floor, f"GAS_FLOOR_BREACH:{bal}<{floor}")
                if gas is not None:
                    gate("gas_floor_after_bundle", bal - max(gas, Decimal("0")) >= floor,
                         f"GAS_FLOOR_BREACH_AFTER_BUNDLE:{bal}-{gas}<{floor}")
            econ.update(gas_wallet_balance_usd=bal, min_gas_floor_usd=floor)
        else:
            gates["gas_floor"] = False

        age = dec("quote_age_s")
        if age is not None:
            gate("quote_fresh", Decimal("0") <= age <= self.max_quote_age_s, f"STALE_QUOTE:{age}s>{self.max_quote_age_s}s")

        intent_key, target = "", None
        try:
            intent_key = check_ref(req.get("intent_key"), "intent_key")
            gates["intent_key"] = True
        except FieldError as exc:
            gate("intent_key", False, str(exc))
        try:
            target = to_int(req.get("target_block"), "target_block")
            gate("target_block", target >= 0, "target_block:NEGATIVE")
        except FieldError as exc:
            gate("target_block", False, str(exc))

        ident_ok = src_ok and chain_ok and bool(intent_key) and target is not None and target >= 0
        bid = bundle_id_for(source, chain, intent_key, target) if ident_ok else ""
        allowed = not reasons
        intent = {"rail": RAIL_ID, "kind": "BUNDLE", "bundle_id": bid, "source": source, "chain": chain,
                  "channel": channel, "intent_key": intent_key, "target_block": target, "quote_age_s": age, **econ}
        return BundleDecision(allowed, "ALLOWED" if allowed else "REJECTED", "BUNDLE", bid, tuple(reasons), (),
                              dict(gates), jsonable(intent))

    # -- execution
    def _journal_try(self, kind: str, ref: str, payload: Mapping[str, Any]) -> Optional[str]:
        try:
            self.journal.append(kind, ref, payload)
            return None
        except (JournalError, TypeError, ValueError) as exc:
            return f"{exc}" if isinstance(exc, JournalError) else f"JOURNAL_WRITE_FAILED:{type(exc).__name__}"

    def submit_bundle(self, req: Mapping[str, Any]) -> BundleDecision:
        d = self.evaluate(req)
        if not d.allowed:
            self._journal_try("REJECTED", d.bundle_id or "NO_BUNDLE_ID", {"reasons": list(d.reasons), "intent": d.intent})
            return d
        try:                     # lookup + write-ahead under one journal lock; a cancelled id is never sent either
            fresh, prior = self.journal.append_if_absent("INTENT", d.bundle_id, d.intent,
                                                         lookup_kinds=BUNDLE_LOOKUP_KINDS)
        except (JournalError, TypeError, ValueError) as exc:
            err = f"{exc}" if isinstance(exc, JournalError) else f"JOURNAL_WRITE_FAILED:{type(exc).__name__}"
            return replace(d, allowed=False, verdict="REJECTED", reasons=(err,))
        if not fresh:
            return replace(d, verdict="DUPLICATE_LOOKUP_REQUIRED",
                           reasons=(f"BUNDLE_ID_ALREADY_JOURNALED:seq={prior.get('seq')}",))
        halted, why = self.halted()
        if halted:                                   # a halt that landed after evaluate() still stops this bundle
            self._journal_try("RESULT", d.bundle_id, {"status": "ABORTED_HALT", "broadcast": False, "why": why})
            return replace(d, allowed=False, verdict="ABORTED_HALT", reasons=(f"GLOBAL_HALT_ACTIVE:{why}",))
        result = call_transport(self.transport, d.intent)
        warnings: Tuple[str, ...] = ()
        err = self._journal_try("RESULT", d.bundle_id, result)
        if err is not None:
            warnings = (f"RESULT_{err}",)
        return replace(d, verdict="HANDED_TO_TRANSPORT", warnings=warnings, transport_result=result,
                       handed_to_transport=True)

    def cancel_bundle(self, bundle_id: Any, reason: str = "") -> BundleDecision:
        """Never blocked: not by arming, gates, GLOBAL_HALT or the journal state."""
        ref = bundle_id.strip() if isinstance(bundle_id, str) and bundle_id.strip() else "UNKNOWN_BUNDLE"
        intent = {"rail": RAIL_ID, "kind": "CANCEL", "bundle_id": ref, "reason": str(reason)[:200]}
        return self._always_send("CANCEL", ref, intent, [])

    def halt_all(self, reason: str = "", *, write_flag: bool = True) -> BundleDecision:
        """GLOBAL_HALT: latch first, then persist the flag file, then tell the transport. Never blocked."""
        self._halt_latched = True
        warnings: List[str] = []
        now = int(self._clock_ms())
        if write_flag and self.halt_path is not None:
            try:
                write_durable(self.halt_path, {"marker": "GLOBAL_HALT", "source": RAIL_ID, "reason": str(reason)[:200],
                                               "pc_utc_ms": now}, backup=False)
            except OSError as exc:
                warnings.append(f"GLOBAL_HALT_FLAG_WRITE_FAILED:{type(exc).__name__}:LATCH_HOLDS")
        ref = deterministic_id("halt-", {"rail": RAIL_ID, "pc_utc_ms": now})
        intent = {"rail": RAIL_ID, "kind": "HALT", "bundle_id": ref, "reason": str(reason)[:200]}
        return self._always_send("HALT", ref, intent, warnings)

    def _always_send(self, kind: str, ref: str, intent: Mapping[str, Any], warnings: List[str]) -> BundleDecision:
        err = self._journal_try(kind + "_INTENT", ref, intent)
        if err is not None:
            warnings.append(f"{err}:{kind}_NOT_BLOCKED")
        result = call_transport(self.transport, intent)
        err = self._journal_try(kind + "_RESULT", ref, result)
        if err is not None:
            warnings.append(f"RESULT_{err}")
        return BundleDecision(True, "HANDED_TO_TRANSPORT", kind, ref, (), tuple(warnings), {"never_blocked": True},
                              jsonable(intent), result, True)


__all__ = [
    "ARM_ENV", "BLOCKED_CHANNELS", "BOT_CHAINS", "BundleDecision", "CHAINS", "CHAIN_CHANNELS", "CHANNEL_PUBLIC_MEMPOOL",
    "FLASHLOAN_VECTORS", "FlashloanMevCoordinator", "PRIVATE_CHANNELS", "REQUIRED_SAFETY_GATES", "SOURCE_CHAINS",
    "STANDALONE_BOTS", "bundle_id_for", "coverage_matrix",
]

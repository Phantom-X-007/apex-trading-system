"""Wave 62 B14 (Lane B): the wiring that hands the Wave 60 fail-closed hooks their Wave 61 providers and the Wave 61 status writers
their status_path. DISARMED. HELD FOR OWNER APPROVAL. NO LIVE ENTRY POINT IMPORTS THIS MODULE.

No runner constructs the Stage 5-7 executors, the fleet reconciler, the WS stream runners or the HL carry bridge today, so this is
their composition root: a runner the owner later arms calls these builders instead of the bare constructors, and every hook is filled.

  build_deribit_vol_executor    hedge_position_reader = HLPerpPositionReader(HL transport), option_position_reader = the Deribit
                                transport's private/get_position, status_path = ROOT/state/live/stage5_7_status.json
  build_prediction_arb_executor position_reader = PredictionPositionReader over the SAME Polymarket / Kalshi transports; refused
                                unless each transport enforces COUNSEL_ELIGIBILITY_REQUIRED and the owner's hash-pinned counsel record
                                it names (APEX_<VENUE>_COUNSEL_RECORD + _SHA256 in the transport's env) validates today (W62 B2)
  stage7_reduction_targets / build_stage7_relay / build_evm_fanout
                                relay I9 (W62 C1): reduction_targets = the pools / position managers pinned in the rail's
                                contract_allowlist + the owner's tokens; foreign_signer_allowlist (I11) passed through, default empty
  stage7_signer_kwargs / Stage7TxSigner
                                STAGE7_SIGNER_REQUIRED_KWARGS for EvmEip1559Signer (W62 B3): the deleverage calls PER PROTOCOL
                                (REDUCTION_SHAPES: aave_v3 / hyperlend repay + withdraw, morpho_blue repay + withdrawCollateral, the
                                CLMM NPM decreaseLiquidity + collect), approval_spenders = those contracts, the owner's book-sized
                                approval cap; the adapter is the executor's tx_signer. A pinned protocol with no built-in reduction
                                shape (pendle, hlp_vault) is refused (STAGE7_PROTOCOL_NOT_REDUCIBLE) unless the owner passes its proven
                                shape (reduction_shapes, which the relay must then carry on its reduction_allowlist)
  EvmChainProbe                 the Stage 7 chain_probe (W62 A-2): read-only JSON-RPC (eth_chainId / eth_getBlockByNumber /
                                eth_getTransactionCount / eth_getTransactionReceipt), nonce read AT the head block it reports, the
                                chain id the node answers and the address echoed back
  build_defi_clmm_executor      all of the above verified, signer_address agreed (resolve_signer_address), status_path; the executor's
                                own boot check (the relay proves the deleverage shapes) runs here, never during an emergency
  stage7_deleverage             the HF deleverage with a STABLE intent key per (chain, signer, position, the signer's CONFIRMED nonce
                                read through the executor's chain_probe); a plan at any other nonce, or no probe answer, is refused
                                (PLAN_NONCE_NOT_CONFIRMED / CHAIN_PROBE_NONCE_UNAVAILABLE): the earlier attempt answers lookup-first
  rebalance_with_expected_out   RebalancePlan.expected_amounts_out from the exact Uniswap V3 burn math
  rail_adapter / build_fleet_reconciler / reconcile_boot / reconcile_periodic / opening_size
                                RailAdapter.owns = CloidOwnership; hl_core_prefixes only on the one core-loop adapter (rail
                                HL_UNIVERSAL_PERP_HIP3, APEX_HOST_ID set and not shared); intents = this machine's exch_stops; receipts
                                and RAIL_HALT_<rail> / RAIL_HOLD_<rail> under ROOT/state/mainnet_fleet (what /api/live/fleet_reconcile
                                and MainnetRailHandler read; an APEX_MAINNET_FLEET_STATE_DIR override must be absolute, so writer and
                                reader agree whatever the cwd); openings sized by opening_clip (a half-open breaker opens at 25 %)
  ws_state_cache / okx_runner / binance_user_stream_runner
                                status_path = ROOT/state/live/ws_health.json; OKX parser ct_val from OkxCtValProvider; Binance USD-M
                                user stream URL = BinanceListenKeyUrl (resolved at every connect, key never stored)
  attach_relay_status           MultiBuilderRelayFanout.publish_status_to(ROOT/state/live/relay_fanout.json)
  with_spot_held_frac / build_carry_planner
                                BridgeInputs.spot_held_frac read every cycle; positions + positions_ms from the caller's venue-reconciled
                                position read every cycle (W62 A-10: without positions_ms the bridge never escalates a stuck reduction)

ARMING (nothing here sets, flips or defaults any flag). An object that can SEND (an executor, a relay / fanout, a reconciler cancel /
unwind callable) is built only when the process-level arming act is present: APEX_MAINNET_MODE exactly LIVE_MAINNET_CANARY or
LIVE_MAINNET_FULL (mainnet_fleet_wiring). Without it those builders return None and the adapters carry no cancel / unwind: nothing that
can send exists. With it, by default (require_signed_arm=True, THE OWNER DECIDES THIS DEFAULT) an executor / relay / fanout is also refused
(MAINNET_SIGNED_ARM_REQUIRED) unless apex.live.mainnet.armed() reads the signed ARMED record made on this host; reductions_only=True
builds it anyway for an already-open position with every opening arm flag (OPENING_ARM_ENVS) hidden from it, so it can only reduce.
Once built, an executor still opens nothing until its own flag (APEX_STAGE5_DERIBIT_VOL_ARMED, APEX_STAGE6_PREDICTION_ARB_ARMED,
APEX_DEFI_YIELD_LIVE_ARMED), its rail's and its transport's flags are each exactly "1"; the per-executor flag is deliberately NOT a build
gate, so taking it away stops openings while flatten / exits / the health-factor deleverage watchdog stay alive (risk reductions are
never blocked). The chain probe, WS runners and the carry helpers are read-only and are built in any mode (network off by default).
Every address a send-capable builder binds (HL account, Polymarket address / funder, Stage 7 signer and relay sender) is checked
against state/mainnet/config.json forbidden_addresses (W62 I-4); unified-account-only is mainnet readiness's `mode` item, not re-read here.

STATE TRANSITIONS  mode env absent/other -> NOT_BUILT (None / no cancel) | mode env live -> every required provider / record present
  and valid -> BUILT(providers + status_path) -> the consumer's own gates decide every send; any missing -> WiringRefused(code), nothing
  built. A provider answering unknown (None) reaches the consumer unchanged: it never becomes 0.
INVARIANTS  W1 nothing able to send is built without the mode env; W2 every built Stage 5-7 executor has its readers and a status_path,
  a Stage 6 executor only over counsel-gated transports with a valid record, a Stage 7 executor only with an agreed signer address, a
  probe, a policy-bound signer and a relay whose reduction_targets are the rail's pinned contracts; W3 at most one adapter claims the HL
  core-loop prefixes, and only with an explicit, unshared APEX_HOST_ID; W4 status files are exactly the paths apex/live/live_status_feeds
  reads (one writing process each); W5 every attempt of one HF deleverage carries one intent key, derived from the chain's confirmed
  nonce, never from caller-supplied nonces (no per-block / per-tick / per-in-flight-count key); W7 every pinned EVM contract has a
  reduction shape of ITS protocol on the signer (or the build is refused): a position that cannot be reduced is never buildable;
  W6 no builder fabricates a counsel record, a key, an address or a cap: each is the owner's input, passed through and checked.
FAILURE MODES  provider raises / unreadable -> None -> the consumer halts + RECONCILE_REQUIRED, FOREIGN_ORDER, HYPE holds, the
  deleverage stays lookup-first; signer sources disagree / unknown, a missing probe / policy / record / pin / host id, a relay that cannot
  prove the deleverage -> WiringRefused at build (never in an emergency); status write fails -> counted by the publisher, never raised
  into a send; crash -> nothing here holds state (consumers' journals do; the intent key is re-derived from the same inputs).
"""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Sequence, Tuple

from . import deribit_mt5_pred_transports as PT
from . import fleet_reconciler as fr
from . import hl_carry_and_fade_bridge as br
from . import live_signers as LS
from . import live_status_feeds as LSF
from . import live_ws_streams as W
from . import mainnet as MN
from . import onchain_relay_transports as R
from . import stage5_7_live_executors as S
from . import w60_wiring_providers as P
from .mainnet_fleet_wiring import DEFAULT_STATE_DIR as FLEET_STATE_DIR
from .mainnet_fleet_wiring import LIVE_MODES, MAINNET_MODE_ENV

LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "DISARMED_WIRING_UNWIRED"
STRICT_MAINNET_ONLY = True

DEFAULT_ROOT = Path(__file__).resolve().parents[2]      # == apex.app.data.ROOT, the root /api/live/* reads under
HOST_ID_ENV = "APEX_HOST_ID"
CORE_LOOP_RAIL = "HL_UNIVERSAL_PERP_HIP3"               # the core loop (apex/live/mainnet.py) trades on the Hyperliquid account
SEL_REPAY, SEL_WITHDRAW = R.SEL_AAVE_REPAY, R.SEL_AAVE_WITHDRAW                       # Aave v3 / HyperLend repay / withdraw
SEL_MORPHO_REPAY, SEL_MORPHO_WITHDRAW_COLLATERAL = R.SEL_MORPHO_REPAY, R.SEL_MORPHO_WITHDRAW_COLLATERAL
# The deleverage calls each protocol's position is reduced by: exactly the shapes relay I9 proves from the bytes. A protocol missing
# here (pendle, hlp_vault, any future one) has NO built-in reduction shape: it is never a reduction target or approval spender, and a
# rail pinning it is refused unless the owner supplies its proven shape (reduction_shapes).
REDUCTION_SHAPES: Mapping[str, Tuple[str, ...]] = {
    "aave_v3": (SEL_REPAY, SEL_WITHDRAW), "hyperlend": (SEL_REPAY, SEL_WITHDRAW),
    "morpho_blue": (SEL_MORPHO_REPAY, SEL_MORPHO_WITHDRAW_COLLATERAL),
    **{p: (S.SEL_DECREASE_LIQUIDITY, S.SEL_COLLECT) for p in S.EVM_CLMM_PROTOCOLS},
}
OPENING_ARM_ENVS = frozenset({S.STAGE5_ARM_ENV, S.STAGE6_ARM_ENV, S.STAGE7_ARM_ENV, R.EvmPrivateRelayTransport.ARM_ENV})
PROBE_METHODS = frozenset({"eth_chainId", "eth_getBlockByNumber", "eth_getTransactionCount", "eth_getTransactionReceipt"})
MAX_PROBE_HASHES = 64
_ADDR = re.compile(r"0x[0-9a-fA-F]{40}")
_SEL = re.compile(r"0x[0-9a-fA-F]{8}")
_HASH = re.compile(r"0x[0-9a-fA-F]{64}")
_QTY = re.compile(r"0x(?:0|[1-9a-fA-F][0-9a-fA-F]{0,63})")


class WiringRefused(ValueError):
    """A wiring the owner's rules forbid; .code is a stable code. Nothing was built."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def _env(env: Optional[Mapping[str, str]]) -> Mapping[str, str]:
    return os.environ if env is None else env


def live_mode(env: Optional[Mapping[str, str]] = None) -> bool:
    """True only when APEX_MAINNET_MODE is exactly one of the live mode names; anything else (unset, PAPER_SHADOW, " LIVE...") is not."""
    try:
        return _env(env).get(MAINNET_MODE_ENV) in LIVE_MODES
    except Exception:
        return False


def _root(root: Any) -> Path:
    return Path(DEFAULT_ROOT if root is None else root)


def status_paths(root: Any = None, env: Optional[Mapping[str, str]] = None) -> dict:
    """Every file (fleet_reconcile: the receipt's directory) the wired writers own, at exactly the path its /api/live/* reader opens,
    APEX_MAINNET_FLEET_STATE_DIR honoured the same way the reader honours it."""
    r = _root(root)
    return {"stage5_7": r / LSF.STAGE5_7_STATUS, "ws_health": r / LSF.WS_HEALTH_STATUS, "relay_fanout": r / LSF.RELAY_FANOUT_STATUS,
            "fleet_reconcile": fleet_state_dir(r, env)}


def fleet_state_dir(root: Any = None, env: Optional[Mapping[str, str]] = None) -> Path:
    """The reconciler's directory, fixed at build: APEX_MAINNET_FLEET_STATE_DIR when set (it must be ABSOLUTE: a relative one would put
    the writer's files under its own cwd and the /api/live reader would look under another, so it is refused), else ROOT/state/
    mainnet_fleet."""
    fleet_dir = str(_env(env).get(LSF.FLEET_DIR_ENV) or "").strip()
    if not fleet_dir:
        return _root(root) / FLEET_STATE_DIR
    d = Path(fleet_dir)
    if not d.is_absolute():
        raise WiringRefused("FLEET_STATE_DIR_NOT_ABSOLUTE")
    return d


def signed_arm_present() -> bool:
    """True only when apex.live.mainnet.armed() returns the ARMED record (signed, when arm_signed is on) and it was made on THIS host
    (mainnet.armed_elsewhere). Any error reads as not armed."""
    try:
        rec = MN.armed()
        return isinstance(rec, dict) and MN.armed_elsewhere(rec) is None
    except Exception:
        return False


class ReductionsOnlyEnv(Mapping):
    """A live view of the process env with every OPENING_ARM_ENVS flag hidden: the object it is handed can never open (its own flag
    reads unset), while proven reductions, which need no arming, still go."""

    def __init__(self, base: Mapping[str, str]) -> None:
        self._base = base

    def __getitem__(self, k: str) -> str:
        if k in OPENING_ARM_ENVS:
            raise KeyError(k)
        return self._base[k]

    def __iter__(self):
        return (k for k in list(self._base) if k not in OPENING_ARM_ENVS)

    def __len__(self) -> int:
        return sum(1 for _ in self)


def _send_env(env: Optional[Mapping[str, str]], require_signed_arm: Any, reductions_only: Any) -> Tuple[bool, Optional[Mapping[str, str]]]:
    """(build?, the env a send-capable object gets). Not a live mode: (False, None), nothing built. reductions_only: a
    ReductionsOnlyEnv (no signed ARMED needed: reductions are never blocked). Otherwise, with require_signed_arm, the signed ARMED record
    on this host is required (MAINNET_SIGNED_ARM_REQUIRED)."""
    if require_signed_arm is not True and require_signed_arm is not False:
        raise WiringRefused("REQUIRE_SIGNED_ARM_NOT_BOOL")
    if reductions_only is not True and reductions_only is not False:
        raise WiringRefused("REDUCTIONS_ONLY_NOT_BOOL")
    if not live_mode(env):
        return False, None
    if reductions_only:
        return True, ReductionsOnlyEnv(_env(env))
    if require_signed_arm and not signed_arm_present():
        raise WiringRefused("MAINNET_SIGNED_ARM_REQUIRED")
    return True, env


def check_separation(addresses: Iterable[Any], mainnet_cfg: Optional[Mapping[str, Any]] = None) -> None:
    """W62 I-4 three-plane isolation: no address a send-capable object binds may be on config.json forbidden_addresses (Intafaced's
    builder-fee address first). The list is read with mainnet.separation itself; a malformed list refuses (fail closed)."""
    cfg = MN.config() if mainnet_cfg is None else mainnet_cfg
    forbidden = cfg.get("forbidden_addresses", []) if isinstance(cfg, Mapping) else None
    if not MN.separation({"forbidden_addresses": forbidden})[0]:
        raise WiringRefused("FORBIDDEN_ADDRESSES_INVALID")
    for a in addresses:
        if isinstance(a, str) and a and not MN.separation({"forbidden_addresses": forbidden, "address": a})[0]:
            raise WiringRefused("FORBIDDEN_ADDRESS_IN_USE")


# ============================================================================================== Stage 5-6 executors
def _provider(build: Callable[[], Any], code: str) -> Any:
    try:
        return build()
    except Exception:
        raise WiringRefused(code) from None


def build_deribit_vol_executor(rail: Any, transport: Any, hedge_router: Any, *, hl_transport: Any,
                               env: Optional[Mapping[str, str]] = None, root: Any = None,
                               mainnet_cfg: Optional[Mapping[str, Any]] = None, require_signed_arm: bool = True,
                               reductions_only: bool = False, **kw: Any) -> Optional[S.DeribitVolLiveExecutor]:
    """Stage 5 with both position readers and its status board; None (nothing built) outside a live mode."""
    ok, env = _send_env(env, require_signed_arm, reductions_only)
    if not ok:
        return None
    hedge_reader = _provider(lambda: P.HLPerpPositionReader.from_transport(hl_transport), "HEDGE_POSITION_READER_UNAVAILABLE")
    check_separation([hedge_reader.user], mainnet_cfg)
    return S.DeribitVolLiveExecutor(rail, transport, hedge_router, env=env, hedge_position_reader=hedge_reader,
                                    option_position_reader=P.deribit_option_position_reader(transport),
                                    status_path=_root(root) / LSF.STAGE5_7_STATUS, **kw)


def check_counsel_eligibility(transport: Any, venue: str, today: Optional[date] = None) -> None:
    """W62 B2: an opening-capable prediction transport must enforce COUNSEL_ELIGIBILITY_REQUIRED itself, and the owner's counsel
    record its env names must validate now (same loader, same env the transport reads on every opening). Nothing is minted here."""
    tag = venue.upper()
    if getattr(transport, "NEEDS_ELIGIBILITY", None) is not True or getattr(transport, "VENUE", None) != venue:
        raise WiringRefused(f"{tag}_ELIGIBILITY_GATE_MISSING")
    try:
        PT.load_counsel_record(venue, transport._env_now(), today or datetime.now(timezone.utc).date())
    except PT.TransportBlocked as e:
        raise WiringRefused(f"{tag}_{e.reason}") from None
    except Exception:
        raise WiringRefused(f"{tag}_COUNSEL_RECORD_UNREADABLE") from None
    why = transport.block_reason("send")
    if why:
        raise WiringRefused(f"{tag}_TRANSPORT_BLOCKED", str(why)[:40])        # e.g. no HTTP client: no geoblock answer, no exit


def build_prediction_arb_executor(rail: Any, polymarket: Any, kalshi: Any, *, env: Optional[Mapping[str, str]] = None,
                                  root: Any = None, today: Optional[date] = None,
                                  mainnet_cfg: Optional[Mapping[str, Any]] = None, require_signed_arm: bool = True,
                                  reductions_only: bool = False, **kw: Any) -> Optional[S.PredictionArbLiveExecutor]:
    """Stage 6 whose share reader goes through the very transports it trades on; None outside a live mode; WiringRefused unless both
    transports are counsel-gated with a valid owner record (the Polymarket geoblock is then checked live on every opening)."""
    ok, env = _send_env(env, require_signed_arm, reductions_only)
    if not ok:
        return None
    check_counsel_eligibility(polymarket, PT.POLYMARKET_VENUE, today)
    check_counsel_eligibility(kalshi, PT.KALSHI_VENUE, today)
    check_separation([getattr(polymarket, "address", None), getattr(polymarket, "funder", None)], mainnet_cfg)
    return S.PredictionArbLiveExecutor(rail, polymarket, kalshi, env=env,
                                       position_reader=P.PredictionPositionReader(polymarket=polymarket, kalshi=kalshi),
                                       status_path=_root(root) / LSF.STAGE5_7_STATUS, **kw)


# ============================================================================================== Stage 7
def _addrs(xs: Any, code: str) -> Tuple[str, ...]:
    if isinstance(xs, (str, bytes)) or not isinstance(xs, (list, tuple, set, frozenset)) \
            or any(not isinstance(a, str) or not _ADDR.fullmatch(a) or int(a, 16) == 0 for a in xs):
        raise WiringRefused(code)
    return tuple(sorted({a.lower() for a in xs}))


def _owner_shapes(reduction_shapes: Any) -> Dict[str, Tuple[str, ...]]:
    """The owner's explicit reduction shapes for protocols WITHOUT a built-in one ({protocol: [selector, ...]}); each selector must be
    one relay I9 can carry on its reduction_allowlist (not a wrapper, not a selector with a built-in rule)."""
    if reduction_shapes is None:
        return {}
    if not isinstance(reduction_shapes, Mapping):
        raise WiringRefused("STAGE7_REDUCTION_SHAPES_INVALID")
    out: Dict[str, Tuple[str, ...]] = {}
    for proto, sels in reduction_shapes.items():
        if proto in REDUCTION_SHAPES:
            raise WiringRefused("STAGE7_REDUCTION_SHAPE_BUILT_IN", str(proto))
        if proto not in S.EVM_PROTOCOLS or isinstance(sels, (str, bytes)) or not isinstance(sels, (list, tuple, set, frozenset)) \
                or not sels or any(not isinstance(x, str) or not _SEL.fullmatch(x)
                                   or x.lower() in R.RULED_SELECTORS | R.WRAPPER_SELECTORS for x in sels):
            raise WiringRefused("STAGE7_REDUCTION_SHAPES_INVALID", str(proto)[:40])
        out[proto] = tuple(sorted({x.lower() for x in sels}))
    return out


def _stage7_plan(rail: Any, tokens: Sequence[str], reduction_shapes: Any = None) -> Tuple[Dict[str, Tuple[str, ...]],
                                                                                         Dict[str, Tuple[str, ...]],
                                                                                         Tuple[Tuple[str, str], ...]]:
    """(relay I9 reduction_targets, {contract: the deleverage selectors of ITS protocol}, the owner-shape (contract, selector) pairs the
    relay must carry on reduction_allowlist), all from the ONE source the executor checks: the rail's contract_allowlist pins.
    pools = the pinned lending contracts with a built-in shape (aave_v3, hyperlend, morpho_blue); position_managers = the CLMM NPMs.
    A pinned contract whose protocol has no built-in shape (pendle, hlp_vault) and no owner shape: STAGE7_PROTOCOL_NOT_REDUCIBLE."""
    pinned = getattr(rail, "_allow", None) or {}
    owner = _owner_shapes(reduction_shapes)
    calls: Dict[str, set] = {}
    pools: set = set()
    npms: set = set()
    extra: set = set()
    for proto in sorted(S.EVM_PROTOCOLS):
        addrs = {str(a).lower() for a in pinned.get(proto, ())}
        if not addrs:
            continue
        sels = REDUCTION_SHAPES.get(proto) or owner.get(proto)
        if not sels:
            raise WiringRefused("STAGE7_PROTOCOL_NOT_REDUCIBLE", proto)        # a position here could never be reduced
        for a in addrs:
            calls[a] = calls.get(a, set()) | set(sels)
        if proto in S.EVM_CLMM_PROTOCOLS:
            npms |= addrs
        elif proto in REDUCTION_SHAPES:
            pools |= addrs
        else:
            extra |= {(a, x) for a in addrs for x in sels}
    if not calls:
        raise WiringRefused("STAGE7_CONTRACT_ALLOWLIST_REQUIRED")
    toks = _addrs(tokens, "STAGE7_TOKENS_REQUIRED")
    if not toks:
        raise WiringRefused("STAGE7_TOKENS_REQUIRED")
    targets = {"pools": tuple(sorted(pools)), "position_managers": tuple(sorted(npms)), "tokens": toks}
    return targets, {a: tuple(sorted(v)) for a, v in sorted(calls.items())}, tuple(sorted(extra))


def stage7_reduction_targets(rail: Any, tokens: Sequence[str], reduction_shapes: Any = None) -> Dict[str, Tuple[str, ...]]:
    """relay I9 reduction_targets (_stage7_plan): the pinned lending pools with a built-in shape, the pinned NPMs, the owner's debt /
    collateral tokens. No pins, no tokens, or a pinned protocol that cannot be reduced: refused."""
    return _stage7_plan(rail, tokens, reduction_shapes)[0]


def _relay_kw(rail: Any, tokens: Sequence[str], foreign_signer_allowlist: Sequence[str], reduction_shapes: Any,
              kw: Mapping[str, Any]) -> dict:
    if "reduction_targets" in kw:
        raise WiringRefused("REDUCTION_TARGETS_FROM_RAIL_ONLY")
    targets, _, extra = _stage7_plan(rail, tokens, reduction_shapes)
    out = {**kw, "reduction_targets": targets, "foreign_signer_allowlist": list(foreign_signer_allowlist)}
    if extra:
        mine = kw.get("reduction_allowlist") or ()
        if isinstance(mine, (str, bytes)) or not isinstance(mine, (list, tuple, set, frozenset)):
            raise WiringRefused("REDUCTION_ALLOWLIST_INVALID")
        out["reduction_allowlist"] = sorted({tuple(str(x).lower() for x in v) for v in mine} | set(extra))
    return out


def build_stage7_relay(rail: Any, *, tokens: Sequence[str], env: Optional[Mapping[str, str]] = None,
                       foreign_signer_allowlist: Sequence[str] = (), reduction_shapes: Any = None, require_signed_arm: bool = True,
                       reductions_only: bool = False, **relay_kw: Any) -> Optional[R.EvmPrivateRelayTransport]:
    """The Stage 7 private relay with reduction_targets = the rail's pinned contracts (so its deleverage is a PROVEN reduction), the
    owner's shapes for protocols without a built-in one on its reduction_allowlist, and the owner's foreign_signer_allowlist (default
    empty). None outside a live mode."""
    ok, env = _send_env(env, require_signed_arm, reductions_only)
    if not ok:
        return None
    return R.EvmPrivateRelayTransport(env=env, **_relay_kw(rail, tokens, foreign_signer_allowlist, reduction_shapes, relay_kw))


def build_evm_fanout(rail: Any, *, tokens: Sequence[str], env: Optional[Mapping[str, str]] = None, root: Any = None,
                     foreign_signer_allowlist: Sequence[str] = (), reduction_shapes: Any = None, require_signed_arm: bool = True,
                     reductions_only: bool = False, **fanout_kw: Any) -> Optional[R.MultiBuilderRelayFanout]:
    """Ethereum multi-builder fanout, every leg with the same rail-derived reduction_targets and allowlist, publishing its status to
    /api/live/relay_fanout. None outside a live mode."""
    ok, env = _send_env(env, require_signed_arm, reductions_only)
    if not ok:
        return None
    fan = R.MultiBuilderRelayFanout.for_ethereum_builders(env=env, **_relay_kw(rail, tokens, foreign_signer_allowlist,
                                                                                  reduction_shapes, fanout_kw))
    return attach_relay_status(fan, root=root)


def stage7_signer_kwargs(rail: Any, *, tokens: Sequence[str], max_approval_amount: int,
                         extra_calls: Optional[Mapping[str, Iterable[str]]] = None, reduction_shapes: Any = None) -> dict:
    """The live_signers.STAGE7_SIGNER_REQUIRED_KWARGS for EvmEip1559Signer: allowed_calls = (token, approve) + every pinned contract's
    deleverage calls OF ITS PROTOCOL (REDUCTION_SHAPES; the owner's reduction_shapes for pendle / hlp_vault) + the owner's extra calls
    (openings, mint); approval_spenders = exactly those reducible contracts; max_approval_amount = the owner's figure sized to the
    book (no default: an 18-dec debt above 1e6 units exceeds live_signers' 1e24 default)."""
    if type(max_approval_amount) is not int or not 0 < max_approval_amount < 2 ** 128:
        raise WiringRefused("STAGE7_APPROVAL_CAP_REQUIRED")
    t, need, _ = _stage7_plan(rail, tokens, reduction_shapes)
    calls: Dict[str, set] = {}
    for to, sels in [*((a, (S.SEL_APPROVE,)) for a in t["tokens"]), *need.items(), *((extra_calls or {}).items())]:
        if isinstance(sels, (str, bytes)):
            raise WiringRefused("STAGE7_EXTRA_CALLS_INVALID")
        key = str(to).lower()
        calls[key] = calls.get(key, set()) | {str(x).lower() for x in sels}
    values = ({k: sorted(v) for k, v in sorted(calls.items())}, list(need), max_approval_amount)
    return dict(zip(LS.STAGE7_SIGNER_REQUIRED_KWARGS, values))


def _policy_problem(policy: Any, plan: Tuple[Mapping[str, Sequence[str]], Mapping[str, Sequence[str]], Any], cap: Any) -> Optional[str]:
    targets, need_calls, _ = plan
    if not isinstance(policy, LS.EvmCallPolicy):
        return "STAGE7_SIGNER_POLICY_REQUIRED"
    if policy.allow_any_call is not False:
        return "STAGE7_SIGNER_ALLOW_ANY_CALL"
    have = {(to.lower(), sel) for to, sel in policy.allowed_calls}
    need = {(a, S.SEL_APPROVE[2:]) for a in targets["tokens"]} | {(a, x[2:]) for a, sels in need_calls.items() for x in sels}
    if not need <= have:
        return "STAGE7_SIGNER_DELEVERAGE_CALLS_MISSING"                       # per protocol: a Morpho pool needs Morpho's calls
    if not set(need_calls) <= {a.lower() for a in policy.approval_spenders}:
        return "STAGE7_SIGNER_APPROVAL_SPENDERS_MISSING"
    if type(cap) is not int or policy.max_approval_amount != cap:
        return "STAGE7_SIGNER_APPROVAL_CAP_MISMATCH"
    return None


class Stage7TxSigner:
    """The executor's tx_signer over a policy-bound EvmEip1559Signer: EvmTx -> {"raw_tx", "tx_hash"}. The key stays in the signer."""

    def __init__(self, signer: Any) -> None:
        if not isinstance(signer, LS.EvmEip1559Signer):
            raise WiringRefused("STAGE7_EVM_SIGNER_REQUIRED")
        self._signer = signer

    @property
    def address(self) -> str:
        return self._signer.address

    @property
    def call_policy(self) -> LS.EvmCallPolicy:
        return self._signer.call_policy

    def __call__(self, tx: S.EvmTx) -> Dict[str, str]:
        s = self._signer.sign_transaction({"type": 2, "chainId": tx.chain_id, "nonce": tx.nonce, "to": tx.to, "value": tx.value_wei,
                                           "data": tx.data, "gas": tx.gas_limit, "maxFeePerGas": tx.max_fee_per_gas_wei,
                                           "maxPriorityFeePerGas": tx.max_priority_fee_per_gas_wei})
        return {"raw_tx": s.raw_tx, "tx_hash": s.tx_hash}


def _qty(v: Any) -> int:
    if not isinstance(v, str) or not _QTY.fullmatch(v):
        raise ValueError("RPC_QUANTITY_INVALID")
    return int(v, 16)


class EvmChainProbe:
    """Stage 7 chain_probe (W62 A-2), read-only: only PROBE_METHODS ever leave the process, over the same pinned-DNS HTTPS path and
    SSRF guard as the relay. One answer is bound to one block: the nonce is read AT the head block it reports (read_block ==
    head_block); the chain id is the node's own eth_chainId (the executor rejects another chain); the address is echoed. A receipt
    seen after that block still counts as "maybe landed" (safe side). Anything odd raises, which the executor reads as unknown."""

    def __init__(self, rpc_url: str, allowed_hosts: Sequence[str], *, allow_network: bool = False, poster: Optional[R.Poster] = None,
                 timeout_s: int = 10, test_allow_private_hosts: bool = False) -> None:
        if allow_network is not True and allow_network is not False:
            raise WiringRefused("ALLOW_NETWORK_NOT_BOOL")
        if test_allow_private_hosts is True and poster is None:
            raise WiringRefused("TEST_PRIVATE_HOSTS_REQUIRE_MOCK_POSTER")
        if isinstance(allowed_hosts, (str, bytes)) or type(timeout_s) is not int or not 1 <= timeout_s <= 60:
            raise WiringRefused("CHAIN_PROBE_CONFIG_INVALID")
        self.endpoint = R.validate_relay_url(rpc_url, frozenset(str(h).lower() for h in allowed_hosts),
                                             allow_private_for_tests=test_allow_private_hosts is True)
        self.allow_network, self._poster, self._timeout_s = allow_network, poster, timeout_s

    @classmethod
    def from_relay(cls, relay: Any, **kw: Any) -> "EvmChainProbe":
        """The relay's own balance RPC (already host-allowlisted) as the read path."""
        ep = relay.balance_rpc
        return cls(ep.url, [ep.host], **kw)

    def _rpc(self, method: str, params: list) -> Any:
        if method not in PROBE_METHODS:
            raise R.TransportBlocked("METHOD_FORBIDDEN", method)
        if self.allow_network is not True:
            raise R.TransportBlocked("NETWORK_NOT_ALLOWED")
        body = R.canonical_json(R.rpc_payload(method, params))
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        status, raw = (self._poster(self.endpoint.url, body, headers) if self._poster is not None
                       else R.https_post_pinned(self.endpoint.url, body, headers, self._timeout_s))
        if type(status) is not int or status != 200:
            raise R.TransportBlocked("HTTP_STATUS")
        reply = R.parse_reply(raw)
        if not isinstance(reply, dict) or reply.get("error") is not None or "result" not in reply:
            raise R.TransportBlocked("MALFORMED_REPLY")
        return reply["result"]

    def __call__(self, req: Mapping[str, Any]) -> Dict[str, Any]:
        address, hashes = req.get("address"), req.get("tx_hashes", [])
        if not (isinstance(address, str) and _ADDR.fullmatch(address)) or not isinstance(hashes, list) \
                or len(hashes) > MAX_PROBE_HASHES or any(not (isinstance(h, str) and _HASH.fullmatch(h)) for h in hashes):
            raise ValueError("PROBE_REQUEST_INVALID")
        chain_id = _qty(self._rpc("eth_chainId", []))
        blk = self._rpc("eth_getBlockByNumber", ["latest", False])
        if not isinstance(blk, Mapping):
            raise ValueError("BLOCK_MALFORMED")
        head, ts = _qty(blk.get("number")), _qty(blk.get("timestamp"))
        nonce = _qty(self._rpc("eth_getTransactionCount", [address.lower(), hex(head)]))
        receipts: Dict[str, bool] = {}
        for h in hashes:
            r = self._rpc("eth_getTransactionReceipt", [h])
            if r is not None and not (isinstance(r, Mapping) and str(r.get("transactionHash", "")).lower() == h.lower()):
                raise ValueError("RECEIPT_MALFORMED")
            receipts[h] = r is not None
        return {"chain_id": chain_id, "address": address.lower(), "head_block": head, "read_block": head, "head_timestamp": ts,
                "nonce": nonce, "receipts": receipts}


def build_defi_clmm_executor(rail: Any, relay: Any, *, tx_signer: Any, eth_call_simulator: Any, chain_probe: Any,
                             tokens: Sequence[str], max_approval_amount: int, configured_signer: Optional[str] = None,
                             env: Optional[Mapping[str, str]] = None, root: Any = None,
                             mainnet_cfg: Optional[Mapping[str, Any]] = None, reduction_shapes: Any = None,
                             require_signed_arm: bool = True, reductions_only: bool = False,
                             **kw: Any) -> Optional[S.DefiClmmYieldLiveExecutor]:
    """Stage 7, every W62 requirement checked at build: the relay's reduction_targets are the rail's pinned contracts (and the owner's
    shapes for protocols without a built-in one are on its reduction_allowlist) and it may use the network; a network-enabled
    EvmChainProbe; a signer whose call policy covers each pinned contract's deleverage OF ITS PROTOCOL with approval_spenders = those
    contracts and exactly the owner's approval cap; the one signer address every source agrees on, none forbidden; the executor's
    own boot proof of the deleverage shapes. Any gap: WiringRefused, nothing built. None outside a live mode."""
    ok, env = _send_env(env, require_signed_arm, reductions_only)
    if not ok:
        return None
    plan = _stage7_plan(rail, tokens, reduction_shapes)
    targets, _, extra = plan
    have = getattr(relay, "reduction_targets", None)
    if not isinstance(have, Mapping) or {k: frozenset(v) for k, v in targets.items()} != {k: frozenset(v) for k, v in have.items()}:
        raise WiringRefused("RELAY_REDUCTION_TARGETS_MISMATCH")
    if not set(extra) <= set(getattr(relay, "reduction_allowlist", None) or ()):
        raise WiringRefused("RELAY_OWNER_REDUCTION_SHAPE_MISSING")              # the relay could not prove that deleverage
    try:
        net = relay.posture().get("allow_network") is True
    except Exception:
        net = False
    if not net:
        raise WiringRefused("RELAY_NETWORK_DISABLED")                          # its deleverage could never leave the process
    if not isinstance(chain_probe, EvmChainProbe):
        raise WiringRefused("CHAIN_PROBE_REQUIRED")
    if chain_probe.allow_network is not True:
        raise WiringRefused("CHAIN_PROBE_NETWORK_DISABLED")
    why = _policy_problem(getattr(tx_signer, "call_policy", None), plan, max_approval_amount)
    if why:
        raise WiringRefused(why)
    addr, why = P.resolve_signer_address(tx_signer, relay, configured_signer)
    if addr is None:
        raise WiringRefused(why)
    check_separation([addr, getattr(relay, "sender_address", None)], mainnet_cfg)
    try:
        return S.DefiClmmYieldLiveExecutor(rail, relay, tx_signer=tx_signer, eth_call_simulator=eth_call_simulator, env=env,
                                           signer_address=addr, chain_probe=chain_probe,
                                           status_path=_root(root) / LSF.STAGE5_7_STATUS, **kw)
    except S.ExecutorConfigError as e:
        raise WiringRefused("STAGE7_EXECUTOR_BOOT_REFUSED", str(e)[:120]) from None


def deleverage_intent_key(chain_id: int, signer: str, protocol: str, contract: str, nonce: int) -> str:
    """One key per (chain, signer, position, the signer's CONFIRMED on-chain nonce). While an attempt is in flight the confirmed nonce
    does not move, so every retry keeps the key (and the executor pins the expired attempt's nonces); once one lands the nonce moves
    and the next emergency is a new key."""
    body = f"apex.w62.deleverage|{chain_id}|{str(signer).lower()}|{protocol}|{str(contract).lower()}|{nonce}"
    return "hfd." + hashlib.sha256(body.encode("utf-8", "surrogatepass")).hexdigest()[:40]


def stage7_confirmed_nonce(executor: Any) -> int:
    """The signer's confirmed nonce from the executor's own chain_probe: read at the head block it reports, for this chain id and this
    signer. Anything else (no probe, no signer, an error, an unbound or malformed answer): CHAIN_PROBE_NONCE_UNAVAILABLE, never a
    fallback to the plan's nonces."""
    probe, addr, chain_id = getattr(executor, "_chain_probe", None), getattr(executor, "signer_address", None), \
        getattr(executor, "chain_id", None)
    if not callable(probe) or not (isinstance(addr, str) and _ADDR.fullmatch(addr)) or type(chain_id) is not int:
        raise WiringRefused("CHAIN_PROBE_NONCE_UNAVAILABLE")
    try:
        ans = probe({"chain_id": chain_id, "address": addr.lower(), "tx_hashes": []})
    except Exception:
        raise WiringRefused("CHAIN_PROBE_NONCE_UNAVAILABLE") from None
    if not isinstance(ans, Mapping) or type(ans.get("chain_id")) is not int or ans["chain_id"] != chain_id \
            or not isinstance(ans.get("address"), str) or ans["address"].lower() != addr.lower() \
            or type(ans.get("head_block")) is not int or ans.get("read_block") != ans["head_block"] \
            or type(ans.get("read_block")) is not int or type(ans.get("nonce")) is not int or ans["nonce"] < 0:
        raise WiringRefused("CHAIN_PROBE_NONCE_UNAVAILABLE")
    return ans["nonce"]


def stage7_deleverage(executor: S.DefiClmmYieldLiveExecutor, telemetry: S.HealthTelemetry, plan: S.DeleveragePlan) -> Any:
    """check_and_deleverage with the key derived from the CONFIRMED nonce (stage7_confirmed_nonce) in place of whatever key the caller
    set. The plan must start at that nonce: a plan built past in-flight attempts (n+2 while attempt 0 holds n, n+1) would otherwise
    be a new key with no journal history, and both bundles could land. A plan at another nonce, or no confirmed nonce, is refused
    (PLAN_NONCE_NOT_CONFIRMED / CHAIN_PROBE_NONCE_UNAVAILABLE) after the executor's HALT latch: nothing is signed, and the earlier
    attempt answers lookup-first through the same key. Healthy telemetry is the executor's NO_ACTION (no chain read). A plan whose
    nonces cannot be read goes with no key: the executor refuses it itself (TX_* before DELEVERAGE_INTENT_KEY_REQUIRED)."""
    if not executor.hf_triggers(telemetry):
        return executor.check_and_deleverage(telemetry, plan)
    if not isinstance(plan, S.DeleveragePlan) or not isinstance(telemetry, S.HealthTelemetry):
        return executor.check_and_deleverage(telemetry, plan)                  # PLAN_INVALID, the executor's own refusal
    try:
        nonces = [tx.nonce for tx in plan.txs]
    except Exception:
        nonces = []
    if not nonces or not all(type(n) is int and n >= 0 for n in nonces):
        return executor.check_and_deleverage(telemetry, replace(plan, intent_key=""))
    key: Optional[str] = None
    confirmed: Optional[int] = None
    try:
        confirmed = stage7_confirmed_nonce(executor)
        key = deleverage_intent_key(executor.chain_id, executor.signer_address, telemetry.protocol, telemetry.contract, confirmed)
        code = None if min(nonces) == confirmed else "PLAN_NONCE_NOT_CONFIRMED"
    except WiringRefused as e:
        code = e.code
    if code is None and key is not None:
        return executor.check_and_deleverage(telemetry, replace(plan, intent_key=key))
    why = tuple(executor.hf_triggers(telemetry))
    executor.halt("HF_EMERGENCY")                                             # no new risk, as check_and_deleverage would
    return S.DefiReceipt(str(code), (str(code), "LOOKUP_FIRST"), triggered_by=why,
                         transport_result={"intent_key": key, "confirmed_nonce": confirmed, "plan_nonce": min(nonces),
                                           "broadcast": False})


def rebalance_with_expected_out(executor: S.DefiClmmYieldLiveExecutor, pos: S.ClmmPosition, plan: S.RebalancePlan, *,
                                sqrt_price_x96: Optional[int] = None) -> Any:
    """The rebalance with expected_amounts_out computed from its own decreaseLiquidity calldata. Unknown: the plan goes as it came
    (expected_amounts_out None) and the executor refuses it itself, so the refusal is the consumer's, never a wiring guess."""
    bound = P.with_expected_amounts_out(pos, plan, sqrt_price_x96=sqrt_price_x96)
    if bound is None and isinstance(plan, S.RebalancePlan):
        bound = replace(plan, expected_amounts_out=None)          # a caller-supplied expectation is never trusted in its place
    return executor.rebalance_clmm_position(pos, bound if bound is not None else plan)


# ============================================================================================== fleet reconciler
def core_host_id(env: Optional[Mapping[str, str]] = None) -> str:
    """The explicit APEX_HOST_ID (never the hostname fallback), refused when unset or a shared default."""
    h = str(_env(env).get(HOST_ID_ENV) or "").strip()
    if not h or h.lower() in P.SHARED_HOST_IDS:
        raise WiringRefused("APEX_HOST_ID_REQUIRED_UNIQUE")
    return h


def _host(env: Optional[Mapping[str, str]]) -> Optional[str]:
    return str(_env(env).get(HOST_ID_ENV) or "").strip() or None


def rail_adapter(rail: str, *, read_positions: Callable[[], Iterable[Any]], read_open_orders: Callable[[], Iterable[Any]],
                 known_ids: Optional[Callable[[], Iterable[str]]], core_loop: bool = False, lookup: Any = None, cancel: Any = None,
                 unwind: Any = None, legacy_stop_ids: Optional[Callable[[], Iterable[str]]] = None,
                 env: Optional[Mapping[str, str]] = None, **tolerances: Any) -> fr.RailAdapter:
    """A RailAdapter whose owns() is CloidOwnership. cancel / unwind (the only callables that send) are dropped outside a live mode:
    an owned orphan is then ORPHAN_CANCEL_FAILED and the rail halts, never cancelled by a disarmed process. They are reductions
    (cancel an orphan, unwind an owned position), so require_signed_arm never applies to them."""
    if core_loop is not True and core_loop is not False:
        raise WiringRefused("CORE_LOOP_MUST_BE_BOOL")
    if core_loop and rail != CORE_LOOP_RAIL:
        raise WiringRefused("CORE_LOOP_PREFIXES_HL_RAIL_ONLY")
    host = core_host_id(env) if core_loop else _host(env)
    owns = P.CloidOwnership(rail, known_ids=known_ids, hl_core_prefixes=core_loop, host=host, legacy_stop_ids=legacy_stop_ids)
    live = live_mode(env)
    return fr.RailAdapter(rail=rail, read_positions=read_positions, read_open_orders=read_open_orders, lookup=lookup,
                          cancel=cancel if live else None, unwind=unwind if live else None, owns=owns, **tolerances)


def build_fleet_reconciler(adapters: Sequence[fr.RailAdapter], *, root: Any = None, env: Optional[Mapping[str, str]] = None,
                           **kw: Any) -> fr.FleetReconciler:
    """The reconciler over the wired adapters; its receipt and RAIL_HALT_<rail> / RAIL_HOLD_<rail> files under ROOT/state/mainnet_fleet
    (the launcher's dir, MainnetRailHandler's and the /api/live reader's)."""
    core = [a for a in adapters if isinstance(getattr(a, "owns", None), P.CloidOwnership) and a.owns.hl_core_prefixes]
    if len(core) > 1:
        raise WiringRefused("CORE_LOOP_PREFIXES_ON_MORE_THAN_ONE_ADAPTER")
    if any(not isinstance(getattr(a, "owns", None), P.CloidOwnership) for a in adapters):
        raise WiringRefused("ADAPTER_OWNS_NOT_CLOID_OWNERSHIP")
    return fr.FleetReconciler(fleet_state_dir(root, env), adapters=adapters, **kw)


def opening_size(reconciler: fr.FleetReconciler, rail: str, size: Any, *, now_ms: int) -> Tuple[Decimal, str]:
    """(the size an opening may use, reason): size x opening_clip (1 when clear, 0.25 while the rail's slippage breaker is HALF_OPEN,
    0 otherwise). The one gate a reduced-size caller uses (W62 #565): never opening_allowed or the RAIL_HALT / RAIL_HOLD files alone.
    Reductions never ask (reduction_allowed is always True). A float / bool / non-finite size opens nothing."""
    if isinstance(size, bool) or not isinstance(size, (int, Decimal)) or (isinstance(size, Decimal) and not size.is_finite()) \
            or size < 0:
        return Decimal(0), "SIZE_INVALID"
    clip, why = reconciler.opening_clip(rail, now_ms=now_ms)
    return Decimal(size) * clip, why


def stop_intents(stops_state_dir: Optional[Path], env: Optional[Mapping[str, str]] = None) -> tuple:
    return P.exch_stops_intents(stops_state_dir, _host(env))


def reconcile_boot(reconciler: fr.FleetReconciler, expected: Sequence[Any] = (), pending: Sequence[Any] = (), *, now_ms: int,
                   stops_state_dir: Optional[Path], env: Optional[Mapping[str, str]] = None) -> dict:
    return reconciler.reconcile_boot(expected, pending, now_ms=now_ms, intents=stop_intents(stops_state_dir, env))


def reconcile_periodic(reconciler: fr.FleetReconciler, expected: Sequence[Any] = (), pending: Sequence[Any] = (), *, now_ms: int,
                       stops_state_dir: Optional[Path], env: Optional[Mapping[str, str]] = None) -> dict:
    return reconciler.reconcile_periodic(expected, pending, now_ms=now_ms, intents=stop_intents(stops_state_dir, env))


# ============================================================================================== live WS streams
def ws_state_cache(*, root: Any = None, **kw: Any) -> W.LiveVenueStateCache:
    return W.LiveVenueStateCache(status_path=_root(root) / LSF.WS_HEALTH_STATUS, **kw)


def okx_runner(cache: W.LiveVenueStateCache, url: Any, ct_val: P.OkxCtValProvider, inst_ids: Iterable[str], *,
               allow_network: bool = False, **kw: Any) -> W.MainnetWsStreamRunner:
    """OKX connection whose parser turns linear contract sizes into base units; an id the provider does not know is left out of the
    map, so its fills stay in contracts (cum_filled_qty None), never a guessed size."""
    if not isinstance(ct_val, P.OkxCtValProvider):
        raise WiringRefused("OKX_CT_VAL_PROVIDER_REQUIRED")
    parser = W.make_parser(W.OKX, ct_val=ct_val.ct_val_map(list(inst_ids)))
    return W.MainnetWsStreamRunner(cache, W.OKX, url, parser=parser, allow_network=allow_network, **kw)


def binance_user_stream_runner(cache: W.LiveVenueStateCache, listen_key_url: P.BinanceListenKeyUrl, *, allow_network: bool = False,
                               **kw: Any) -> W.MainnetWsStreamRunner:
    """Binance USD-M user stream; the URL (with a renewed listen key) is resolved at every connect and never stored."""
    if not isinstance(listen_key_url, P.BinanceListenKeyUrl):
        raise WiringRefused("BINANCE_LISTEN_KEY_URL_REQUIRED")
    return W.MainnetWsStreamRunner(cache, W.BINANCE, listen_key_url, market=W.PERP, allow_network=allow_network, **kw)


# ============================================================================================== relay fanout
def attach_relay_status(fanout: Any, *, root: Any = None) -> Any:
    """Opt a caller-built MultiBuilderRelayFanout into /api/live/relay_fanout. Builds nothing that sends."""
    fanout.publish_status_to(_root(root) / LSF.RELAY_FANOUT_STATUS)
    return fanout


# ============================================================================================== HL carry bridge
def with_spot_held_frac(inp: br.BridgeInputs, reader: P.HypeSpotHeldFracReader) -> br.BridgeInputs:
    """The inputs with spot_held_frac read NOW: HYPE spot x the HYPE quote's mid / carry capital. No HYPE quote, no carry capital, or
    an unreadable spot: None (the HYPE hedge holds), never 0 and never last cycle's value."""
    q = inp.quotes.get(P.HYPE) if isinstance(inp.quotes, Mapping) else None
    cap = inp.capital_usd.get(br.CARRY_STRATEGY_ID) if isinstance(inp.capital_usd, Mapping) else None
    try:
        frac = reader(q.mid, cap) if isinstance(q, br.Quote) else None
    except Exception:
        frac = None
    return replace(inp, spot_held_frac=frac)


class CarryPlanner:
    """One bridge cycle: positions + positions_ms from the caller's venue-reconciled position read (W62 A-10 B8: the strategy's own
    signed qty per symbol, every fill of it, a lost answer included, and this machine's wall ms of the venue read), spot_held_frac read
    now. An unreadable or malformed position read leaves the caller's positions with positions_ms None: the bridge then holds a stuck
    reduction and alerts instead of escalating it (never a read time it did not see)."""

    def __init__(self, bridge: Any, spot_reader: P.HypeSpotHeldFracReader,
                 positions_reader: Callable[[], Tuple[Mapping[str, Mapping[str, Decimal]], int]]) -> None:
        self.bridge, self.spot_reader, self.positions_reader = bridge, spot_reader, positions_reader

    def plan(self, inp: br.BridgeInputs, flags: br.BridgeFlags, now_ms: int) -> Any:
        positions, read_ms = inp.positions, None
        try:
            got = self.positions_reader()
            if isinstance(got, tuple) and len(got) == 2 and isinstance(got[0], Mapping) and type(got[1]) is int:
                positions, read_ms = got
        except Exception:
            pass
        return self.bridge.plan(with_spot_held_frac(replace(inp, positions=positions, positions_ms=read_ms), self.spot_reader),
                                flags, now_ms)


def build_carry_planner(bridge: Any, *, spot_reader: Any, positions_reader: Any) -> CarryPlanner:
    """Refused at build without a bridge, a HypeSpotHeldFracReader or a venue-reconciled positions reader."""
    if not callable(getattr(bridge, "plan", None)):
        raise WiringRefused("BRIDGE_REQUIRED")
    if not isinstance(spot_reader, P.HypeSpotHeldFracReader):
        raise WiringRefused("HYPE_SPOT_READER_REQUIRED")
    if not callable(positions_reader):
        raise WiringRefused("BRIDGE_POSITIONS_READER_REQUIRED")
    return CarryPlanner(bridge, spot_reader, positions_reader)


__all__ = [
    "CORE_LOOP_RAIL", "CarryPlanner", "DEFAULT_ROOT", "EXECUTION_MODE", "EvmChainProbe", "HOST_ID_ENV", "LIVE_ORDER_CAPABLE",
    "OPENING_ARM_ENVS", "PROBE_METHODS", "REDUCTION_SHAPES", "ReductionsOnlyEnv", "STRICT_MAINNET_ONLY", "Stage7TxSigner",
    "WiringRefused", "attach_relay_status", "binance_user_stream_runner", "build_carry_planner", "build_defi_clmm_executor",
    "build_deribit_vol_executor", "build_evm_fanout", "build_fleet_reconciler", "build_prediction_arb_executor",
    "build_stage7_relay", "check_counsel_eligibility", "check_separation", "core_host_id", "deleverage_intent_key",
    "fleet_state_dir", "live_mode", "okx_runner", "opening_size", "rail_adapter", "rebalance_with_expected_out", "reconcile_boot",
    "reconcile_periodic", "signed_arm_present", "stage7_confirmed_nonce", "stage7_deleverage", "stage7_reduction_targets",
    "stage7_signer_kwargs", "status_paths", "stop_intents", "with_spot_held_frac", "ws_state_cache",
]

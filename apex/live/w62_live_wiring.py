"""Wave 62 B14 (Lane B): the wiring that hands the Wave 60 fail-closed hooks their Wave 61 providers and the Wave 61 status writers
their status_path. DISARMED. HELD FOR OWNER APPROVAL. NO LIVE ENTRY POINT IMPORTS THIS MODULE.

No runner constructs the Stage 5-7 executors, the fleet reconciler, the WS stream runners or the HL carry bridge today, so this is
their composition root: a runner the owner later arms calls these builders instead of the bare constructors, and every hook is filled.

  build_deribit_vol_executor    hedge_position_reader = HLPerpPositionReader(HL transport), option_position_reader = the Deribit
                                transport's private/get_position, status_path = ROOT/state/live/stage5_7_status.json
  build_prediction_arb_executor position_reader = PredictionPositionReader over the SAME Polymarket / Kalshi transports, status_path
  build_defi_clmm_executor      signer_address = resolve_signer_address(...) (refused to build on None), status_path
  rebalance_with_expected_out   RebalancePlan.expected_amounts_out from the exact Uniswap V3 burn math (None: the plan goes unbound
                                and the executor refuses it, EXPECTED_AMOUNTS_OUT_INVALID)
  rail_adapter / build_fleet_reconciler / reconcile_boot / reconcile_periodic
                                RailAdapter.owns = CloidOwnership; hl_core_prefixes only on the one core-loop adapter (rail
                                HL_UNIVERSAL_PERP_HIP3, APEX_HOST_ID set and not shared); intents = this machine's exch_stops; receipts
                                under ROOT/state/mainnet_fleet (what /api/live/fleet_reconcile reads)
  ws_state_cache / okx_runner / binance_user_stream_runner
                                status_path = ROOT/state/live/ws_health.json; OKX parser ct_val from OkxCtValProvider; Binance USD-M
                                user stream URL = BinanceListenKeyUrl (resolved at every connect, key never stored)
  attach_relay_status           MultiBuilderRelayFanout.publish_status_to(ROOT/state/live/relay_fanout.json)
  with_spot_held_frac / plan_carry_cycle
                                BridgeInputs.spot_held_frac = HypeSpotHeldFracReader(HYPE mid, carry capital), read every cycle

ARMING (nothing here sets, flips or defaults any flag). An object that can SEND (an executor; a reconciler cancel / unwind callable) is
built only when the process-level arming act is present: APEX_MAINNET_MODE exactly LIVE_MAINNET_CANARY or LIVE_MAINNET_FULL
(mainnet_fleet_wiring). Without it the executor builders return None and the adapters carry no cancel / unwind: nothing that can
send exists. With it an executor still opens nothing until its own flag (APEX_STAGE5_DERIBIT_VOL_ARMED, APEX_STAGE6_PREDICTION_ARB_ARMED,
APEX_DEFI_YIELD_LIVE_ARMED), its rail's and its transport's flags are each exactly "1"; the per-executor flag is deliberately NOT a build
gate, so taking it away stops openings while flatten / exits / the health-factor deleverage watchdog stay alive (risk reductions are
never blocked). WS runners and the carry helpers are read-only and are built in any mode (the runners open nothing unless
allow_network is True; it defaults to False here).

STATE TRANSITIONS  mode env absent/other -> NOT_BUILT (None / no cancel) | mode env live -> BUILT(providers + status_path) -> the
  consumer's own gates decide every send. A provider answering unknown (None) reaches the consumer unchanged: it never becomes 0.
INVARIANTS  W1 nothing able to send is built without the mode env; W2 every built Stage 5-7 executor has its readers and a status_path,
  a Stage 7 executor only with an agreed signer address; W3 at most one adapter claims the HL core-loop prefixes, and only with an
  explicit, unshared APEX_HOST_ID; W4 status files are exactly the paths apex/live/live_status_feeds reads (one writing process each).
FAILURE MODES  provider raises / unreadable -> None -> the consumer halts + RECONCILE_REQUIRED, FOREIGN_ORDER, HYPE holds;
  signer sources disagree / unknown -> WiringRefused (no executor); host id missing or shared -> WiringRefused (no core adapter);
  status write fails -> counted by the publisher, never raised into a send; crash -> nothing here holds state (consumers' journals do).
"""
from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from . import fleet_reconciler as fr
from . import hl_carry_and_fade_bridge as br
from . import live_status_feeds as LSF
from . import live_ws_streams as W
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


class WiringRefused(ValueError):
    """A wiring the owner's rules forbid; the message is a stable code. Nothing was built."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _env(env: Optional[Mapping[str, str]]) -> Mapping[str, str]:
    return os.environ if env is None else env


def live_mode(env: Optional[Mapping[str, str]] = None) -> bool:
    """True only when APEX_MAINNET_MODE is exactly one of the live mode names; anything else (unset, PAPER_SHADOW, " LIVE...") is not."""
    try:
        return _env(env).get(MAINNET_MODE_ENV) in LIVE_MODES
    except Exception:
        return False


def status_paths(root: Any = None, env: Optional[Mapping[str, str]] = None) -> dict:
    """Every file (fleet_reconcile: the receipt's directory) the wired writers own, at exactly the path its /api/live/* reader opens,
    APEX_MAINNET_FLEET_STATE_DIR honoured the same way the reader honours it."""
    r = Path(DEFAULT_ROOT if root is None else root)
    fleet_dir = str(_env(env).get(LSF.FLEET_DIR_ENV) or "").strip()
    return {"stage5_7": r / LSF.STAGE5_7_STATUS, "ws_health": r / LSF.WS_HEALTH_STATUS, "relay_fanout": r / LSF.RELAY_FANOUT_STATUS,
            "fleet_reconcile": Path(fleet_dir) if fleet_dir else r / FLEET_STATE_DIR}


# ============================================================================================== Stage 5-7 executors
def _provider(build: Callable[[], Any], code: str) -> Any:
    try:
        return build()
    except Exception:
        raise WiringRefused(code) from None


def build_deribit_vol_executor(rail: Any, transport: Any, hedge_router: Any, *, hl_transport: Any,
                               env: Optional[Mapping[str, str]] = None, root: Any = None, **kw: Any) -> Optional[S.DeribitVolLiveExecutor]:
    """Stage 5 with both position readers and its status board; None (nothing built) outside a live mode."""
    if not live_mode(env):
        return None
    hedge_reader = _provider(lambda: P.HLPerpPositionReader.from_transport(hl_transport), "HEDGE_POSITION_READER_UNAVAILABLE")
    return S.DeribitVolLiveExecutor(rail, transport, hedge_router, env=env, hedge_position_reader=hedge_reader,
                                    option_position_reader=P.deribit_option_position_reader(transport),
                                    status_path=status_paths(root)["stage5_7"], **kw)


def build_prediction_arb_executor(rail: Any, polymarket: Any, kalshi: Any, *, env: Optional[Mapping[str, str]] = None,
                                  root: Any = None, **kw: Any) -> Optional[S.PredictionArbLiveExecutor]:
    """Stage 6 whose share reader goes through the very transports it trades on; None outside a live mode."""
    if not live_mode(env):
        return None
    return S.PredictionArbLiveExecutor(rail, polymarket, kalshi, env=env,
                                       position_reader=P.PredictionPositionReader(polymarket=polymarket, kalshi=kalshi),
                                       status_path=status_paths(root)["stage5_7"], **kw)


def build_defi_clmm_executor(rail: Any, relay: Any, *, tx_signer: Any, eth_call_simulator: Any, configured_signer: Optional[str] = None,
                             env: Optional[Mapping[str, str]] = None, root: Any = None, **kw: Any) -> Optional[S.DefiClmmYieldLiveExecutor]:
    """Stage 7 bound to the one signer address every source agrees on; WiringRefused when they disagree or none states one (the
    executor would otherwise fall back to a guess). None outside a live mode."""
    if not live_mode(env):
        return None
    addr, why = P.resolve_signer_address(tx_signer, relay, configured_signer)
    if addr is None:
        raise WiringRefused(why)
    return S.DefiClmmYieldLiveExecutor(rail, relay, tx_signer=tx_signer, eth_call_simulator=eth_call_simulator, env=env,
                                       signer_address=addr, status_path=status_paths(root)["stage5_7"], **kw)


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
    an owned orphan is then ORPHAN_CANCEL_FAILED and the rail halts, never cancelled by a disarmed process."""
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
    """The reconciler over the wired adapters, its receipt under ROOT/state/mainnet_fleet (the launcher's dir and the reader's)."""
    core = [a for a in adapters if isinstance(getattr(a, "owns", None), P.CloidOwnership) and a.owns.hl_core_prefixes]
    if len(core) > 1:
        raise WiringRefused("CORE_LOOP_PREFIXES_ON_MORE_THAN_ONE_ADAPTER")
    if any(not isinstance(getattr(a, "owns", None), P.CloidOwnership) for a in adapters):
        raise WiringRefused("ADAPTER_OWNS_NOT_CLOID_OWNERSHIP")
    return fr.FleetReconciler(status_paths(root, env)["fleet_reconcile"], adapters=adapters, **kw)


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
    return W.LiveVenueStateCache(status_path=status_paths(root)["ws_health"], **kw)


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
    fanout.publish_status_to(status_paths(root)["relay_fanout"])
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


def plan_carry_cycle(bridge: br.HlCarryAndFadeBridge, inp: br.BridgeInputs, flags: br.BridgeFlags, now_ms: int,
                     reader: P.HypeSpotHeldFracReader) -> br.BridgePlan:
    return bridge.plan(with_spot_held_frac(inp, reader), flags, now_ms)


__all__ = [
    "CORE_LOOP_RAIL", "DEFAULT_ROOT", "EXECUTION_MODE", "HOST_ID_ENV", "LIVE_ORDER_CAPABLE", "STRICT_MAINNET_ONLY", "WiringRefused",
    "attach_relay_status", "binance_user_stream_runner", "build_defi_clmm_executor", "build_deribit_vol_executor",
    "build_fleet_reconciler", "build_prediction_arb_executor", "core_host_id", "live_mode", "okx_runner", "plan_carry_cycle",
    "rail_adapter", "rebalance_with_expected_out", "reconcile_boot", "reconcile_periodic", "status_paths", "stop_intents",
    "with_spot_held_frac", "ws_state_cache",
]

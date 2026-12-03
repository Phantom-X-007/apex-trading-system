"""Read-only go-live evidence for the three APEX rollout stages.

Stage 1 scores are checklist completion, at 12.5 percentage points per
verified check. Capital is directional collateral in USD. Gas amounts are
planning reserves in USD and do not include solver bonds or infrastructure.
Atomic settlement limits principal exposure. Failed transactions can burn gas.

Wave 38-B splits each Stage 1 checklist in two. Five engineering gates (source,
fast path, atomic revert, hard lines, disarmed dry run) are evidence the repository
can produce alone, and a sealed ``pre_account_verification_receipt`` may supply
them. Three account-connection gates (private RPC, launch prerequisites, gas
reserve) need the owner's real credentials. No receipt can supply those three:
they are read only from the fleet audit's fresh operator evidence.

Use a fixed ``now_ms`` to reproduce a snapshot. Its SHA-256 covers sorted,
compact ASCII JSON with Decimal values encoded as strings and the seal omitted.
Upstream seals detect corruption and provide no authorization. All output text
comes from the catalog. Telemetry contributes only bounded typed evidence.
"""

from __future__ import annotations

import ast
import hashlib
import hmac
import json
import re
import stat
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any


SCHEMA = "apex.zero_collateral_golive.v1"
TARGET_CONTROL_CENTER_VERSION = "21.15.0"
PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"

_OFFLINE = "OFFLINE_NO_SNAPSHOT"
_UNVERIFIED = "UNVERIFIED"
_VERIFIED = "VERIFIED_SNAPSHOT"
_DAY_MS = 86_400_000
_HOUR_MS = 3_600_000
_RPC_MAX_AGE_MS = 120_000  # Same heartbeat window as zero_cap_fleet_ops.
_MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
_BYTECODE_SHA256 = "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642"
_CONTRACT = "contracts/ApexAtomicFlashExecutor.sol"
_RUST = "rust/apex-core/src/"
_RECEIPT = "pre_account_verification_receipt"
_OPERATOR_DRY_RUN = "OPERATOR_DRY_RUN"
_ENGINEERING_GATES = ("source_present", "production_fast_path_verified", "atomic_revert_evidence",
                      "hard_lines_evidence", "disarmed_dry_run_passed")
_ACCOUNT_GATES = ("runner_rpc_verified", "launch_prerequisites_verified", "gas_reserve_verified")

# filename stem -> schema, digest field, timestamp field
_SOURCES = {
    "fleet_live_audit": ("apex.fleet_live_audit.v1", "snapshot_sha256", "now_ms"),
    "solana_speed_stack": ("apex.solana_speed_stack.v1", "content_sha256", "now_ms"),
    "sui_ptb_engine": ("apex.sui_ptb_zero_contract_engine.v1", "plan_sha256", "evaluated_at_ms"),
    "felix_cdp_watcher": ("apex.felix_cdp_liquidation_watcher.v1", "report_sha256", "now_ms"),
    "firepit_preliq_evc": ("apex.firepit_preliq_evc_engine.v1", "report_sha256", "evaluated_at_ms"),
    "multichain_mev_venues": ("apex.multichain_mev_venue_scorer.v1", "content_sha256", "now_ms"),
    "zero_cap_meta_orchestrator": ("apex.zero_cap_meta_orchestrator.v1", "report_sha256", "evaluated_at_ms"),
    "venue_measurements": ("apex.venue_measurements_live.v1", "snapshot_sha256", "now_ms"),
    "max_profit_cherry_pick": ("apex.max_profit_cherry_pick.v1", "snapshot_sha256", "as_of_ms"),
    "strategy_performance_ledger": ("apex.strategy_performance_ledger.v1", "snapshot_sha256", "as_of_ms"),
    "total_estate_catalog": ("apex.total_estate_catalog.v1", "snapshot_sha256", "now_ms"),
    "universal_strategy_registry": ("apex.universal_strategy_registry.v1", "snapshot_sha256", "as_of_ms"),
    _RECEIPT: ("apex.pre_account_verification_receipt.v1", "snapshot_sha256", "observed_at_ms"),
}

_CORE_FILES = (
    "apex/live/mainnet.py", "apex/live/stack_testnet.py", "apex/live/stack_exec.py",
    "apex/live/hl_core_exec.py", "apex/live/order_gate.py", "apex/live/inflight.py",
    "apex/live/reconcile.py", "apex/live/exch_stops.py", "apex/live/dynamic.py",
    "apex/live/restart_on_boot.py", "apex/desk/execution.py", "apex/ratelimit.py",
    "apex/risk_guardrails.py", "apex/fsutil.py", "apex/fund/ledger.py", "apex/fund/ledger_verify.py",
)

_FLEET = {
    "mev_bot/hyperevm_ws_keeper.mjs": "ZERO_COLLATERAL",
    "sui_mev_bot/sui_keeper.mjs": "ZERO_COLLATERAL",
    "keepers_evm/keeper_runner.mjs": "ZERO_COLLATERAL",
    "evm_hidden_edges_bot/hidden_edges_runner.mjs": "ZERO_COLLATERAL",
    "univ4_fluid_bot/univ4_fluid_runner.mjs": "ZERO_COLLATERAL",
    "oracle_rebase_bot/oracle_rebase_runner.mjs": "ZERO_COLLATERAL_SHADOW",
    "pga_gas_optimizer/pga_runner.mjs": "FEE_TELEMETRY_SUPPORT",
    "sol_jito_bot/sol_jito_runner.mjs": "ZERO_COLLATERAL",
    "meme_jito_bot/meme_jito_runner.mjs": "FUNDED_SHADOW_STAGE_3",
    "stablecoin_depeg_bot/depeg_runner.mjs": "PASSIVE_WATCHDOG_STAGE_2",
    "hypercore_evm_arb/hypercore_arb_runner.mjs": "ZERO_COLLATERAL_SHADOW",
}


@dataclass(frozen=True)
class _System:
    system_id: str
    sources: tuple[str, ...]
    evidence_sources: tuple[str, ...]
    upside: str
    launch_gate: str
    gas_usd: str = "0"
    pending_state: str = EXECUTION_MODE
    rpc_needed: bool = True


_ATOMIC = (
    _System("ZC01_EVM_ATOMIC_FLASH_MEV", (
        _CONTRACT, "mev_bot/launch_lock.json", "mev_bot/multichain_evm_keeper.mjs",
        "mev_bot/deploy_executor.mjs", "mev_bot/hyperevm_ws_keeper.mjs",
    ), ("fleet_live_audit", "multichain_mev_venues"),
        "Atomic flash-loan spreads on Arbitrum, Base, Optimism, Ethereum and HyperEVM. "
        "Scale depends on executable liquidity, repayment fees and inclusion costs.",
        "Confirm the 18-file seal and pinned executor bytecode, then deploy or verify the executor on each approved chain.",
        "250", "NEEDS_CONTRACT_DEPLOY_AND_RPC"),
    _System("ZC02_SOLANA_ATOMIC_JITO_BAM_KAMINO", (
        "apex/strategies/solana_atomic_arb.py", "sol_jito_bot/sol_jito_runner.mjs",
        "sol_jito_bot/leader_tip_controller.mjs", "sol_jito_bot/unsigned_tx_verifier.mjs",
        "sol_jito_bot/lending_liq_scanner.mjs", _RUST + "solana_amm.rs",
    ), ("fleet_live_audit", "solana_speed_stack", "venue_measurements"),
        "Atomic Raydium, Orca, Meteora, PumpSwap and Phoenix spreads can use Kamino flash liquidity. "
        "The 20 ms BAM window, priority fees and landing rates determine realized edge.",
        "Confirm Jito BAM access, verify Kamino market fee at or below 1 bp, and prove the unsigned Solana relay path with Drift blocked.", "100"),
    _System("ZC03_SUI_ATOMIC_PTB_ENGINE", (
        "apex/sui_ptb_zero_contract_engine.py", "sui_mev_bot/ptb_builder.mjs",
        "sui_mev_bot/sui_keeper.mjs", _RUST + "multichain_amm.rs",
    ), ("fleet_live_audit", "sui_ptb_engine"),
        "DeepBook V3, Cetus, Bucket USDB and LST spreads can repay within a single PTB. "
        "The design needs zero custom contracts and pays SUI gas.",
        "Verify the DeepBook V3 fast path, Sui gRPC or GraphQL access and single-PTB repayment on current protocol objects.", "50"),
    _System("ZC04_HYPEREVM_LIQUIDATION_AND_COREWRITER", (
        "apex/felix_cdp_liquidation_watcher.py", "apex/firepit_preliq_evc_engine.py",
        "apex/strategies/hyperevm_arb.py", "scripts/run_hyperlend_keeper.py",
        "hypercore_evm_arb/precompile_reader.mjs", "deploy/ofa_intent_solver_router.mjs",
        _RUST + "multichain_amm.rs",
    ), ("fleet_live_audit", "felix_cdp_watcher", "firepit_preliq_evc", "multichain_mev_venues"),
        "Felix CDP, Firepit, Euler EVC and HyperLend expose protocol incentives and dislocations. "
        "CoreWriter and read-precompile opportunities require route-level settlement proof because HyperCore writes can be delayed.",
        "Verify flash-funded unwind and gas economics per route, and keep delayed CoreWriter settlement out of the atomic launch until proved.",
        "150", "NEEDS_CONTRACT_DEPLOY_AND_RPC"),
    _System("ZC05_CLEAN_OFA_INTENT_SOLVER", ("deploy/ofa_intent_solver_router.mjs",), ("fleet_live_audit",),
        "CoW Swap batches, UniswapX and Across intents, and MEV-Share backruns can earn settlement spreads. "
        "Select atomic, no-inventory routes and account for solver bonds or bridge exposure separately.",
        "Register with the relevant solver venues, verify bond and inventory requirements, and prove clean on-chain settlement for each eligible route.",
        "100", "NEEDS_SOLVER_REGISTRATION", False),
    _System("ZC06_DEFI_FLASH_LIQUIDATION_KEEPERS", (
        "apex/strategies/defi_liquidation_keeper.py", "mev_bot/morpho_scanner.mjs",
        "scripts/run_hyperlend_keeper.py", "evm_hidden_edges_bot/morpho_preliq_watcher.mjs",
        "keepers_evm/keeper_runner.mjs", "apex/firepit_preliq_evc_engine.py",
    ), ("fleet_live_audit", "firepit_preliq_evc", "multichain_mev_venues"),
        "Aave V3, Morpho, Compound, Euler and HyperLend can pay liquidation incentives. "
        "Only verified flash-funded repayment and unwind routes qualify for this stage.",
        "Verify supported deployment, borrower index freshness and fully funded flash repayment per protocol and chain.", "150"),
    _System("ZC07_ZERO_CAP_STANDALONE_BOT_FLEET", tuple(_FLEET) + ("deploy/soak_all_bots.mjs",),
        ("fleet_live_audit", "zero_cap_meta_orchestrator"),
        "Run zero-collateral scanners independently and use shared telemetry to compare net landed P&L against gas burn. "
        "Funded and passive fleet roles stay in their own rollout stages.",
        "Attach the ten-bot arb-ath parity and soak receipts, then verify the chain, restart and circuit breaker per eligible bot.", "250"),
)

_NEUTRAL = (
    _System("DN01_COLLATERAL_STACKING_YIELD_RAIL", ("apex/collateral_stacking_engine.py", "apex/treasury_yield_engine.py"), (),
            "Layer T-bills, sUSDe, HLP and Pendle PT only where eligibility and liquidity support zero added directional delta.",
            "Reconcile realized yield, haircuts, redemption terms and margin eligibility, then approve collateral and concentration limits."),
    _System("DN02_CROSS_VENUE_FUNDING_DISPERSION_CARRY", (
        "apex/funding_basis_engine.py", "apex/strategies/funding_dispersion_carry.py",
    ), (), "Match opposing HL, Binance, Bybit and OKX exposures to capture funding dispersion.",
            "Confirm compliant venue accounts, current funding schedules, paired fills, borrow and fees, and an owner-approved margin budget."),
    _System("DN03_SPOT_PERP_BASIS_AND_EUROPEAN_BOX", (
        "apex/strategies/spot_perp_basis.py", "apex/rates/usd_rate_map.py",
    ), (), "Compare net spot-perp cash-and-carry with R1 and R2 Deribit European box financing.",
            "Verify executable four-leg European box quotes, cash and margin requirements, and residual basis risk."),
    _System("DN04_STABLECOIN_PEG_AND_UPBIT_KIMCHI", (
        "apex/venue_measurement_recorders.py", "apex/strategies/peg_and_yield_arb.py", "stablecoin_depeg_bot/depeg_runner.mjs",
    ), ("venue_measurements",), "Compare HL peg deviations and the Upbit premium with executable fees, FX and settlement costs.",
            "Verify redemption and transfer routes and compliant KRW banking and exchange eligibility before any deployment."),
    _System("DN05_CENTER_BOOK_INTERNAL_CROSSING_POD", ("apex/center_book_netter_engine.py",), (),
            "Net overlapping proprietary pod flow before trading residual inventory externally.",
            "Reconcile internal fills and residuals in shadow and verify segregation, pricing and reject handling."),
)

_DIRECTIONAL = (
    _System("HA01_HL_MAINNET_CORE_16_FILES", _CORE_FILES, ("fleet_live_audit",),
            "The funded HL core uses the Weekend Fade and other registered sleeves under the existing OMS and risk caps.",
            "Verify paper evidence, recovery and a fresh mainnet dry run. Obtain owner sign-off for the specific pilot, risk limits and OMS switches."),
    _System("HA02_OOS_CHERRY_PICKED_MULTI_VERTICAL_META", (
        "apex/max_profit_cherry_pick_allocator.py", "apex/strategy_performance_ledger.py",
    ), ("max_profit_cherry_pick", "strategy_performance_ledger"),
            "Select 1h trend, funding, basis, BVOL VRP, unlock, macro ETF, TradFi/xyz and stat-arb sleeves by causal out-of-sample performance.",
            "Reconcile the individual and combined ledger and verify purged walk-forward, DSR, PBO, realistic costs and forward fills before promotion."),
    _System("HA03_PREDICTION_MARKETS_WEATHER_AND_EVENT_DESK", (
        "apex/prediction_arb_engine.py", "apex/weather_markets.py", "apex/ground_truth/thermal_and_onchain.py",
        "apex/fund/bubblemap_cluster_alpha.py", "apex/meme_shield.py", "meme_jito_bot/meme_jito_runner.mjs",
    ), ("venue_measurements",),
            "I2 Polymarket and Kalshi use public Open-Meteo forecasts. G2 on-chain thermal and M5 Bubblemap Meme Shield add event and exit risk context.",
            "Validate forecast availability, settlement rules, compliant trading access, causal OOS results and funded pilot limits."),
)


def _wire(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
                      allow_nan=False, default=str).encode("ascii")


def _seal(value: Any) -> str:
    return hashlib.sha256(_wire(value)).hexdigest()


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(_: str) -> None:
    raise ValueError("non-finite JSON number")


def _field(obj: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _count(value: Any, maximum: int = 1_000_000) -> int | None:
    return value if type(value) is int and 0 <= value <= maximum else None


def _decimal(value: Any) -> Decimal | None:
    if type(value) not in (str, int, Decimal) or len(str(value)) > 64:
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    if number.is_finite() and -24 <= number.as_tuple().exponent <= 10 and -10**12 <= number <= 10**12:
        return number
    return None


def _fresh(value: Any, now_ms: int, max_age_ms: int = _DAY_MS) -> bool:
    return type(value) is int and value > 0 and 0 <= now_ms - value <= max_age_ms


def _regular(path: Path) -> bool:
    """Reject aliases, special files and hard links before opening an allowlisted file."""
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and path.resolve(strict=True) == path


def _read_file(path: Path, limit: int) -> bytes:
    if not _regular(path):
        raise ValueError("aliased or non-regular file")
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError("oversized file")
    return data


def _read_snapshot(root: Path, name: str, now_ms: int) -> tuple[dict[str, Any], str]:
    schema, seal_field, clock = _SOURCES[name]
    try:
        raw = _read_file(root / f"{name}.json", _MAX_SNAPSHOT_BYTES)
        doc = json.loads(raw, object_pairs_hook=_object, parse_float=Decimal, parse_constant=_reject_constant)
        if not isinstance(doc, dict) or doc.get("schema") != schema:
            return {}, "SCHEMA_MISMATCH"
        if doc.get("paper_shadow_only") is not True or doc.get("live_order_capable") is not False:
            return {}, "POSTURE_MISMATCH"
        claimed = doc.pop(seal_field, None)
        if not isinstance(claimed, str) or not re.fullmatch(r"[0-9a-f]{64}", claimed):
            return {}, "INTEGRITY_MISMATCH"
        # Old producers may encode numeric JSON decimals. Verify their wire seal
        # using JSON's native types and retain the exact-decimal parse for projections.
        wire_doc = json.loads(raw)
        del wire_doc[seal_field]
        if not hmac.compare_digest(claimed, _seal(wire_doc)):
            return {}, "INTEGRITY_MISMATCH"
        # The pre-account receipt describes an operator dry run on a disarmed host.
        # Anything else under its schema is rejected rather than trusted.
        if name == _RECEIPT and (doc.get("provenance") != _OPERATOR_DRY_RUN or doc.get("disarmed") is not True):
            return {}, "POSTURE_MISMATCH"
        at_ms = doc.get(clock)
        if type(at_ms) is not int or not 0 < at_ms <= now_ms:
            return {}, "INVALID_TIMESTAMP"
        # Historical backtest windows retain their date and need forward evidence.
        # A historical report never clears a live market-data or runtime check.
        if name not in ("max_profit_cherry_pick", "strategy_performance_ledger") and not _fresh(at_ms, now_ms):
            return {}, "STALE"
        return doc, _VERIFIED
    except FileNotFoundError:
        return {}, _OFFLINE
    except (OSError, ValueError, InvalidOperation, RecursionError):
        return {}, "INVALID_OR_UNREADABLE"


def _exists(root: Path, relative: str) -> bool:
    try:
        return _regular(root / relative)
    except OSError:
        return False


def _assignments(root: Path, relative: str, numeric: tuple[str, ...] = ()) -> dict[str, str]:
    """Read literal assignment text with AST, preserving the spelling of decimals."""
    try:
        text = _read_file(root / relative, 2 * 1024 * 1024).decode("utf-8-sig")
        tree = ast.parse(text)
    except (OSError, SyntaxError, ValueError, RecursionError):
        return {}
    literals = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        targets = node.targets[0]
        values = node.value
        if isinstance(targets, ast.Name):
            if isinstance(values, ast.Constant) and type(values.value) is bool:
                literals[targets.id] = str(values.value)
            elif targets.id in numeric:
                literals[targets.id] = ast.get_source_segment(text, values)
        elif isinstance(targets, ast.Tuple) and isinstance(values, ast.Tuple):
            for target, value in zip(targets.elts, values.elts):
                if isinstance(target, ast.Name) and target.id in numeric:
                    literals[target.id] = ast.get_source_segment(text, value)
    return literals


def _source_checks(root: Path, system: _System) -> dict[str, bool]:
    return {path: _exists(root, path) for path in system.sources}


def _lock_evidence(root: Path, fleet: dict[str, Any]) -> dict[str, Any]:
    lock = fleet.get("mev_launch_lock")
    locked = _count(_field(lock, "locked_file_count"), 100)
    checked = _count(_field(lock, "checked_files"), 100)
    matches = False
    try:
        manifest = json.loads(_read_file(root / "mev_bot/launch_lock.json", 64 * 1024), object_pairs_hook=_object)
        contract = _read_file(root / _CONTRACT, 512 * 1024).replace(b"\r\n", b"\n")
        files = _field(manifest, "files")
        matches = (
            isinstance(files, dict) and len(files) == locked == checked == _field(manifest, "lockedFileCount")
            and locked >= 18 and _field(manifest, "schema") == "APEX_MEV_LAUNCH_LOCK_V2"
            and _field(manifest, "expectedBytecodeSha256") == _BYTECODE_SHA256
            and files.get(_CONTRACT) == hashlib.sha256(contract).hexdigest()
            and _field(lock, "status") == "VERIFIED" and _field(lock, "all_files_verified") is True
            and _field(lock, "bytecode_matches_pinned") is True
        )
    except (OSError, ValueError, RecursionError):
        pass
    return {
        "launch_lock_status": _VERIFIED if matches else _UNVERIFIED,
        "locked_files_reported": locked,
        "checked_files_reported": checked,
        "pinned_bytecode_sha12": _BYTECODE_SHA256[:12] if matches else None,
        "compiled_artifact_verified_in_audit": matches and _field(lock, "artifact") == "VERIFIED",
    }


def _fleet_evidence(root: Path, fleet: dict[str, Any]) -> dict[str, Any]:
    reports = _field(fleet, "standalone_fleet", "bots")
    rows = reports if isinstance(reports, list) else []
    bots = []
    for runner, role in _FLEET.items():
        bot_id = runner.split("/")[0]
        present = _exists(root, runner)
        matching = [r for r in rows if _field(r, "bot_id") == bot_id]
        disarmed = len(matching) == 1 and all(
            matching[0].get(key) is True for key in ("present", "runner_present", "armed_default_safe")
        ) and matching[0].get("posture") == "DISARMED_BOT_READY"
        bots.append({"bot_id": bot_id, "role": role, "runner_present": present,
                     "shipping_posture": "DISARMED" if present and disarmed else _UNVERIFIED})
    return {
        "bots": bots,
        "bots_present": sum(b["runner_present"] for b in bots),
        "disarmed_defaults_verified": sum(b["shipping_posture"] == "DISARMED" for b in bots),
        "arb_ath_parity": {"expected_bots": 10, "status": _UNVERIFIED},
        "soak_test_receipt": {"reported_test_target": 468, "status": _UNVERIFIED},
    }


def _atomic_evidence(root: Path, docs: dict[str, dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    fleet = docs["fleet_live_audit"]
    rust = fleet.get("rust_hot_path")
    node_napi_loaded = bool(
        _field(rust, "node_napi_loaded") is True
        or _field(rust, "napi_fleet_wiring", "node_napi_loaded") is True
    )
    local_fast = {
        "active_rust_kernels": _count(_field(rust, "active_rust_kernels_count"), 100),
        "total_rust_kernels": _count(_field(rust, "total_kernels_count"), 100),
        "hot_path_wired_in_audit": _field(rust, "hot_path_wired") is True,
        "node_napi_loaded": node_napi_loaded,
    }
    sol = docs["solana_speed_stack"]
    fee = _decimal(sol.get("kamino_real_flash_fee_bps"))
    venue = docs["venue_measurements"]
    private_bench = (
        _field(venue, "recorders_provenance", "solana_speed_stack") == "local_verified"
        and venue.get("now_ms") == sol.get("now_ms")
    )
    sol_bench = (
        private_bench and _field(sol, "thirty_min_benchmark_gate", "verdict") == "GO"
        and _field(sol, "thirty_min_benchmark_gate", "blockers") == []
        and _count(sol.get("golden_replay_mismatches")) == 0
        and _count(sol.get("drift_executed_count")) == 0
        and (_count(sol.get("drift_blocked_count")) or 0) > 0
        and fee is not None and 0 < fee <= 1
    )
    sui = docs["sui_ptb_engine"]
    sui_pass = (
        sui.get("status") == "OK" and _count(sui.get("contracts_deployed_required")) == 0
        and sui.get("fail_closed_reasons") == []
        and _field(sui, "summary", "all_hot_potato_invariants_valid") is True
        and _field(sui, "summary", "pnl_conservation_exact") is True
        and (_count(_field(sui, "summary", "executable_count")) or 0) > 0
    )
    felix = docs["felix_cdp_watcher"].get("evaluation")
    firepit = docs["firepit_preliq_evc"].get("summary")
    return (
        _lock_evidence(root, fleet) | {"venue_model_available": bool(docs["multichain_mev_venues"])},
        local_fast | {
            "solana_amm_active_kernels": _count(_field(rust, "solana_amm_active_count"), 100) if node_napi_loaded else 0,
            "python_core_bridge_solana_amm_kernels": _count(_field(rust, "solana_amm_active_count"), 100),
            "kamino_flash_fee_ceiling_bps": Decimal("1"),
            "kamino_reported_flash_fee_bps": fee if fee is not None and 0 < fee <= 1 else None,
            "unverified_zero_bp_refused": True, "drift_hard_block_required": True,
            "bam_auction_window_ms": 20, "reference_kernel_p99_us": Decimal("146"),
            "local_benchmark_verified": sol_bench,
        },
        local_fast | {
            "deepbook_v3_rust_active": bool(
                node_napi_loaded and _field(rust, "kernel_groups", "multichain_amm", "mc_sui_deepbook_clob") == "rust"
            ),
            "local_ptb_invariants_pass": sui_pass,
            "custom_contracts_required": 0,
        },
        local_fast | {
            "multichain_amm_active_kernels": _count(_field(rust, "multichain_amm_active_count"), 100) if node_napi_loaded else 0,
            "python_core_bridge_multichain_amm_kernels": _count(_field(rust, "multichain_amm_active_count"), 100),
            "reference_kernel_p99_us": Decimal("88"),
            "felix_model_pass": _field(felix, "status") == "OK" and _field(felix, "fail_closed") is False,
            "firepit_model_zero_collateral": _field(firepit, "zero_collateral_verified") is True,
            "venue_model_available": bool(docs["multichain_mev_venues"]),
        },
        {"retail_sandwiching_allowed": False, "solver_bond_usd": None},
        {"venue_model_available": bool(docs["multichain_mev_venues"]),
         "firepit_model_zero_collateral": _field(firepit, "zero_collateral_verified") is True},
        _fleet_evidence(root, fleet) | {"allocation_model_available": bool(docs["zero_cap_meta_orchestrator"])},
    )


def _blockers(*actions: str) -> list[dict[str, Any]]:
    return [{"step": step, "action": action} for step, action in enumerate(filter(None, actions), start=1)]


def _pct(done: int, total: int) -> Decimal:
    """Exact percentage of ``done`` in ``total``, to two places."""
    return (Decimal(done) * Decimal(100) / Decimal(total)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _receipt_audit_clean(receipt: dict[str, Any]) -> bool:
    audit = _field(receipt, "checks", "security_audit")
    return (_field(audit, "ok") is True and _field(audit, "passed") == 7 and _field(audit, "total") == 7
            and _field(audit, "violations") == 0)


def _attestation(receipt: dict[str, Any], system_id: str, now_ms: int) -> dict[str, Any]:
    """The receipt's per-system engineering attestation, or {} when it is absent, unattributed, armed or older than a day.

    Only the engineering fields are ever read from it. A receipt cannot carry the RPC, launch-prerequisite
    or gas-reserve gates, whatever it claims, because those need the owner's real credentials."""
    row = _field(receipt, "stage_1_attestations", system_id)
    if (_field(row, "provenance") != _OPERATOR_DRY_RUN or _field(row, "disarmed") is not True
            or not _fresh(_field(row, "observed_at_ms"), now_ms)):
        return {}
    return row


def _receipt_soak(receipt: dict[str, Any]) -> tuple[bool, bool, int | None]:
    """(arb-ath parity verified, soak tests verified, tests passed) from the receipt's standalone bot soak."""
    soak = _field(receipt, "checks", "standalone_bot_soak")
    ran = _field(soak, "executed") is True and _field(soak, "ok") is True
    parity = (ran and _field(soak, "arb_ath_parity_verified") is True
              and _count(_field(soak, "bots_total"), 100) == 10 and _count(_field(soak, "bots_passed"), 100) == 10)
    passed = _count(_field(soak, "tests_passed"))
    tests = ran and passed is not None and passed > 0
    return parity, tests, passed if tests else None


def _stage_one(root: Path, docs: dict[str, dict[str, Any]], source_status: dict[str, Any],
               now_ms: int) -> list[dict[str, Any]]:
    fleet = docs["fleet_live_audit"]
    pre = docs[_RECEIPT]
    pre_audit = _receipt_audit_clean(pre)
    pre_parity, pre_tests, pre_tests_passed = _receipt_soak(pre)
    stance = _field(fleet, "operating_stance_summary", "hard_lines_all_enforced") is True
    evidence_rows = _atomic_evidence(root, docs)
    output = []
    for i, (system, evidence) in enumerate(zip(_ATOMIC, evidence_rows)):
        code = _source_checks(root, system)
        complete = all(code.values())
        # The standard fleet audit currently has no production receipts. An
        # upstream operator audit can include per-system attestations here.
        # A locally sealed report describes what it observed and grants no authority.
        receipt = _field(fleet, "launch_evidence", system.system_id)
        if (_field(receipt, "provenance") != "OPERATOR_DRY_RUN"
                or not _fresh(_field(receipt, "observed_at_ms"), now_ms, _RPC_MAX_AGE_MS)
                or _field(receipt, "disarmed") is not True):
            receipt = {}
        # The sealed pre-account receipt can add engineering evidence only. Its
        # attestation is separate from the fleet receipt and never touches the
        # three account-connection gates below.
        attested = _attestation(pre, system.system_id, now_ms)
        local_lock = evidence.get("launch_lock_status") == _VERIFIED
        local_ptb = evidence.get("local_ptb_invariants_pass") is True
        fast = complete and (_field(receipt, "production_fast_path_verified") is True
                             or _field(attested, "production_fast_path_verified") is True)
        atomic = complete and (local_lock or local_ptb or _field(receipt, "atomic_revert_verified") is True
                               or _field(attested, "atomic_revert_verified") is True)
        clean = complete and stance and (
            local_lock or evidence.get("local_benchmark_verified") is True
            or _field(receipt, "hard_lines_verified") is True
            or (pre_audit and _field(attested, "hard_lines_verified") is True)
        )
        rpc = _field(receipt, "runner_rpc_verified") is True
        gate = _field(receipt, "launch_prerequisites_verified") is True
        if i == 0:
            gate = gate and local_lock
        elif i == 1:
            gate = gate and evidence["local_benchmark_verified"]
        dry_run = (_field(receipt, "dry_run_passed") is True
                   or _field(attested, "disarmed_dry_run_passed") is True)
        gas = _field(receipt, "gas_reserve_verified") is True
        if i == 6 and (receipt or pre):
            parity = _count(receipt.get("arb_ath_parity_bots")) == 10 or pre_parity
            total = _count(receipt.get("soak_tests_total"))
            fleet_tests = total is not None and total > 0 and _count(receipt.get("soak_tests_passed")) == total
            tests = fleet_tests or pre_tests
            evidence["arb_ath_parity"]["status"] = _VERIFIED if parity else _UNVERIFIED
            evidence["soak_test_receipt"]["status"] = _VERIFIED if tests else _UNVERIFIED
            if pre_tests and not fleet_tests:
                evidence["soak_test_receipt"]["tests_passed"] = pre_tests_passed
            dry_run = dry_run and parity and tests
        checklist = {
            "source_present": complete,
            "production_fast_path_verified": fast,
            "atomic_revert_evidence": atomic,
            "hard_lines_evidence": clean,
            "runner_rpc_verified": rpc,
            "launch_prerequisites_verified": gate,
            "disarmed_dry_run_passed": dry_run,
            "gas_reserve_verified": gas,
        }
        score = sum(checklist.values())
        engineering = {name: checklist[name] for name in _ENGINEERING_GATES}
        account = {name: checklist[name] for name in _ACCOUNT_GATES}
        output.append({
            "system_id": system.system_id, "source_checks": code, "code_complete": complete,
            "evidence_status": _VERIFIED if score == 8 else (
                _UNVERIFIED if any(source_status[name]["status"] != _OFFLINE for name in system.evidence_sources)
                or receipt or attested else _OFFLINE
            ),
            "evidence": evidence,
            "launch_checklist": checklist,
            # Two readings of the same eight gates. Engineering is what the repository proves alone.
            # Account connection is what only the owner's real RPC, gas wallet and deployment can prove.
            # only_account_connection_remaining is True exactly when no engineering gate is outstanding;
            # it does not say the account gates are open, account_connection_checklist does.
            "engineering_checklist": engineering,
            "engineering_readiness_pct": _pct(sum(engineering.values()), len(engineering)),
            "account_connection_checklist": account,
            "account_connection_readiness_pct": _pct(sum(account.values()), len(account)),
            "only_account_connection_remaining": all(engineering.values()),
            "rust_or_fast_path_ready": fast, "atomic_revert_protected": atomic,
            "security_and_hard_lines_clean": clean,
            "live_data_or_rpc_connected": "VERIFIED_LIVE" if rpc else (
                "NEEDS_PRIVATE_RPC_KEY" if system.rpc_needed else "LOCAL_SIM_ONLY"
            ),
            "capital_required_usd": Decimal("0"), "gas_only_usd": Decimal(system.gas_usd),
            "gas_reserve_basis": "PLANNING_ESTIMATE",
            "current_live_state": "DISARMED_READY_FOR_OWNER_APPROVAL" if score == 8 else system.pending_state,
            "exact_remaining_blockers": _blockers(
                "Complete or restore the missing sources listed in source_checks." if not complete else "",
                system.launch_gate if not gate or not dry_run else "",
                "Configure the private RPC or relay on the owner host and verify chain identity and fresh state." if not rpc and system.rpc_needed else "",
                "Prove the venue connection and live data path from the owner host." if not rpc and not system.rpc_needed else "",
                "Prove the production fast path in the unsigned runner." if not fast else "",
                "Show per-route repayment, minimum net profit and atomic rollback in a dry run." if not atomic else "",
                "Verify the applicable Hard Lines and fail-closed behavior for this deployment." if not clean else "",
                "Owner confirms the operator gas budget and funds the isolated wallet." if not gas else "",
                "Record a passing disarmed soak and breaker checks for this deployment." if not dry_run else "",
                "Obtain explicit owner approval for the exact module, venue, budget and arming action.",
            ),
            "extraction_upside_note": system.upside,
            "readiness_score_pct": Decimal(f"{score * 125 // 10}.{score * 125 % 10}"),
        })
    return output


def _pre_account_summary(stage_one: list[dict[str, Any]]) -> dict[str, Any]:
    """Stage 1 headline across the seven systems. Every string comes from this catalog."""
    total = len(stage_one)
    pcts = [row["engineering_readiness_pct"] for row in stage_one]
    complete = sum(pct == Decimal("100") for pct in pcts)
    all_eight = all(row["current_live_state"] == "DISARMED_READY_FOR_OWNER_APPROVAL" for row in stage_one)
    if all_eight:
        headline = ("Every Stage 1 engineering and account-connection gate is evidenced. "
                    "Explicit owner approval to arm each module still remains.")
    elif complete == total:
        headline = (f"All {total} Stage 1 systems pass every engineering gate. Only the real account connection remains: "
                    "private RPCs, a funded gas wallet, deployed executors and owner arming.")
    else:
        headline = (f"{complete} of {total} Stage 1 systems pass every engineering gate. "
                    "The rest still need engineering evidence before the account connection can start.")
    return {
        "stage_1_engineering_avg_pct": str((sum(pcts, Decimal(0)) / Decimal(total)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "stage_1_100pct_engineering_count": complete,
        "stage_1_total": total,
        "only_real_account_connection_remaining": all(row["only_account_connection_remaining"] for row in stage_one),
        "headline": headline,
    }


def _hour_close_ms(value: Any) -> int | None:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:00:00(?:Z|\+00:00)", value):
        return None
    try:
        start = datetime.fromisoformat(value)
        return (start - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(milliseconds=1) + _HOUR_MS
    except ValueError:
        return None


def _public_venues(venue: dict[str, Any], now_ms: int) -> dict[str, Any]:
    peg, kimchi = venue.get("hl_stable_peg"), venue.get("upbit_kimchi")
    enabled = venue.get("data_origin") == "live_public" and venue.get("read_only_public_data") is True
    peg_ms = _field(peg, "book_time_ms")
    kimchi_ms = _hour_close_ms(_field(kimchi, "hour_utc"))
    peg_value = _decimal(_field(peg, "peg_deviation_bp")) if (
        enabled and _fresh(peg_ms, now_ms, _HOUR_MS)
        and _field(peg, "available") is True and _field(peg, "data_origin") == "live_public"
    ) else None
    kimchi_value = _decimal(_field(kimchi, "premium_bp")) if (
        enabled and _fresh(kimchi_ms, now_ms, 2 * _HOUR_MS)
        and _field(kimchi, "available") is True and _field(kimchi, "data_origin") == "live_public"
    ) else None
    return {"status": "VERIFIED_LIVE" if peg_value is not None and kimchi_value is not None else _UNVERIFIED,
            "hl_peg_deviation_bp": peg_value, "upbit_kimchi_premium_bp": kimchi_value, "compliant_krw_rail_required": True}


def _configured_hl_core(root: Path, core: dict[str, Any]) -> dict[str, Any]:
    stack = _assignments(root, "apex/live/stack_exec.py", ("NET_XYZ_CAP", "FADE_RAMP_STEPS", "FADE_RAMP_DEFAULT_STEP"))
    ramp = re.fullmatch(r"\([^,]+,\s*([0-9.]+),[^,]+,[^,]+\)", stack.get("FADE_RAMP_STEPS", ""))
    ramp_pct = _decimal(ramp[1]) if ramp and stack.get("FADE_RAMP_DEFAULT_STEP") == "1" else None
    switches = _assignments(root, "apex/live/oms_switches.py")
    count = len(switches) or None
    return {
        "core_files_present": sum(core.values()), "expected_core_files": len(_CORE_FILES),
        "weekend_fade_step_1_pct": ramp_pct * 100 if ramp_pct is not None and 0 <= ramp_pct <= 1 else None,
        "net_xyz_cap": _decimal(stack.get("NET_XYZ_CAP")),
        "oms_switches_total": count,
        "oms_switches_enabled": sum(value == "True" for value in switches.values()) if count is not None else None,
        "shipping_posture": "DISARMED", "deployed_runtime_posture": _UNVERIFIED,
    }


def _causality_observed(doc: dict[str, Any]) -> bool:
    proof = doc.get("causality_proof")
    prefix = _field(proof, "prefix_sha256")
    return (
        _field(proof, "causal_invariant_holds") is True
        and _field(proof, "negative_control_detects_lookahead") is True
        and isinstance(prefix, str) and re.fullmatch(r"[0-9a-f]{64}", prefix) is not None
    )


def _research_stages(root: Path, docs: dict[str, dict[str, Any]], now_ms: int) -> tuple[list, list]:
    venue = docs["venue_measurements"]
    neutral, directional = [], []
    for systems, rows in ((_NEUTRAL, neutral), (_DIRECTIONAL, directional)):
        for system in systems:
            checks = _source_checks(root, system)
            rows.append({
                "system_id": system.system_id, "source_checks": checks, "code_complete": all(checks.values()),
                "current_live_state": EXECUTION_MODE, "promotion_status": _UNVERIFIED,
                "evidence_sources": list(system.evidence_sources), "extraction_upside_note": system.upside,
                "exact_remaining_blockers": _blockers(
                    "Complete or restore the missing sources listed in source_checks." if not all(checks.values()) else "",
                    system.launch_gate, "Obtain explicit owner approval for the exact funded pilot.",
                ),
            })
    neutral[0]["modeled_reference"] = {"annualized_incremental_bps": Decimal("602.04"), "added_directional_delta": Decimal("0"),
                                      "basis": "WAVE_31_MODEL_REFERENCE"}
    neutral[3]["public_measurements"] = _public_venues(venue, now_ms)
    directional[0]["current_live_state"] = "DISARMED"
    directional[0]["shipping_configuration"] = _configured_hl_core(root, directional[0]["source_checks"])
    cherry = docs["max_profit_cherry_pick"]
    ledger = docs["strategy_performance_ledger"]
    overfit = cherry.get("overfit_audit")
    dsr = _decimal(_field(overfit, "firm_trial_dsr"))
    pbo = _decimal(_field(overfit, "cscv_pbo"))
    portfolio = _field(cherry, "portfolios", "P2_OOS_CHERRY_PICKED_ALPHA_1X")
    real_parquet = cherry.get("data_origin") == "LOCAL_REAL_PARQUET"
    directional[1]["research_evidence"] = {
        "cherry_pick_report_available": bool(cherry), "performance_ledger_available": bool(ledger),
        "cherry_pick_as_of_ms": cherry.get("as_of_ms"), "performance_ledger_as_of_ms": ledger.get("as_of_ms"),
        "cherry_pick_prefix_proof_reported": _causality_observed(cherry),
        "ledger_prefix_proof_reported": _causality_observed(ledger),
        "cherry_pick_real_parquet": real_parquet,
        "ledger_real_parquet": ledger.get("data_origin") == "LOCAL_PARQUET",
        "reported_oos_sharpe": _decimal(_field(portfolio, "oos_sharpe")),
        "reported_firm_trial_dsr": dsr if dsr is not None and 0 <= dsr <= 1 else None,
        "reported_cscv_pbo": pbo if pbo is not None and 0 <= pbo <= 1 else None,
        "purged_fold_count_reported": _count(_field(cherry, "window", "fold_count")),
        "purged_oos_dsr_and_pbo_promotion_proof": _UNVERIFIED,
    }
    directional[2]["weather_public_data_status"] = "VERIFIED_LIVE" if (
        _field(venue, "recorders_provenance", "i2_weather_markets") == "live_public"
        and _fresh(venue.get("now_ms"), now_ms, _HOUR_MS)
    ) else _UNVERIFIED
    return neutral, directional


def _friction_audit() -> dict[str, Any]:
    return {
        "HARD_LINES_NEVER_WEAKEN": [
            {"id": "CLEAN_EDGES", "rule": "No creator deception, price pushing, wash volume, spoofing, retail sandwiching or customer front-running."},
            {"id": "ATOMIC_REVERT", "rule": "Verify repayment and minimum net profit within the atomic boundary. Preserve rollback and account for gas burn."},
            {"id": "DRIFT_AND_KAMINO", "rule": "Keep Drift hard-blocked. Refuse unverified zero-bp Kamino assumptions and keep the 1 bp ceiling."},
            {"id": "FAIL_CLOSED_AND_REDUCE", "rule": "Fail closed on missing, stale, corrupt or non-finite telemetry. Always preserve reduce_only, HALT and FLATTEN."},
            {"id": "OWNER_APPROVAL", "rule": "Owner controls keys, funding and per-module arming. Register before running, report measured evidence and protect running systems with isolated worktrees."},
        ],
        "SELF_SABOTAGE_FRICTION_IDENTIFIED": [
            {"id": "SYNTHETIC_DEFCON", "wave": "35-E", "status": "PARALLEL_FIX_UNVERIFIED",
             "finding": "Synthetic Sample stressed CEX and venue: bravo fixtures can falsely trigger DEFCON_1_EMERGENCY.",
             "action": "Exclude fixture origins from live posture and preserve failsafe handling for missing real evidence."},
            {"id": "ATR_TIGHTENING", "wave": "34-A", "status": "RESEARCH_FIX_DOCUMENTED",
             "finding": "The pure 4x ATR research pilot tightened momentum's swing stop. Wave 34-A changed the tested distance to the wider of 4x ATR and the legacy stop.",
             "action": "Verify the approved widen-only behavior in the runner and preserve emergency exits."},
            {"id": "WEEKEND_FADE_AND_H7", "wave": "28-C", "status": "MEASURED_RESEARCH_FINDING",
             "finding": "Over-filtering Weekend Fade suppresses the tested signal. Daily four-leg H7 taker fees each way drag the combined study.",
             "reported_h7_taker_drag_bps": Decimal("-714"),
             "action": "Use the registered Weekend Fade and keep the cost-rejected H7 taker overlay out of its rollout."},
            {"id": "ESTATE_DATA_COVERAGE", "wave": "35-B/C", "status": "PARALLEL_FIX_UNVERIFIED",
             "finding": "Five daily sleeves cannot represent the 1h futures, BVOL, unlocks, ETF, xyz and depth estate.",
             "reported_local_data_files": 33090, "reported_unlock_events": 331,
             "action": "Reconcile the inventory and report full real-data vertical coverage, missing bars and OOS results."},
            {"id": "EQUAL_WEIGHT_DRAG", "wave": "35-C", "status": "PARALLEL_FIX_UNVERIFIED",
             "finding": "Equal weights can dilute profitable sleeves with weak or negative variants.",
             "action": "Compare causal OOS selections and volatility targets against equal weights after realistic costs."},
            {"id": "DIRECTIONAL_GATES_ON_ATOMIC", "status": "FLAGGED",
             "finding": "Directional DSR is irrelevant to verifying deterministic flash-loan repayment and minimum-profit reverts.",
             "action": "Evaluate Stage 1 with per-route settlement, net-of-gas-and-flash-fee economics and real landing evidence."},
            {"id": "STATIC_SCALE_CAPS", "status": "FLAGGED",
             "finding": "Fixed per-bot or per-venue caps can leave real executable liquidity unused.",
             "action": "Propose owner-approved stepped ramps using measured liquidity, fill quality, gas burn and drawdown."},
        ],
    }


def _rollout(stage_one: list[dict[str, Any]]) -> list[dict[str, Any]]:
    atomic_ready = sum(row["current_live_state"] == "DISARMED_READY_FOR_OWNER_APPROVAL" for row in stage_one)
    plan = (
        (1, "Zero-Collateral Atomic Launch", "OWNER_REVIEW_AVAILABLE" if atomic_ready else "BLOCKED_BY_EVIDENCE",
         "Verify the sealed EVM executor, Solana Jito/Kamino, Sui PTB and HyperEVM per route. Clear each module's RPC, gas, deployment and disarmed-soak checks before requesting its arming approval."),
        (2, "Delta-Neutral Compounding", "QUEUED_STAGE_1",
         "Start after Stage 1 canaries reconcile. Verify hedges, margin, custody, financing and compliant settlement rails and request approval for the funded pilot."),
        (3, "Proven OOS Cherry-Picked Alpha", "QUEUED_STAGE_2",
         "After Stage 2 controls clear, use the purged OOS, DSR, PBO and forward record to select the directional pilot and request per-module approval."),
        (None, "Attribute Realized Net Returns", "QUEUED_POST_LAUNCH",
         "Reconcile landed fills, gas, tips, reverts, financing, funding and withdrawals against the venue and ledger."),
        (None, "Review Execution Friction", "QUEUED_POST_LAUNCH",
         "Compare realized costs and selection against the audit findings and retain all five protections."),
        (None, "Rank Deployments on Measured Economics", "QUEUED_POST_LAUNCH",
         "Review gas runway and verified liquidity for atomics, margin-adjusted net yield for neutral positions and forward drawdown for directional positions."),
        (None, "Approve Stepped Size Ramps", "OWNER_DECISION_REQUIRED",
         "Require owner approval for the exact venue, module and new cap before scaling inside the registered limits."),
        (None, "Recheck Safety and Reconcile Continuously", "RECURRING",
         "Track telemetry freshness, circuits and execution drift. Keep HALT, FLATTEN and reduce-only available through every rollout stage."),
    )
    return [{"step": step, "stage": stage, "name": name, "status": status, "prerequisites_and_action": action}
            for step, (stage, name, status, action) in enumerate(plan, start=1)]


def _inventory(root: Path, docs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Map registry rows to fixed rollout sources without echoing telemetry labels."""
    estate = docs["total_estate_catalog"]
    registry = docs["universal_strategy_registry"]
    entries = registry.get("strategies")
    stages = {
        path: (stage, system.system_id)
        for stage, systems in ((3, _DIRECTIONAL), (2, _NEUTRAL), (1, _ATOMIC))
        for system in systems for path in system.sources
    }
    stages.update({
        "apex/strategies/flashloan_arb.py": (1, _ATOMIC[0].system_id),
        "apex/strategies/flashloan_master_engine.py": (1, _ATOMIC[0].system_id),
        "apex/strategies/intent_rfq_solver.py": (1, _ATOMIC[4].system_id),
        "apex/alpha/lst_peg_yield_arb.py": (2, _NEUTRAL[3].system_id),
        "apex/carry_exec/engine.py": (2, _NEUTRAL[1].system_id),
        "apex/strategies/prediction_market_arb.py": (3, _DIRECTIONAL[2].system_id),
        "apex/strategies/prediction_outcome_super_engine.py": (3, _DIRECTIONAL[2].system_id),
    })
    lifecycle = {"LIVE_CAPABLE_CORE", "UPGRADED_NATIVE_HOOK", "UPGRADED_VIA_UNIVERSAL_WRAPPER",
                 "ACTIVE_PAPER_SLEEVE", "CLOSED_FAILED_ARCHIVED", "SUPPORT_HELPER"}
    modules = {}
    for row in entries if isinstance(entries, list) else ():
        path = _field(row, "module_path")
        if not isinstance(path, str) or not re.fullmatch(r"apex/(?:[a-z0-9_]{1,100}/)*[a-z0-9_]{1,100}\.py", path):
            continue
        if not _exists(root, path):
            continue
        posture = _field(row, "lifecycle_status")
        posture = posture if isinstance(posture, str) and posture in lifecycle else _UNVERIFIED
        stage, system = stages.get(path, (None, None))
        if posture == "CLOSED_FAILED_ARCHIVED":
            disposition = "ARCHIVED_REQUIRES_REREGISTRATION"
        elif posture == "SUPPORT_HELPER":
            disposition = "SUPPORT_ONLY"
        elif posture == _UNVERIFIED:
            disposition = _UNVERIFIED
        elif stage is None:
            stage, system = 3, _DIRECTIONAL[1].system_id
            disposition = "STAGE_3_RESEARCH_QUEUE"
        else:
            disposition = "MAPPED_TO_ROLLOUT_SYSTEM"
        modules[hashlib.sha256(path.encode("ascii")).hexdigest()] = {
            "rollout_stage": stage, "rollout_system": system,
            "registry_lifecycle": posture, "disposition": disposition,
            "promotion_status": _UNVERIFIED,
        }
    return {
        "estate_modules_reported": _count(_field(estate, "summary", "total_modules_cataloged")),
        "registry_modules_reported": _count(_field(registry, "summary", "total_modules")),
        "registry_modules_present": len(modules),
        "registry_research_queue_count": sum(row["disposition"] == "STAGE_3_RESEARCH_QUEUE" for row in modules.values()),
        "registry_modules_without_rollout_mapping": sum(row["rollout_stage"] is None for row in modules.values()),
        "strategy_index": modules,
        "strategy_index_key": "SHA256_OF_REPO_RELATIVE_MODULE_PATH",
        "unmapped_promotion_status": _UNVERIFIED,
    }


def build_zero_collateral_golive_snapshot(
    repo_root: str | Path | None = None,
    state_dir: str | Path | None = None,
    *,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Build the viewer-safe rollout report from local source and allowlisted snapshots."""
    clock = time.time_ns() // 1_000_000 if now_ms is None else now_ms
    if type(clock) is not int or clock <= 0:
        raise ValueError("now_ms must be a positive integer epoch millisecond")
    root = Path(__file__).resolve().parents[1] if repo_root is None else Path(repo_root).absolute()
    state = root / "state" if state_dir is None else Path(state_dir).absolute()
    docs = {}
    source_evidence = {}
    for name, (_, _, key) in _SOURCES.items():
        doc, reason = _read_snapshot(state, name, clock)
        docs[name] = doc
        source_evidence[name] = {
            "status": reason if reason in (_OFFLINE, _VERIFIED) else _UNVERIFIED,
            "reason": None if reason == _VERIFIED else reason,
            "as_of_ms": doc.get(key),
        }
    stage_one = _stage_one(root, docs, source_evidence, clock)
    stage_two, stage_three = _research_stages(root, docs, clock)
    snapshot = {
        "schema": SCHEMA, "target_control_center_version": TARGET_CONTROL_CENTER_VERSION,
        "execution_mode": EXECUTION_MODE, "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE, "viewer_safe": True, "as_of_ms": clock,
        "evidence_status": _VERIFIED if any(docs.values()) else (
            _OFFLINE if all(source["status"] == _OFFLINE for source in source_evidence.values()) else _UNVERIFIED
        ),
        "source_evidence": source_evidence, "estate_inventory": _inventory(root, docs),
        "stage_1_zero_collateral": stage_one,
        "pre_account_readiness_summary": _pre_account_summary(stage_one),
        "stage_2_delta_neutral": stage_two,
        "stage_3_high_alpha_directional": stage_three,
        "anti_self_sabotage_audit": _friction_audit(),
        "ordered_rollout_steps": _rollout(stage_one),
    }
    return snapshot | {"snapshot_sha256": _seal(snapshot)}

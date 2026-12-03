"""Read-only preflight for four zero-collateral execution tracks.

Readiness = 100 * passed checks / listed checks, rounded down to 2 decimals.
For an atomic route, gross USD surplus (after returning principal) minus the
flash fee, gas and tip must be strictly positive and meet the net USD floor.
The same calculation cannot establish atomicity across HyperEVM and HyperCore.

Engineering readiness uses the same formula over the checks that need no owner
account: the sealed source, native kernels, local invariants and the disarmed
state. The remaining checks are owner account blockers: the private RPC, the
gas wallet, the executor address and the owner-recorded fork evidence.

Public RPC probes (Wave 38-A) send ``User-Agent: apex-preflight/1.0``. The
default Python agent receives HTTP 403 from the Arbitrum and Base endpoints.
Each network lists a fixed public mirror that is tried only after the primary
fails or returns an invalid response. The public Sui fullnode no longer serves
JSON-RPC, so the probe reads the official GraphQL service. It passes only when
the reported genesis digest is Sui mainnet's.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
from decimal import Context, Decimal, ROUND_DOWN, localcontext
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from apex.zero_cap_fleet_ops import _object, _reject_constant, _sealed_bytes, canonical_json

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
SCHEMA = "apex.zero_cap_4chain_preflight.v1"

ROOT = Path(__file__).resolve().parents[1]
REPORT_PATH = Path("reports/zero_cap_4chain_preflight.json")
FORK_EVIDENCE_PATH = Path("reports/zero_cap_4chain_fork_evidence.json")
FORK_EVIDENCE_SCHEMA = "apex.zero_cap_4chain_fork_evidence.v1"
FORK_MAX_AGE_S = 86_400

_LOCK_SHA256 = "9f8d7731912f4011a2c54e88f00f283f6963cecb1e949150005f758bd8506b10"
_LOCK_FILE_COUNT = 18
_EXECUTOR_SOURCE = "contracts/ApexAtomicFlashExecutor.sol"
_EXECUTOR_ARTIFACT = Path("mev_bot/artifacts/ApexAtomicFlashExecutor.json")
_JSON_LIMIT = 64 * 1024
_RPC_TIMEOUT_S = 4.0
# One attempt per listed endpoint plus a margin. Each probe thread gets one deadline.
_RPC_DEADLINE_S = 2 * _RPC_TIMEOUT_S + 2.0
_USER_AGENT = "apex-preflight/1.0"
_DECIMAL_CONTEXT = Context(prec=48, rounding=ROUND_DOWN)
_USD = re.compile(r"(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,12})?")
_EVM_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")

# These URLs and methods are fixed. Private provisioning metadata is never
# used as transport configuration.
_PUBLIC_RPC = {
    "arbitrum": ("https://arb1.arbitrum.io/rpc", "eth_chainId", 42161),
    "base": ("https://mainnet.base.org", "eth_chainId", 8453),
    "optimism": ("https://mainnet.optimism.io", "eth_chainId", 10),
    "ethereum": ("https://ethereum-rpc.publicnode.com", "eth_chainId", 1),
    "solana": ("https://api.mainnet-beta.solana.com", "getSlot", None),
    "sui": ("https://graphql.mainnet.sui.io/graphql", "suix_getLatestSuiSystemState", None),
    "hyperevm": ("https://rpc.hyperliquid.xyz/evm", "eth_chainId", 999),
}
# Primary first, then the public mirror. "jsonrpc" posts the probe message
# unchanged. "sui_graphql" sends one fixed read-only query and returns the
# result as the JSON-RPC system-state fields that _valid_rpc_result checks.
_PUBLIC_RPC_ENDPOINTS = {
    "arbitrum": (("https://arb1.arbitrum.io/rpc", "jsonrpc"),
                 ("https://arbitrum-one-rpc.publicnode.com", "jsonrpc")),
    "base": (("https://mainnet.base.org", "jsonrpc"), ("https://base-rpc.publicnode.com", "jsonrpc")),
    "optimism": (("https://mainnet.optimism.io", "jsonrpc"), ("https://optimism-rpc.publicnode.com", "jsonrpc")),
    "ethereum": (("https://ethereum-rpc.publicnode.com", "jsonrpc"), ("https://cloudflare-eth.com", "jsonrpc")),
    "solana": (("https://api.mainnet-beta.solana.com", "jsonrpc"), ("https://solana-rpc.publicnode.com", "jsonrpc")),
    "sui": (("https://graphql.mainnet.sui.io/graphql", "sui_graphql"), ("https://mainnet.suiet.app", "jsonrpc")),
    "hyperevm": (("https://rpc.hyperliquid.xyz/evm", "jsonrpc"), ("https://hyperliquid.drpc.org", "jsonrpc")),
}
# A full Sui system state (the mirror's reply) is about 240 KB.
_RESPONSE_LIMITS = {"sui": 1024 * 1024}
# Sui mainnet's chain identifier is the first 4 bytes of its genesis checkpoint digest.
_SUI_MAINNET_CHAIN = "35834a8a"
_SUI_MAINNET_GENESIS_DIGEST_HEX = "35834a8ac17ca48fb14ac8f99c17c98747e95dd07294ae41a46b382246a4499b"
_SUI_GRAPHQL_QUERY = "{chainIdentifier epoch{epochId protocolConfigs{protocolVersion}}}"
_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
# Checks that need an owner account or owner-recorded evidence. Every other
# check is engineering work this checkout can verify by itself.
ACCOUNT_CONNECTION_CHECKS = (
    "private_rpc_configured", "gas_wallet_configured", "executor_address_configured",
    "fork_gas_runway", "fork_atomic_simulation",
)
_NETWORKS = {
    "evm": ("arbitrum", "base", "optimism", "ethereum"),
    "solana": ("solana",),
    "sui": ("sui",),
    "hyperevm": ("hyperevm",),
}
_RUNNER_ARM_FLAGS = {
    "evm": ("APEX_MULTICHAIN_LIVE_ARMED", "APEX_DEPLOY_ARMED"),
    "solana": ("SOL_JITO_LIVE_ARMED",),
    "sui": ("SUI_MEV_LIVE_ARMED",),
    "hyperevm": ("APEX_MEV_LIVE_ARMED", "APEX_FELIX_LIVE_ARMED", "HIDDEN_EDGES_LIVE_ARMED", "APEX_DEPLOY_ARMED"),
}
_FLOORS_USD = {
    "evm": Decimal("1.00"),
    "solana": Decimal("0.01"),
    "sui": Decimal("0.50"),
    "hyperevm": Decimal("1.00"),
}
_FORK_CASES = {
    "arbitrum": ("executor_bytecode_match",),
    "base": ("executor_bytecode_match",),
    "optimism": ("executor_bytecode_match",),
    "ethereum": ("executor_bytecode_match",),
    "solana": ("kamino_reserve_verified", "jito_tip_and_compute_verified"),
    "sui": ("deepbook_pool_params_verified", "flash_receipt_repaid"),
    "hyperevm": ("executor_bytecode_match", "hyperlend_repaid", "felix_liquidation_simulated",
                 "firepit_evc_simulated", "small_block_gas_verified"),
}
_KERNELS = {
    "speed_stack": ("meme_shield", "jito_ev", "hl_alo"),
    "solana_amm": ("clmm_quote", "dlmm_quote", "cpmm_quote", "cycle_prescreen", "cycle_borrow"),
    "multichain_amm": ("evm_v3_v4", "curve_stableswap", "woofi_pmm", "sui_deepbook_clob", "cycle_borrow"),
}


def _decode_json(raw):
    return json.loads(raw, object_pairs_hook=_object, parse_constant=_reject_constant)


def _launch_lock(root):
    report = {"status": "INVALID", "checked_files": 0, "expected_files": _LOCK_FILE_COUNT,
              "source_sha256": None, "artifact": "NOT_CHECKED", "expected_bytecode_sha256": None}
    try:
        raw = _sealed_bytes(root, "mev_bot/launch_lock.json", limit=_JSON_LIMIT)
        # Wave 36-B pins the exact owner seal before opening any manifest path.
        if hashlib.sha256(raw).hexdigest() != _LOCK_SHA256:
            return report
        manifest = _decode_json(raw)
        report["expected_bytecode_sha256"] = manifest["expectedBytecodeSha256"]
        for relative, expected in manifest["files"].items():
            digest = hashlib.sha256(_sealed_bytes(root, relative)).hexdigest()
            if digest != expected:
                return report
            if relative == _EXECUTOR_SOURCE:
                report["source_sha256"] = digest
            report["checked_files"] += 1
    except (OSError, ValueError, RuntimeError):
        return report

    report["status"] = "VERIFIED"
    artifact = root / _EXECUTOR_ARTIFACT
    if not artifact.exists() and not artifact.is_symlink():
        return report | {"artifact": "MISSING"}
    try:
        if artifact.resolve() != artifact:
            return report | {"artifact": "INVALID"}
        bytecode = _decode_json(_sealed_bytes(root, _EXECUTOR_ARTIFACT))["bytecode"]
        if isinstance(bytecode, str) and hashlib.sha256(bytecode.encode()).hexdigest() == manifest["expectedBytecodeSha256"]:
            return report | {"artifact": "VERIFIED"}
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        pass
    return report | {"artifact": "INVALID"}


def _solana_cycle(bridge):
    q64 = 1 << 64
    cpmm = {"kind": "cpmm", "reserve_in": 8 * 10**11, "reserve_out": 10**12,
            "fee_num": 25, "fee_den": 10_000}
    clmm = {
        "kind": "clmm", "sqrt_price_x64": q64, "liquidity": 4 * 10**15,
        "ticks": tuple((q64 - k * (q64 // 1_000_000), (-1)**(k + 1) * 10**14) for k in range(1, 41)),
        "a_to_b": True, "fee_ppm": 3_000, "sqrt_price_limit_x64": 4_295_048_016,
    }
    dlmm = {
        "kind": "dlmm", "active_id": 0, "bin_step": 10, "swap_for_y": True, "clock_unix_ts": 1_000_100,
        "bins": tuple((-k, q64 * (10_000 - 10 * k) // 10_000, 0, 5 * 10**9) for k in range(14)),
        "base_factor": 10_000, "filter_period": 30, "decay_period": 600, "reduction_factor": 5_000,
        "variable_fee_control": 40_000, "max_volatility_accumulator": 350_000,
        "volatility_accumulator": 20_000, "volatility_reference": 0, "index_reference": 2,
        "last_update_timestamp": 1_000_000,
    }
    hops = cpmm, clmm, dlmm, cpmm | {"reserve_in": 10**12, "fee_num": 30, "fee_on_output": True}
    canonical = tuple(bridge._hop(hop) for hop in hops)
    native, _ = bridge._amm_route("cycle_borrow")
    return lambda: native(canonical, 1, 10_000, 0, 0, 10**12)[3] > 0


def _multichain_cycle(bridge):
    q64, q96, e18 = 1 << 64, 1 << 96, 10**18
    hops = (
        {"kind": "evm_v3_v4", "sqrt_price_x96": q96, "liquidity": 4 * 10**15,
         "ticks": tuple((q96 + k * (q96 // 1_000_000), (-1)**(k + 1) * 10**14) for k in range(1, 31)),
         "zero_for_one": False, "fee_ppm": 500, "hook_fee_ppm": 100, "sqrt_price_limit_x96": (1 << 127) - 1},
        {"kind": "curve_stableswap", "balances": (10**11, 12 * 10**10, 10**11), "coin_in": 0, "coin_out": 1,
         "a_precise": 20_000, "fee_ppm": 400, "offpeg_fee_multiplier_ppm": 2_000_000},
        {"kind": "woofi_pmm", "oracle_price_e18": 11 * e18 // 10, "spread_e18": 5 * e18 // 10_000,
         "coeff_e18": 50_000_000, "max_gamma_e18": e18 // 2, "max_notional_swap": 10**11,
         "base_reserve": 10**11, "quote_reserve": 10**11, "fee_rate_1e5": 20, "sell_base": True,
         "clock_unix_ts": 1_010, "oracle_timestamp": 1_000, "max_oracle_age_secs": 30},
        {"kind": "sui_deepbook_clob", "levels": tuple((q64 * (10_000 - 5 * k) // 10_000, 10**9) for k in range(16)),
         "sell_base": True, "taker_fee_ppm": 500, "lot_size": 1, "min_size": 1},
    )
    canonical = tuple(bridge._mc_hop(hop) for hop in hops)
    native, _ = bridge._mc_route("cycle_borrow")
    return lambda: native(canonical, 5, 10_000, 0, 10**12)[3] > 0


def _speed_stack(bridge):
    shield_eval, _ = bridge._speed_route("meme_shield")
    jito_ev, _ = bridge._speed_route("jito_ev")
    alo_price, _ = bridge._speed_route("hl_alo")

    def run():
        shield = shield_eval(True, True, True, 1, 2, 3, 200_000, 0, False, False)
        jito = jito_ev(100_000, 10_000, 5_000, 5_000, 50_000)
        alo = alo_price("100", "101", True, "0.01", 5, 2)
        return shield == (True, 0) and jito == (True, 80_000) and alo == "100"

    return run


def _benchmark(workload, bridge):
    samples = 300
    try:
        call = workload(bridge)
        for _ in range(5):
            if not call():
                return {"p99_us": None, "samples": 0, "under_1ms": False}
        elapsed = []
        for _ in range(samples):
            start = time.perf_counter_ns()
            passed = call()
            elapsed.append(time.perf_counter_ns() - start)
            if not passed:
                return {"p99_us": None, "samples": 0, "under_1ms": False}
        p99_ns = sorted(elapsed)[(99 * samples + 99) // 100 - 1]
        with localcontext(_DECIMAL_CONTEXT):
            return {"p99_us": format(Decimal(p99_ns) / 1000, "f"),
                    "samples": samples, "under_1ms": 0 < p99_ns < 1_000_000}
    except (AttributeError, IndexError, KeyError, OverflowError, RuntimeError, TypeError, ValueError):
        return {"p99_us": None, "samples": 0, "under_1ms": False}


def _rust_report():
    bridge = None
    try:
        from apex import core_bridge as bridge

        status = bridge.hot_path_status()
    except (ImportError, OSError, RuntimeError, ValueError):
        status = {}

    groups = {}
    benchmarks = {"speed_stack": _speed_stack, "solana_amm": _solana_cycle, "multichain_amm": _multichain_cycle}
    for name, expected in _KERNELS.items():
        section = status if name == "speed_stack" else status.get(name, {})
        routes = section.get("kernels", {})
        kernels = {kernel: routes.get(kernel) == "rust" for kernel in expected}
        timing = {"p99_us": None, "samples": 0, "under_1ms": False}
        runnable = all(kernels.values()) if name == "speed_stack" else kernels["cycle_borrow"]
        if runnable:
            # Call the native functions selected by the bridge. Its public
            # wrappers can fall back to Python on a native error.
            timing = _benchmark(benchmarks[name], bridge)
        groups[name] = {"kernels": kernels, "native_kernels": sum(kernels.values()),
                        "expected_kernels": len(expected), **timing}
    return {"native_kernels": sum(group["native_kernels"] for group in groups.values()),
            "expected_kernels": sum(map(len, _KERNELS.values())), "groups": groups}


def _refuses_value(call, *, match):
    try:
        call()
    except ValueError as error:
        return match in str(error)
    return False


def _solana_policy():
    try:
        from apex.strategies import flashloan_master_engine as flash

        quote = flash.compute_kamino_flash_fee_ceil
        return {
            "drift_blocked": flash.is_drift_blocked("drift") and flash.is_drift_blocked(flash.DRIFT_PROGRAM_ID),
            "unverified_zero_bp_refused": _refuses_value(
                lambda: quote(10_001, assumed_fee_bp=0), match="KAMINO_ZERO_BP_REFUSED",
            ),
            "one_bp_rounds_up": quote(10_001, assumed_fee_bp=1).total_fee_raw == 2
            and flash.KAMINO_MIN_ASSUMED_FEE_BP == 1,
            "configured_assumed_ceiling_bp": flash.KAMINO_MAX_ASSUMED_FEE_BP,
        }
    except (ImportError, AttributeError, ValueError, RuntimeError):
        return {}


def _sui_policy():
    try:
        from apex import core_bridge as bridge
        from apex import sui_ptb_zero_contract_engine as sui

        borrow = sui.PtbCommandSpec("MoveCall", "deepbook", "pool", "borrow", creates_hot_potato="fixture")
        repay = sui.PtbCommandSpec("MoveCall", "deepbook", "pool", "repay", destroys_hot_potato="fixture")

        def clob(amount, sell_base=True):
            return bridge.fast_sui_deepbook_clob_quote(
                amount, ((2 << 64, 100),), sell_base, 0, lot_size=10, min_size=20,
            )

        sell, buy = clob(55), clob(115, False)
        return {
            "no_custom_contract": sui.CONTRACTS_DEPLOYED_REQUIRED == 0,
            "receipt_fixture_pass": sui.verify_hot_potato_invariant([borrow, repay])["valid"]
            and not sui.verify_hot_potato_invariant([borrow])["valid"],
            "lot_size_min_size_fixture_pass": sell["amount_in_used"] == 50 and sell["amount_out"] == 100
            and buy["amount_in_used"] == 100 and buy["amount_out"] == 50
            and _refuses_value(lambda: clob(15), match="min_size")
            and _refuses_value(lambda: clob(35, False), match="min_size"),
        }
    except (ImportError, KeyError, AttributeError, ValueError, RuntimeError):
        return {}


def _hyperevm_policy(root):
    try:
        from apex.strategies import hyperevm_arb as hyper

        return {
            "shadow_sources_present": all((root / path).is_file() for path in (
                "apex/strategies/hyperevm_arb.py",
                "apex/felix_cdp_liquidation_watcher.py",
                "apex/firepit_preliq_evc_engine.py",
            )),
            "small_block_guard_matches": hyper.HYPEREVM_SMALL_BLOCK_SAFE_GAS == 2_700_000,
            "corewriter_matches": hyper.HYPEREVM_COREWRITER_ADDR == "0x" + "33" * 20,
            "read_precompile_matches": hyper.HYPEREVM_READ_PRECOMPILE_ADDR == "0x" + "00" * 18 + "0800",
        }
    except (ImportError, OSError, AttributeError, ValueError, RuntimeError):
        return {}


def _flag(raw):
    return isinstance(raw, str) and raw.strip().lower() in {"1", "true", "yes", "on"}


def _disarmed(raw):
    return raw is None or (isinstance(raw, str) and raw.strip().lower() in {"0", "false", "no", "off"})


def _https_url(raw):
    if not isinstance(raw, str) or re.search(r"\s|[\\\x00-\x1f\x7f]", raw):
        return False
    try:
        parsed = urlsplit(raw)
        return (parsed.scheme == "https" and bool(parsed.hostname) and parsed.username is None
                and parsed.password is None and parsed.port != 0 and not parsed.fragment)
    except ValueError:
        return False


def _executor_address(raw):
    return isinstance(raw, str) and bool(_EVM_ADDRESS.fullmatch(raw)) and int(raw[2:], 16) != 0


def _env_status(env, rpc_names, gas_name, armed_name, *, evm=False):
    checks = {name: (_https_url if evm else _flag)(env.get(name)) for name in rpc_names}
    checks[gas_name] = _flag(env.get(gas_name))
    disarmed = _disarmed(env.get(armed_name))
    checks[armed_name] = not disarmed
    return checks, {"private_rpc_configured": all(checks[name] for name in rpc_names),
                    "gas_wallet_configured": checks[gas_name], "disarmed": disarmed}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _post_json(url, payload, timeout, limit=_JSON_LIMIT):
    """POST one JSON body to a fixed public URL: no proxy, no redirects, bounded read."""
    headers = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": _USER_AGENT}
    request = Request(url, json.dumps(payload).encode(), headers)
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    with opener.open(request, timeout=timeout) as response:
        raw = response.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("RPC response too large")
    return _decode_json(raw)


def _base58_hex(text):
    if not isinstance(text, str) or not 32 <= len(text) <= 44 or any(c not in _BASE58_ALPHABET for c in text):
        return None
    value = 0
    for char in text:
        value = value * 58 + _BASE58_ALPHABET.index(char)
    return value.to_bytes(32, "big").hex() if value < 1 << 256 else None


def _sui_graphql(url, timeout):
    """Read the epoch and protocol version from Sui GraphQL as a JSON-RPC style reply."""
    reply = _post_json(url, {"query": _SUI_GRAPHQL_QUERY}, timeout)
    data = reply.get("data") if isinstance(reply, dict) and "errors" not in reply else None
    epoch = data.get("epoch") if isinstance(data, dict) else None
    configs = epoch.get("protocolConfigs") if isinstance(epoch, dict) else None
    epoch_id = epoch.get("epochId") if isinstance(epoch, dict) else None
    version = configs.get("protocolVersion") if isinstance(configs, dict) else None
    if (not isinstance(data, dict) or _base58_hex(data.get("chainIdentifier")) != _SUI_MAINNET_GENESIS_DIGEST_HEX
            or type(epoch_id) is not int or type(version) is not int or not 0 <= epoch_id < 2**64
            or not 0 < version < 2**64):
        return {"jsonrpc": "2.0", "id": 1, "error": {"code": -32603, "message": "SUI_GRAPHQL_REPLY_REFUSED"}}
    return {"jsonrpc": "2.0", "id": 1, "result": {
        "epoch": str(epoch_id), "protocolVersion": str(version), "chainIdentifier": _SUI_MAINNET_CHAIN,
    }}


def _rpc_http(network, message, timeout):
    """Probe the primary public endpoint, then its fixed mirror; return the first valid reply."""
    _, method, expected = _PUBLIC_RPC[network]
    if message != {"jsonrpc": "2.0", "id": 1, "method": method, "params": []}:
        raise ValueError("RPC method refused")
    last_reply, last_error = None, None
    for url, protocol in _PUBLIC_RPC_ENDPOINTS[network]:
        try:
            if protocol == "sui_graphql":
                reply = _sui_graphql(url, timeout)
            else:
                reply = _post_json(url, message, timeout, _RESPONSE_LIMITS.get(network, _JSON_LIMIT))
        except Exception as error:  # an unreachable or refusing endpoint moves on to the mirror
            last_error = error
            continue
        if _rpc_reply_passes(method, expected, reply):
            return reply
        last_reply = reply
    if last_reply is not None:
        return last_reply
    raise RuntimeError("Every public endpoint failed") from last_error


def _valid_rpc_result(method, expected, result):
    if method == "eth_chainId":
        return isinstance(result, str) and result == hex(expected)
    if method == "getSlot":
        return type(result) is int and 0 < result < 2**64
    return isinstance(result, dict) and all(
        isinstance(result.get(key), str) and re.fullmatch(r"[0-9]{1,20}", result[key])
        for key in ("epoch", "protocolVersion")
    ) and int(result["protocolVersion"]) > 0 and result.get("chainIdentifier", _SUI_MAINNET_CHAIN) == _SUI_MAINNET_CHAIN


def _rpc_reply_passes(method, expected, response):
    return (isinstance(response, dict) and response.get("jsonrpc") == "2.0"
            and type(response.get("id")) is int and response["id"] == 1
            and "error" not in response and _valid_rpc_result(method, expected, response.get("result")))


def _probe_public_rpcs(transport):
    responses = Queue()

    def probe(network, method, expected):
        request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": []}
        try:
            response = transport(network, request, _RPC_TIMEOUT_S)
            result = "PASS" if _rpc_reply_passes(method, expected, response) else "INVALID_RESPONSE"
        except Exception:
            result = "UNAVAILABLE"
        responses.put((network, result))

    results = dict.fromkeys(_PUBLIC_RPC, "TIMEOUT")
    deadline = time.monotonic() + _RPC_DEADLINE_S
    for network, (_, method, expected) in _PUBLIC_RPC.items():
        Thread(target=probe, args=(network, method, expected), daemon=True).start()
    for _ in _PUBLIC_RPC:
        try:
            network, result = responses.get(timeout=max(0, deadline - time.monotonic()))
        except Empty:
            break
        results[network] = result
    return results


def _profit_passes(values, floor):
    fields = ("gross_profit_usd", "flash_fee_usd", "gas_usd", "tip_usd")
    costs = [values.get(field) for field in fields]
    if not all(isinstance(cost, str) and _USD.fullmatch(cost) for cost in costs):
        return False
    with localcontext(_DECIMAL_CONTEXT):
        gross, flash_fee, gas, tip = map(Decimal, costs)
        net = gross - flash_fee - gas - tip
        return gas > 0 and net > 0 and net >= floor


def _fork_evidence(root, enabled):
    if not enabled:
        return "NOT_REQUESTED", {}
    try:
        path = root / FORK_EVIDENCE_PATH
        if path.resolve() == path and not path.exists():
            return "MISSING", {}
        evidence = _decode_json(_sealed_bytes(root, FORK_EVIDENCE_PATH, limit=_JSON_LIMIT))
        checked_at = evidence["checked_at_unix_s"]
        if (evidence["schema"] != FORK_EVIDENCE_SCHEMA or type(checked_at) is not int
                or not 0 <= int(time.time()) - checked_at <= FORK_MAX_AGE_S
                or not isinstance(evidence["networks"], dict)):
            return "INVALID_OR_STALE", {}
        return "OWNER_RECORDED", evidence["networks"]
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
        return "INVALID_OR_MISSING", {}


def _network_report(network, raw, floor):
    if not isinstance(raw, dict):
        raw = {}
    height = raw.get("pinned_height")
    _, _, chain_id = _PUBLIC_RPC[network]
    identity = chain_id if chain_id is not None else {"solana": "mainnet-beta", "sui": "35834a8a"}[network]
    pinned = (type(height) is int and 0 < height < 2**64
              and type(raw.get("chain")) is type(identity) and raw["chain"] == identity
              and raw.get("reads_only") is True)
    return {
        "pinned_fork_reported": pinned,
        "gas_runway_reported": pinned and raw.get("gas_runway_verified") is True,
        "executor_bytecode_reported": "executor_bytecode_match" in _FORK_CASES[network]
        and pinned and raw.get("executor_bytecode_match") is True,
        "simulation_reported": (
            pinned and all(raw.get(case) is True for case in _FORK_CASES[network])
            and all(raw.get(case) is True for case in (
                "profitable_case_succeeded", "unprofitable_case_reverted", "principal_repaid",
                "no_residual_exposure", "no_directional_sharpe_gate",
            )) and _profit_passes(raw, floor)
        ),
    }


def _gas_plan():
    plan = {"stage_minimum_usd": "50", "stage_maximum_usd": "500"}
    for name, amounts in (("starter", (15, 15, 0, 0, 75, 15, 30)),
                          ("full", (25, 25, 25, 65, 150, 60, 100))):
        allocations = dict(zip(_PUBLIC_RPC, map(Decimal, amounts), strict=True))
        with localcontext(_DECIMAL_CONTEXT):
            plan[name] = {"allocations_usd": {key: format(value, "f") for key, value in allocations.items()},
                          "total_usd": format(sum(allocations.values(), Decimal(0)), "f")}
    return plan | {"evm_l2_reference_usd": ["30", "100"], "solana_reference_sol": ["0.5", "1.5"],
                   "sui_reference_sui": ["15", "40"], "hyperevm_reference_usd": ["30", "100"]}


def _percent(passed, total):
    if total <= 0:
        return Decimal("0.00")
    with localcontext(_DECIMAL_CONTEXT):
        return (100 * Decimal(passed) / total).quantize(Decimal("0.01"))


def _track(checks, environment, networks, floor, **details):
    percent = _percent(sum(checks.values()), len(checks))
    blockers = [name for name, passed in checks.items() if not passed]
    engineering = {name: passed for name, passed in checks.items() if name not in ACCOUNT_CONNECTION_CHECKS}
    return {
        "status": "BLOCKED" if blockers else "DRY_RUN_EVIDENCE_COMPLETE",
        "readiness_pct": format(percent, "f"),
        "checks": checks,
        "blockers": blockers,
        "environment": environment,
        "networks": networks,
        "minimum_net_profit_usd": format(floor, "f"),
        **details,
        "engineering_checks_passed": sum(engineering.values()),
        "engineering_checks_total": len(engineering),
        "engineering_readiness_pct": format(_percent(sum(engineering.values()), len(engineering)), "f"),
        "engineering_blockers": [name for name, passed in engineering.items() if not passed],
        "account_connection_blockers": [name for name in ACCOUNT_CONNECTION_CHECKS
                                        if name in checks and not checks[name]],
    }


def _pre_account_summary(tracks, public_rpc, probed):
    passed = sum(track["engineering_checks_passed"] for track in tracks.values())
    total = sum(track["engineering_checks_total"] for track in tracks.values())
    rpc_passed = sum(status == "PASS" for status in public_rpc.values())
    engineering_done = total > 0 and passed == total
    rpc_verified = probed and rpc_passed == len(_PUBLIC_RPC)
    remaining = {name: list(track["account_connection_blockers"]) for name, track in tracks.items()}
    account_remaining = any(remaining.values())
    return {
        "engineering_checks_passed": passed,
        "engineering_checks_total": total,
        "engineering_readiness_pct": format(_percent(passed, total), "f"),
        "all_engineering_checks_passed": engineering_done,
        "engineering_blockers": {name: list(track["engineering_blockers"]) for name, track in tracks.items()},
        "public_rpc_probed": probed,
        "public_rpc_passed": rpc_passed,
        "public_rpc_total": len(_PUBLIC_RPC),
        "public_rpc_verified": rpc_verified,
        "account_connection_blockers": remaining,
        "account_connection_remaining": account_remaining,
        "only_account_connection_remaining": engineering_done and rpc_verified and account_remaining,
    }


def run_4chain_preflight_snapshot(
    *, root=ROOT, environ=None, probe_public_rpcs=False, include_fork_evidence=False, rpc_transport=None,
):
    """Audit the checkout and optional local, owner-reviewed fork records."""
    root = Path(root).resolve()
    env = os.environ if environ is None else environ
    lock = _launch_lock(root)
    rust = _rust_report()
    fork_status, evidence = _fork_evidence(root, include_fork_evidence)
    solana, sui, hyper = _solana_policy(), _sui_policy(), _hyperevm_policy(root)
    environment = {
        "evm": _env_status(env, ("EVM_RPC_ARB", "EVM_RPC_BASE", "EVM_RPC_OP", "EVM_RPC_ETH"),
                           "EVM_GAS_WALLET_CONFIGURED", "EVM_MEV_LIVE_ARMED", evm=True),
        "solana": _env_status(env, ("SOLANA_PRIVATE_RPC_CONFIGURED", "JITO_BLOCK_ENGINE_CONFIGURED"),
                              "SOLANA_GAS_WALLET_CONFIGURED", "SOLANA_BOT_LIVE_ARMED"),
        "sui": _env_status(env, ("SUI_PRIVATE_RPC_CONFIGURED",), "SUI_GAS_WALLET_CONFIGURED", "SUI_PTB_LIVE_ARMED"),
        "hyperevm": _env_status(env, ("HYPEREVM_RPC_CONFIGURED",), "HYPEREVM_GAS_WALLET_CONFIGURED",
                               "HYPEREVM_BOT_LIVE_ARMED"),
    }
    evm_env, evm_checks = environment["evm"]
    evm_env["EVM_FLASH_EXECUTOR_ADDR"] = _executor_address(env.get("EVM_FLASH_EXECUTOR_ADDR"))
    evm_checks["executor_address_configured"] = evm_env["EVM_FLASH_EXECUTOR_ADDR"]
    multi_rust = rust["groups"]["multichain_amm"]
    solana_rust = rust["groups"]["solana_amm"]
    native_multi_fast = multi_rust["native_kernels"] == 5 and multi_rust["under_1ms"]
    checks_by_track = {
        "evm": {"sealed_executor_source": lock["status"] == "VERIFIED" and lock["source_sha256"] is not None,
                "compiled_executor_bytecode": lock["artifact"] == "VERIFIED", "native_solver": native_multi_fast},
        "solana": {
            "native_solver": solana_rust["native_kernels"] == 5 and solana_rust["under_1ms"],
            "native_speed_stack": rust["groups"]["speed_stack"]["under_1ms"],
            "fee_and_protocol_policy": all(solana.get(key) is True for key in (
                "drift_blocked", "unverified_zero_bp_refused", "one_bp_rounds_up",
            )),
        },
        "sui": {"native_deepbook": multi_rust["kernels"]["sui_deepbook_clob"],
                "ptb_and_deepbook_fixtures": (root / "apex/sui_ptb_zero_contract_engine.py").is_file()
                and all(sui.get(key) is True for key in (
                    "no_custom_contract", "receipt_fixture_pass", "lot_size_min_size_fixture_pass",
                ))},
        "hyperevm": {"native_solver": native_multi_fast,
                     "local_execution_invariants": all(hyper.get(key) is True for key in (
                         "shadow_sources_present", "small_block_guard_matches", "corewriter_matches",
                         "read_precompile_matches",
                     ))},
    }
    details = {
        "evm": {},
        "solana": {"kamino_and_drift": solana},
        "sui": {"ptb": sui, "custom_deployment_usd": "0"},
        "hyperevm": {"invariants": hyper, "corewriter_cross_domain_atomic": False,
                     "corewriter_cross_domain_status": "BLOCKED_ASYNC_SETTLEMENT",
                     "same_domain_small_block_gas_cap": 2_700_000},
    }
    tracks = {}
    for track, networks in _NETWORKS.items():
        env_report, env_checks = environment[track]
        runner_flags = {name: not _disarmed(env.get(name)) for name in _RUNNER_ARM_FLAGS[track]}
        env_report.update(runner_flags)
        env_checks["disarmed"] = env_checks["disarmed"] and not any(runner_flags.values())
        floor = _FLOORS_USD[track]
        fork = {network: _network_report(network, evidence.get(network), floor) for network in networks}
        checks = env_checks | checks_by_track[track] | {
            "fork_gas_runway": all(row["gas_runway_reported"] for row in fork.values()),
            "fork_atomic_simulation": all(row["simulation_reported"] for row in fork.values()),
        }
        tracks[track] = _track(checks, env_report, fork, floor, **details[track])

    public_rpc = (_probe_public_rpcs(_rpc_http if rpc_transport is None else rpc_transport)
                  if probe_public_rpcs else dict.fromkeys(_PUBLIC_RPC, "NOT_REQUESTED"))
    body = {
        "schema": SCHEMA,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "launch_lock": lock,
        "rust": rust,
        "gas_plan": _gas_plan(),
        "fork_evidence_status": fork_status,
        "chains": tracks,
        "public_rpc": public_rpc,
        "pre_account_summary": _pre_account_summary(tracks, public_rpc, bool(probe_public_rpcs)),
    }
    return body | {"snapshot_sha256": hashlib.sha256(canonical_json(body).encode()).hexdigest()}


def verify_snapshot(snapshot):
    """Verify the content digest of a serialized v1 snapshot."""
    try:
        claimed = snapshot.get("snapshot_sha256")
        if snapshot.get("schema") != SCHEMA or not isinstance(claimed, str) or not re.fullmatch(r"[0-9a-f]{64}", claimed):
            return False
        body = {key: value for key, value in snapshot.items() if key != "snapshot_sha256"}
        return hmac.compare_digest(claimed, hashlib.sha256(canonical_json(body).encode()).hexdigest())
    except (AttributeError, RecursionError, TypeError, ValueError):
        return False

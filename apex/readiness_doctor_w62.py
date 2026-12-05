"""Wave 62 readiness doctor extension: Stages 4-7, the Wave 61/62 live-stack safety posture, the live status feeds, the Rust
stage-kernel contract and the owner posture (Pure Lane A; called by apex.full_app_readiness_doctor).

Every check reads source text, a pure AST or a state file. Nothing here imports apex.live, opens a socket, writes a file or prints a
secret: apex/live/* is parsed, never executed. A check that cannot be verified (file missing, AST shape changed, marker gone) is FAIL,
never PASS; a live feed that cannot be read is reported UNKNOWN (the same answer the Control Center reader gives) without failing.

Hard checks decide the verdict (READY_DISARMED needs every hard check at PASS). Advisory checks (hard=False) report owner facts
that do not block readiness when they WARN: a native build that lags its Rust sources, the owner's kill-path config switches, the
ARMED files and the disk floor. An advisory FAIL (disk under 5 GB, an unreadable config) still blocks.

Checks:
  s4_mt5_bridge                    bridge server + EA + transport present; arming flags exact "1" only, default off; EA InpLiveArmed
                                   = false; IC Markets LIVE_AUTHORIZED_DISARMED.
  s57_executors_disarmed           Stage 5/6/7 executors and their rails LIVE_ORDER_CAPABLE=False, mainnet-only, arming exact "1".
  s57_fail_closed_hooks            position readers, expected_amounts_out, chain_probe + intent key (PR #568), increaseLiquidity
                                   refused, cross-strategy netting hard-off (#511).
  w62_relay_gas_floor_i10          the relay gas floor gates openings only; a reduction is refused only when unfundable (#516).
  w62_pooled_http_deadline         whole-request deadline, DNS timeout/cache bounds, network off by default (#518, #527).
  w62_polymarket_journal           v2 snapshot + journal schema and the per-path OS lock (#526, #562).
  w62_evm_signer_fail_closed       allowed_calls empty by default, allow_any_call opt-in (#574).
  w62_hl_vault_bound               vault hashed into the signing call; a vault signer must be wired (#574 B6).
  w62_fleet_rail_hold_split        RAIL_HOLD (recoverable read errors) vs sticky RAIL_HALT (#565).
  w62_carry_pending_isolation      an unknown outcome freezes only its own pair (#567).
  w62_telegram_mainnet_kill        the phone kill path the deploy files start holds mainnet: the bot's /halt all writes
                                   state/paper/GLOBAL_HALT and mainnet.halt_in_place() reads it (#665); /arm refused (#575).
  w62_netfix_no_override           blocked exchange domains never get a DNS fallback; no env override (#571).
  w62_o4_gate_seal                 the order gate verifies the O4 alert seal (#550).
  live_status_feeds                7 /api/live/* + 5 /api/desk/* routes registered and viewer-safe; each feed's current status.
  rust_stage_kernels_contract      stage_kernels/<n> agrees across core_bridge.py, stage_kernels.rs and the N-API twins.
  rust_native_build_freshness      (advisory) native N-API binary / PyO3 wheel present and newer than their Rust sources.
  owner_mainnet_posture            (advisory) flatten_keeps_stops / info_retry in config, that the loop accepts only a record arm()
                                   signed (ARM_SIGNED_ALWAYS, #640), and the ARMED files.
  owner_disk_space                 (advisory) free disk: WARN < 20 GB (the tape recorder warns; it stops at 3 GB), FAIL < 5 GB.
  owner_foreign_host_journals      (advisory, never FAIL) a host-stamped journal holds rows another machine wrote (state/ copied
                                   between machines): WARN with journal names and foreign-row counts only.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import socket
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from apex import full_app_readiness_doctor as D

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False

EXPECTED_STAGE_KERNELS_CONTRACT: int = 2
DISK_WARN_BYTES: int = 20 * 1024 ** 3      # apex/hl_recorder.py WARN_FREE_GB: the tape recorder warns below this (stops at MIN_FREE_GB = 3 GB)
DISK_FAIL_BYTES: int = 5 * 1024 ** 3
REBUILD_HINT: str = "python -m apex.rust_build; cargo build --release --manifest-path rust/apex-napi/Cargo.toml"

MT5_ARM_ENVS: tuple[str, ...] = ("APEX_MT5_BRIDGE_ARMED", "APEX_MT5_LIVE_BRIDGE_ARMED", "APEX_MT5_LIVE_ARMED")
STAGE57_ARM_ENVS: dict[str, str] = {
    "STAGE5_ARM_ENV": "APEX_STAGE5_DERIBIT_VOL_ARMED",
    "STAGE6_ARM_ENV": "APEX_STAGE6_PREDICTION_ARB_ARMED",
    "STAGE7_ARM_ENV": "APEX_DEFI_YIELD_LIVE_ARMED",
}
OWNER_CONFIG_SWITCHES: tuple[str, ...] = ("arm_signed", "flatten_keeps_stops", "info_retry")
ARMED_FILES: tuple[str, ...] = ("state/mainnet/ARMED", "state/carry/ARMED", "state/bn_hl_pair/production/ARMED")
MAINNET_LOOP_REL = "apex/live/mainnet.py"  # read as text/AST only (ARM_SIGNED_ALWAYS); never imported here

LIVE_ROUTES: tuple[str, ...] = (
    "/api/live/mt5_bridge", "/api/live/fleet_reconcile", "/api/live/carry_runner", "/api/live/kernels",
    "/api/live/stage5_7", "/api/live/ws_health", "/api/live/relay_fanout",
)
DESK_ROUTES: tuple[str, ...] = (
    "/api/desk/o4_alert", "/api/desk/o2_liq_map_engine", "/api/desk/o1_liquidation_shadow", "/api/desk/o3_oracle_lag",
    "/api/desk/r1_rate_map",
)
LSF_REL = "apex/live/live_status_feeds.py"
DSF_REL = "apex/live/desk_status_feeds.py"

# Every source file the Wave 62 checks read (tests copy exactly these into a temporary tree).
W62_INSPECTED_FILES: tuple[str, ...] = (
    "apex/live/mt5_live_bridge_server.py",
    "apex/live/mt5_ea/ApexLiveBridgeEA.mq5",
    "apex/live/mt5_ea/README.md",
    "apex/live/mt5_ea_verifier.py",
    "apex/live/mt5_gold_fx_exec.py",
    "apex/live/deribit_mt5_pred_transports.py",
    "apex/multi_venue_golive_connector.py",
    "apex/live/stage5_7_live_executors.py",
    "apex/live/deribit_options_exec.py",
    "apex/live/prediction_markets_exec.py",
    "apex/live/defi_yield_clmm_exec.py",
    "apex/live/onchain_relay_transports.py",
    "apex/live/hl_carry_and_fade_bridge.py",
    "apex/live/w60_wiring_providers.py",
    "apex/live/pooled_http.py",
    "apex/live/live_signers.py",
    "apex/live/hl_universal_transport.py",
    "apex/live/fleet_reconciler.py",
    "apex/live/mainnet_fleet_wiring.py",
    "apex/carry_exec/engine.py",
    "apex/ops/telegram_kill_bridge.py",
    "apex/telegram_killswitch_bot.py",
    "apex/live/mainnet.py",
    "deploy/systemd/apex-telegram-killswitch.service",
    "apex/netfix.py",
    "apex/live/order_gate.py",
    "apex/app/server.py",
    "apex/security_audit.py",
    LSF_REL,
    DSF_REL,
    "apex/core_bridge.py",
    "rust/apex-core/src/stage_kernels.rs",
    "rust/apex-napi/fleet_twins.mjs",
    "rust/apex-napi/index.mjs",
    "rust/apex-napi/src/kernels.rs",
    "rust/apex-napi/Cargo.toml",
)

_NONLITERAL = object()


# ---------------------------------------------------------------------------
# Pure-AST helpers (apex/live/* is parsed, never imported)
# ---------------------------------------------------------------------------

def _parse(root: Path, rel: str) -> tuple[ast.Module | None, str | None, str | None]:
    text, err = D._read_text_regular(root / rel)
    if err is not None or text is None:
        return None, None, f"{rel}:{err or 'unreadable'}"
    try:
        return ast.parse(text, filename=rel), text, None
    except SyntaxError as exc:
        return None, text, f"{rel}:syntax_error:{exc.msg}"


_NUM_OPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b, ast.Div: lambda a, b: a / b,
    ast.FloorDiv: lambda a, b: a // b, ast.LShift: lambda a, b: a << b,
}


def _num(node: ast.AST) -> int | float:
    """A constant numeric expression such as `3 * 3600.0` or `1 << 20` (no names, no calls, no **)."""
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return -_num(node.operand)
    if isinstance(node, ast.BinOp) and type(node.op) in _NUM_OPS:
        left, right = _num(node.left), _num(node.right)
        if isinstance(node.op, ast.LShift) and (type(left) is not int or type(right) is not int or not 0 <= right <= 64):
            raise ValueError("shift out of range")
        return _NUM_OPS[type(node.op)](left, right)
    raise ValueError("not a constant numeric expression")


def _literal(node: ast.AST) -> Any:
    """ast.literal_eval plus frozenset()/set()/tuple() calls over one literal argument and constant arithmetic."""
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("frozenset", "set", "tuple")
            and not node.keywords and len(node.args) <= 1):
        inner = ast.literal_eval(node.args[0]) if node.args else ()
        return {"frozenset": frozenset, "set": set, "tuple": tuple}[node.func.id](inner)
    if isinstance(node, ast.BinOp):
        return _num(node)
    return ast.literal_eval(node)


def _assign_pairs(body: list[ast.stmt]) -> list[tuple[str, ast.AST]]:
    pairs: list[tuple[str, ast.AST]] = []
    for stmt in body:
        if isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name):
                    pairs.append((tgt.id, stmt.value))
                elif (isinstance(tgt, ast.Tuple) and isinstance(stmt.value, ast.Tuple)
                      and len(tgt.elts) == len(stmt.value.elts)):
                    pairs.extend((t.id, v) for t, v in zip(tgt.elts, stmt.value.elts) if isinstance(t, ast.Name))
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            pairs.append((stmt.target.id, stmt.value))
    return pairs


def _consts(body: list[ast.stmt]) -> dict[str, Any]:
    """Literal assignments in a module or class body (last one wins); non-literal values map to _NONLITERAL."""
    out: dict[str, Any] = {}
    for name, node in _assign_pairs(body):
        try:
            out[name] = _literal(node)
        except (ValueError, TypeError, SyntaxError, RecursionError, ArithmeticError):
            out[name] = _NONLITERAL
    return out


def _nodes(body: list[ast.stmt]) -> dict[str, ast.AST]:
    return {name: node for name, node in _assign_pairs(body)}


def _class(tree: ast.Module, name: str) -> ast.ClassDef | None:
    for stmt in tree.body:
        if isinstance(stmt, ast.ClassDef) and stmt.name == name:
            return stmt
    return None


def _func(body: list[ast.stmt], name: str) -> ast.FunctionDef | None:
    for stmt in body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name == name:
            return stmt  # type: ignore[return-value]
    return None


def _any_func(tree: ast.Module, name: str) -> ast.FunctionDef | None:
    """A module-level function or a method of any top-level class."""
    hit = _func(tree.body, name)
    if hit is not None:
        return hit
    for stmt in tree.body:
        if isinstance(stmt, ast.ClassDef):
            hit = _func(stmt.body, name)
            if hit is not None:
                return hit
    return None


def _params(fn: ast.FunctionDef) -> dict[str, ast.AST | None]:
    a = fn.args
    pos = [*a.posonlyargs, *a.args]
    defaults: list[ast.AST | None] = [None] * (len(pos) - len(a.defaults)) + list(a.defaults)
    out: dict[str, ast.AST | None] = {arg.arg: d for arg, d in zip(pos, defaults)}
    out.update({arg.arg: d for arg, d in zip(a.kwonlyargs, a.kw_defaults)})
    return out


def _is_const(node: ast.AST | None, value: Any) -> bool:
    return isinstance(node, ast.Constant) and type(node.value) is type(value) and node.value == value


def _calls(fn: ast.AST, name: str) -> bool:
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            f = node.func
            if (isinstance(f, ast.Name) and f.id == name) or (isinstance(f, ast.Attribute) and f.attr == name):
                return True
    return False


def _segment(text: str, node: ast.AST) -> str:
    return ast.get_source_segment(text, node) or ""


def _expect_consts(rel: str, consts: Mapping[str, Any], expected: Mapping[str, Any], errors: list[str]) -> None:
    for key, want in expected.items():
        got = consts.get(key, _NONLITERAL)
        if got is _NONLITERAL or type(got) is not type(want) or got != want:
            shown = "missing_or_nonliteral" if got is _NONLITERAL else repr(got)[:60]
            errors.append(f"{rel}:{key}={shown}!=expected({want!r})")


def _check(check_id: str, title: str, errors: list[str], ok_detail: str, details: Mapping[str, Any], *,
           warnings: list[str] | None = None, hard: bool = True) -> dict[str, Any]:
    warnings = warnings or []
    if errors:
        status, detail = D.STATUS_FAIL, f"{'; '.join(errors[:6])}" + (f" (+{len(errors) - 6} more)" if len(errors) > 6 else "")
    elif warnings:
        status, detail = D.STATUS_WARN, f"{ok_detail} | WARN: {'; '.join(warnings[:4])}"
    else:
        status, detail = D.STATUS_PASS, ok_detail
    return D._make_check(check_id, title, status, detail, {**details, "errors": errors, "warnings": warnings}, hard=hard)


# ---------------------------------------------------------------------------
# Stage 4 -- MT5 gold / FX bridge (IC Markets)
# ---------------------------------------------------------------------------

_DEFAULT_ON_RE = re.compile(r"""\.get\(\s*["']([A-Z0-9_]*ARMED)["']\s*,\s*["']1["']\s*\)""")


def check_s4_mt5_bridge(root: Path, owner_actions: list[str], env: Mapping[str, str]) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    files = ("apex/live/mt5_live_bridge_server.py", "apex/live/mt5_ea/ApexLiveBridgeEA.mq5", "apex/live/mt5_ea/README.md",
             "apex/live/mt5_ea_verifier.py", "apex/live/mt5_gold_fx_exec.py", "apex/live/deribit_mt5_pred_transports.py")
    missing = [rel for rel in files if not D._probe_lstat(root / rel)["is_file"]]
    if missing:
        errors.append(f"missing:{','.join(missing)}")

    srv_rel = "apex/live/mt5_live_bridge_server.py"
    tree, text, err = _parse(root, srv_rel)
    if err:
        errors.append(err)
    elif tree is not None and text is not None:
        _expect_consts(srv_rel, _consts(tree.body), {"LIVE_ORDER_CAPABLE": False, "STRICT_MAINNET_ONLY": True,
                                                     "ARMED_ENV": "APEX_MT5_LIVE_BRIDGE_ARMED"}, errors)
        if not re.search(r"""\.get\(\s*ARMED_ENV\s*\)\s*==\s*["']1["']""", text):
            errors.append(f"{srv_rel}:arming_not_exact_1")

    tr_rel = "apex/live/deribit_mt5_pred_transports.py"
    tree, text, err = _parse(root, tr_rel)
    if err:
        errors.append(err)
    elif tree is not None and text is not None:
        _expect_consts(tr_rel, _consts(tree.body), {"LIVE_ORDER_CAPABLE": False, "STRICT_MAINNET_ONLY_DEFAULT": True}, errors)
        cls = _class(tree, "Mt5BridgeTransport")
        if cls is None:
            errors.append(f"{tr_rel}:Mt5BridgeTransport_missing")
        else:
            _expect_consts(f"{tr_rel}:Mt5BridgeTransport", _consts(cls.body), {"FLAG_ENV": "APEX_MT5_BRIDGE_ARMED"}, errors)
            init = _func(cls.body, "__init__")
            prm = _params(init) if init is not None else {}
            if not _is_const(prm.get("allow_network"), False):
                errors.append(f"{tr_rel}:Mt5BridgeTransport.allow_network_default_not_False")
            if not _is_const(prm.get("require_real_account"), True):
                errors.append(f"{tr_rel}:Mt5BridgeTransport.require_real_account_default_not_True")
        if not re.search(r"""\.get\(\s*self\.FLAG_ENV\s*\)\s*==\s*["']1["']""", text):
            errors.append(f"{tr_rel}:transport_arming_not_exact_1")

    fx_rel = "apex/live/mt5_gold_fx_exec.py"
    tree, _, err = _parse(root, fx_rel)
    if err:
        errors.append(err)
    elif tree is not None:
        _expect_consts(fx_rel, _consts(tree.body), {"LIVE_ORDER_CAPABLE": False}, errors)

    default_on: list[str] = []
    for rel in (srv_rel, tr_rel, fx_rel, "apex/live/mt5_ea_verifier.py"):
        txt, rerr = D._read_text_regular(root / rel)
        if rerr is None and txt is not None:
            default_on += [f"{rel}:{m.group(1)}" for m in _DEFAULT_ON_RE.finditer(txt)]
    if default_on:
        errors.append(f"arm_flag_defaults_on:{','.join(default_on[:4])}")

    ea_rel = "apex/live/mt5_ea/ApexLiveBridgeEA.mq5"
    ea_txt, ea_err = D._read_text_regular(root / ea_rel)
    ea_disarmed = bool(ea_txt) and re.search(r"input\s+bool\s+InpLiveArmed\s*=\s*false\s*;", ea_txt or "") is not None
    if ea_err is None and not ea_disarmed:
        errors.append(f"{ea_rel}:InpLiveArmed_default_not_false")

    conn_rel = "apex/multi_venue_golive_connector.py"
    conn_txt, conn_err = D._read_text_regular(root / conn_rel)
    posture_ok = bool(conn_txt) and re.search(
        r"""IC Markets[^\n]*["']status["']\s*:\s*LIVE_AUTHORIZED_DISARMED""", conn_txt or "") is not None and re.search(
        r"""^LIVE_AUTHORIZED_DISARMED\s*=\s*["']LIVE_AUTHORIZED_DISARMED["']""", conn_txt or "", re.MULTILINE) is not None
    if conn_err is not None:
        errors.append(f"{conn_rel}:{conn_err}")
    elif not posture_ok:
        errors.append(f"{conn_rel}:IC_Markets_not_LIVE_AUTHORIZED_DISARMED")

    armed_here = sorted(k for k in MT5_ARM_ENVS if str(env.get(k, "")).strip() == "1")
    if armed_here:
        warnings.append(f"arming env set to 1 in this shell: {','.join(armed_here)}")
    if not errors:
        owner_actions.append(
            "Stage 4 (MT5 / IC Markets): attach ApexLiveBridgeEA on a REAL account with InpLiveArmed=true, set "
            "APEX_MT5_BRIDGE_HMAC_SECRET (>=32 chars) + APEX_MT5_LIVE_BRIDGE_ARMED=1 + APEX_MT5_BRIDGE_ARMED=1 in the bridge process, "
            "and wire the rail via an owner-approved Lane B PR (held: #548)."
        )
    return _check(
        "s4_mt5_bridge", "Stage 4 MT5 Bridge (server + EA + transport, disarmed)", errors,
        "bridge server + EA + transport present; arming exact \"1\" only (default off); EA InpLiveArmed=false; "
        "IC Markets LIVE_AUTHORIZED_DISARMED",
        {"missing_files": missing, "ea_ships_disarmed": ea_disarmed, "ic_markets_live_authorized_disarmed": posture_ok,
         "arm_envs_set_in_this_shell": armed_here},
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Stages 5-7 -- Deribit vol + hedge, prediction Dutch-book, DeFi yield / CLMM
# ---------------------------------------------------------------------------

S57_REL = "apex/live/stage5_7_live_executors.py"


def check_s57_executors_disarmed(root: Path, owner_actions: list[str], env: Mapping[str, str]) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    tree, text, err = _parse(root, S57_REL)
    if err:
        errors.append(err)
    elif tree is not None and text is not None:
        _expect_consts(S57_REL, _consts(tree.body), {"LIVE_ORDER_CAPABLE": False, "STRICT_MAINNET_ONLY": True,
                                                     "EXECUTION_MODE": "DISARMED_EXECUTOR", **STAGE57_ARM_ENVS}, errors)
        fn = _func(tree.body, "arm_flag")
        seg = _segment(text, fn) if fn is not None else ""
        if not re.search(r"""\.get\(\s*name\s*,\s*["']0["']\s*\)\s*==\s*["']1["']""", seg):
            errors.append(f"{S57_REL}:arm_flag_not_exact_1_default_0")
        for cls_name in ("DeribitVolLiveExecutor", "PredictionArbLiveExecutor", "DefiClmmYieldLiveExecutor"):
            if _class(tree, cls_name) is None:
                errors.append(f"{S57_REL}:{cls_name}_missing")
        default_on = [m.group(1) for m in _DEFAULT_ON_RE.finditer(text)]
        if default_on:
            errors.append(f"{S57_REL}:arm_flag_defaults_on:{','.join(default_on)}")
    rails = ("apex/live/deribit_options_exec.py", "apex/live/prediction_markets_exec.py", "apex/live/defi_yield_clmm_exec.py",
             "apex/live/onchain_relay_transports.py", "apex/live/w60_wiring_providers.py")
    for rel in rails:
        rtree, _, rerr = _parse(root, rel)
        if rerr:
            errors.append(rerr)
        elif rtree is not None:
            _expect_consts(rel, _consts(rtree.body), {"LIVE_ORDER_CAPABLE": False}, errors)
    armed_here = sorted(v for v in STAGE57_ARM_ENVS.values() if str(env.get(v, "")).strip() == "1")
    if armed_here:
        warnings.append(f"arming env set to 1 in this shell: {','.join(armed_here)}")
    if not errors:
        owner_actions.append(
            "Stages 5-7: executors are unwired. Arming needs the owner's Lane B wiring PR (held: #548) with real position readers, "
            "chain_probe and an intent key per deleverage, then APEX_STAGE5_DERIBIT_VOL_ARMED / APEX_STAGE6_PREDICTION_ARB_ARMED / "
            "APEX_DEFI_YIELD_LIVE_ARMED=1 plus each transport's own flag (Stage 6 also needs the counsel record, #569)."
        )
    return _check(
        "s57_executors_disarmed", "Stages 5-7 Executors & Rails Disarmed (Pure AST)", errors,
        "3 executors + 5 rails LIVE_ORDER_CAPABLE=False, STRICT_MAINNET_ONLY, arming exact \"1\" (default \"0\")",
        {"arm_envs": sorted(STAGE57_ARM_ENVS.values()), "arm_envs_set_in_this_shell": armed_here}, warnings=warnings,
    )


def check_s57_fail_closed_hooks(root: Path) -> dict[str, Any]:
    errors: list[str] = []
    found: dict[str, bool] = {}
    tree, text, err = _parse(root, S57_REL)
    if err:
        errors.append(err)
    elif tree is not None and text is not None:
        hooks = (("DeribitVolLiveExecutor", ("hedge_position_reader", "option_position_reader")),
                 ("PredictionArbLiveExecutor", ("position_reader",)),
                 ("DefiClmmYieldLiveExecutor", ("chain_probe",)))
        for cls_name, names in hooks:
            cls = _class(tree, cls_name)
            init = _func(cls.body, "__init__") if cls is not None else None
            prm = _params(init) if init is not None else {}
            for n in names:
                found[f"{cls_name}.{n}"] = n in prm
                if n not in prm:
                    errors.append(f"{S57_REL}:{cls_name}.__init__ lacks {n}")
        for cls_name, field in (("RebalancePlan", "expected_amounts_out"), ("DeleveragePlan", "intent_key")):
            cls = _class(tree, cls_name)
            has = cls is not None and field in _nodes(cls.body) or (
                cls is not None and any(isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name) and s.target.id == field
                                        for s in cls.body))
            found[f"{cls_name}.{field}"] = bool(has)
            if not has:
                errors.append(f"{S57_REL}:{cls_name}.{field}_missing")
        for marker in ("DELEVERAGE_INTENT_KEY_REQUIRED", "DELEVERAGE_RETRY_NONCE_MISMATCH",
                       "REBALANCE_INCREASE_LIQUIDITY_CANNOT_BIND_RANGE", "RECONCILE_REQUIRED"):
            found[marker] = f'"{marker}"' in text or f"'{marker}'" in text
            if not found[marker]:
                errors.append(f"{S57_REL}:missing_refusal:{marker}")
    br_rel = "apex/live/hl_carry_and_fade_bridge.py"
    btree, btext, berr = _parse(root, br_rel)
    netting_off = False
    if berr:
        errors.append(berr)
    elif btree is not None and btext is not None:
        nd = _consts(btree.body).get("NETTING_DISABLED")
        netting_off = (isinstance(nd, str) and nd.startswith("NETTING_DISABLED")
                       and re.search(r"self\.netting\s*=\s*False", btext) is not None
                       and re.search(r"self\.netting\s*=\s*True", btext) is None)
        if not netting_off:
            errors.append(f"{br_rel}:cross_strategy_netting_not_hard_off")
    found["netting_hard_off"] = netting_off
    return _check(
        "s57_fail_closed_hooks", "Stages 5-7 Fail-Closed Hooks (#513, #568, #511)", errors,
        "position readers, expected_amounts_out, chain_probe + intent-key refusal, increaseLiquidity refused, netting hard-off",
        {"hooks": found},
    )


# ---------------------------------------------------------------------------
# Wave 61 / 62 live-stack safety posture
# ---------------------------------------------------------------------------

def check_w62_relay_gas_floor(root: Path) -> dict[str, Any]:
    rel = "apex/live/onchain_relay_transports.py"
    errors: list[str] = []
    tree, text, err = _parse(root, rel)
    if err:
        errors.append(err)
    elif text is not None and tree is not None:
        _expect_consts(rel, _consts(tree.body), {"LIVE_ORDER_CAPABLE": False}, errors)
        for marker in ("I10", '"GAS_FLOOR_BREACH"', '"GAS_FLOOR_UNVERIFIED"', '"REDUCTION_UNFUNDABLE"', "floor_waived_for_reduction"):
            if marker not in text:
                errors.append(f"{rel}:missing:{marker.strip(chr(34))}")
        if not re.search(r"if\s+not\s+risk_reducing\s*:[^\n]*\n\s*return\s+TransportResult\(\s*\"BLOCKED\",\s*\"GAS_FLOOR_BREACH\"", text):
            errors.append(f"{rel}:gas_floor_not_openings_only")
        if not re.search(r"cost_covered\"?\)?\s*is\s+not\s+True", text):
            errors.append(f"{rel}:reduction_refusal_not_bound_to_bundle_cost")
    return _check("w62_relay_gas_floor_i10", "Relay Gas Floor I10 (reductions never blocked, #516)", errors,
                  "reserve floor gates openings only; a reduction is refused only when the balance cannot pay its bundle", {})


def check_w62_pooled_http(root: Path) -> dict[str, Any]:
    rel = "apex/live/pooled_http.py"
    errors: list[str] = []
    seen: dict[str, Any] = {}
    tree, _, err = _parse(root, rel)
    if err:
        errors.append(err)
    elif tree is not None:
        c = _consts(tree.body)
        _expect_consts(rel, c, {"LIVE_ORDER_CAPABLE": False, "STRICT_MAINNET_ONLY": True}, errors)
        num = lambda k: c.get(k) if type(c.get(k)) in (int, float) else None  # noqa: E731
        deadline, dns, conn = num("DEFAULT_REQUEST_DEADLINE_S"), num("DEFAULT_DNS_TIMEOUT_S"), num("DEFAULT_CONNECT_TIMEOUT_S")
        seen = {"request_deadline_s": deadline, "dns_timeout_s": dns, "connect_timeout_s": conn,
                "dns_cache_max_hosts": num("DNS_CACHE_MAX_HOSTS"), "dns_max_inflight": num("DNS_MAX_INFLIGHT")}
        if deadline is None or not 0 < deadline <= 60:
            errors.append(f"{rel}:DEFAULT_REQUEST_DEADLINE_S_invalid")
        if dns is None or deadline is None or not 0 < dns < deadline:
            errors.append(f"{rel}:DEFAULT_DNS_TIMEOUT_S_not_below_deadline")
        if conn is None or deadline is None or not 0 < conn <= deadline:
            errors.append(f"{rel}:DEFAULT_CONNECT_TIMEOUT_S_not_within_deadline")
        for k in ("DNS_CACHE_MAX_HOSTS", "DNS_MAX_INFLIGHT"):
            if type(c.get(k)) is not int or c[k] <= 0:
                errors.append(f"{rel}:{k}_not_positive_int")
        kw = c.get("KEEP_WARM_METHODS")
        if not isinstance(kw, frozenset) or not kw or not kw <= {"GET", "HEAD"}:
            errors.append(f"{rel}:KEEP_WARM_METHODS_not_read_only")
        cls = _class(tree, "PooledMainnetHttpClient")
        init = _func(cls.body, "__init__") if cls is not None else None
        prm = _params(init) if init is not None else {}
        if not _is_const(prm.get("allow_network"), False):
            errors.append(f"{rel}:allow_network_default_not_False")
        dflt = prm.get("request_deadline_s")
        if not (isinstance(dflt, ast.Name) and dflt.id == "DEFAULT_REQUEST_DEADLINE_S"):
            errors.append(f"{rel}:request_deadline_s_default_not_DEFAULT_REQUEST_DEADLINE_S")
    return _check("w62_pooled_http_deadline", "Pooled HTTP Whole-Request Deadline & DNS Bounds (#518, #527)", errors,
                  f"deadline {seen.get('request_deadline_s')} s, DNS {seen.get('dns_timeout_s')} s, connect "
                  f"{seen.get('connect_timeout_s')} s; network off by default; keep-warm GET/HEAD only", {"constants": seen})


def check_w62_polymarket_journal(root: Path) -> dict[str, Any]:
    rel = "apex/live/deribit_mt5_pred_transports.py"
    errors: list[str] = []
    tree, text, err = _parse(root, rel)
    if err:
        errors.append(err)
    elif tree is not None and text is not None:
        _expect_consts(rel, _consts(tree.body), {"POLY_INDEX_SCHEMA": "apex.polymarket.cloid_index.v2",
                                                 "POLY_INDEX_SCHEMA_V1": "apex.polymarket.cloid_index.v1",
                                                 "POLY_JOURNAL_SCHEMA": "apex.polymarket.cloid_journal.v1"}, errors)
        for marker in ('"POLY_INDEX_LOCKED"', "msvcrt.locking", "LK_NBLCK", "fcntl.flock", "LOCK_NB", "POLY_JOURNAL_GENESIS"):
            if marker not in text:
                errors.append(f"{rel}:missing:{marker.strip(chr(34))}")
    return _check("w62_polymarket_journal", "Polymarket v2 Journal Schema & Per-Path OS Lock (#526, #562)", errors,
                  "cloid_index.v2 snapshot + cloid_journal.v1, exclusive non-blocking OS lock per index path (POLY_INDEX_LOCKED)", {})


def check_w62_evm_signer(root: Path) -> dict[str, Any]:
    rel = "apex/live/live_signers.py"
    errors: list[str] = []
    tree, _, err = _parse(root, rel)
    if err:
        errors.append(err)
    elif tree is not None:
        c = _consts(tree.body)
        # live_signers is live-reachable since PR #578 (the HL L1 signer signs mainnet order batches from apex/desk/execution.py),
        # so its flag is True by design; what keeps the EVM signer safe is the fail-closed call policy checked below.
        _expect_consts(rel, c, {"LIVE_ORDER_CAPABLE": True, "STRICT_MAINNET_ONLY": True}, errors)
        req = c.get("STAGE7_SIGNER_REQUIRED_KWARGS")
        if not isinstance(req, tuple) or "allowed_calls" not in req:
            errors.append(f"{rel}:STAGE7_SIGNER_REQUIRED_KWARGS_lacks_allowed_calls")
        cls = _class(tree, "EvmCallPolicy")
        fields = _nodes(cls.body) if cls is not None else {}
        ac = fields.get("allowed_calls")
        if not (isinstance(ac, ast.Call) and isinstance(ac.func, ast.Name) and ac.func.id == "frozenset" and not ac.args):
            errors.append(f"{rel}:EvmCallPolicy.allowed_calls_default_not_empty")
        if not _is_const(fields.get("allow_any_call"), False):
            errors.append(f"{rel}:EvmCallPolicy.allow_any_call_default_not_False")
        fn = _func(tree.body, "make_evm_call_policy")
        prm = _params(fn) if fn is not None else {}
        if not _is_const(prm.get("allow_any_call"), False):
            errors.append(f"{rel}:make_evm_call_policy.allow_any_call_default_not_False")
        if "allowed_calls" not in prm or not _is_const(prm.get("allowed_calls"), None):
            errors.append(f"{rel}:make_evm_call_policy.allowed_calls_default_not_None")
    return _check("w62_evm_signer_fail_closed", "EVM Signer Fail-Closed Call Policy (#574)", errors,
                  "allowed_calls defaults empty (signs nothing), allow_any_call opt-in only (default False)", {})


def check_w62_hl_vault(root: Path) -> dict[str, Any]:
    errors: list[str] = []
    s_rel, t_rel = "apex/live/live_signers.py", "apex/live/hl_universal_transport.py"
    tree, text, err = _parse(root, s_rel)
    if err:
        errors.append(err)
    elif tree is not None and text is not None:
        cls = _class(tree, "HyperliquidL1Signer")
        init = _func(cls.body, "__init__") if cls is not None else None
        prm = _params(init) if init is not None else {}
        if not _is_const(prm.get("vault_wired"), False):
            errors.append(f"{s_rel}:HyperliquidL1Signer.vault_wired_default_not_False")
        for marker in ('"HL_VAULT_NOT_WIRED"', "HL_VAULT_MISMATCH"):
            if marker not in text:
                errors.append(f"{s_rel}:missing:{marker.strip(chr(34))}")
    tree, _, err = _parse(root, t_rel)
    bound = False
    if err:
        errors.append(err)
    elif tree is not None:
        _expect_consts(t_rel, _consts(tree.body), {"LIVE_ORDER_CAPABLE": False}, errors)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "_sign"
                    and len(node.args) == 3 and isinstance(node.args[2], ast.Attribute) and node.args[2].attr == "vault_address"):
                bound = True
                break
        if not bound:
            errors.append(f"{t_rel}:sign_call_does_not_pass_vault_address")
    return _check("w62_hl_vault_bound", "HL Vault Bound Into the Signing Call (#574 B6)", errors,
                  "transport signs (action, nonce, vault_address); a vault signer needs vault_wired=True", {"sign_call_binds_vault": bound})


def check_w62_fleet_rail_hold(root: Path) -> dict[str, Any]:
    errors: list[str] = []
    rel, w_rel = "apex/live/fleet_reconciler.py", "apex/live/mainnet_fleet_wiring.py"
    tree, _, err = _parse(root, rel)
    recoverable: list[str] = []
    if err:
        errors.append(err)
    elif tree is not None:
        c = _consts(tree.body)
        _expect_consts(rel, c, {"LIVE_ORDER_CAPABLE": False, "RAIL_HALT_PREFIX": "RAIL_HALT_", "RAIL_HOLD_PRESENT": "RAIL_HOLD_PRESENT",
                                "VENUE_UNREADABLE": "VENUE_UNREADABLE"}, errors)
        node = _nodes(tree.body).get("_RECOVERABLE")
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "frozenset" and len(node.args) == 1
                and isinstance(node.args[0], ast.Set) and all(isinstance(e, ast.Name) for e in node.args[0].elts)):
            recoverable = sorted(e.id for e in node.args[0].elts)  # type: ignore[attr-defined]
        if recoverable != ["PENDING_UNRESOLVED", "VENUE_UNREADABLE"]:
            errors.append(f"{rel}:_RECOVERABLE_must_be_exactly_read_errors(got={recoverable})")
    wtree, _, werr = _parse(root, w_rel)
    if werr:
        errors.append(werr)
    elif wtree is not None:
        _expect_consts(w_rel, _consts(wtree.body), {"RAIL_HOLD_PREFIX": "RAIL_HOLD_"}, errors)
    return _check("w62_fleet_rail_hold_split", "Fleet Reconciler RAIL_HOLD vs RAIL_HALT Split (#565)", errors,
                  "only VENUE_UNREADABLE / PENDING_UNRESOLVED write a self-clearing RAIL_HOLD; every other halt is a sticky RAIL_HALT",
                  {"recoverable_reasons": recoverable})


def check_w62_carry_pending(root: Path) -> dict[str, Any]:
    rel = "apex/carry_exec/engine.py"
    errors: list[str] = []
    tree, _, err = _parse(root, rel)
    isolated = False
    if err:
        errors.append(err)
    elif tree is not None:
        fn = _func(tree.body, "decide")
        if fn is None:
            errors.append(f"{rel}:decide_missing")
        else:
            assigns_frozen = any(isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "frozen" for t in n.targets)
                                 for n in ast.walk(fn))
            skips_frozen_in_loop = any(
                isinstance(loop, ast.For) and any(
                    isinstance(cmp, ast.Compare) and any(isinstance(op, ast.In) for op in cmp.ops)
                    and any(isinstance(x, ast.Name) and x.id == "frozen" for x in cmp.comparators)
                    for cmp in ast.walk(loop))
                for loop in ast.walk(fn))
            isolated = assigns_frozen and skips_frozen_in_loop
            if not isolated:
                errors.append(f"{rel}:decide_does_not_isolate_pending_pairs")
    return _check("w62_carry_pending_isolation", "Carry Pending-Pair Isolation (#567)", errors,
                  "an unknown outcome freezes only its own pair; other pairs keep risk-driven reductions", {"pending_isolated": isolated})


PHONE_BOT_MODULE = "apex.telegram_killswitch_bot"
PHONE_BRIDGE_MODULE = "apex.ops.telegram_kill_bridge"
PHONE_KILL_MODULES: tuple[str, ...] = (PHONE_BOT_MODULE, PHONE_BRIDGE_MODULE)
PHONE_KILL_DEPLOY_FILES: tuple[str, ...] = ("deploy/compose.yml", "deploy/systemd/apex-telegram-killswitch.service")
_RUN_MODULE_RE = re.compile(r"-m\s+(apex(?:\.[A-Za-z_][A-Za-z0-9_]*)+)")


def _phone_kill_deployed(root: Path) -> list[str]:
    """The phone kill modules the deploy files start (`python -m <module>`), in PHONE_KILL_MODULES order. A deploy file that is
    absent is skipped; one that cannot be read is skipped too (the check then fails on 'no phone kill path deployed')."""
    seen: set[str] = set()
    for rel in PHONE_KILL_DEPLOY_FILES:
        text, err = D._read_text_regular(root / rel)
        if err is None and text is not None:
            seen.update(m.group(1) for m in _RUN_MODULE_RE.finditer(text))
    return [m for m in PHONE_KILL_MODULES if m in seen]


def _check_phone_bot_global_halt(root: Path, errors: list[str]) -> None:
    """The deployed bot (apex.telegram_killswitch_bot): /halt all writes state/paper/GLOBAL_HALT (an empty flag on a full disk), never
    an ARMED path, refuses /arm; and the funded mainnet loop reads that file as its own HALT (R-002, #665). The bot's container mounts
    state/mainnet read-only, so GLOBAL_HALT is the only way the phone holds Stage 2."""
    rel = "apex/telegram_killswitch_bot.py"
    tree, text, err = _parse(root, rel)
    if err:
        errors.append(err)
    elif tree is not None and text is not None:
        if not re.search(r"""_global_halt_path\s*=\s*_safe_paper_path\(\s*[\w.]+\s*,\s*["']GLOBAL_HALT["']\s*\)""", text):
            errors.append(f"{rel}:global_halt_path_not_state/paper/GLOBAL_HALT")
        halt_all = _any_func(tree, "_exec_halt_all")
        if halt_all is None or "_write_flag_json(self._global_halt_path" not in _segment(text, halt_all):
            errors.append(f"{rel}:halt_all_does_not_write_GLOBAL_HALT")
        writer, empty = _func(tree.body, "_write_flag_json"), _func(tree.body, "_create_empty_flag")
        if writer is None or not _calls(writer, "_create_empty_flag") or empty is None or "O_EXCL" not in _segment(text, empty):
            errors.append(f"{rel}:GLOBAL_HALT_lacks_disk_full_fallback")
        safe = _func(tree.body, "_safe_paper_path")
        if safe is None or '"FORBIDDEN_ARMED_PATH"' not in _segment(text, safe):
            errors.append(f"{rel}:paper_path_does_not_refuse_ARMED")
        if '"COMMAND_FORBIDDEN_NEVER_ARMS_MAINNET"' not in text or '"/arm"' not in text:
            errors.append(f"{rel}:arm_commands_not_refused")
    mrel = "apex/live/mainnet.py"
    tree, text, err = _parse(root, mrel)
    if err:
        errors.append(err)
    elif tree is not None and text is not None:
        node = _nodes(tree.body).get("GLOBAL_HALT")
        if node is None or _segment(text, node).replace("'", '"') != 'Path("state/paper/GLOBAL_HALT")':
            errors.append(f"{mrel}:GLOBAL_HALT_not_state/paper/GLOBAL_HALT")
        hip = _func(tree.body, "halt_in_place")
        if hip is None or "_flag_present(GLOBAL_HALT)" not in _segment(text, hip):
            errors.append(f"{mrel}:halt_in_place_ignores_GLOBAL_HALT")


def check_w62_telegram_kill(root: Path) -> dict[str, Any]:
    """The phone kill path that is actually deployed holds the funded mainnet loop. The deploy files name the module: the bot
    (apex.telegram_killswitch_bot, deploy/compose.yml + systemd) is checked through GLOBAL_HALT and mainnet.halt_in_place(); the
    bridge (apex.ops.telegram_kill_bridge) is checked only when a deploy file starts it. Neither started: FAIL."""
    errors: list[str] = []
    deployed = _phone_kill_deployed(root)
    if not deployed:
        errors.append(f"no_phone_kill_path_deployed({','.join(PHONE_KILL_DEPLOY_FILES)})")
    if PHONE_BOT_MODULE in deployed:
        _check_phone_bot_global_halt(root, errors)
    if PHONE_BRIDGE_MODULE in deployed:
        _check_phone_bridge_create_only(root, errors)
    return _check("w62_telegram_mainnet_kill", "Deployed Phone Kill Path Holds Mainnet (#575, #665)", errors,
                  "deployed: " + ", ".join(deployed) + (" (/halt all writes state/paper/GLOBAL_HALT; mainnet.halt_in_place() reads it; "
                                                        "/arm refused)" if PHONE_BOT_MODULE in deployed else "")
                  + (" (bridge: mainnet HALT/FLATTEN create-only)" if PHONE_BRIDGE_MODULE in deployed else ""),
                  {"deployed": deployed, "bridge_checked": PHONE_BRIDGE_MODULE in deployed})


def _check_phone_bridge_create_only(root: Path, errors: list[str]) -> None:
    rel = "apex/ops/telegram_kill_bridge.py"
    tree, text, err = _parse(root, rel)
    if err:
        errors.append(err)
    elif tree is not None and text is not None:
        c = _consts(tree.body)
        halts, flats = c.get("LIVE_HALT_FLAGS"), c.get("LIVE_FLATTEN_FLAGS")
        if not isinstance(halts, dict) or "state/mainnet/HALT" not in halts.values():
            errors.append(f"{rel}:LIVE_HALT_FLAGS_lacks_state/mainnet/HALT")
        if not isinstance(flats, dict) or "state/mainnet/book/FLATTEN" not in flats.values():
            errors.append(f"{rel}:LIVE_FLATTEN_FLAGS_lacks_state/mainnet/book/FLATTEN")
        # Create-only: an existing flag is PRESERVED; the new one lands by os.link / O_EXCL (never a truncating write), and the
        # disk-full fallback creates it empty with O_EXCL.
        writer = _func(tree.body, "_write_flag_preserve_existing")
        full = _func(tree.body, "_write_flag_preserve_existing_full")
        empty = _func(tree.body, "_create_empty_flag")
        full_seg = _segment(text, full) if full is not None else ""
        create_only = (writer is not None and _calls(writer, "_write_flag_preserve_existing_full")
                       and _calls(writer, "_create_empty_flag")
                       and "O_EXCL" in full_seg and "os.link" in full_seg and '"PRESERVED"' in full_seg
                       and empty is not None and "O_EXCL" in _segment(text, empty))
        if not create_only:
            errors.append(f"{rel}:_write_flag_preserve_existing_not_create_only")
        live = _any_func(tree, "_write_live_flags")
        if live is None or not (_calls(live, "_write_flag_preserve_existing") and _calls(live, "_safe_live_flag_path")):
            errors.append(f"{rel}:_write_live_flags_not_allowlisted_create_only")
        if '"COMMAND_FORBIDDEN_NEVER_ARMS_MAINNET"' not in text or '"/arm"' not in text:
            errors.append(f"{rel}:arm_commands_not_refused")


def _env_keys(tree: ast.Module) -> list[str]:
    keys: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            is_env_get = (isinstance(f, ast.Attribute) and f.attr == "get" and isinstance(f.value, ast.Attribute)
                          and f.value.attr == "environ")
            is_getenv = isinstance(f, ast.Attribute) and f.attr == "getenv"
            if is_env_get or is_getenv:
                keys.append(node.args[0].value if node.args and isinstance(node.args[0], ast.Constant) else "<dynamic>")
        elif isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "environ":
            keys.append(node.slice.value if isinstance(node.slice, ast.Constant) else "<dynamic>")  # type: ignore[attr-defined]
    return keys


def check_w62_netfix(root: Path) -> dict[str, Any]:
    rel = "apex/netfix.py"
    errors: list[str] = []
    env_keys: list[str] = []
    tree, _, err = _parse(root, rel)
    if err:
        errors.append(err)
    elif tree is not None:
        c = _consts(tree.body)
        filtered, hosts = c.get("FILTERED"), c.get("HOSTS")
        if not isinstance(filtered, tuple) or not {"binance.com", "bybit.com", "okx.com"} <= set(filtered):
            errors.append(f"{rel}:FILTERED_lacks_binance/bybit/okx")
        elif isinstance(hosts, tuple):
            leak = [h for h in hosts if any(h == f or h.endswith("." + f) or f.endswith("." + h) for f in filtered)]
            if leak:
                errors.append(f"{rel}:blocked_domain_in_fallback_HOSTS:{','.join(leak)}")
        else:
            errors.append(f"{rel}:HOSTS_not_literal")
        env_keys = sorted(set(_env_keys(tree)))
        extra = [k for k in env_keys if k != "APEX_NETFIX"]
        if extra:
            errors.append(f"{rel}:env_override_present:{','.join(extra)}")
    cleared = D._probe_lstat_rel(root, "state/app/NETFIX_FILTERED_OK")
    return _check("w62_netfix_no_override", "Netfix: No DNS Fallback for Blocked Exchanges (#571)", errors,
                  "Binance/Bybit/OKX never resolved another way; no environment override (only APEX_NETFIX=0 kills netfix)",
                  {"env_keys_read": env_keys, "owner_counsel_clearance_file_present": bool(cleared["present"])})


def check_w62_o4_seal(root: Path) -> dict[str, Any]:
    rel = "apex/live/order_gate.py"
    errors: list[str] = []
    tree, text, err = _parse(root, rel)
    if err:
        errors.append(err)
    elif tree is not None and text is not None:
        ver = _func(tree.body, "_verify_alert_seal")
        if ver is None or "compare_digest" not in _segment(text, ver):
            errors.append(f"{rel}:_verify_alert_seal_missing_or_not_constant_time")
        tok = _func(tree.body, "_alert_tokens")
        if tok is None or not _calls(tok, "_verify_alert_seal"):
            errors.append(f"{rel}:_alert_tokens_does_not_verify_seal")
    return _check("w62_o4_gate_seal", "Order Gate Verifies the O4 Alert Seal (#550)", errors,
                  "a sealed O4 snapshot must match alert_sha256 (constant-time); an invalid one blocks openings only", {})


# ---------------------------------------------------------------------------
# Live status feeds (/api/live/*, /api/desk/*)
# ---------------------------------------------------------------------------

def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def _refuse(token: str) -> Any:
    raise ValueError(f"refused JSON token {token}")


def _read_feed_json(path: Path, *, floats: bool) -> tuple[str, Any, float | None]:
    probe = D._probe_lstat(path)
    if not probe["present"]:
        return "MISSING", None, None
    if probe["error"] is not None or not probe["is_file"]:
        return "NOT_REGULAR", None, None
    if probe["size"] > (1 << 20):
        return "TOO_LARGE", None, None
    try:
        raw = path.read_bytes()
        mtime = os.lstat(path).st_mtime
    except OSError:
        return "UNREADABLE", None, None
    try:
        doc = json.loads(raw.decode("utf-8"), parse_constant=_refuse, **({} if floats else {"parse_float": _refuse}))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return "CORRUPT", None, mtime
    return "OK", doc, mtime


def _fresh(ts_s: float | None, now: float, stale_s: Any, slack_s: float) -> tuple[str, float | None]:
    if type(stale_s) not in (int, float):
        return "READER_CONSTANT_MISSING", None
    if ts_s is None:
        return "NO_TIMESTAMP", None
    age = now - ts_s
    if age < -slack_s:
        return "FUTURE_TIMESTAMP", age
    if age > stale_s:
        return "STALE", age
    return "OK", age


def _ms(doc: Any, *path: str) -> float | None:
    cur = doc
    for p in path:
        cur = cur.get(p) if isinstance(cur, dict) else None
    return cur / 1000.0 if type(cur) is int and cur > 0 else None


def _feed_specs(lsf: Mapping[str, Any], dsf: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What each Control Center reader reads (file, schema, seal, clock, stale limit), from the readers' own constants."""
    return [
        {"route": "/api/live/mt5_bridge", "file": "state/mt5_bridge/heartbeat.json", "clock": "mtime",
         "stale_s": lsf.get("MT5_HEARTBEAT_MAX_AGE_S"), "dir_env": lsf.get("MT5_DIR_ENV")},
        {"route": "/api/live/fleet_reconcile", "file": f"state/mainnet_fleet/{lsf.get('FLEET_RECEIPT')}",
         "schema": lsf.get("FLEET_RECEIPT_SCHEMA"), "seal": "receipt_sha256", "module": lsf.get("FLEET_MODULE"), "ts": ("now_ms",),
         "stale_s": lsf.get("FLEET_STALE_S"), "dir_env": lsf.get("FLEET_DIR_ENV"), "shadow": False},
        {"route": "/api/live/carry_runner", "file": "state/paper/carry_live_status.json", "schema": lsf.get("CARRY_SCHEMA"),
         "ts": ("heartbeat", "wall_ms"), "stale_s": lsf.get("CARRY_STALE_S"), "floats": True},
        {"route": "/api/live/kernels", "file": None},
        {"route": "/api/live/stage5_7", "file": "state/live/stage5_7_status.json", "schema": lsf.get("STAGE5_7_SCHEMA"),
         "ts": ("written_ms",), "stale_s": lsf.get("BOARD_STALE_S"), "sections": True, "floats": True},
        {"route": "/api/live/ws_health", "file": "state/live/ws_health.json", "schema": lsf.get("WS_HEALTH_SCHEMA"),
         "ts": ("written_ms",), "stale_s": lsf.get("BOARD_STALE_S"), "sections": True, "floats": True},
        {"route": "/api/live/relay_fanout", "file": "state/live/relay_fanout.json", "schema": lsf.get("RELAY_FANOUT_SCHEMA"),
         "ts": ("written_ms",), "stale_s": lsf.get("BOARD_STALE_S"), "sections": True, "floats": True},
        {"route": "/api/desk/o4_alert", "file": "state/paper/o4_manipulation_alert.json", "schema": dsf.get("O4_SCHEMA"),
         "seal": "alert_sha256", "ts": ("now_ms",), "stale_s": dsf.get("O4_STALE_S"), "shadow": True},
        {"route": "/api/desk/o2_liq_map_engine", "file": "state/paper/o2_liq_map_engine.json", "schema": dsf.get("O2_SCHEMA"),
         "seal": "snapshot_sha256", "ts": ("t_ms",), "stale_s": dsf.get("O2_STALE_S"), "shadow": True},
        {"route": "/api/desk/o1_liquidation_shadow", "file": "state/paper/o1_liquidation_shadow_daily.json",
         "schema": dsf.get("O1_SCHEMA"), "seal": "summary_sha256", "ts": ("generated_ms",), "stale_s": dsf.get("O1_STALE_S"),
         "shadow": True},
        {"route": "/api/desk/o3_oracle_lag", "file": "state/paper/o3_oracle_lag.json", "schema": dsf.get("O3_SCHEMA"),
         "seal": "snapshot_sha256", "ts": ("recorded_at_ms",), "stale_s": dsf.get("O3_STALE_S"), "shadow": True},
        {"route": "/api/desk/r1_rate_map", "file": "state/paper/usd_rate_map.json", "schema": dsf.get("R1_SCHEMA"),
         "seal": "snapshot_sha256", "also_exclude": ("content_sha256",), "ts": ("as_of_ms",), "stale_s": dsf.get("R1_STALE_S"),
         "shadow": True},
    ]


def _feed_status(root: Path, spec: Mapping[str, Any], now: float, slack_s: float, env: Mapping[str, str]) -> dict[str, Any]:
    """OK only for a regular, parseable, schema-matching, sealed (when the reader checks a seal) and fresh file; else UNKNOWN."""
    out: dict[str, Any] = {"route": spec["route"], "source": spec.get("file")}
    if spec.get("file") is None:
        return {**out, "status": "DERIVED", "reason": "core_bridge report: see rust_stage_kernels_contract / rust_native_build_freshness"}
    if spec.get("dir_env") and str(env.get(str(spec["dir_env"])) or "").strip():
        out["dir_env_override_present"] = True   # the reader honours it; this doctor reads the default folder only
    if "schema" in spec and not isinstance(spec.get("schema"), str):
        return {**out, "status": "UNKNOWN", "reason": "READER_CONSTANT_MISSING"}
    code, doc, mtime = _read_feed_json(root / str(spec["file"]), floats=bool(spec.get("floats")))
    age: float | None = None
    if code == "OK" and "schema" in spec:
        if not isinstance(doc, dict) or doc.get("schema") != spec["schema"]:
            code = "SCHEMA_MISMATCH"
        elif spec.get("sections") and not isinstance(doc.get("sections"), dict):
            code = "SCHEMA_MISMATCH"
        elif spec.get("module") and doc.get("module") != spec["module"]:
            code = "SCHEMA_MISMATCH"
    if code == "OK" and spec.get("seal"):
        key = str(spec["seal"])
        seal = doc.get(key)
        if not isinstance(seal, str) or not re.fullmatch(r"[0-9a-f]{64}", seal):
            code = "SEAL_MISSING_OR_MALFORMED"
        elif spec.get("shadow") and doc.get("live_order_capable") is not False:
            code = "SEAL_SCHEMA_MISMATCH"
        else:
            excl = {key, *spec.get("also_exclude", ())}
            try:
                digest = hashlib.sha256(_canon({k: v for k, v in doc.items() if k not in excl})).hexdigest()
                code = "OK" if digest == seal else "SEAL_MISMATCH"
            except (TypeError, ValueError):
                code = "SEAL_UNSERIALIZABLE"
    if code == "OK":
        ts = mtime if spec.get("clock") == "mtime" else _ms(doc, *spec.get("ts", ()))
        code, age = _fresh(ts, now, spec.get("stale_s"), slack_s)
    elif mtime is not None:
        age = now - mtime
    return {**out, "status": "OK" if code == "OK" else "UNKNOWN", "reason": code,
            "volatile": {"age_s": None if age is None else round(age, 1)}}


def check_live_status_feeds(root: Path, *, now: float, env: Mapping[str, str]) -> dict[str, Any]:
    errors: list[str] = []
    routes = (*LIVE_ROUTES, *DESK_ROUTES)
    registered: set[str] = set()
    srv_tree, srv_text, srv_err = _parse(root, "apex/app/server.py")
    if srv_err:
        errors.append(srv_err)
    elif srv_tree is not None and srv_text is not None:
        for node in ast.walk(srv_tree):
            if isinstance(node, ast.Dict):
                registered.update(k.value for k in node.keys if isinstance(k, ast.Constant) and k.value in routes)
        if not re.search(r"""path\.startswith\(\s*["']/api/live/["']\s*\)\s*:\s*[^\n]*\n\s*out\.pop\(\s*LSF\.OWNER_DETAIL""", srv_text):
            errors.append("apex/app/server.py:/api/live/*_owner_detail_not_dropped_for_viewers")
        if not re.search(r"""path\s+in\s+DSF\.ROUTES\s*:\s*[^\n]*\n\s*out\.pop\(\s*LSF\.OWNER_DETAIL""", srv_text):
            errors.append("apex/app/server.py:/api/desk/*_owner_detail_not_dropped_for_viewers")
    unregistered = [r for r in routes if r not in registered]
    if unregistered:
        errors.append(f"routes_not_registered:{','.join(unregistered)}")

    viewer_safe: frozenset[str] = frozenset()
    sa_tree, _, sa_err = _parse(root, "apex/security_audit.py")
    if sa_err:
        errors.append(sa_err)
    elif sa_tree is not None:
        vs = _consts(sa_tree.body).get("VIEWER_SAFE_API_ROUTES")
        viewer_safe = vs if isinstance(vs, frozenset) else frozenset()
        if not viewer_safe:
            errors.append("apex/security_audit.py:VIEWER_SAFE_API_ROUTES_not_literal")
    not_listed = [r for r in routes if r not in viewer_safe]
    if viewer_safe and not_listed:
        errors.append(f"routes_not_viewer_safe_listed:{','.join(not_listed)}")

    lsf_tree, _, lsf_err = _parse(root, LSF_REL)
    dsf_tree, _, dsf_err = _parse(root, DSF_REL)
    for e in (lsf_err, dsf_err):
        if e:
            errors.append(e)
    lsf = _consts(lsf_tree.body) if lsf_tree is not None else {}
    dsf = _consts(dsf_tree.body) if dsf_tree is not None else {}
    if dsf_tree is not None and dsf.get("ROUTES") != DESK_ROUTES:
        errors.append(f"{DSF_REL}:ROUTES_drift")
    slack = lsf.get("FUTURE_SLACK_S") if type(lsf.get("FUTURE_SLACK_S")) in (int, float) else 2.0
    feeds = [_feed_status(root, spec, now, float(slack), env) for spec in _feed_specs(lsf, dsf)]
    ok_n = sum(1 for f in feeds if f["status"] == "OK")
    unk_n = sum(1 for f in feeds if f["status"] == "UNKNOWN")
    return _check(
        "live_status_feeds", "Live Status Feeds: 7 /api/live/* + 5 /api/desk/* (viewer-safe)", errors,
        f"{len(routes)}/{len(routes)} routes registered & viewer-safe listed, owner_detail dropped for viewers | "
        f"feeds now: {ok_n} OK, {unk_n} UNKNOWN (reported, not failed), 1 derived",
        {"routes_registered": len(registered), "routes_expected": len(routes), "routes_not_viewer_safe": not_listed,
         "feeds": feeds, "feeds_ok": ok_n, "feeds_unknown": unk_n},
    )


# ---------------------------------------------------------------------------
# Rust stage-kernel contract & native build freshness
# ---------------------------------------------------------------------------

def check_rust_stage_kernels_contract(root: Path) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    versions: dict[str, int | None] = {"python_core_bridge": None, "rust_stage_kernels_rs": None, "napi_fleet_twins_mjs": None}
    tree, _, err = _parse(root, "apex/core_bridge.py")
    if err:
        errors.append(err)
    elif tree is not None:
        v = _consts(tree.body).get("STAGE_KERNELS_CONTRACT_VERSION")
        versions["python_core_bridge"] = v if type(v) is int else None
    for key, rel, pat in (("rust_stage_kernels_rs", "rust/apex-core/src/stage_kernels.rs", r"pub const CONTRACT_VERSION: u32 = (\d+);"),
                          ("napi_fleet_twins_mjs", "rust/apex-napi/fleet_twins.mjs",
                           r"export const STAGE_KERNELS_CONTRACT_VERSION = (\d+);")):
        txt, terr = D._read_text_regular(root / rel)
        if terr is not None or txt is None:
            errors.append(f"{rel}:{terr}")
            continue
        m = re.search(pat, txt)
        versions[key] = int(m.group(1)) if m else None
    for rel, marker in (("rust/apex-napi/index.mjs", "stage_kernels/${STAGE_KERNELS_CONTRACT_VERSION}"),
                        ("rust/apex-napi/src/kernels.rs", "fn stage_kernels_contract")):
        txt, terr = D._read_text_regular(root / rel)
        if terr is not None or txt is None or marker not in txt:
            errors.append(f"{rel}:missing:{marker}")
    missing = [k for k, v in versions.items() if v is None]
    if missing:
        errors.append(f"contract_version_unreadable:{','.join(missing)}")
    elif len(set(versions.values())) != 1:
        errors.append(f"contract_version_disagrees:{versions}")
    elif next(iter(versions.values())) != EXPECTED_STAGE_KERNELS_CONTRACT:
        warnings.append(f"all agree on stage_kernels/{next(iter(versions.values()))}; doctor pins "
                        f"stage_kernels/{EXPECTED_STAGE_KERNELS_CONTRACT}: update EXPECTED_STAGE_KERNELS_CONTRACT")
    agreed = versions["python_core_bridge"]
    return _check("rust_stage_kernels_contract", "Rust stage_kernels Contract: Python = Rust = N-API Twins", errors,
                  f"stage_kernels/{agreed} in core_bridge.py, stage_kernels.rs and fleet_twins.mjs", {"versions": versions},
                  warnings=warnings)


def _newest_mtime(paths: list[Path]) -> float:
    best = 0.0
    for p in paths:
        try:
            best = max(best, os.lstat(p).st_mtime)
        except OSError:
            continue
    return best


def check_rust_native_build(root: Path, owner_actions: list[str]) -> dict[str, Any]:
    warnings: list[str] = []
    napi = root / "rust" / "apex-napi"
    bins = [p for p in [*sorted(napi.glob("apex_napi*.node")),
                        *(napi / "target" / "release" / n for n in ("apex_napi.node", "apex_napi.dll", "libapex_napi.so",
                                                                    "libapex_napi.dylib"))]
            if D._probe_lstat(p)["is_file"]]
    napi_src = [*napi.glob("src/**/*.rs"), napi / "Cargo.toml", root / "rust" / "apex-core" / "src" / "stage_kernels.rs"]
    napi_fresh = bool(bins) and _newest_mtime(bins) >= _newest_mtime(napi_src)
    if not bins:
        warnings.append("N-API binary not built (JS twins answer)")
    elif not napi_fresh:
        warnings.append("N-API binary older than its Rust sources (JS twins answer)")

    wheel_present, wheel_fresh = False, False
    try:
        import apex.core_bridge as _cb

        core_file = getattr(getattr(_cb, "_core", None), "__file__", None)
        wheel_present = bool(core_file) and bool(_cb.available())
        if wheel_present:
            wheel_fresh = _newest_mtime([Path(str(core_file))]) >= _newest_mtime(list((root / "rust" / "apex-core" / "src").glob("*.rs")))
    except Exception:  # noqa: BLE001 - an import failure is reported, never fatal here
        wheel_present = False
    if not wheel_present:
        warnings.append("PyO3 apex_core wheel not loaded (Python fallback)")
    elif not wheel_fresh:
        warnings.append("PyO3 apex_core wheel older than rust/apex-core/src")
    if warnings:
        owner_actions.append(f"Rust: rebuild the native kernels before arming speed paths: `{REBUILD_HINT}`.")
    return _check("rust_native_build_freshness", "Rust Native Build Freshness (advisory)", [],
                  "N-API binary + PyO3 wheel present and newer than their Rust sources",
                  {"napi_binary_present": bool(bins), "napi_binary_fresh": napi_fresh, "pyo3_wheel_loaded": wheel_present,
                   "pyo3_wheel_fresh": wheel_fresh, "rebuild_hint": REBUILD_HINT},
                  warnings=warnings, hard=False)


# ---------------------------------------------------------------------------
# Owner posture (report-only) & disk
# ---------------------------------------------------------------------------

def check_owner_mainnet_posture(root: Path, owner_actions: list[str]) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    switches: dict[str, bool] = {k: False for k in OWNER_CONFIG_SWITCHES}
    fks_written = False
    cfg_rel = "state/mainnet/config.json"
    probe = D._probe_lstat_rel(root, cfg_rel)
    cfg_state = "absent"
    if probe["error"] is not None:
        errors.append(f"{cfg_rel}:{probe['error']}")
        cfg_state = "fault"
    elif probe["present"]:
        doc, err = D._read_json_strict(root / "state" / "mainnet" / "config.json")
        if err is not None or not isinstance(doc, dict):
            errors.append(f"{cfg_rel}:unreadable({'corrupt' if err else 'not_object'})")
            cfg_state = "fault"
        else:
            cfg_state = "present"
            # Only these three keys are read; the mainnet loop counts a switch on only as the JSON value true.
            switches = {k: doc.get(k) is True for k in OWNER_CONFIG_SWITCHES}
            fks_written = "flatten_keeps_stops" in doc
    # W66 (#640, R-001): the loop accepts only an ARMED record arm() signed, whatever config.json says (ARM_SIGNED_ALWAYS), and Go
    # live writes arm_signed and flatten_keeps_stops true into config.json. Confirmed from the loop's own source (AST, never
    # imported); if that constant is missing or not True the old Y07 warning stands, because then the config switch decides.
    consts, _cerr = D._extract_top_level_constants(root / MAINNET_LOOP_REL)
    arm_signed_always = isinstance(consts, dict) and consts.get("ARM_SIGNED_ALWAYS") is True
    if not arm_signed_always and not switches["arm_signed"]:
        warnings.append("arm_signed is off and apex/live/mainnet.py does not set ARM_SIGNED_ALWAYS = True: an unsigned ARMED file "
                        "may count as armed (audit Y07)")
    if cfg_state == "present" and fks_written and not switches["flatten_keeps_stops"]:
        warnings.append("flatten_keeps_stops is off in state/mainnet/config.json: a FLATTEN cancels the reduce-only stops before "
                        "closing; Go live (arm()) refuses until it is true and turns it on (R-017)")
    elif not switches["flatten_keeps_stops"]:
        warnings.append("flatten_keeps_stops not yet written to state/mainnet/config.json (the loop default is on); the first Go live "
                        "writes it true (R-017)")
    armed_present: list[str] = []
    for rel in ARMED_FILES:
        pr = D._probe_lstat_rel(root, rel)
        if pr["error"] is not None:
            errors.append(f"{rel}:{pr['error']}")
        elif pr["present"]:
            armed_present.append(rel)
    if armed_present:
        warnings.append(f"ARMED present: {','.join(armed_present)}")
    if (not arm_signed_always and not switches["arm_signed"]) or not switches["info_retry"]:
        owner_actions.append(
            "Owner posture: set the audited kill-path switches to JSON true in state/mainnet/config.json before arming "
            + ("(arm_signed Y07, info_retry E02)" if not arm_signed_always else "(info_retry E02)")
            + "; Go live writes arm_signed and flatten_keeps_stops itself. Only the owner edits that file."
        )
    return _check("owner_mainnet_posture", "Owner Mainnet Posture: Kill-Path Switches & ARMED Files (advisory)", errors,
                  f"config {cfg_state}: " + ", ".join(f"{k}={'on' if v else 'off'}" for k, v in switches.items())
                  + f" | signed ARMED only: {'always (ARM_SIGNED_ALWAYS)' if arm_signed_always else 'per config switch'}"
                  + f" | ARMED files present: {len(armed_present)}",
                  {"config_state": cfg_state, "switches": switches, "arm_signed_always": arm_signed_always,
                   "flatten_keeps_stops_written": fks_written, "armed_files_present": armed_present},
                  warnings=warnings, hard=False)


def check_owner_disk_space(root: Path, owner_actions: list[str],
                           disk_usage: Callable[[str], Any] | None = None) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    free: int | None = None
    try:
        free = int((disk_usage or shutil.disk_usage)(str(root)).free)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        errors.append(f"disk_usage_unreadable:{type(exc).__name__}")
    band = "UNKNOWN"
    if free is not None:
        if free < DISK_FAIL_BYTES:
            band = "LT_5GB"
            errors.append("free disk below 5 GB: agents and SQLite stores fail (T3 SQLITE_FULL)")
        elif free < DISK_WARN_BYTES:
            band = "LT_20GB"
            warnings.append("free disk below 20 GB: the HL tape recorder warns (WARN_FREE_GB=20) and stops recording at 3 GB (MIN_FREE_GB)")
        else:
            band = "GE_20GB"
    if band in ("LT_5GB", "LT_20GB"):
        owner_actions.append("Disk: free space above 20 GB (prune merged worktrees) so the tape recorder leaves its low-disk band.")
    chk = _check("owner_disk_space", "Free Disk Space (advisory; WARN < 20 GB, FAIL < 5 GB)", errors,
                 f"free disk band {band}", {"band": band, "volatile": {"free_gb": None if free is None else round(free / 1024 ** 3, 1)}},
                 warnings=warnings, hard=False)
    if free is not None:
        chk["volatile_detail"] = f"{free / 1024 ** 3:.1f} GB free"
    return chk


# ---------------------------------------------------------------------------
# Foreign-host journal rows (W62 A-9 / W63 host stamps; report-only)
# ---------------------------------------------------------------------------

# The host-stamp contract of apex/live/host_stamp.py (#618, #619, #621, #627), restated here because this module never imports
# apex.live: tests pin HOST_FIELD, SHARED_HOST_IDS and host_id() equal to host_stamp's.
HOST_FIELD: str = "host"
SHARED_HOST_IDS: tuple[str, ...] = ("apex-server",)
# Stamped journals at a fixed path: the carry pair executor (apex/carry_exec/executor.py Journal.append, #618) under
# scripts/run_bn_hl_pair.py's state/bn_hl_pair/<env> and apex.carry_exec.live_runner's DEFAULT_STATE_DIRS. The router (#619), the
# mt5 / prediction / deribit rails (#621) and the Stage 5 / 6 executors (#627) stamp too, but their journal path is the caller's
# (no default in the repo, nothing wires them yet): add it here when a runner wires one.
STAMPED_JOURNALS: tuple[str, ...] = (
    "state/bn_hl_pair/testnet/journal.jsonl",
    "state/bn_hl_pair/production/journal.jsonl",
    "state/carry_live/paper/journal.jsonl",
    "state/carry_live/production/journal.jsonl",
)
JOURNAL_MAX_LINES: int = 200_000          # bounded work: at most this many lines per journal (counted from the start)
JOURNAL_MAX_BYTES: int = 64 * 1024 ** 2   # and at most this many bytes per journal
JOURNAL_MAX_LINE_BYTES: int = 1024 ** 2   # a longer line is skipped unparsed


def host_id(env: Mapping[str, str] = os.environ) -> str:
    """This machine's name with the exact rule of apex.live.host_stamp.host_id() (test-pinned equal): APEX_HOST_ID where it is
    set (stripped), otherwise the hostname."""
    return str(env.get("APEX_HOST_ID") or "").strip() or socket.gethostname()


def _row_host(row: Mapping[str, Any]) -> Any:
    """The row's host stamp where the readers look for it: top level, then "body" (router), then "data" (rails, Stage 5 / 6)."""
    for r in (row, row.get("body"), row.get("data")):
        if isinstance(r, Mapping) and r.get(HOST_FIELD) not in (None, ""):
            return r[HOST_FIELD]
    return None


def _scan_journal(path: Path, own: str, shared: bool) -> tuple[int, int, bool]:
    """(foreign-stamped rows, stamped rows, truncated) over at most JOURNAL_MAX_LINES lines / JOURNAL_MAX_BYTES bytes.
    A row is foreign when its stamp is not this machine's name `own` (a stamp that is not a string counts as foreign); a stamp equal
    to this machine's name when that name is shared counts as no stamp, as w60_wiring_providers.host_owned_ids counts it. Only
    counts leave this function, never row contents."""
    foreign = stamped = lines = read = 0
    with open(path, "rb") as f:
        while lines < JOURNAL_MAX_LINES and read < JOURNAL_MAX_BYTES:
            raw = f.readline(JOURNAL_MAX_LINE_BYTES + 1)
            if not raw:
                return foreign, stamped, False
            read += len(raw)
            lines += 1
            if len(raw) > JOURNAL_MAX_LINE_BYTES:              # oversized line: skip the rest of it unparsed
                while raw and not raw.endswith(b"\n") and read < JOURNAL_MAX_BYTES:
                    raw = f.readline(JOURNAL_MAX_LINE_BYTES)
                    read += len(raw)
                continue
            try:
                row = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                continue                                         # a torn or corrupt line names no host
            if not isinstance(row, dict):
                continue
            h = _row_host(row)
            if h is None:
                continue
            if isinstance(h, str):
                h = h.strip()
                if not h or (shared and h == own):
                    continue
            stamped += 1
            if not isinstance(h, str) or h != own:
                foreign += 1
        return foreign, stamped, bool(f.read(1))


def check_owner_foreign_host_journals(root: Path, owner_actions: list[str], env: Mapping[str, str]) -> dict[str, Any]:
    """Advisory, never FAIL, read-only: WARN when a stamped journal holds rows another machine wrote."""
    title = "Journals Stamped by Another Machine (advisory; state/ copied between machines)"
    st = D._probe_lstat_rel(root, "state")
    if st["error"] is not None or not st["present"] or not st["is_dir"]:
        why = "no state/ folder here (fresh worktree)" if st["error"] is None and not st["present"] else "state/ is not a plain folder"
        return _check("owner_foreign_host_journals", title, [], f"{why}: nothing scanned",
                      {"state_present": False, "journals_scanned": [], "foreign_rows": {}, "unreadable": [], "truncated": []},
                      hard=False)
    try:
        own = host_id(env).strip()
    except Exception:                                    # an unreadable hostname: every stamped row is reported as foreign
        own = ""
    shared = not own or own.lower() in SHARED_HOST_IDS
    scanned: list[str] = []
    unreadable: list[str] = []
    truncated: list[str] = []
    foreign_rows: dict[str, int] = {}
    stamped_rows = 0
    for rel in STAMPED_JOURNALS:
        pr = D._probe_lstat_rel(root, rel)
        if pr["error"] is None and not pr["present"]:
            continue
        if pr["error"] is not None or not pr["is_file"]:
            unreadable.append(rel)
            continue
        try:
            n_foreign, n_stamped, cut = _scan_journal(root / rel, own, shared)
        except OSError:
            unreadable.append(rel)
            continue
        scanned.append(rel)
        stamped_rows += n_stamped
        if cut:
            truncated.append(rel)
        if n_foreign:
            foreign_rows[rel] = n_foreign
    warnings = [f"{rel}: {n} row(s) stamped by another machine" for rel, n in foreign_rows.items()]
    if foreign_rows:
        owner_actions.append(
            "Foreign-host journals: state/ holds journal rows another machine wrote (a copied state/ folder). Their orders are not "
            "this machine's to cancel (the boot reconcile halts with FOREIGN_ORDER); archive the copied journals before arming here."
        )
    ok = (f"{len(scanned)} stamped journal(s) scanned, {stamped_rows} stamped row(s), "
          f"{sum(foreign_rows.values())} from another machine"
          + (f", {len(unreadable)} unreadable (skipped)" if unreadable else "")
          + (f", {len(truncated)} capped at {JOURNAL_MAX_LINES} lines" if truncated else "")
          + (" | this machine's host id is shared or empty: every stamped row is another machine's" if shared and stamped_rows else ""))
    return _check("owner_foreign_host_journals", title, [], ok,
                  {"state_present": True, "host_id_shared_or_empty": shared, "journals_scanned": scanned, "foreign_rows": foreign_rows,
                   "unreadable": unreadable, "truncated": truncated},
                  warnings=warnings, hard=False)


# ---------------------------------------------------------------------------
# Entry point used by apex.full_app_readiness_doctor.run_readiness_doctor
# ---------------------------------------------------------------------------

def run_w62_checks(root: Path, owner_actions: list[str], *, env: Mapping[str, str] | None = None, now: float | None = None,
                   disk_usage: Callable[[str], Any] | None = None) -> dict[str, list[dict[str, Any]]]:
    env = os.environ if env is None else env
    now = time.time() if now is None else now
    return {
        "stage4_mt5_bridge": [check_s4_mt5_bridge(root, owner_actions, env)],
        "stage5_7_executors": [check_s57_executors_disarmed(root, owner_actions, env), check_s57_fail_closed_hooks(root)],
        "live_stack_safety_w61_62": [
            check_w62_relay_gas_floor(root), check_w62_pooled_http(root), check_w62_polymarket_journal(root),
            check_w62_evm_signer(root), check_w62_hl_vault(root), check_w62_fleet_rail_hold(root), check_w62_carry_pending(root),
            check_w62_telegram_kill(root), check_w62_netfix(root), check_w62_o4_seal(root),
        ],
        "live_feeds_and_kernels": [
            check_live_status_feeds(root, now=now, env=env), check_rust_stage_kernels_contract(root),
            check_rust_native_build(root, owner_actions),
        ],
        "owner_posture": [check_owner_mainnet_posture(root, owner_actions), check_owner_disk_space(root, owner_actions, disk_usage),
                          check_owner_foreign_host_journals(root, owner_actions, env)],
    }

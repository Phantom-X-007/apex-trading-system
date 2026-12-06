"""Wave 62 A2: readiness doctor Stages 4-7, Wave 61/62 safety posture, live feeds, Rust contract and owner posture.

Every new check gets a PASS fixture (a temporary copy of the real sources) and a FAIL / WARN / UNKNOWN fixture (one mutation),
plus viewer-safety (no raw 0x address, absolute path or secret in the JSON), read-only and no-apex.live-import tests.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from apex import full_app_readiness_doctor as DOC
from apex import readiness_doctor_w62 as W62
from scripts import check_lane_guard as LG

ROOT = Path(__file__).resolve().parents[1]
GB = 1024 ** 3
_RAW_ETH_ADDR_RE = re.compile(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")
_SECRET_LEAK_RE = re.compile(r"(?:\bsk-[A-Za-z0-9_-]{16,}|\bgh[pousr]_[A-Za-z0-9]{16,}|\bAKIA[0-9A-Z]{16}|BEGIN [A-Z ]*PRIVATE KEY)")


def _disk(free_gb: float):
    def usage(_path: str):
        return shutil._ntuple_diskusage(500 * GB, int((500 - free_gb) * GB), int(free_gb * GB))
    return usage


PLENTY = _disk(100)


def _sources() -> set[str]:
    lock = json.loads((ROOT / "mev_bot" / "launch_lock.json").read_text(encoding="utf-8"))
    return {
        "mev_bot/launch_lock.json", *lock["files"].keys(),
        "contracts/ApexAtomicFlashExecutorV3.sol", "contracts/ApexRedStoneAtomAdapter.sol",
        *(b["entry"] for b in DOC.STAGE1_CORE_BOTS), *(b["env_example"] for b in DOC.STAGE1_CORE_BOTS), *DOC.STAGE1_V3_ENTRIES,
        "deploy/.env.example", "sol_jito_bot/sol_live_tx_signer.mjs", "sol_jito_bot/sol_rpc_safety.mjs",
        "meme_jito_bot/snipe_and_copy.mjs", "meme_jito_bot/meme_live_executor.mjs",
        "apex/core_bridge.py", "rust/apex-core/Cargo.toml", "rust/apex-napi/Cargo.toml", "rust/apex-napi/index.mjs",
        "rust/apex-napi/fleet_twins.mjs", ".dockerignore", "deploy/compose.yml", "deploy/systemd/apex-mev-fleet.service",
        "apex/live/oms_switches.py", *DOC.STAGE2_CORE_MONEY_PATH_FILES, *DOC.STAGE2_CARRY_EXEC_REQUIRED, *DOC.STAGE2_SUPPORT_MODULES,
        "apex/live/universal_fleet_launcher.py", "apex/live/mainnet_fleet_wiring.py", "apex/live/top_profit_live_dispatcher.py",
        "apex/app/server.py", "apex/app/version.py", "apex/app/static/sw.js", "scripts/check_lane_guard.py", ".github/CODEOWNERS",
        "apex/desk/intafaced_adapter.py", *W62.W62_INSPECTED_FILES,
    }


@pytest.fixture(scope="module")
def base_repo(tmp_path_factory) -> Path:
    dst = tmp_path_factory.mktemp("w62base") / "repo"
    for rel in sorted(_sources()):
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, target)
    return dst


@pytest.fixture()
def repo(base_repo: Path, tmp_path: Path) -> Path:
    dst = tmp_path / "repo"
    shutil.copytree(base_repo, dst)
    return dst


def _run(repo: Path, **kw) -> dict:
    kw.setdefault("env", {})
    kw.setdefault("disk_usage", PLENTY)
    return DOC.run_readiness_doctor(repo, skip_audit=True, **kw)


def _checks(report: dict) -> dict[str, dict]:
    return {c["check_id"]: c for st in report["stages"].values() for c in st["checks"]}


def _mutate(repo: Path, rel: str, old: str, new: str, count: int = 1) -> None:
    p = repo / rel
    text = p.read_text(encoding="utf-8")
    assert text.count(old) >= count, f"{rel}: fixture marker {old!r} not found"
    p.write_text(text.replace(old, new), encoding="utf-8")


def _write_json(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


def _sealed(doc: dict, key: str, *, exclude: tuple[str, ...] = ()) -> dict:
    body = {k: v for k, v in doc.items() if k != key and k not in exclude}
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")
    return {**doc, key: hashlib.sha256(canon).hexdigest()}


NEW_CHECK_IDS = (
    "s4_mt5_bridge", "s57_executors_disarmed", "s57_fail_closed_hooks", "w62_relay_gas_floor_i10", "w62_pooled_http_deadline",
    "w62_polymarket_journal", "w62_evm_signer_fail_closed", "w62_hl_vault_bound", "w62_fleet_rail_hold_split",
    "w62_carry_pending_isolation", "w62_telegram_mainnet_kill", "w62_netfix_no_override", "w62_o4_gate_seal",
    "live_status_feeds", "rust_stage_kernels_contract", "rust_native_build_freshness", "owner_mainnet_posture", "owner_disk_space",
    "owner_foreign_host_journals",
)
ADVISORY = {"rust_native_build_freshness", "owner_mainnet_posture", "owner_disk_space", "owner_foreign_host_journals"}


# ---------------------------------------------------------------------------
# Baseline, lane, import, read-only and viewer safety
# ---------------------------------------------------------------------------

def test_pass_fixture_every_new_check_and_verdict_shape(repo: Path):
    rep = _run(repo)
    cmap = _checks(rep)
    assert rep["schema"] == "apex.full_app_readiness_doctor.v2"
    assert rep["summary"]["total_checks"] == 33 and len(cmap) == 33
    for cid in NEW_CHECK_IDS:
        assert cid in cmap, cid
        assert cmap[cid]["hard"] is (cid not in ADVISORY), cid
        if cid not in ADVISORY:
            assert cmap[cid]["status"] == DOC.STATUS_PASS, (cid, cmap[cid]["detail"])
    # advisory WARNs (no native build in a temp tree, flatten_keeps_stops not yet written by Go live) never block READY_DISARMED
    assert cmap["owner_mainnet_posture"]["status"] == DOC.STATUS_WARN
    assert cmap["owner_mainnet_posture"]["details"]["arm_signed_always"] is True
    assert any("flatten_keeps_stops not yet written" in w for w in cmap["owner_mainnet_posture"]["details"]["warnings"])
    assert rep["summary"]["hard_warned"] == 0 and rep["summary"]["failed"] == 0
    assert rep["overall_verdict"] == DOC.VERDICT_READY_DISARMED
    assert list(rep["stages"]) == list(DOC.STAGE_KEYS)


def test_module_lane_a_and_no_apex_live_import_at_runtime(repo: Path):
    assert W62.PAPER_SHADOW_ONLY is True and W62.LIVE_ORDER_CAPABLE is False
    for rel in ("apex/readiness_doctor_w62.py", "apex/full_app_readiness_doctor.py"):
        assert LG.is_lane_a_code(rel) is True and LG.is_lane_b(rel) is False
    assert LG.is_neutral("tests/test_wave62_readiness_doctor.py") is True
    code = ("import sys, json; from apex import full_app_readiness_doctor as D; "
            f"D.run_readiness_doctor({str(repo)!r}, skip_audit=True, env={{}}); "
            "print(json.dumps(sorted(m for m in sys.modules if m == 'apex.live' or m.startswith('apex.live.'))))")
    proc = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, cwd=str(ROOT), check=False)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == []


def test_read_only_and_deterministic_hash(repo: Path):
    before = {p.relative_to(repo).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns) for p in repo.rglob("*") if p.is_file()}
    rep1 = _run(repo, disk_usage=_disk(100))
    rep2 = _run(repo, disk_usage=_disk(73.4))           # free disk is volatile: same band, same content hash
    after = {p.relative_to(repo).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns) for p in repo.rglob("*") if p.is_file()}
    assert before == after
    assert rep1["content_sha256"] == rep2["content_sha256"]
    assert _checks(rep2)["owner_disk_space"]["volatile_detail"] == "73.4 GB free"


def test_viewer_safe_json_no_raw_address_path_or_secret(repo: Path):
    raw_addr = "0x" + "Ab12" * 10
    secret = "sk-ant-" + "Z" * 30
    _write_json(repo / "state" / "mainnet" / "config.json",
                {"address": raw_addr, "agent_address": raw_addr, "agent_key": secret, "arm_signed": True,
                 "flatten_keeps_stops": True, "info_retry": True})
    fleet = repo / "state" / "mainnet_fleet" / "fleet_reconcile_receipt.json"
    _write_json(fleet, {"schema": "x", "owner_detail": {"addr": raw_addr, "key": secret}})
    out = json.dumps(_run(repo), ensure_ascii=True, allow_nan=False)
    ascii_out = DOC.format_ascii_report(json.loads(out))
    for text in (out, ascii_out):
        assert raw_addr not in text and raw_addr.lower() not in text
        assert secret not in text
        assert not _RAW_ETH_ADDR_RE.search(text)
        assert not _SECRET_LEAK_RE.search(text)
        assert str(repo) not in text and str(repo).replace("\\", "/") not in text


def test_cli_json_flag_is_viewer_safe_v2(repo: Path):
    proc = subprocess.run([sys.executable, "-B", "-m", "apex.full_app_readiness_doctor", "--root", str(repo), "--json", "--skip-audit"],
                          capture_output=True, text=True, cwd=str(ROOT), check=False)
    data = json.loads(proc.stdout)
    assert data["schema"] == "apex.full_app_readiness_doctor.v2" and data["viewer_safe"] is True
    assert {"hard_checks", "hard_passed", "hard_warned", "advisory_warned"} <= set(data["summary"])
    assert not _RAW_ETH_ADDR_RE.search(proc.stdout) and str(repo) not in proc.stdout


# ---------------------------------------------------------------------------
# Stage 4 & Stages 5-7
# ---------------------------------------------------------------------------

def test_s4_mt5_ea_armed_default_and_posture_fail(repo: Path):
    _mutate(repo, "apex/live/mt5_ea/ApexLiveBridgeEA.mq5", "InpLiveArmed          = false;", "InpLiveArmed          = true;")
    _mutate(repo, "apex/multi_venue_golive_connector.py", '"status": LIVE_AUTHORIZED_DISARMED, "rollout_order"',
            '"status": "LIVE", "rollout_order"')
    rep = _run(repo)
    chk = _checks(rep)["s4_mt5_bridge"]
    assert chk["status"] == DOC.STATUS_FAIL and rep["overall_verdict"] == DOC.VERDICT_BLOCKED
    assert chk["details"]["ea_ships_disarmed"] is False and chk["details"]["ic_markets_live_authorized_disarmed"] is False


def test_s4_mt5_arm_default_on_fails_and_env_armed_warns(repo: Path):
    _mutate(repo, "apex/live/mt5_live_bridge_server.py", "env.get(ARMED_ENV) == \"1\"", "env.get(ARMED_ENV, \"1\") == \"1\"")
    assert _checks(_run(repo))["s4_mt5_bridge"]["status"] == DOC.STATUS_FAIL
    clean = repo.parent / "clean"
    shutil.copytree(repo, clean)
    _mutate(clean, "apex/live/mt5_live_bridge_server.py", "env.get(ARMED_ENV, \"1\") == \"1\"", "env.get(ARMED_ENV) == \"1\"")
    rep = _run(clean, env={"APEX_MT5_BRIDGE_ARMED": "1"})
    chk = _checks(rep)["s4_mt5_bridge"]
    assert chk["status"] == DOC.STATUS_WARN and chk["details"]["arm_envs_set_in_this_shell"] == ["APEX_MT5_BRIDGE_ARMED"]
    assert rep["overall_verdict"] == DOC.VERDICT_ATTENTION_NEEDED


def test_s57_executor_live_capable_and_arm_default_fail(repo: Path):
    rel = "apex/live/stage5_7_live_executors.py"
    _mutate(repo, rel, "LIVE_ORDER_CAPABLE = False", "LIVE_ORDER_CAPABLE = True")
    _mutate(repo, rel, 'src.get(name, "0") == "1"', 'src.get(name, "1") == "1"')
    chk = _checks(_run(repo))["s57_executors_disarmed"]
    assert chk["status"] == DOC.STATUS_FAIL
    assert any("LIVE_ORDER_CAPABLE" in e for e in chk["details"]["errors"])
    assert any("arm_flag_not_exact_1_default_0" in e for e in chk["details"]["errors"])


def test_s57_hooks_missing_chain_probe_and_netting_on_fail(repo: Path):
    _mutate(repo, "apex/live/stage5_7_live_executors.py", "chain_probe: Optional[Callable[[Mapping[str, Any]], Any]] = None",
            "probe: Optional[Callable[[Mapping[str, Any]], Any]] = None")
    _mutate(repo, "apex/live/stage5_7_live_executors.py", '"DELEVERAGE_INTENT_KEY_REQUIRED"', '"DELEVERAGE_KEY_DERIVED"')
    _mutate(repo, "apex/live/hl_carry_and_fade_bridge.py", "self.netting = False", "self.netting = True")
    chk = _checks(_run(repo))["s57_fail_closed_hooks"]
    assert chk["status"] == DOC.STATUS_FAIL
    hooks = chk["details"]["hooks"]
    assert hooks["DefiClmmYieldLiveExecutor.chain_probe"] is False
    assert hooks["DELEVERAGE_INTENT_KEY_REQUIRED"] is False and hooks["netting_hard_off"] is False


# ---------------------------------------------------------------------------
# Wave 61/62 safety posture: one mutation per check
# ---------------------------------------------------------------------------

W62_MUTATIONS = [
    ("w62_relay_gas_floor_i10", "apex/live/onchain_relay_transports.py", '"REDUCTION_UNFUNDABLE"', '"REDUCTION_REFUSED"'),
    ("w62_pooled_http_deadline", "apex/live/pooled_http.py", "allow_network: bool = False", "allow_network: bool = True"),
    ("w62_polymarket_journal", "apex/live/deribit_mt5_pred_transports.py", '"apex.polymarket.cloid_index.v2"',
     '"apex.polymarket.cloid_index.v3"'),
    ("w62_evm_signer_fail_closed", "apex/live/live_signers.py", "    allow_any_call: bool = False\n",
     "    allow_any_call: bool = True\n"),
    ("w62_hl_vault_bound", "apex/live/hl_universal_transport.py", "self._sign(action, nonce, self.vault_address)",
     "self._sign(action, nonce)"),
    ("w62_fleet_rail_hold_split", "apex/live/fleet_reconciler.py", "_RECOVERABLE = frozenset({VENUE_UNREADABLE, PENDING_UNRESOLVED})",
     "_RECOVERABLE = frozenset({VENUE_UNREADABLE, PENDING_UNRESOLVED, FOREIGN_ORDER})"),
    ("w62_carry_pending_isolation", "apex/carry_exec/engine.py", " or max(p.spot, -p.perp) <= 0 or c in frozen:",
     " or max(p.spot, -p.perp) <= 0:"),
    ("w62_telegram_mainnet_kill", "apex/live/mainnet.py", "return _flag_present(HALT) or _flag_present(GLOBAL_HALT)",
     "return _flag_present(HALT)"),
    ("w62_netfix_no_override", "apex/netfix.py", 'FILTERED = ("binance.com",',
     'OVERRIDE = os.environ.get("APEX_NETFIX_UNBLOCK")\nFILTERED = ("binance.com",'),
    ("w62_o4_gate_seal", "apex/live/order_gate.py", "    _verify_alert_seal(alert)\n", "\n"),
]


@pytest.mark.parametrize("check_id,rel,old,new", W62_MUTATIONS, ids=[m[0] for m in W62_MUTATIONS])
def test_w62_safety_check_fails_on_regression(repo: Path, check_id: str, rel: str, old: str, new: str):
    assert _checks(_run(repo))[check_id]["status"] == DOC.STATUS_PASS
    _mutate(repo, rel, old, new)
    rep = _run(repo)
    chk = _checks(rep)[check_id]
    assert chk["status"] == DOC.STATUS_FAIL, chk["detail"]
    assert chk["hard"] is True and rep["overall_verdict"] == DOC.VERDICT_BLOCKED


# W66: the phone kill check follows the module the deploy files start (the bot, not the undeployed bridge)
PHONE_KILL_MUTATIONS = [
    ("mainnet_global_path", "apex/live/mainnet.py", 'GLOBAL_HALT = Path("state/paper/GLOBAL_HALT")',
     'GLOBAL_HALT = Path("state/paper/GLOBAL_HALT_OFF")', "GLOBAL_HALT_not_state/paper/GLOBAL_HALT"),
    ("bot_global_path", "apex/telegram_killswitch_bot.py", '_safe_paper_path(config.root, "GLOBAL_HALT")',
     '_safe_paper_path(config.root, "GLOBAL_HALT_OFF")', "global_halt_path_not_state/paper/GLOBAL_HALT"),
    ("bot_halt_all_write", "apex/telegram_killswitch_bot.py", "_write_flag_json(self._global_halt_path, global_payload)",
     "_atomic_write_json(self._global_halt_path, global_payload)", "halt_all_does_not_write_GLOBAL_HALT"),
    ("bot_disk_full", "apex/telegram_killswitch_bot.py", "        if not _create_empty_flag(path):\n            raise\n\n\ndef _is_fleet",
     "        raise\n\n\ndef _is_fleet", "GLOBAL_HALT_lacks_disk_full_fallback"),
    ("bot_armed_path", "apex/telegram_killswitch_bot.py", '"FORBIDDEN_ARMED_PATH", "Kill-switch bot NEVER touches ARMED files"',
     '"FORBIDDEN_PATH", "Kill-switch bot NEVER touches ARMED files"', "paper_path_does_not_refuse_ARMED"),
    ("deploy_not_bot", "deploy/*", "python -m apex.telegram_killswitch_bot --run", "python -m apex.not_a_bot --run",
     "no_phone_kill_path_deployed"),
]
PHONE_KILL_DEPLOY = ("deploy/compose.yml", "deploy/systemd/apex-telegram-killswitch.service")


@pytest.mark.parametrize("case,rel,old,new,marker", PHONE_KILL_MUTATIONS, ids=[m[0] for m in PHONE_KILL_MUTATIONS])
def test_w66_phone_kill_check_follows_the_deployed_bot(repo: Path, case: str, rel: str, old: str, new: str, marker: str):
    ok = _checks(_run(repo))["w62_telegram_mainnet_kill"]
    assert ok["status"] == DOC.STATUS_PASS and ok["details"]["deployed"] == ["apex.telegram_killswitch_bot"]
    assert ok["details"]["bridge_checked"] is False and "GLOBAL_HALT" in ok["detail"]
    for one in (PHONE_KILL_DEPLOY if rel == "deploy/*" else (rel,)):      # both deploy files start the bot
        _mutate(repo, one, old, new)
    chk = _checks(_run(repo))["w62_telegram_mainnet_kill"]
    assert chk["status"] == DOC.STATUS_FAIL and chk["hard"] is True and marker in chk["detail"], chk["detail"]


def test_w66_undeployed_bridge_regression_does_not_block_and_a_deployed_one_does(repo: Path):
    _mutate(repo, "apex/ops/telegram_kill_bridge.py", '"HL mainnet loop": "state/mainnet/HALT"', '"HL mainnet loop": "state/paper/HALT"')
    assert _checks(_run(repo))["w62_telegram_mainnet_kill"]["status"] == DOC.STATUS_PASS      # not started by any deploy file
    for rel in PHONE_KILL_DEPLOY:
        _mutate(repo, rel, "python -m apex.telegram_killswitch_bot --run", "python -m apex.ops.telegram_kill_bridge --run")
    chk = _checks(_run(repo))["w62_telegram_mainnet_kill"]
    assert chk["details"]["deployed"] == ["apex.ops.telegram_kill_bridge"] and chk["details"]["bridge_checked"] is True
    assert chk["status"] == DOC.STATUS_FAIL and "LIVE_HALT_FLAGS_lacks_state/mainnet/HALT" in chk["detail"]


def test_w62_pooled_http_deadline_constant_and_missing_file_fail(repo: Path):
    _mutate(repo, "apex/live/pooled_http.py", "DEFAULT_REQUEST_DEADLINE_S = 20.0", "DEFAULT_REQUEST_DEADLINE_S = 0.0")
    assert _checks(_run(repo))["w62_pooled_http_deadline"]["status"] == DOC.STATUS_FAIL
    (repo / "apex" / "live" / "pooled_http.py").unlink()
    chk = _checks(_run(repo))["w62_pooled_http_deadline"]
    assert chk["status"] == DOC.STATUS_FAIL and "missing" in chk["detail"]


# ---------------------------------------------------------------------------
# Live status feeds
# ---------------------------------------------------------------------------

def _feed(report: dict, route: str) -> dict:
    return next(f for f in _checks(report)["live_status_feeds"]["details"]["feeds"] if f["route"] == route)


def test_feeds_unknown_when_absent_ok_when_sealed_and_fresh(repo: Path):
    rep = _run(repo)
    chk = _checks(rep)["live_status_feeds"]
    assert chk["status"] == DOC.STATUS_PASS and chk["details"]["routes_registered"] == 12
    assert chk["details"]["feeds_unknown"] == 11 and _feed(rep, "/api/live/kernels")["status"] == "DERIVED"
    assert _feed(rep, "/api/desk/o2_liq_map_engine")["reason"] == "MISSING"

    now_ms = int(time.time() * 1000)
    o2 = _sealed({"schema": "apex.liq_desk.o2_liq_map_adapter.v1", "live_order_capable": False, "t_ms": now_ms, "coins": []},
                 "snapshot_sha256")
    _write_json(repo / "state" / "paper" / "o2_liq_map_engine.json", o2)
    board = {"schema": "apex.live.stage5_7_status.v1", "written_ms": now_ms, "sections": {}}
    _write_json(repo / "state" / "live" / "stage5_7_status.json", board)
    rep_ok = _run(repo, now=now_ms / 1000.0 + 1)
    assert _feed(rep_ok, "/api/desk/o2_liq_map_engine")["status"] == "OK"
    assert _feed(rep_ok, "/api/live/stage5_7")["status"] == "OK"

    tampered = {**o2, "coins": ["HYPE"]}                       # body edited after sealing
    _write_json(repo / "state" / "paper" / "o2_liq_map_engine.json", tampered)
    rep_bad = _run(repo, now=now_ms / 1000.0 + 1)
    assert _feed(rep_bad, "/api/desk/o2_liq_map_engine")["reason"] == "SEAL_MISMATCH"
    rep_stale = _run(repo, now=now_ms / 1000.0 + 3600)          # stage5_7 board stale after BOARD_STALE_S = 30 s
    assert _feed(rep_stale, "/api/live/stage5_7")["reason"] == "STALE"
    assert _checks(rep_stale)["live_status_feeds"]["status"] == DOC.STATUS_PASS   # UNKNOWN is reported, not failed


def test_feeds_route_not_viewer_safe_or_unregistered_fails(repo: Path):
    _mutate(repo, "apex/security_audit.py", '    "/api/desk/r1_rate_map",\n', "\n")
    _mutate(repo, "apex/app/server.py", '"/api/live/ws_health": lambda q: LSF.ws_health(D.ROOT),', "")
    chk = _checks(_run(repo))["live_status_feeds"]
    assert chk["status"] == DOC.STATUS_FAIL
    assert chk["details"]["routes_not_viewer_safe"] == ["/api/desk/r1_rate_map"]
    assert any("/api/live/ws_health" in e for e in chk["details"]["errors"])


# ---------------------------------------------------------------------------
# Rust contract & native build
# ---------------------------------------------------------------------------

def test_rust_contract_disagreement_fails(repo: Path):
    assert _checks(_run(repo))["rust_stage_kernels_contract"]["details"]["versions"] == {
        "python_core_bridge": 2, "rust_stage_kernels_rs": 2, "napi_fleet_twins_mjs": 2}
    _mutate(repo, "rust/apex-napi/fleet_twins.mjs", "export const STAGE_KERNELS_CONTRACT_VERSION = 2;",
            "export const STAGE_KERNELS_CONTRACT_VERSION = 3;")
    chk = _checks(_run(repo))["rust_stage_kernels_contract"]
    assert chk["status"] == DOC.STATUS_FAIL and "contract_version_disagrees" in chk["detail"]


def test_rust_native_build_missing_warns_advisory_and_fresh_binary_detected(repo: Path):
    rep = _run(repo)
    chk = _checks(rep)["rust_native_build_freshness"]
    assert chk["status"] == DOC.STATUS_WARN and chk["hard"] is False
    assert chk["details"]["napi_binary_present"] is False and "python -m apex.rust_build" in chk["details"]["rebuild_hint"]
    assert rep["overall_verdict"] == DOC.VERDICT_READY_DISARMED
    binary = repo / "rust" / "apex-napi" / "target" / "release" / "apex_napi.dll"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_bytes(b"fake")
    later = time.time() + 60
    os.utime(binary, (later, later))
    chk2 = _checks(_run(repo))["rust_native_build_freshness"]
    assert chk2["details"]["napi_binary_present"] is True and chk2["details"]["napi_binary_fresh"] is True


# ---------------------------------------------------------------------------
# Owner posture & disk
# ---------------------------------------------------------------------------

def test_owner_posture_switches_armed_files_and_corrupt_config(repo: Path):
    cfg = repo / "state" / "mainnet" / "config.json"
    _write_json(cfg, {"arm_signed": True, "flatten_keeps_stops": True, "info_retry": True, "cap_usd": 5000})
    chk = _checks(_run(repo))["owner_mainnet_posture"]
    assert chk["status"] == DOC.STATUS_PASS and chk["details"]["switches"] == {
        "arm_signed": True, "flatten_keeps_stops": True, "info_retry": True}
    assert "cap_usd" not in json.dumps(chk)                       # nothing else is read from the config

    _write_json(cfg, {"arm_signed": "true", "flatten_keeps_stops": True, "info_retry": 1})   # only JSON true counts
    rep = _run(repo)
    chk = _checks(rep)["owner_mainnet_posture"]
    assert chk["details"]["switches"]["arm_signed"] is False and chk["details"]["switches"]["info_retry"] is False
    # W66 (#640): the loop accepts only a record arm() signed whatever config says, so arm_signed off is no longer a warning
    assert chk["status"] == DOC.STATUS_PASS and chk["details"]["warnings"] == [] and chk["details"]["arm_signed_always"] is True
    assert "signed ARMED only: always (ARM_SIGNED_ALWAYS)" in chk["detail"] and "any ARMED" not in json.dumps(rep)
    assert any("info_retry E02" in a and "arm_signed Y07" not in a for a in rep["owner_action_items"])

    _write_json(cfg, {"arm_signed": True, "flatten_keeps_stops": False, "info_retry": True})   # explicitly off: a real gap
    chk = _checks(_run(repo))["owner_mainnet_posture"]
    assert chk["status"] == DOC.STATUS_WARN and chk["details"]["flatten_keeps_stops_written"] is True
    assert any("flatten_keeps_stops is off" in w and "cancels the reduce-only stops" in w for w in chk["details"]["warnings"])

    _write_json(cfg, {"arm_signed": True, "info_retry": True})                    # not yet written: advisory until the first Go live
    chk = _checks(_run(repo))["owner_mainnet_posture"]
    assert chk["status"] == DOC.STATUS_WARN and chk["details"]["flatten_keeps_stops_written"] is False
    assert chk["details"]["warnings"] == [
        "flatten_keeps_stops not yet written to state/mainnet/config.json (the loop default is on); the first Go live writes it true (R-017)"]

    (repo / "state" / "carry").mkdir(parents=True)
    (repo / "state" / "carry" / "ARMED").write_text("owner\n", encoding="utf-8")
    chk = _checks(_run(repo))["owner_mainnet_posture"]
    assert chk["details"]["armed_files_present"] == ["state/carry/ARMED"]

    cfg.write_text("{corrupt", encoding="utf-8")
    rep = _run(repo)
    assert _checks(rep)["owner_mainnet_posture"]["status"] == DOC.STATUS_FAIL
    assert rep["overall_verdict"] == DOC.VERDICT_BLOCKED


def test_owner_posture_arm_signed_warning_returns_if_the_loop_stops_enforcing_signatures(repo: Path):
    # W66: the doctor only drops the Y07 warning because apex/live/mainnet.py sets ARM_SIGNED_ALWAYS = True (#640, read by AST).
    _write_json(repo / "state" / "mainnet" / "config.json", {"flatten_keeps_stops": True, "info_retry": True})
    chk = _checks(_run(repo))["owner_mainnet_posture"]
    assert chk["status"] == DOC.STATUS_PASS and chk["details"]["arm_signed_always"] is True
    _mutate(repo, "apex/live/mainnet.py", "ARM_SIGNED_ALWAYS = True", "ARM_SIGNED_ALWAYS = False")
    rep = _run(repo)
    chk = _checks(rep)["owner_mainnet_posture"]
    assert chk["status"] == DOC.STATUS_WARN and chk["details"]["arm_signed_always"] is False
    assert any("unsigned ARMED file may count as armed" in w for w in chk["details"]["warnings"])
    assert "signed ARMED only: per config switch" in chk["detail"]
    assert any("arm_signed Y07" in a for a in rep["owner_action_items"])
    (repo / "apex" / "live" / "mainnet.py").unlink()                             # unreadable source: never assumed enforced
    assert _checks(_run(repo))["owner_mainnet_posture"]["details"]["arm_signed_always"] is False


@pytest.mark.parametrize("free_gb,status,verdict", [
    (25, DOC.STATUS_PASS, DOC.VERDICT_READY_DISARMED),
    (19.9, DOC.STATUS_WARN, DOC.VERDICT_READY_DISARMED),        # advisory WARN: reported, never blocks
    (4.9, DOC.STATUS_FAIL, DOC.VERDICT_BLOCKED),
])
def test_owner_disk_space_bands(repo: Path, free_gb: float, status: str, verdict: str):
    rep = _run(repo, disk_usage=_disk(free_gb))
    assert _checks(rep)["owner_disk_space"]["status"] == status
    assert rep["overall_verdict"] == verdict


def test_owner_disk_space_unreadable_fails_closed(repo: Path):
    def broken(_path: str):
        raise OSError("no volume")
    rep = _run(repo, disk_usage=broken)
    chk = _checks(rep)["owner_disk_space"]
    assert chk["status"] == DOC.STATUS_FAIL and chk["details"]["band"] == "UNKNOWN"


# ---------------------------------------------------------------------------
# Docs
# ---------------------------------------------------------------------------

def test_wave62_status_doc_and_handoff():
    doc = (ROOT / "docs" / "APEX_WAVE62_FULL_APP_STATUS.md").read_text(encoding="utf-8")
    handoff = (ROOT / "docs" / "AGENT_HANDOFF.md").read_text(encoding="utf-8")
    assert len(handoff.splitlines()) <= 125
    assert "APEX_WAVE62_FULL_APP_STATUS.md" in handoff and "Wave 62 A2" in handoff
    for marker in ("Stage 4", "Stage 5", "Stage 6", "Stage 7", "#548", "#551", "workflow", "READY_DISARMED",
                   "apex.full_app_readiness_doctor", "stage_kernels/2", "arm_signed", "APEX_WAVE59_FULL_APP_STATUS.md"):
        assert marker in doc, marker
    for text in (doc, handoff):
        assert not _RAW_ETH_ADDR_RE.search(text) and not _SECRET_LEAK_RE.search(text)

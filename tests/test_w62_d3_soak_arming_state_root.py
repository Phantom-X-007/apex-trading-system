"""W62 D3: the Stage 1 soak refuses every arming gate (not only *_ARMED names), keeps its fleet state out of the checkout's
real state/paper, and finds a host-lease mismatch in preflight instead of dying mid-soak with SUPERVISOR_EXITED:2."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from apex import stage1_dry_run_soak as soak
from tests.test_wave61_a5_stage1_soak import Clock

HOST = {"APEX_FLEET_HOST_ID": "soak-host-1"}
OK_DISK = 10 << 30


def _pf(root, plan="eu-solana", env=None, **kw):
    kw.setdefault("node_major", 22)
    kw.setdefault("free_bytes", OK_DISK)
    return soak.preflight(root, plan, {**HOST, **(env or {})}, **kw)


# ----------------------------------------------------------------------------------------------- arming variables
@pytest.mark.parametrize("name,value", [
    ("APEX_O4_ALERT_WRITER_ARM", "WRITE_LIVE_O4_ALERT"),
    ("APEX_LIVE_CONFIRM", "I_UNDERSTAND"),
    ("APEX_MAINNET_MODE", "LIVE_MAINNET_CANARY"),
    ("APEX_MAINNET_MODE", "live_mainnet_full"),
    ("APEX_MT5_ALLOW_LIVE", "1"),
    ("APEX_DERIBIT_TRANSPORT_ARMED", "1"),
    ("APEX_KALSHI_TRANSPORT_ARMED", "yes"),
    ("SOL_JITO_LIVE_ARMED", "1"),
])
def test_every_arming_gate_refuses_the_soak_and_its_value_is_never_printed(tmp_path, name, value):
    rep = _pf(tmp_path, env={name: value}, build=False)
    assert f"ENV_ARMED:{name}" in rep["refusals"] and rep["ok"] is False
    text = json.dumps(rep)
    assert f"={value}" not in text and (len(value) < 4 or value not in text)


@pytest.mark.parametrize("name,value", [("APEX_MAINNET_MODE", "PAPER"), ("APEX_MAINNET_MODE", ""), ("APEX_LIVE_CONFIRM", "0"),
                                        ("APEX_O4_ALERT_WRITER_ARM", ""), ("BUILD_ARCH", "arm64")])
def test_safe_values_pass(tmp_path, name, value):
    assert not any(r.startswith("ENV_ARMED") for r in _pf(tmp_path, env={name: value}, build=False)["refusals"])


def test_the_explicit_list_names_the_gates_the_pattern_missed():
    for name in ("APEX_O4_ALERT_WRITER_ARM", "APEX_LIVE_CONFIRM"):
        assert not soak.ARM_ENV_RE.search(name) and soak.is_arming_name(name)
    assert "APEX_MAINNET_MODE" in soak.ARM_ENV_MODES


def test_child_env_forces_arming_to_zero_and_drops_the_mode(tmp_path):
    child, note = soak.build_child_env({"APEX_O4_ALERT_WRITER_ARM": "", "APEX_LIVE_CONFIRM": "0", "APEX_MAINNET_MODE": "PAPER",
                                        "APEX_DERIBIT_TRANSPORT_ARMED": "0", "PATH": "/usr/bin"})
    assert child["APEX_O4_ALERT_WRITER_ARM"] == "0" and child["APEX_LIVE_CONFIRM"] == "0"
    assert child["APEX_DERIBIT_TRANSPORT_ARMED"] == "0" and "APEX_MAINNET_MODE" not in child and child["PATH"] == "/usr/bin"
    assert note["mode_vars_stripped"] == ["APEX_MAINNET_MODE"]


# ----------------------------------------------------------------------------------------------- state root
def test_the_real_paper_state_is_refused_without_a_soak_marker(tmp_path):
    live = tmp_path / "state" / "paper"
    live.mkdir(parents=True)
    for sup in ("real", "attach"):
        rep = _pf(tmp_path, state_root=live, supervisor=sup, build=False)
        assert "STATE_ROOT_IS_LIVE_PAPER_STATE" in rep["refusals"], sup
        rep = _pf(tmp_path, state_root=live / "sol_jito_bot", supervisor=sup, build=False)     # a bot folder inside it too
        assert "STATE_ROOT_IS_LIVE_PAPER_STATE" in rep["refusals"], sup
    (live / soak.SOAK_ROOT_MARKER).write_text("soak-only checkout\n")
    rep = _pf(tmp_path, state_root=live, supervisor="real", build=False, supports_state_root=False)
    assert not any(r.startswith("STATE_ROOT") for r in rep["refusals"])


def test_a_dedicated_root_needs_supervisor_support_and_no_fixed_dir_sleeve(tmp_path):
    sr = soak.default_state_root(tmp_path)
    assert sr.relative_to(tmp_path).as_posix() == "state/soak/stage1/paper_state"
    rep = _pf(tmp_path, state_root=sr, supervisor="real", build=False, supports_state_root=False)
    assert "STATE_ROOT_UNSUPPORTED_BY_SUPERVISOR" in rep["refusals"]
    rep = _pf(tmp_path, state_root=sr, supervisor="real", build=False, supports_state_root=True)
    assert not any(r.startswith("STATE_ROOT") for r in rep["refusals"]) and rep["state_root"] == str(sr)
    rep = _pf(tmp_path, "tokyo-v3", state_root=sr, supervisor="real", build=False, supports_state_root=True)
    assert "STATE_ROOT_FIXED_DIR_SLEEVES:mev_bot_v3,mev_bot_felix_v3,mev_bot_atom" in rep["refusals"]
    rep = _pf(tmp_path, state_root=sr, supervisor="attach", build=False)            # attach starts nothing: reads only
    assert not any(r.startswith("STATE_ROOT") for r in rep["refusals"])


def test_this_checkouts_supervisor_takes_a_state_root():
    root = Path(__file__).resolve().parents[1]
    assert soak.supervisor_supports_state_root(root) is True         # deploy/fleet_supervisor.mjs --state-root (W62, Lane B)


def test_halt_and_latches_are_read_from_the_soak_state_root(tmp_path):
    sr = soak.default_state_root(tmp_path)
    (sr / "sol_jito_bot").mkdir(parents=True)
    (sr / "sol_jito_bot" / "HALT").write_text("1")
    (sr / "GLOBAL_HALT").write_text("1")
    (sr / "SOL_JITO_ARMED").write_text("1")                            # under state/soak, which the legacy walk skips
    rep = _pf(tmp_path, state_root=sr, build=False)
    assert {"SLEEVE_HALT:sol_jito_bot", "GLOBAL_HALT_PRESENT"} <= set(rep["refusals"])
    assert "ARMED_FILE:state/soak/stage1/paper_state/SOL_JITO_ARMED" in rep["refusals"]


def test_launcher_passes_the_state_root_only_when_it_is_not_the_real_paper_state(tmp_path):
    sr = soak.default_state_root(tmp_path)
    argv = soak.NodeSupervisorLauncher(tmp_path, tmp_path / "run", state_root=sr)._argv("--run", "solana")
    assert argv[-2:] == ["--state-root", str(sr)]
    argv = soak.NodeSupervisorLauncher(tmp_path, tmp_path / "run", state_root=tmp_path / "state" / "paper")._argv("--run", "solana")
    assert "--state-root" not in argv


def test_fake_soak_latches_land_in_the_soak_root_not_in_state_paper(tmp_path):
    root = tmp_path / "root"
    sr = soak.default_state_root(root)
    launcher = soak.FakeFleetLauncher(root, "eu-solana", state_root=sr)
    clock = Clock()
    cfg = soak.RunConfig(root=root, plan="eu-solana", run_dir=tmp_path / "run", duration_s=60, interval_s=5, fake_fleet=True,
                         state_root=sr)
    code, report = soak.run_soak(cfg, env=dict(HOST), launcher=launcher, clock_ms=clock, sleep=clock.sleep,
                                 preflight_overrides={"build": False, "free_bytes": OK_DISK}, say=lambda m: None)
    assert code == soak.EXIT_OK and report["meta"]["state_root"] == str(sr)
    assert (sr / "fleet_supervisor_status.json").exists() and not (root / "state" / "paper").exists()


# ----------------------------------------------------------------------------------------------- host lease
def _lease(folder: Path, host: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / soak.FLEET_OWNER_FILE).write_text(json.dumps({"schema": "apex.fleet_owner.v1", "host_id": host, "heartbeat_ms": 1}))


def test_a_lease_held_by_another_host_is_refused_in_preflight(tmp_path):
    sr = soak.default_state_root(tmp_path)
    _lease(sr, "tokyo-1")
    rep = _pf(tmp_path, state_root=sr, supervisor="real", build=False, supports_state_root=True)
    assert "FLEET_HOST_LEASE_MISMATCH" in rep["refusals"]
    lease = next(c for c in rep["checks"] if c["check"] == "fleet_host_lease")
    assert "tokyo-1" in lease["detail"] and "soak-host-1" in lease["detail"] and "exit 2" in lease["detail"]
    _lease(sr, "soak-host-1")
    rep = _pf(tmp_path, state_root=sr, supervisor="real", build=False, supports_state_root=True)
    assert rep["ok"] is True


def test_an_unreadable_lease_or_generic_host_id_is_refused(tmp_path):
    sr = soak.default_state_root(tmp_path)
    sr.mkdir(parents=True)
    (sr / soak.FLEET_OWNER_FILE).write_text("{not json")
    rep = _pf(tmp_path, state_root=sr, supervisor="real", build=False, supports_state_root=True)
    assert "FLEET_LEASE_UNREADABLE" in rep["refusals"]
    (sr / soak.FLEET_OWNER_FILE).unlink()
    rep = _pf(tmp_path, env={"APEX_FLEET_HOST_ID": "localhost"}, state_root=sr, supervisor="real", build=False,
              supports_state_root=True)
    assert "FLEET_HOST_ID_INVALID" in rep["refusals"]


def test_a_go_live_lease_of_another_host_is_a_warning_not_a_refusal(tmp_path):
    sr = soak.default_state_root(tmp_path)
    _lease(tmp_path / "state" / "paper", "tokyo-1")
    rep = _pf(tmp_path, state_root=sr, supervisor="real", build=False, supports_state_root=True)
    assert rep["ok"] is True
    warn = next(c for c in rep["checks"] if c["check"] == "fleet_host_lease_go_live")
    assert warn["status"] == soak.WARN and "tokyo-1" in warn["detail"]


def test_cli_preflight_defaults_to_the_dedicated_state_root(tmp_path, capsys):
    code = soak.main(["preflight", "--plan", "eu-solana", "--root", str(tmp_path), "--json"], env=dict(HOST))
    out = json.loads(capsys.readouterr().out)
    assert code == soak.EXIT_REFUSED and out["state_root"].replace("\\", "/").endswith("state/soak/stage1/paper_state")
    assert "STATE_ROOT_UNSUPPORTED_BY_SUPERVISOR" in out["refusals"]

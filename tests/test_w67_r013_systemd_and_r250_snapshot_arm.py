"""Offline deployment regressions for R-013, R-087, R-088 and R-250."""
import json
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from deploy import mainnet_start as start
from tests.test_deploy_server import services
from tests.test_mainnet_e2e import ADDR, AGENT_KEY, HOST, ready, world  # noqa: F401 (fixture)
from tests.test_wave57_deploy_kit_hardening import SH
from tests.test_wave58_deploy_hardening import ROOT, _dockerignore_rules, _ignored, _unit


def test_services_use_unprivileged_role_accounts():
    units = {p.stem: _unit(p)["Service"] for p in (ROOT / "deploy/systemd").glob("*.service")}
    assert len(units) >= 3
    users = [service["User"][0] for service in units.values()]
    assert len(set(users)) == len(users)
    assert all(user.startswith("apex-") for user in users)
    for service, user in zip(units.values(), users):
        assert service["Group"] == [user]
        assert service["NoNewPrivileges"] == service["PrivateTmp"] == ["true"]
        assert service["ProtectSystem"] == ["strict"] and service["UMask"] == ["0077"]
        assert service["ProtectProc"] == ["invisible"]
        assert "-/run/docker.sock" in service["InaccessiblePaths"]


def test_build_context_excludes_noncanonical_bot_credentials():
    rules = _dockerignore_rules()
    for path in (
        "mev_bot/hot_key.txt", "mev_bot/env.local", "mev_bot/wallets/hot.json",
        "sol_jito_bot/solana-key.json", "keepers_evm/nested/keys/operator.hex",
        "hypercore_evm_arb/mnemonic.txt", "sui_mev_bot/private/secret.backup",
        "meme_jito_bot/.envrc", "pga_gas_optimizer/auth.p12", "univ4_fluid_bot/seed.txt",
    ):
        assert _ignored(path, rules), path
    assert not _ignored("mev_bot/env.example", rules)


@pytest.mark.parametrize("name", ["mainnet", "quiet-alert", "app"])
def test_compose_reboot_recovery_preserves_mainnet_deadman_and_control_plane(name):
    spec = services()[name]
    assert spec["restart"] == "unless-stopped"


@pytest.mark.parametrize("name", ["fleet-supervisor", "telegram-killswitch", "caddy-terminal"])
def test_compose_retries_crashes_but_not_policy_refusals(name):
    spec = services()[name]
    assert spec["restart"].startswith("on-failure")
    if not SH:
        pytest.skip("POSIX shell unavailable")
    shell, flag, script, argv0 = spec["entrypoint"]
    assert shell == "/bin/sh"
    for status, expected in ((0, 0), (1, 1), (2, 0), (3, 0)):
        result = subprocess.run(
            [SH, flag, script.replace("$$", "$"), argv0, "sh", "-c", f"exit {status}"],
            capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == expected, result.stderr


@pytest.mark.real_arm_defaults
@pytest.mark.parametrize(
    ("age", "boot_age", "close_only"),
    [(30, 120, False), (30, 10, True), (25 * 3600, 48 * 3600, True), (30, None, True)],
)
def test_signed_snapshot_requires_a_fresh_arm_from_this_boot(
    world, monkeypatch, capsys, age, boot_age, close_only,
):
    ready(world, monkeypatch)
    monkeypatch.setenv("HL_MAINNET_ADDRESS", ADDR)
    monkeypatch.setenv("HL_MAINNET_AGENT_KEY", AGENT_KEY)
    now = pd.Timestamp.now(tz="UTC")
    boot_stat = Path("boot-stat")
    if boot_age is not None:
        boot_stat.write_text(f"cpu 0 0 0\nbtime {int(now.timestamp()) - boot_age}\n", encoding="utf-8")
    monkeypatch.setattr(start, "BOOT_STAT", boot_stat, raising=False)
    rec = start.mn.arm(start.mn.arm_phrase(), now=now - pd.Timedelta(seconds=age), check=lambda **_: {"items": []})
    assert start.mn.armed() == rec and rec["mac"]
    start.PIN.write_text(json.dumps({"at": rec["at"], "host": HOST}), encoding="utf-8")
    snapshot = {p: p.read_bytes() for p in (start.mn.ARMED, start.PIN, start.mn.ARMED.parent / start.mn.ARM_KEY)}
    assert start.mn.disarm("owner") and not start.mn.armed()
    for path, data in snapshot.items():
        path.write_bytes(data)
    assert start.mn.armed() == rec
    calls = []
    monkeypatch.setattr(start.os, "execv", lambda exe, argv: calls.append((exe, argv)))
    monkeypatch.setattr(start.time, "sleep", lambda _: pytest.fail("a local arm should launch at least close-only"))
    assert start.main() == 0
    expected = [sys.executable, "-m", "apex.live.mainnet", "--loop"]
    if close_only:
        expected.append("--close-only")
        out = capsys.readouterr().out
        assert "re-confirm" in out and "revoke the API wallet" in out
    assert calls == [(sys.executable, expected)]


def test_close_only_pass_keeps_flatten_working_with_halt(world, monkeypatch):
    mn = start.mn
    ready(world, monkeypatch)
    monkeypatch.setattr(mn, "make_exchange", lambda *_: world)
    env = {"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": AGENT_KEY, "APEX_HOST_ID": HOST}
    world.pos["BTC"] = 0.012
    before = dict(world.pos)
    result = mn.one_pass(env=env, post=world.post, close_only=True)
    assert not result["full"] and world.sent == [] and world.pos == before
    mn.HALT.touch()
    mn.FLATTEN.touch()
    result = mn.one_pass(env=env, post=world.post, close_only=True)
    assert result["status"] == "flattened" and world.pos == {}
    assert world.sent and all(order["reduce"] for order in world.sent)

"""The server deployment (deploy/, SPEC lane L7): what starts with no profile, where the mainnet key may come from, and the start guard
that keeps an ARMED file copied from another machine from starting a second loop. No network, no real key: keys here are random bytes."""
import importlib.util
import json
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest
import yaml

COMPOSE = Path("deploy/compose.yml")
TODAY = {"owner", "recorder", "tick", "watch", "outcome-trades", "outcome-books", "quiet-alert"}   # the one-shot owner step and the six services
PROFILED = {"mainnet": "python -m deploy.mainnet_start", "app": "python -m apex.app", "twin": "python -m apex.live.twin_exec --paper --loop",
            "fullrate": "python -m apex.fullrate --loop"}
# Wave 44-B: four more opt-in services, service -> its one profile (the full rules are in tests/test_wave44b_telegram_11bot_and_deploy_profiles.py)
OPT_IN_44B = {"frontier-refresh": "frontier-refresh", "telegram-killswitch": "telegram-killswitch", "fleet-supervisor": "fleet",
              "caddy-terminal": "commercial-terminal"}
SHARED = ["../data:/app/data", "../state:/app/state", "../logs:/app/logs", "../reports:/app/reports"]
NOW = pd.Timestamp("2026-11-17T12:00:00+00:00")


def services() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]


@pytest.fixture
def guard(monkeypatch, tmp_path):
    """deploy/mainnet_start.py loaded from its file, with state/ in an empty folder."""
    spec = importlib.util.spec_from_file_location("apex_deploy_mainnet_start", Path("deploy/mainnet_start.py").resolve())
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.chdir(tmp_path)
    boot_stat = tmp_path / "proc-stat"
    boot_stat.write_text(f"btime {int(NOW.timestamp()) - 3600}\n", encoding="ascii")
    monkeypatch.setattr(mod, "BOOT_STAT", boot_stat)
    return mod


def wallet():
    """(private key, its address): random, made for one test and never stored."""
    from eth_account import Account
    key = "0x" + secrets.token_hex(32)
    return key, str(Account.from_key(key).address)


def configure(guard, account: str, agent: str) -> dict:
    return guard.mn.set_config({"address": account, "agent_address": agent})


def write_armed(guard, at: pd.Timestamp) -> dict:
    rec = {"at": at.isoformat(), "by": "owner (app)", "cap_usd": 5000.0, "runner": "stack_combo"}
    guard.mn.ARMED.parent.mkdir(parents=True, exist_ok=True)
    guard.mn.ARMED.write_text(json.dumps(rec), encoding="utf-8")
    return rec


# ------------------------------------------------------------------------------------------------ compose
def test_no_profile_starts_exactly_todays_services_and_every_new_one_is_behind_its_own_profile():
    s = services()
    assert {n for n, c in s.items() if not c.get("profiles")} == TODAY
    assert set(s) == TODAY | set(PROFILED) | set(OPT_IN_44B)
    assert all(s[n]["profiles"] == [p] for n, p in OPT_IN_44B.items())            # Wave 44-B: each of its four has one explicit profile and never starts by default
    for name, command in PROFILED.items():
        c = s[name]
        if name == "app":
            assert c["profiles"] == ["app", "commercial-terminal"] and c["command"] == command
        else:
            assert c["profiles"] == [name] and c["command"] == command
        assert c["restart"] == ("unless-stopped" if name in ("mainnet", "app") else "on-failure:5") and c["init"] is True
        assert c["depends_on"]["owner"]["condition"] == "service_completed_successfully"
    assert not any("mainnet" in str(c.get("command")) for n, c in s.items() if n != "mainnet")


def test_the_mainnet_key_comes_only_from_an_env_file_outside_the_repo():
    s = services()
    assert s["mainnet"]["env_file"] == [{"path": "${APEX_MAINNET_ENV_FILE:-/etc/apex/mainnet.env}", "required": True}]
    assert [n for n, c in s.items() if "env_file" in c and any("mainnet.env" in str(e) for e in c["env_file"])] == ["mainnet"]
    assert s["tick"]["env_file"] == [{"path": "${APEX_TESTNET_ENV_FILE:-/etc/apex/testnet.env}", "required": False}]
    assert s["watch"]["env_file"] == [{"path": "${APEX_TESTNET_ENV_FILE:-/etc/apex/testnet.env}", "required": False}]
    assert s["telegram-killswitch"]["env_file"] == [{"path": "${APEX_TELEGRAM_ENV_FILE:-/etc/apex/telegram.env}", "required": True}]
    # Wave 58 (S1-D): the fleet's bot secrets, external and optional (its image no longer mounts mev_bot/.env); W69: after the filled
    # host template (deploy/.env), so the secrets file wins over the template's blank lines (tests/node/w69_env_forwarding_chain.test.mjs)
    assert s["fleet-supervisor"]["env_file"] == [{"path": ".env", "required": False}, {"path": "${APEX_FLEET_ENV_FILE:-/etc/apex/mev-fleet.env}", "required": False}]
    assert set(n for n, c in s.items() if "env_file" in c) == {"tick", "watch", "mainnet", "telegram-killswitch", "fleet-supervisor"}
    for name, c in s.items():                                                      # never through `environment:`, which reads deploy/.env and the shell
        assert not any(str(k).startswith("HL_MAINNET") for k in c.get("environment", {})), name
        assert not any(str(k).startswith("HL_TESTNET") for k in c.get("environment", {})), name
    text = COMPOSE.read_text(encoding="utf-8")
    assert "HL_MAINNET_AGENT_KEY" not in text and "HL_MAINNET_ADDRESS" not in text


def test_mainnet_starts_through_the_guard_and_shares_the_same_state():
    c = services()["mainnet"]
    assert c["volumes"] == SHARED + ["./mainnet_start.py:/app/deploy/mainnet_start.py:ro"]
    assert all("mainnet.env" not in v and "/etc/apex" not in v for v in c["volumes"])     # the env file is read by compose, never mounted
    assert "APEX_HOST_ID" in c["environment"] and "APEX_ALERT_URL" in c["environment"]


def test_no_service_publishes_a_port_and_the_app_stays_on_loopback():
    s = services()
    assert not any("ports" in c or "expose" in c for c in s.values())
    assert s["app"]["network_mode"] == "host"                                      # the app binds 127.0.0.1 itself (apex/app/server.py)
    # Wave 44-B: the commercial edge is the one other service on the host's network, because that is the only way to reach the app's loopback
    # listener; it binds 80/443 itself (profile commercial-terminal, never by default) and mounts no APEX state.
    assert sorted(n for n, c in s.items() if "network_mode" in c) == ["app", "caddy-terminal"]
    assert s["caddy-terminal"]["network_mode"] == "host" and s["caddy-terminal"]["profiles"] == ["commercial-terminal"]
    assert "HL_" not in json.dumps(s["app"])


def test_nothing_in_deploy_looks_like_a_key():
    for name in ("Dockerfile", "compose.yml", "README.md", "requirements.txt", "mainnet_start.py"):      # the committed files only: the owner's deploy/.env is never read
        text = (Path("deploy") / name).read_text(encoding="utf-8")
        # W62 J-4: the one allowed 64-hex shape is a base-image digest on a Dockerfile FROM line (`image:tag@sha256:<64 hex>`).
        text = re.sub(r"(?m)^(FROM\s.*?@)sha256:[0-9a-f]{64}(?=\s)", r"\1sha256:<digest>", text) if name == "Dockerfile" else text
        assert not re.search(r"(?<![0-9a-fA-F])(0x)?[0-9a-fA-F]{64}(?![0-9a-fA-F])", text), name


def compose(*args: str, env: dict = None) -> subprocess.CompletedProcess:
    import os
    return subprocess.run(["docker", "compose", "-f", str(COMPOSE), *args], capture_output=True, text=True, timeout=120,
                          env={**os.environ, "APEX_HOST_ID": "tokyo-test", **(env or {})})


@pytest.fixture
def docker_compose():
    if not shutil.which("docker") or subprocess.run(["docker", "compose", "version"], capture_output=True, timeout=60).returncode != 0:
        pytest.skip("docker compose is not installed here")


def test_docker_compose_accepts_the_file_and_resolves_the_same_default_services(docker_compose):
    r = compose("config", "--services")
    assert r.returncode == 0, r.stderr
    assert set(r.stdout.split()) == TODAY
    for name in ("app", "twin", "fullrate"):
        r = compose("--profile", name, "config", "--services")
        assert r.returncode == 0 and set(r.stdout.split()) == TODAY | {name}, r.stderr


def test_docker_compose_refuses_the_mainnet_profile_without_the_servers_env_file(docker_compose, tmp_path):
    missing = compose("--profile", "mainnet", "config", "--quiet", env={"APEX_MAINNET_ENV_FILE": str(tmp_path / "absent.env")})
    assert missing.returncode != 0 and "absent.env" in missing.stderr
    f = tmp_path / "mainnet.env"
    f.write_text("HL_MAINNET_ADDRESS=0xYOUR_ACCOUNT_ADDRESS\nHL_MAINNET_AGENT_KEY=0xYOUR_SERVER_API_WALLET_PRIVATE_KEY\n", encoding="utf-8")
    there = compose("--profile", "mainnet", "config", "--services", env={"APEX_MAINNET_ENV_FILE": str(f)})
    assert there.returncode == 0 and set(there.stdout.split()) == TODAY | {"mainnet"}, there.stderr
    assert compose("config", "--quiet", env={"APEX_MAINNET_ENV_FILE": str(tmp_path / "absent.env")}).returncode == 0    # no profile: the file is not needed


def test_docker_compose_refuses_to_start_without_a_host_id(docker_compose):
    r = compose("config", "--quiet", env={"APEX_HOST_ID": ""})
    assert r.returncode != 0 and "APEX_HOST_ID" in r.stderr


# ------------------------------------------------------------------------------------------------ 2026-11-18: lane E2
def test_the_host_id_has_no_shared_default_and_is_given_to_every_service_that_compares_it_with_armed():
    """Until 2026-11-18 every server defaulted to "apex-server", so a second server from the same files took the first one's name."""
    text = COMPOSE.read_text(encoding="utf-8")
    assert ":-apex-server" not in text and "APEX_HOST_ID:-" not in text
    s = services()
    for name in ("tick", "quiet-alert", "mainnet", "app"):
        assert s[name]["environment"]["APEX_HOST_ID"].startswith("${APEX_HOST_ID:?"), name


def test_the_quiet_loop_watcher_runs_without_a_profile_and_without_a_key():
    c = services()["quiet-alert"]
    assert c["command"] == "python -m apex.live.quiet_alert --loop" and not c.get("profiles")
    assert c["restart"] == "unless-stopped" and c["depends_on"]["owner"]["condition"] == "service_completed_successfully"
    assert not any(str(k).startswith("HL_") for k in c["environment"]) and "env_file" not in c
    assert set(SHARED).issubset(c["volumes"])
    assert "../state/mainnet:/app/state/mainnet:ro" in c["volumes"]


def test_every_continuous_service_has_a_healthcheck_and_reports_are_mounted():
    s = services()
    held = {"watch": "fast_watch", "outcome-trades": "hl_outcomes_trades", "outcome-books": "hl_outcomes_record", "quiet-alert": "quiet_alert",
            "twin": "twin_exec", "fullrate": "fullrate"}
    from apex import singleton
    for name, lock in held.items():
        assert s[name]["healthcheck"]["test"] == ["CMD", "python", "-m", "apex.singleton", "held", lock] and lock in singleton.NAMES
    for name in ("recorder", "tick", "app"):
        assert s[name]["healthcheck"]["test"][:3] == ["CMD", "python", "-c"]
    assert "state/fund/hl_tick.json" in s["tick"]["healthcheck"]["test"][-1]
    for name, c in s.items():
        if name not in ("owner", "mainnet"):
            assert c["healthcheck"]["interval"] and c["healthcheck"]["retries"], name
        if name not in ("app", "telegram-killswitch", "fleet-supervisor", "caddy-terminal"):   # Wave 44-B: these write no report, so they mount none
            assert "../reports:/app/reports" in c["volumes"], name
    assert "/app/reports" in s["owner"]["command"]


def test_the_healthcheck_commands_run(tmp_path, monkeypatch):
    """The recorder's and the tick's checks are Python one-liners: run them against a fresh and a stale folder."""
    import os, time
    s = services()
    monkeypatch.chdir(tmp_path)
    rec, tick = s["recorder"]["healthcheck"]["test"][-1], s["tick"]["healthcheck"]["test"][-1]
    run = lambda code: subprocess.run([sys.executable, "-c", code], capture_output=True).returncode
    assert run(rec) == 1 and run(tick) == 1                                         # nothing yet
    day = time.strftime("%Y-%m-%d", time.gmtime())
    f = tmp_path / "data" / "hl" / "tape" / "trades" / day / "05.csv.gz"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"x")
    (tmp_path / "state" / "fund").mkdir(parents=True)
    (tmp_path / "state" / "fund" / "hl_tick.json").write_text(json.dumps({"at": pd.Timestamp.now(tz="UTC").isoformat()}))
    assert run(rec) == 0 and run(tick) == 0
    old = time.time() - 3 * 3600
    os.utime(f, (old, old))
    (tmp_path / "state" / "fund" / "hl_tick.json").write_text(json.dumps({"at": (pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=3)).isoformat()}))
    assert run(rec) == 1 and run(tick) == 1


def test_the_handover_is_a_script_that_refuses_an_armed_pc_and_writes_the_marker_the_pc_reads():
    ps = Path("deploy/pc_handover.ps1").read_text(encoding="utf-8")
    ops = Path("scripts/apex_ops.ps1").read_text(encoding="utf-8")                   # the armed check is shared with install_deps.ps1
    assert 'state\\mainnet\\ARMED' in ops and "held mainnet" in ops and '. (Join-Path $root "scripts\\apex_ops.ps1")' in ps
    assert ps.index("$why = Get-ArmedReason $root $py") < ps.index("Disable-ScheduledTask -TaskName $t")
    for task in ("APEX keepalive", "APEX fund", "APEX recorder"):
        assert f'"{task}"' in ps
    assert 'state\\HANDED_OVER.json' in ps and "Undo" in ps
    for reader in ("scripts/keepalive.ps1", "scripts/install_all_tasks.ps1", "scripts/evidence_backup.py"):
        assert "HANDED_OVER.json" in Path(reader).read_text(encoding="utf-8"), reader
    bat = Path("deploy/pc_handover.bat").read_bytes()
    assert b"\r\n" in bat and b"-Verb RunAs" in bat and b"pc_handover.ps1" in bat


# ------------------------------------------------------------------------------------------------ the start guard: the key
def test_key_check_refuses_everything_but_the_api_wallet_the_app_names(guard):
    key, agent = wallet()
    own_key, account = wallet()
    other_key, _ = wallet()
    cfg = configure(guard, account, agent)
    env = {"HL_MAINNET_ADDRESS": account, "HL_MAINNET_AGENT_KEY": key}
    assert guard.key_problem(env, cfg) is None
    assert "env file does not hold" in guard.key_problem({}, cfg)
    assert "env file does not hold" in guard.key_problem({"HL_MAINNET_ADDRESS": "0xYOUR_ACCOUNT_ADDRESS", "HL_MAINNET_AGENT_KEY": "0xYOUR_SERVER_API_WALLET_PRIVATE_KEY"}, cfg)
    assert "not entered in the server's app" in guard.key_problem(env, guard.mn.DEFAULTS)
    assert "is not the account" in guard.key_problem({**env, "HL_MAINNET_ADDRESS": agent}, cfg)
    assert "not a private key" in guard.key_problem({**env, "HL_MAINNET_AGENT_KEY": "0x1234"}, cfg)
    assert "ACCOUNT'S OWN key" in guard.key_problem({**env, "HL_MAINNET_AGENT_KEY": own_key}, cfg)
    assert "belongs to" in guard.key_problem({**env, "HL_MAINNET_AGENT_KEY": other_key}, cfg)
    for bad in ({**env, "HL_MAINNET_AGENT_KEY": own_key}, {**env, "HL_MAINNET_AGENT_KEY": other_key}, {**env, "HL_MAINNET_AGENT_KEY": "0x1234"}):
        said = guard.key_problem(bad, cfg)
        assert bad["HL_MAINNET_AGENT_KEY"] not in said and bad["HL_MAINNET_AGENT_KEY"][2:] not in said     # a reason never carries the key


# ------------------------------------------------------------------------------------------------ the start guard: which machine armed
def test_an_armed_file_is_accepted_only_when_it_was_made_on_this_server(guard):
    assert "not armed" in guard.arm_problem(None, {}, "tokyo", NOW)[0]
    fresh = {"at": (NOW - pd.Timedelta(seconds=20)).isoformat()}
    why, pin = guard.arm_problem(fresh, {}, "tokyo", NOW)
    assert why is None and pin == {"at": fresh["at"], "host": "tokyo", "seen": NOW.isoformat(timespec="seconds")}
    # A matching pin proves origin. The launcher separately checks the signed time and current boot.
    assert guard.arm_problem(fresh, pin, "tokyo", NOW + pd.Timedelta(days=7)) == (None, None)
    # an ARMED that came with the PC's state: made yesterday, no pin here
    copied = {"at": (NOW - pd.Timedelta(hours=20)).isoformat()}
    why, pin2 = guard.arm_problem(copied, {}, "tokyo", NOW)
    assert "was not made on this server" in why and pin2 is None
    # a pin for an earlier arming does not carry over to a different ARMED record
    why, pin3 = guard.arm_problem(copied, pin, "tokyo", NOW)
    assert "was not made on this server" in why and pin3 is None
    # this server's state restored on a machine with another name: refused until the owner says it replaces the first
    why, pin4 = guard.arm_problem(fresh, pin, "osaka", NOW + pd.Timedelta(days=7))
    assert "accepted on host 'tokyo'" in why and "APEX_HOST_ID=tokyo" in why and pin4 is None
    # an ARMED that names the machine it was made on (mainnet.arm since 2026-11-17): another machine's is refused however fresh, its own is pinned
    why, pin5 = guard.arm_problem({**fresh, "host": "owners-pc"}, {}, "tokyo", NOW)
    assert "made on 'owners-pc'" in why and pin5 is None
    assert guard.arm_problem({**fresh, "host": "owners-pc"}, pin, "tokyo", NOW)[0] == why          # a pin does not outrank what the record itself says
    why, pin6 = guard.arm_problem({**fresh, "host": "tokyo"}, {}, "tokyo", NOW)
    assert why is None and pin6["host"] == "tokyo"


@pytest.mark.parametrize("at", ["", "not a time", None, (NOW + pd.Timedelta(minutes=5)).isoformat(), (NOW - pd.Timedelta(seconds=601)).isoformat()])
def test_an_unreadable_future_or_stale_arming_time_is_never_pinned(guard, at):
    why, pin = guard.arm_problem({"at": at}, {}, "tokyo", NOW)
    assert why and pin is None


def test_an_arming_time_without_a_zone_is_read_as_utc(guard):
    why, pin = guard.arm_problem({"at": "2026-11-17T11:59:30"}, {}, "tokyo", NOW)
    assert why is None and pin["host"] == "tokyo"


def test_rearming_after_a_disarm_is_pinned_again(guard):
    key, agent = wallet()
    _, account = wallet()
    configure(guard, account, agent)
    env = {"HL_MAINNET_ADDRESS": account, "HL_MAINNET_AGENT_KEY": key}
    write_armed(guard, NOW - pd.Timedelta(seconds=5))
    assert guard.step(env, "tokyo", NOW) == (None, False)
    first = json.loads(guard.PIN.read_text())
    assert guard.mn.disarm("owner (app)")
    assert "not armed" in guard.step(env, "tokyo", NOW + pd.Timedelta(hours=1))[0]
    second_at = NOW + pd.Timedelta(hours=2)
    write_armed(guard, second_at)
    assert guard.step(env, "tokyo", second_at + pd.Timedelta(seconds=10)) == (None, False)
    assert json.loads(guard.PIN.read_text())["at"] == second_at.isoformat() != first["at"]


def test_step_records_the_key_check_without_the_key_and_withdraws_it_when_the_check_fails(guard):
    key, agent = wallet()
    wrong, _ = wallet()
    _, account = wallet()
    configure(guard, account, agent)
    env = {"HL_MAINNET_ADDRESS": account, "HL_MAINNET_AGENT_KEY": key}
    assert "not armed" in guard.step(env, "tokyo", NOW)[0]                          # the key is right, nothing is armed
    mark = json.loads(guard.KEY_OK.read_text())
    assert mark["ok"] is True and mark["host"] == "tokyo" and mark["agent_address"] == agent.lower()
    before = guard.KEY_OK.read_text()
    assert "not armed" in guard.step(env, "tokyo", NOW + pd.Timedelta(minutes=5))[0] and guard.KEY_OK.read_text() == before
    write_armed(guard, NOW)
    assert "belongs to" in guard.step({**env, "HL_MAINNET_AGENT_KEY": wrong}, "tokyo", NOW)[0]
    assert not guard.KEY_OK.exists() and not guard.PIN.exists()                     # a wrong key: no mark, and the fresh ARMED is not pinned
    for p in guard.mn.STATE.rglob("*"):
        if p.is_file():
            assert key[2:] not in p.read_text() and wrong[2:] not in p.read_text()


def test_restart_of_an_armed_server_starts_at_once_and_a_copied_armed_never_does(guard):
    key, agent = wallet()
    _, account = wallet()
    configure(guard, account, agent)
    env = {"HL_MAINNET_ADDRESS": account, "HL_MAINNET_AGENT_KEY": key}
    write_armed(guard, NOW - pd.Timedelta(seconds=30))
    assert guard.step(env, "tokyo", NOW) == (None, False)
    pinned = guard.PIN.read_text()
    assert guard.step(env, "tokyo", NOW + pd.Timedelta(minutes=30)) == (None, False)
    why, close_only = guard.step(env, "tokyo", NOW + pd.Timedelta(days=30))
    assert close_only and "re-confirm" in why
    assert guard.PIN.read_text() == pinned
    guard.PIN.unlink()                                                              # the same file arriving on a server that never saw it made
    assert "was not made on this server" in guard.step(env, "tokyo", NOW + pd.Timedelta(days=1))[0]
    assert not guard.PIN.exists()


def test_main_waits_quietly_then_becomes_the_loop_and_never_prints_the_key(guard, monkeypatch, capsys):
    key, agent = wallet()
    _, account = wallet()
    configure(guard, account, agent)
    monkeypatch.setenv("HL_MAINNET_ADDRESS", account)
    monkeypatch.setenv("HL_MAINNET_AGENT_KEY", key)
    monkeypatch.setenv("APEX_HOST_ID", "tokyo")
    sleeps, started = [], []

    def sleep(s):                                                                   # the owner arms in the app during the third wait
        sleeps.append(s)
        if len(sleeps) == 3:
            write_armed(guard, pd.Timestamp.now(tz="UTC"))
    monkeypatch.setattr(guard.time, "sleep", sleep)
    monkeypatch.setattr(guard.os, "execv", lambda exe, argv: started.append((exe, argv)))
    assert guard.main([]) == 0
    assert started == [(sys.executable, [sys.executable, "-m", "apex.live.mainnet", "--loop"])]
    assert sleeps == [guard.POLL_S] * 3
    out = capsys.readouterr().out
    assert out.count("waiting") == 1 and "not armed" in out and "armed on tokyo" in out   # one line for three waits
    assert key not in out and key[2:] not in out
    assert json.loads(guard.PIN.read_text())["host"] == "tokyo"


def test_main_never_starts_the_loop_on_an_armed_file_from_another_machine(guard, monkeypatch, capsys):
    key, agent = wallet()
    _, account = wallet()
    configure(guard, account, agent)
    monkeypatch.setenv("HL_MAINNET_ADDRESS", account)
    monkeypatch.setenv("HL_MAINNET_AGENT_KEY", key)
    monkeypatch.delenv("APEX_HOST_ID", raising=False)
    write_armed(guard, pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=3))
    started = []

    class Stop(Exception):
        pass

    def sleep(s, n=[0]):
        n[0] += 1
        if n[0] >= 5:
            raise Stop
    monkeypatch.setattr(guard.time, "sleep", sleep)
    monkeypatch.setattr(guard.os, "execv", lambda exe, argv: started.append(argv))
    with pytest.raises(Stop):
        guard.main([])
    assert started == [] and not guard.PIN.exists()
    assert "was not made on this server" in capsys.readouterr().out


def test_the_key_check_shows_nothing_of_an_address_line_that_is_not_an_address(guard):
    """Security review, 2026-11-18: with the two lines of the env file swapped, HL_MAINNET_ADDRESS holds the private key, and the
    message that it "is not the account entered" printed its first six and last four characters to the container's log."""
    key, agent = wallet()
    _, account = wallet()
    cfg = configure(guard, account, agent)
    why = guard.key_problem({"HL_MAINNET_ADDRESS": key, "HL_MAINNET_AGENT_KEY": account}, cfg)      # swapped
    bare = key[2:] if key.startswith("0x") else key
    assert "not an address" in why and "swapped" in why
    assert not any(bare[i:i + 4].lower() in why.lower() for i in range(0, len(bare) - 3))         # no four characters of the key, anywhere in it
    for junk in ("0x123", account + "00", account[2:], "not-an-address", account.replace("0x", "0X")):
        assert "not an address" in guard.key_problem({"HL_MAINNET_ADDRESS": junk, "HL_MAINNET_AGENT_KEY": key}, cfg)
    assert guard.key_problem({"HL_MAINNET_ADDRESS": account, "HL_MAINNET_AGENT_KEY": key}, cfg) is None   # the right way round, as before

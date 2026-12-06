"""Wave 67: VPS bootstrap per-stage Unix user isolation, clock-gate tolerances & honest host preflight (Pure Lane A).

Covers audit findings:
- R-013 (CEIL-3 / SIGN-2 / FLEET-8): dedicated nologin Unix users per stage (apex-mev, apex-mainnet, apex-carry,
  apex-cex, apex-deribit, apex-defi, apex-mt5, apex-pred, apex-telegram) owning their respective chmod 600
  /etc/apex/*.env files under root-owned chmod 711 /etc/apex, and fail-closed refusal of docker-group membership
  for `apex` or any `apex-*` stage user.
- FLEET over-caution: configurable per-bot tolerance in /usr/local/sbin/apex-clock-gate (5 ms default for
  latency-critical MEV bots, 50 ms for non-latency keepers like oracle_rebase / depeg), never gating the Telegram
  kill switch or HALT / FLATTEN.
- R-034 (ALARM-14): deploy/preflight_stage1_7_vps.mjs distinguishes `template_*` checks from live `host_secret_isolation`
  (/etc/apex 0711/0750, 0600 per-stage distinct owners, no symlinks, no docker group, no *_ARMED=1, zero secret leaks)
  with deterministic `--json` and `content_sha256` seal.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_wave60_a3_stage1_7_vps_kit import _bash, _clean_env

ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = ROOT / "deploy" / "stage1_7_vps_bootstrap.sh"
PREFLIGHT = ROOT / "deploy" / "preflight_stage1_7_vps.mjs"

EXPECTED_STAGE_USERS = {
    "mev-fleet.env": "apex-mev",
    "mainnet.env": "apex-mainnet",
    "carry.env": "apex-carry",
    "cex.env": "apex-cex",
    "mt5.env": "apex-mt5",
    "deribit.env": "apex-deribit",
    "prediction.env": "apex-pred",
    "defi.env": "apex-defi",
    "telegram.env": "apex-telegram",
}

ROLE_FILES = {
    "tokyo": (
        "mev-fleet.env",
        "mainnet.env",
        "carry.env",
        "cex.env",
        "deribit.env",
        "defi.env",
        "telegram.env",
    ),
    "eu": (
        "mev-fleet.env",
        "cex.env",
        "mt5.env",
        "prediction.env",
        "telegram.env",
    ),
}


def _posix(p: Path) -> str:
    s = p.as_posix()
    return f"/{s[0].lower()}{s[2:]}" if os.name == "nt" and re.match(r"^[A-Za-z]:/", s) else s


def _gate_script() -> str:
    text = BOOTSTRAP.read_text(encoding="utf-8")
    m = re.search(r"^CLOCK_GATE_SCRIPT='(.*?)'\n\nclock_gate\(\)", text, re.S | re.M)
    assert m, "CLOCK_GATE_SCRIPT block not found"
    return m.group(1)


def _fake_chronyc(bin_dir: Path, offset: str, leap: str = "Normal") -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    f = bin_dir / "chronyc"
    f.write_bytes(
        (
            "#!/usr/bin/env bash\n"
            'case "$*" in\n'
            "  *waitsync*) exit 0 ;;\n"
            '  *tracking*) printf "Reference ID    : 00000000 ()\\n'
            f"System time     : {offset} seconds fast of NTP time\\n"
            f'Leap status     : {leap}\\n" ;;\n'
            "esac\n"
        ).encode("utf-8")
    )
    f.chmod(0o755)


def _run_preflight(*args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    return subprocess.run(
        [node, str(PREFLIGHT), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        env=env if env is not None else _clean_env(),
    )


def _build_etc_fixture(
    etc_dir: Path,
    role: str,
    *,
    dir_mode: str = "0711",
    dir_owner: str = "root",
    file_contents: dict[str, str] | None = None,
    file_overrides: dict[str, dict] | None = None,
    docker_members: list[str] | None = None,
    omit_files: set[str] | None = None,
) -> Path:
    etc_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        etc_dir.chmod(int(dir_mode, 8))
    passwd_lines = [
        "root:x:0:0:root:/root:/bin/bash",
        "apex:x:1000:1000:apex:/home/apex:/bin/bash",
    ]
    files_meta: dict[str, dict] = {}
    for idx, fname in enumerate(sorted(EXPECTED_STAGE_USERS), start=990):
        u = EXPECTED_STAGE_USERS[fname]
        passwd_lines.append(f"{u}:x:{idx}:{idx}:{u}:/nonexistent:/usr/sbin/nologin")
    for idx, fname in enumerate(ROLE_FILES[role], start=990):
        if omit_files and fname in omit_files:
            continue
        u = EXPECTED_STAGE_USERS[fname]
        body = (file_contents or {}).get(fname, f"# {fname} stub\n")
        fp = etc_dir / fname
        fp.write_bytes(body.encode("utf-8"))
        meta = {"mode": "0600", "owner": u, "uid": idx, "shell": "/usr/sbin/nologin"}
        if file_overrides and fname in file_overrides:
            meta.update(file_overrides[fname])
        if os.name != "nt":
            fp.chmod(int(str(meta["mode"]), 8))
        files_meta[fname] = meta
    group_members = ",".join(docker_members or [])
    meta_doc = {
        "dirMode": dir_mode,
        "dirOwner": dir_owner,
        "passwdText": "\n".join(passwd_lines) + "\n",
        "groupText": f"root:x:0:\ndocker:x:988:{group_members}\n",
        "dockerGroupMembers": list(docker_members or []),
        "files": files_meta,
    }
    (etc_dir / ".apex-test-stat.json").write_bytes(json.dumps(meta_doc, indent=2).encode("utf-8"))
    return etc_dir


# -------------------------------------------------------------------------------------- 1. R-013 / CEIL-3 bootstrap
def test_lf_line_endings_on_all_vps_isolation_files():
    for path in (BOOTSTRAP, PREFLIGHT, Path(__file__)):
        raw = path.read_bytes()
        assert b"\r\n" not in raw, f"{path} contains CRLF line endings"


@pytest.mark.parametrize("role", ["tokyo", "eu"])
def test_bootstrap_dry_run_creates_per_stage_nologin_users_and_0711_etc_apex(role: str):
    bash = _bash()
    if not bash:
        pytest.skip("bash not available")
    r = subprocess.run(
        [bash, "deploy/stage1_7_vps_bootstrap.sh", "--role", role, "--dry-run"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        env=_clean_env(),
    )
    assert r.returncode == 0, r.stderr
    out = r.stdout

    expected_files = ROLE_FILES[role]
    expected_users = {EXPECTED_STAGE_USERS[f] for f in expected_files}
    other_users = set(EXPECTED_STAGE_USERS.values()) - expected_users

    # 1. Dedicated nologin service users match the role's exact stage set
    created_users = set(
        re.findall(
            r"DRY-RUN: useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin (apex-[a-z0-9-]+)",
            out,
        )
    )
    assert created_users == expected_users
    assert not (created_users & other_users)

    # 2. /etc/apex is root:root mode 711 (traverse-only, non-listable by stage users)
    assert "DRY-RUN: install -d -m 711 -o root -g root /etc/apex" in out
    assert "DRY-RUN: chmod 711 /etc/apex" in out
    assert "chmod 700 /etc/apex" not in out

    # 3. Every /etc/apex/*.env stub is mode 600 owned by its dedicated stage user (never root or shared apex)
    installed = re.findall(
        r"DRY-RUN: install -m 600 -o (apex-[a-z0-9-]+) -g (apex-[a-z0-9-]+) /dev/null /etc/apex/([a-z0-9-]+\.env)",
        out,
    )
    assert len(installed) == len(expected_files)
    for owner, group, fname in installed:
        assert owner == group == EXPECTED_STAGE_USERS[fname]

    # 4. Docker group is verified absent for apex and every stage user, never granted
    checked_no_docker = set(re.findall(r"DRY-RUN: verify user '([^']+)' is NOT in the 'docker' group", out))
    assert expected_users <= checked_no_docker
    assert "add it to the docker group" not in BOOTSTRAP.read_text(encoding="utf-8")


def test_bootstrap_never_adds_any_user_to_docker_group_and_refuses_docker_membership(tmp_path: Path):
    bash = _bash()
    if not bash:
        pytest.skip("bash not available")
    text = BOOTSTRAP.read_text(encoding="utf-8")
    non_comments = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert not re.search(r"\b(?:usermod\s+[^\n]*\bdocker\b|gpasswd\s+-a\s+[^\n]*\bdocker\b|adduser\s+[^\n]*\bdocker\b)", non_comments)

    # Extract user_in_docker_group + refuse_docker_group_member and prove a real run fails closed when apex/apex-mev is in docker
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_id = bin_dir / "id"
    fake_id.write_bytes(
        b"#!/usr/bin/env bash\n"
        b'if [ "$1" = "-u" ]; then echo 1001; exit 0; fi\n'
        b'if [ "$1" = "-nG" ]; then echo "apex-mev docker"; exit 0; fi\n'
        b"exit 0\n"
    )
    fake_id.chmod(0o755)
    harness = tmp_path / "check_docker.sh"
    m = re.search(r"(die\(\) \{.*?\n\})\n.*?(user_in_docker_group\(\) \{.*?\n\}\n\nrefuse_docker_group_member\(\) \{.*?\n\})", text, re.S)
    assert m, "docker guard functions not found"
    harness.write_bytes(
        (
            "#!/usr/bin/env bash\nset -euo pipefail\nDRY_RUN=0\n"
            + m.group(1)
            + "\n"
            + m.group(2)
            + '\nrefuse_docker_group_member "apex-mev"\n'
        ).encode("utf-8")
    )
    cp = subprocess.run(
        [bash, "-c", f'export PATH="{_posix(bin_dir)}:$PATH"; bash "{_posix(harness)}"'],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert cp.returncode == 1
    assert "docker" in cp.stderr and "R-013/CEIL-3" in cp.stderr


def test_bootstrap_create_apex_etc_preserves_existing_secrets_and_refuses_symlinks(tmp_path: Path):
    bash = _bash()
    if not bash:
        pytest.skip("bash not available")
    text = BOOTSTRAP.read_text(encoding="utf-8")
    funcs = []
    for pat in (
        r"die\(\) \{[^\n]*\}",
        r"note\(\) \{[^\n]*\}",
        r"run\(\) \{.*?\n\}",
        r"stage_service_user\(\) \{.*?\n\}",
        r"stage_env_stub\(\) \{.*?\n\}",
        r"create_apex_etc\(\) \{.*?\n\}",
    ):
        m = re.search(pat, text, re.S)
        assert m, pat
        funcs.append(m.group(0))

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "ops.log"
    # Mock chown/install so non-root Windows/Linux test runners record ownership assertions without CAP_CHOWN
    (bin_dir / "chown").write_bytes(
        f'#!/usr/bin/env bash\necho "chown $*" >> "{_posix(log_file)}"\n'.encode("utf-8")
    )
    (bin_dir / "chown").chmod(0o755)
    (bin_dir / "install").write_bytes(
        (
            "#!/usr/bin/env bash\n"
            f'echo "install $*" >> "{_posix(log_file)}"\n'
            'if [ "$1" = "-d" ]; then mkdir -p "${@: -1}"; else : > "${@: -1}"; fi\n'
        ).encode("utf-8")
    )
    (bin_dir / "install").chmod(0o755)

    etc_dir = tmp_path / "etc_apex"
    etc_dir.mkdir()
    sentinel = "# existing secret sentinel — must never be overwritten\nKEEPER_SENTINEL=keep_me\n"
    (etc_dir / "mev-fleet.env").write_bytes(sentinel.encode("utf-8"))

    driver = tmp_path / "run_etc.sh"
    driver.write_bytes(
        (
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            f'APEX_ETC="{_posix(etc_dir)}"\n'
            'ROLE="eu"\nDRY_RUN=0\n'
            'STAGE_ENV_FILES_TOKYO=()\n'
            'STAGE_ENV_FILES_EU=("$APEX_ETC/mev-fleet.env" "$APEX_ETC/cex.env" "$APEX_ETC/mt5.env" "$APEX_ETC/prediction.env" "$APEX_ETC/telegram.env")\n'
            + "\n\n".join(funcs)
            + "\ncreate_apex_etc\n"
        ).encode("utf-8")
    )
    cp = subprocess.run(
        [bash, "-c", f'export PATH="{_posix(bin_dir)}:$PATH"; bash "{_posix(driver)}"'],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert cp.returncode == 0, cp.stderr
    assert (etc_dir / "mev-fleet.env").read_text(encoding="utf-8") == sentinel
    assert "Owned by apex-pred:apex-pred, mode 600" in (etc_dir / "prediction.env").read_text(encoding="utf-8")
    ops = log_file.read_text(encoding="utf-8")
    assert f"chown apex-mev:apex-mev {_posix(etc_dir)}/mev-fleet.env" in ops
    assert f"install -m 600 -o apex-pred -g apex-pred /dev/null {_posix(etc_dir)}/prediction.env" in ops

    # Symlink refusal (only on platforms/accounts allowing symlink creation)
    target = tmp_path / "outside.txt"
    target.write_bytes(b"outside\n")
    cex_env = etc_dir / "cex.env"
    cex_env.unlink()
    try:
        cex_env.symlink_to(target)
    except OSError:
        return  # Windows without Developer Mode symlink privilege
    cp_sym = subprocess.run(
        [bash, "-c", f'export PATH="{_posix(bin_dir)}:$PATH"; bash "{_posix(driver)}"'],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert cp_sym.returncode == 1
    assert "symlink" in cp_sym.stderr


# -------------------------------------------------------------------------------------- 2. FLEET per-bot clock gate
@pytest.mark.parametrize(
    ("args", "offset", "expected_rc", "expected_state", "expected_gate_s"),
    [
        (["--bot", "mev_bot"], "0.003000000", 0, "ok", "0.005"),
        (["--bot", "mev_bot"], "0.008000000", 1, "blocked", "0.005"),
        (["--bot=sol_jito_bot"], "0.006000000", 1, "blocked", "0.005"),
        (["--bot", "oracle_rebase_bot"], "0.012000000", 0, "alarm", "0.050"),
        (["--bot", "oracle_rebase"], "0.045000000", 0, "alarm", "0.050"),
        (["--bot", "stablecoin_depeg_bot"], "0.015000000", 0, "alarm", "0.050"),
        (["--bot", "depeg"], "0.055000000", 1, "blocked", "0.050"),
        (["--tolerance-ms", "5"], "0.004000000", 0, "ok", "0.005"),
        (["--tolerance-ms", "5"], "0.006000000", 1, "blocked", "0.005"),
        (["--max-offset-ms=50"], "0.020000000", 0, "alarm", "0.050"),
        (["--max-offset-s", "0.025"], "0.020000000", 0, "alarm", "0.025"),
        (["--max-offset-s", "0.025"], "0.030000000", 1, "blocked", "0.025"),
        (["5ms"], "0.007000000", 1, "blocked", "0.005"),
        (["50ms"], "0.020000000", 0, "alarm", "0.050"),
        (["0.015"], "0.010000000", 0, "alarm", "0.015"),
    ],
)
def test_clock_gate_per_bot_and_cli_tolerance(
    tmp_path: Path,
    args: list[str],
    offset: str,
    expected_rc: int,
    expected_state: str,
    expected_gate_s: str,
):
    bash = _bash()
    if not bash:
        pytest.skip("bash not available")
    bin_dir = tmp_path / "bin"
    _fake_chronyc(bin_dir, offset)
    gate = tmp_path / "apex-clock-gate"
    gate.write_bytes((_gate_script() + "\n").encode("utf-8"))
    status = tmp_path / "clock_drift.json"
    env = {k: v for k, v in os.environ.items() if not k.startswith("APEX_")}
    env["APEX_CLOCK_DRIFT_STATUS"] = status.as_posix()
    quoted = " ".join(f'"{a}"' for a in args)
    cp = subprocess.run(
        [bash, "-c", f'export PATH="{_posix(bin_dir)}:$PATH"; bash "{_posix(gate)}" {quoted}'],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    assert cp.returncode == expected_rc, cp.stderr
    rec = json.loads(status.read_text(encoding="utf-8"))
    assert rec["state"] == expected_state
    assert rec["gate_s"] == expected_gate_s


@pytest.mark.parametrize("bad_arg", ["0ms", "-5ms", "--tolerance-ms=0", "--max-offset-s=abc", "--unknown-flag"])
def test_clock_gate_rejects_invalid_tolerance_args(tmp_path: Path, bad_arg: str):
    bash = _bash()
    if not bash:
        pytest.skip("bash not available")
    gate = tmp_path / "apex-clock-gate"
    gate.write_bytes((_gate_script() + "\n").encode("utf-8"))
    cp = subprocess.run([bash, str(gate), bad_arg], capture_output=True, text=True, timeout=60)
    assert cp.returncode == 2


def test_clock_gate_never_gates_telegram_killswitch_or_halt_flatten():
    text = BOOTSTRAP.read_text(encoding="utf-8")
    assert "apex-telegram-killswitch.service.d" not in text
    assert "NEVER used for the Telegram kill switch or any HALT / FLATTEN path" in text
    assert "NEVER gating the Telegram kill switch or any HALT / FLATTEN path" in text


# -------------------------------------------------------------------------------------- 3. R-034 / ALARM-14 preflight
def test_preflight_labels_template_checks_distinct_from_host_secret_isolation():
    r = _run_preflight("--host", "all", "--json")
    assert r.returncode in (0, 1), r.stderr
    report = json.loads(r.stdout)
    ids = [c["id"] for c in report["checks"]]
    assert "env_template" not in ids
    assert "template_env" in ids and "template_region_rules" in ids and "host_secret_isolation" in ids
    for c in report["checks"]:
        if c["id"] == "template_env":
            assert "template only, not live /etc/apex" in c["detail"]
    if os.name == "nt":
        for c in report["checks"]:
            if c["id"] == "host_secret_isolation":
                assert c["status"] == "SKIP"


@pytest.mark.parametrize("role", ["tokyo", "eu"])
def test_preflight_host_secret_isolation_passes_valid_per_stage_layout(tmp_path: Path, role: str):
    fake_secret = "0x" + ("cd" * 32)  # built dynamically; lives inside /etc/apex/*.env where secrets belong, never printed
    etc_dir = _build_etc_fixture(
        tmp_path / f"etc_{role}",
        role,
        dir_mode="0711",
        file_contents={"mev-fleet.env": f"# Stage 1 secrets\nKEEPER_PRIVATE_KEY={fake_secret}\nAPEX_MEV_LIVE_ARMED=0\n"},
    )
    r = _run_preflight("--host", role, "--etc-dir", str(etc_dir), "--json")
    assert r.returncode in (0, 1), r.stderr
    report = json.loads(r.stdout)
    [iso] = [c for c in report["checks"] if c["id"] == "host_secret_isolation" and c["host"] == role]
    assert iso["status"] == "PASS", iso
    assert f"{len(ROLE_FILES[role])} distinct stage users" in iso["detail"]
    assert fake_secret not in r.stdout

    # Deterministic --json + exact content_sha256 seal
    r2 = _run_preflight("--host", role, "--etc-dir", str(etc_dir), "--json")
    if os.name == "nt":
        assert r.stdout == r2.stdout
    body = {k: v for k, v in report.items() if k != "content_sha256"}
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert hashlib.sha256(canon.encode("utf-8")).hexdigest() == report["content_sha256"]


def test_preflight_host_secret_isolation_catches_permissions_owners_docker_armed_and_symlinks(tmp_path: Path):
    fake_secret = "0x" + ("ef" * 32)

    # Case A: loose file mode (0644), shared `apex` owner, docker-group membership, and *_ARMED=1 inside /etc/apex/*.env
    etc_bad = _build_etc_fixture(
        tmp_path / "etc_bad",
        "tokyo",
        dir_mode="0755",
        file_contents={"mev-fleet.env": f"KEEPER_PRIVATE_KEY={fake_secret}\nAPEX_MEV_LIVE_ARMED=1\n"},
        file_overrides={
            "mev-fleet.env": {"mode": "0644", "owner": "apex", "uid": 1000},
            "mainnet.env": {"mode": "0600", "owner": "apex-mev", "uid": 990},
        },
        docker_members=["apex-mev"],
        omit_files={"telegram.env"},
    )
    r = _run_preflight("--host", "tokyo", "--etc-dir", str(etc_bad), "--json")
    assert r.returncode == 1
    report = json.loads(r.stdout)
    assert report["summary"]["verdict"] == "BLOCKED"
    [iso] = [c for c in report["checks"] if c["id"] == "host_secret_isolation"]
    assert iso["status"] == "FAIL"
    joined = "\n".join(iso["findings"])
    assert "/etc/apex: mode 0755 must be 0711 or 0750" in joined
    assert "user apex-mev: member of docker group" in joined
    assert "mev-fleet.env: mode 0644 is not 0600" in joined
    assert "mev-fleet.env: owner apex != expected dedicated stage user apex-mev" in joined
    assert "mev-fleet.env:L2 APEX_MEV_LIVE_ARMED: arming key is not 0" in joined
    assert "telegram.env: missing" in joined
    assert fake_secret not in r.stdout

    # Case B: two stages sharing the same UID fails even if modes are 0600
    etc_shared_uid = _build_etc_fixture(
        tmp_path / "etc_shared",
        "eu",
        dir_mode="0750",
        file_overrides={
            "cex.env": {"mode": "0600", "owner": "apex-cex", "uid": 990},
            "mev-fleet.env": {"mode": "0600", "owner": "apex-mev", "uid": 990},
        },
    )
    r_shared = _run_preflight("--host", "eu", "--etc-dir", str(etc_shared_uid), "--json")
    assert r_shared.returncode == 1
    [iso_shared] = [c for c in json.loads(r_shared.stdout)["checks"] if c["id"] == "host_secret_isolation"]
    assert iso_shared["status"] == "FAIL"
    assert any("shares owner" in f for f in iso_shared["findings"])

    # Case C: missing --etc-dir or --check-host without /etc/apex fails closed
    r_missing = _run_preflight("--host", "tokyo", "--etc-dir", str(tmp_path / "does_not_exist"), "--json")
    assert r_missing.returncode == 1
    [iso_missing] = [c for c in json.loads(r_missing.stdout)["checks"] if c["id"] == "host_secret_isolation"]
    assert iso_missing["status"] == "FAIL" and "/etc/apex: missing" in iso_missing["findings"]

    # Case D: symlinked stage env file is refused when OS allows creating a symlink
    etc_sym = _build_etc_fixture(tmp_path / "etc_sym", "eu", dir_mode="0711")
    outside = tmp_path / "outside.env"
    outside.write_bytes(b"# outside\n")
    mt5 = etc_sym / "mt5.env"
    mt5.unlink()
    try:
        mt5.symlink_to(outside)
    except OSError:
        return
    r_sym = _run_preflight("--host", "eu", "--etc-dir", str(etc_sym), "--json")
    assert r_sym.returncode == 1
    [iso_sym] = [c for c in json.loads(r_sym.stdout)["checks"] if c["id"] == "host_secret_isolation"]
    assert iso_sym["status"] == "FAIL"
    assert "mt5.env: symlink refused" in iso_sym["findings"]


def test_preflight_linux_platform_checks_etc_apex_by_default_without_fixture_file(tmp_path: Path):
    """On Linux (even without --check-host or .apex-test-stat.json), missing /etc/apex fails closed instead of SKIP."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    mod = PREFLIGHT.resolve().as_uri()
    missing_dir = (tmp_path / "missing_etc_apex").as_posix()
    script = tmp_path / "probe_linux_iso.mjs"
    script.write_bytes(
        (
            f"const m = await import({json.dumps(mod)});\n"
            f"const failMissing = m.checkHostSecretIsolation('tokyo', {{ platform: 'linux', etcDir: {json.dumps(missing_dir)} }});\n"
            "const skipOffLinux = m.checkHostSecretIsolation('tokyo', { platform: 'win32', etcDir: null, checkHost: false });\n"
            "const failForcedCheckHost = m.checkHostSecretIsolation('tokyo', { platform: 'win32', etcDir: null, checkHost: true });\n"
            "console.log(JSON.stringify({ failMissing, skipOffLinux, failForcedCheckHost }));\n"
        ).encode("utf-8")
    )
    cp = subprocess.run([node, str(script)], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert cp.returncode == 0, cp.stderr
    res = json.loads(cp.stdout.strip())
    assert res["failMissing"]["status"] == "FAIL"
    assert res["skipOffLinux"]["status"] == "SKIP"
    assert res["failForcedCheckHost"]["status"] == "FAIL"


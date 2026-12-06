"""Wave 60 PR-A3: Stage 1-7 multi-region VPS bootstrap, preflight CLI and zero-secret env templates (Pure Lane A).

Covers deploy/stage1_7_vps_bootstrap.sh (bash syntax, fail-closed structure, dry-run that changes nothing, refusal of an
armed shell), deploy/preflight_stage1_7_vps.mjs (node --check, offline deterministic --json for tokyo / eu / all, fault
injection) and deploy/env_templates/stage1_7_{tokyo,eu}.env.example (every arming key 0, PAPER_SHADOW, zero secrets under
apex.security_audit's own patterns, per-stage /etc/apex isolation, region split).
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

from apex import security_audit

ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = ROOT / "deploy" / "stage1_7_vps_bootstrap.sh"
PREFLIGHT = ROOT / "deploy" / "preflight_stage1_7_vps.mjs"
TEMPLATES = {
    "tokyo": ROOT / "deploy" / "env_templates" / "stage1_7_tokyo.env.example",
    "eu": ROOT / "deploy" / "env_templates" / "stage1_7_eu.env.example",
}
ALL_STAGE_ENV_FILES = (
    "/etc/apex/mev-fleet.env",
    "/etc/apex/mainnet.env",
    "/etc/apex/carry.env",
    "/etc/apex/cex.env",
    "/etc/apex/mt5.env",
    "/etc/apex/deribit.env",
    "/etc/apex/prediction.env",
    "/etc/apex/defi.env",
    "/etc/apex/telegram.env",
)
EXPECTED_ENV_FILES = {
    "tokyo": {"/etc/apex/mev-fleet.env", "/etc/apex/mainnet.env", "/etc/apex/carry.env", "/etc/apex/cex.env",
              "/etc/apex/deribit.env", "/etc/apex/defi.env", "/etc/apex/telegram.env"},
    "eu": {"/etc/apex/mev-fleet.env", "/etc/apex/cex.env", "/etc/apex/mt5.env", "/etc/apex/prediction.env",
           "/etc/apex/telegram.env"},
}
ARM_KEY_RE = re.compile(r"(?:_ARMED|_OPT_IN|_ALLOW_LIVE)$")
# checks whose result depends on the machine running the suite, not on this kit
ENVIRONMENT_DEPENDENT_CHECKS = {"node_version", "clock_sync", "rust_napi", "host_secret_isolation"}


def _clean_env() -> dict:
    """The caller's environment with every arming / region variable removed, so the suite is hermetic."""
    env = {k: v for k, v in os.environ.items()
           if not k.endswith("_ARMED") and k not in {"APEX_VPS_ROLE", "APEX_FLEET_ONLY", "APEX_FLEET_PROFILE"}}
    return env


def _bash() -> str | None:
    """A POSIX bash that understands repository-relative paths (Git Bash on Windows, never the WSL launcher stub)."""
    candidates = []
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramW6432", "")):
            if base:
                candidates.append(Path(base) / "Git" / "bin" / "bash.exe")
    found = shutil.which("bash")
    if found:
        candidates.append(Path(found))
    for c in candidates:
        if c.is_file() and "system32" not in str(c).lower():
            return str(c)
    return None


def _parse_env(path: Path) -> list[tuple[int, str, str]]:
    out = []
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", s)
        assert m, f"{path.name}:{i} is not KEY=VALUE"
        out.append((i, m.group(1), m.group(2).strip()))
    return out


def _run_preflight(*args: str, root: Path | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    cmd = [node, str(PREFLIGHT), *args]
    if root is not None:
        cmd += ["--root", str(root)]
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120,
                          env=env if env is not None else _clean_env())


def _checks_by(report: dict, check_id: str) -> list[dict]:
    return [c for c in report["checks"] if c["id"] == check_id]


# ------------------------------------------------------------------------------------------------ bootstrap script
def test_bootstrap_bash_syntax():
    bash = _bash()
    if not bash:
        pytest.skip("bash not available")
    r = subprocess.run([bash, "-n", "deploy/stage1_7_vps_bootstrap.sh"], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


def test_bootstrap_structural_safety_invariants():
    text = BOOTSTRAP.read_text(encoding="utf-8")
    assert "\r\n" not in text, "POSIX script must be LF"
    assert text.startswith("#!/usr/bin/env bash\n")
    assert re.search(r"^set -euo pipefail$", text, re.M)
    assert re.search(r"^umask 077$", text, re.M)
    # --role tokyo|eu --dry-run surface
    for flag in ("--role", "--dry-run", "--console"):
        assert flag in text
    assert "tokyo|eu) ;;" in text
    # tailnet / console lockout guard before sshd / ufw are touched
    assert "100.64.0.0/10" in text and "fd7a:115c:a1e0" in text
    assert "fd7a:115c:a1e0:*) return 0" in text
    guard = text.index("if ! in_tailnet_session; then")
    assert guard < text.index('write_file "$SSHD_DROPIN"') < text.index("run ufw allow in on tailscale0 to any port 22")
    # the tailnet SSH rule is added before any public SSH rule is removed
    assert text.index("run ufw allow in on tailscale0") < text.index("ufw delete allow OpenSSH")
    # low-latency sysctl profile
    assert "/etc/sysctl.d/99-apex-lowlatency.conf" in text
    for kv in ("net.core.default_qdisc=fq", "net.ipv4.tcp_congestion_control=bbr", "net.ipv4.tcp_low_latency=1",
               "net.ipv4.tcp_fastopen=3", "net.ipv4.tcp_tw_reuse=1", "net.core.rmem_max=16777216",
               "net.core.wmem_max=16777216", "net.core.netdev_max_backlog=16384"):
        assert kv in text, kv
    # chrony clock gate (W62: refuse at 50 ms, alarm at 5 ms), never on the kill-switch path
    assert 'MAX_CLOCK_OFFSET_S="0.050"' in text and 'CLOCK_ALARM_OFFSET_S="0.005"' in text and "chronyc -n tracking" in text
    assert "ExecStartPre=/usr/local/sbin/apex-clock-gate" in text
    assert "apex-mev-fleet.service.d" in text and "apex-telegram-killswitch.service.d" not in text
    # non-root user + dedicated per-stage users + root-owned chmod 711 /etc/apex + chmod 600 per-stage stubs
    assert 'APEX_USER="${APEX_USER:-apex}"' in text
    assert 'install -d -m 711 -o root -g root "$APEX_ETC"' in text
    assert 'install -m 600 -o "$svc_user" -g "$svc_user" /dev/null "$file"' in text
    for f in ALL_STAGE_ENV_FILES:
        assert f.replace("/etc/apex", "$APEX_ETC") in text, f
    # toolchain verification + local Release builds
    for needle in ("docker compose version", "REQUIRED_NODE_MAJOR=\"22\"", 'REQUIRED_PYTHON="python3.13"',
                   "cargo build --release --locked --manifest-path \"$REPO_ROOT/rust/apex-napi/Cargo.toml\"",
                   "cargo build --release --locked --manifest-path \"$REPO_ROOT/rust/apex-core/Cargo.toml\""):
        assert needle in text, needle
    # never arms: no non-zero arming assignment anywhere (comments included), both masters pinned readonly 0
    assert not re.search(r"_ARMED=(?!0\b)\S", text)
    assert "readonly APEX_FLEET_LIVE_ARMED=0" in text
    assert "readonly APEX_UNIVERSAL_FLEET_MASTER_ARMED=0" in text
    assert "state/mainnet/ARMED" not in text.replace("never creates state/mainnet/ARMED", "")
    # no piped installers, no secret material
    assert not re.search(r"curl[^\n|]*\|\s*(?:sudo\s+)?(?:ba)?sh", text)


@pytest.mark.parametrize("role", ["tokyo", "eu"])
def test_bootstrap_dry_run_changes_nothing(role):
    bash = _bash()
    if not bash:
        pytest.skip("bash not available")
    r = subprocess.run([bash, "deploy/stage1_7_vps_bootstrap.sh", "--role", role, "--dry-run"], cwd=ROOT,
                       capture_output=True, text=True, encoding="utf-8", timeout=120, env=_clean_env())
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert "DRY-RUN complete: nothing was changed." in out
    assert "Posture: APEX_FLEET_LIVE_ARMED=0 APEX_UNIVERSAL_FLEET_MASTER_ARMED=0" in out
    stubs = set(re.findall(r"install -m 600 -o apex-[a-z0-9-]+ -g apex-[a-z0-9-]+ /dev/null (/etc/apex/[a-z0-9-]+\.env)", out))
    assert stubs == EXPECTED_ENV_FILES[role]
    assert "install -d -m 711 -o root -g root /etc/apex" in out
    assert "write /etc/sysctl.d/99-apex-lowlatency.conf (mode 644" in out


def test_bootstrap_refuses_armed_shell_and_bad_role():
    bash = _bash()
    if not bash:
        pytest.skip("bash not available")
    env = _clean_env()
    env["APEX_MEV_LIVE_ARMED"] = "1"
    r = subprocess.run([bash, "deploy/stage1_7_vps_bootstrap.sh", "--role", "tokyo", "--dry-run"], cwd=ROOT,
                       capture_output=True, text=True, timeout=60, env=env)
    assert r.returncode == 1
    assert "APEX_MEV_LIVE_ARMED" in r.stderr and "DRY-RUN:" not in r.stdout
    r2 = subprocess.run([bash, "deploy/stage1_7_vps_bootstrap.sh", "--role", "mars", "--dry-run"], cwd=ROOT,
                        capture_output=True, text=True, timeout=60, env=_clean_env())
    assert r2.returncode == 2 and "usage:" in r2.stderr


# ------------------------------------------------------------------------------------------------ preflight CLI
def test_preflight_node_check():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    r = subprocess.run([node, "--check", str(PREFLIGHT)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


def test_preflight_source_is_zero_dependency_and_offline_by_default():
    text = PREFLIGHT.read_text(encoding="utf-8")
    imports = re.findall(r'^import .* from "([^"]+)";$', text, re.M)
    assert imports and all(i.startswith("node:") for i in imports), imports
    assert 'export const SCHEMA = "apex.stage1_7_vps_preflight.v1";' in text
    assert "export const LIVE_ORDER_CAPABLE = false;" in text
    assert 'probeRtt: false' in text
    # the probe completes a TLS handshake only: no HTTP client, no request body
    assert "fetch(" not in text and "node:http" not in text and "node:https" not in text
    for venue in ("api.hyperliquid.xyz", "api.binance.com", "api.bybit.com", "www.okx.com", "api.coinbase.com",
                  "www.deribit.com", "clob.polymarket.com", "api.elections.kalshi.com",
                  "frankfurt.mainnet.block-engine.jito.wtf", "amsterdam.mainnet.block-engine.jito.wtf",
                  "ny.mainnet.block-engine.jito.wtf", "graphql.mainnet.sui.io"):
        assert venue in text, venue


@pytest.mark.parametrize("host", ["tokyo", "eu", "all"])
def test_preflight_offline_json(host):
    r = _run_preflight("--host", host, "--json")
    assert r.returncode in (0, 1), r.stderr
    report = json.loads(r.stdout)
    assert report["schema"] == "apex.stage1_7_vps_preflight.v1"
    assert report["live_order_capable"] is False and report["paper_shadow_only"] is True
    assert report["host_selection"] == host
    assert report["rtt"] is None
    hosts = ["tokyo", "eu"] if host == "all" else [host]
    assert [h["id"] for h in report["hosts"]] == hosts
    for h in hosts:
        for cid in ("template_env", "template_region_rules"):
            [c] = [c for c in _checks_by(report, cid) if c["host"] == h]
            assert c["status"] == "PASS", c
    for cid in ("launch_lock", "bootstrap_script", "runtime_disarmed"):
        [c] = _checks_by(report, cid)
        assert c["status"] == "PASS", c
    fails = {c["id"] for c in report["checks"] if c["status"] == "FAIL"}
    assert fails <= ENVIRONMENT_DEPENDENT_CHECKS, fails
    assert r.returncode == (1 if fails else 0)
    assert report["summary"]["verdict"] == ("BLOCKED" if fails else "READY_DISARMED")
    # every endpoint scrubbed to scheme://host/***
    assert len(report["endpoints"]) == 15
    for e in report["endpoints"]:
        assert re.fullmatch(r"https://[a-z0-9.-]+/\*\*\*", e["endpoint"]), e
    assert "YOUR_API_KEY" not in r.stdout and "api-key" not in r.stdout
    # content seal: sha256 over the sorted-key compact JSON of everything but the seal
    body = {k: v for k, v in report.items() if k != "content_sha256"}
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert hashlib.sha256(canon.encode("utf-8")).hexdigest() == report["content_sha256"]


def _without_live_clock(out: str) -> str:
    """The clock_sync check measures the host's live offset (e.g. "0.005 ms" vs "0.007 ms" on the Linux gate, W66) and the report's content_sha256
    covers it: compare everything else exactly."""
    doc = json.loads(out)
    doc.pop("content_sha256", None)
    for c in doc.get("checks", []):
        if isinstance(c, dict) and c.get("id") == "clock_sync":
            c["detail"] = re.sub(r"\d+(?:\.\d+)? ms", "<ms>", str(c.get("detail", "")))
    return json.dumps(doc, sort_keys=True)


def test_preflight_json_is_deterministic():
    a = _run_preflight("--host", "all", "--json")
    b = _run_preflight("--host", "all", "--json")
    assert a.stdout and _without_live_clock(a.stdout) == _without_live_clock(b.stdout)


def test_preflight_runtime_region_and_armed_shell():
    env = _clean_env()
    env["APEX_FLEET_ONLY"] = "sol_jito_bot,mev_bot"
    r = _run_preflight("--host", "tokyo", "--json", env=env)
    [c] = _checks_by(json.loads(r.stdout), "runtime_region")
    assert c["status"] == "WARN" and "REGION RULE WARNING" in c["detail"]
    assert any("SOLANA_JITO_FROM_TOKYO" in f for f in c["findings"])
    env = _clean_env()
    env["APEX_FLEET_PROFILE"] = "tokyo-mev"
    r = _run_preflight("--host", "eu", "--json", env=env)
    [c] = _checks_by(json.loads(r.stdout), "runtime_region")
    assert c["status"] == "WARN" and any("HYPERLIQUID_MEV_FROM_EU" in f for f in c["findings"])
    env = _clean_env()
    env["SOL_JITO_LIVE_ARMED"] = "1"
    r = _run_preflight("--host", "eu", "--json", env=env)
    assert r.returncode == 1
    [c] = _checks_by(json.loads(r.stdout), "runtime_disarmed")
    assert c["status"] == "FAIL" and c["findings"] == ["SOL_JITO_LIVE_ARMED"]


def test_preflight_usage_errors():
    assert _run_preflight("--host", "mars").returncode == 2
    assert _run_preflight("--samples", "0").returncode == 2
    assert _run_preflight("--bogus").returncode == 2


def test_preflight_flags_tampered_template(tmp_path):
    (tmp_path / "deploy" / "env_templates").mkdir(parents=True)
    shutil.copy2(BOOTSTRAP, tmp_path / "deploy" / BOOTSTRAP.name)
    fake_key = "0x" + "ab" * 32  # built at runtime: never a literal in source
    text = TEMPLATES["tokyo"].read_text(encoding="utf-8")
    text = text.replace("APEX_MEV_LIVE_ARMED=0", "APEX_MEV_LIVE_ARMED=1")
    text = text.replace("APEX_MAINNET_MODE=PAPER_SHADOW", "APEX_MAINNET_MODE=LIVE_MAINNET_FULL")
    text = text.replace(
        "ORACLE_LAG_WS_URL=wss://hermes.pyth.network/ws",
        "ORACLE_LAG_WS_URL=wss://hermes.pyth.network/keyed-fixture/ws",
    )
    text += f"\nAPEX_OPERATOR_KEY={fake_key}\nSOL_JITO_LIVE_ARMED=0\n"
    (tmp_path / "deploy" / "env_templates" / TEMPLATES["tokyo"].name).write_text(text, encoding="utf-8")
    r = _run_preflight("--host", "tokyo", "--json", root=tmp_path)
    assert r.returncode == 1
    report = json.loads(r.stdout)
    [tpl] = _checks_by(report, "template_env")
    assert tpl["status"] == "FAIL"
    joined = "\n".join(tpl["findings"])
    assert "APEX_MEV_LIVE_ARMED: arming key is not 0" in joined
    assert "APEX_MAINNET_MODE: mode is not PAPER_SHADOW" in joined
    assert "APEX_OPERATOR_KEY" in joined
    assert "ORACLE_LAG_WS_URL: non-placeholder private host" in joined
    [region] = _checks_by(report, "template_region_rules")
    assert region["status"] == "FAIL" and any("SOLANA_JITO_FROM_TOKYO" in f for f in region["findings"])
    assert fake_key not in r.stdout  # findings name keys and lines, never values
    [lock] = _checks_by(report, "launch_lock")
    assert lock["status"] == "FAIL"  # missing in the tmp root: fail closed, not skipped


# ------------------------------------------------------------------------------------------------ env templates
@pytest.mark.parametrize("host", ["tokyo", "eu"])
def test_env_template_zero_arming_and_paper_shadow(host):
    entries = _parse_env(TEMPLATES[host])
    keys = [k for _, k, _ in entries]
    assert len(keys) == len(set(keys)), "duplicate keys"
    values = {k: v for _, k, v in entries}
    arm = [(i, k, v) for i, k, v in entries if ARM_KEY_RE.search(k)]
    assert len(arm) >= 15
    bad = [(i, k) for i, k, v in arm if v != "0"]
    assert not bad, bad
    assert values["APEX_FLEET_LIVE_ARMED"] == "0"
    assert values["APEX_UNIVERSAL_FLEET_MASTER_ARMED"] == "0"
    modes = {k: v for k, v in values.items() if k.endswith("_MODE")}
    assert modes and set(modes.values()) == {"PAPER_SHADOW"}, modes
    assert values["APEX_VPS_ROLE"] == host
    assert values["APEX_HOST_ID"] != "apex-server"
    files = {v for k, v in values.items() if k.endswith("_ENV_FILE")}
    assert files == EXPECTED_ENV_FILES[host]
    # every URL is TLS, credential-free and either a public venue host or an .invalid placeholder
    for i, k, v in entries:
        for url in re.findall(r"[a-z]+://[^\s,]+", v):
            assert url.startswith(("https://", "wss://")), (i, k)
            host_part = re.match(r"[a-z]+://([^/?#]+)", url).group(1)
            assert "@" not in host_part, (i, k)
            if host_part.endswith(".invalid"):
                assert "YOUR_API_KEY" in url, (i, k)


def test_env_templates_region_split():
    tokyo = {k for _, k, _ in _parse_env(TEMPLATES["tokyo"])}
    eu = {k for _, k, _ in _parse_env(TEMPLATES["eu"])}
    tokyo_vals = {k: v for _, k, v in _parse_env(TEMPLATES["tokyo"])}
    eu_vals = {k: v for _, k, v in _parse_env(TEMPLATES["eu"])}
    # Stage 1 Solana Jito never on Tokyo; HyperLiquid / HyperEVM MEV never on EU
    assert not {k for k in tokyo if k.startswith(("SOL_JITO_", "MEME_JITO_", "JITO_", "APEX_SOLANA_JITO_"))}
    assert not {k for k in eu if k.startswith(("APEX_HYPEREVM_", "APEX_HL_", "APEX_MEV_", "HYPERCORE_ARB_", "PGA_"))}
    # Wave 61 A9: the one Tokyo host runs the whole Tokyo set via its profile alone (an ONLY list is intersected with it)
    assert tokyo_vals["APEX_FLEET_PROFILE"] == "tokyo" and tokyo_vals["APEX_FLEET_ONLY"] == ""
    assert eu_vals["APEX_FLEET_ONLY"] == "sol_jito_bot,meme_jito_bot"
    assert eu_vals["APEX_FLEET_PROFILE"] == "eu-solana-meme"
    # stage ownership
    assert {"APEX_HL_UNIVERSAL_PERP_HIP3_LIVE_ARMED", "APEX_CEX_MULTI_VENUE_PERP_SPOT_LIVE_ARMED",
            "APEX_DERIBIT_OPTIONS_VOL_SURFACE_LIVE_ARMED", "APEX_DEFI_YIELD_ACTIVE_CLMM_LP_LIVE_ARMED",
            "APEX_SUI_PTB_LIVE_ARMED", "APEX_MEV_V3_LIVE_ARMED", "APEX_ATOM_OEV_LIVE_ARMED"} <= tokyo
    assert {"SOL_JITO_LIVE_ARMED", "MEME_JITO_LIVE_ARMED", "APEX_MT5_GOLD_FX_BRIDGE_LIVE_ARMED", "APEX_MT5_BRIDGE_ARMED",
            "APEX_PREDICTION_MARKETS_WEATHER_LIVE_ARMED", "APEX_POLYMARKET_TRANSPORT_ARMED",
            "APEX_KALSHI_TRANSPORT_ARMED", "APEX_CEX_MULTI_VENUE_PERP_SPOT_LIVE_ARMED"} <= eu
    assert "APEX_COINBASE_REST_HOST" in eu and "APEX_COINBASE_REST_HOST" not in tokyo


TOKYO_V25_SLEEVES = {"mev_bot", "sui_mev_bot", "keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot",
                     "oracle_rebase_bot", "pga_gas_optimizer", "stablecoin_depeg_bot", "hypercore_evm_arb"}
TOKYO_V3_SLEEVES = (TOKYO_V25_SLEEVES - {"mev_bot"}) | {"mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom"}
EU_SLEEVES = {"sol_jito_bot", "meme_jito_bot"}


def _supervisor_plan(host: str, **overrides: str) -> dict:
    """deploy/fleet_supervisor.mjs --dry-run-plan (spawns and writes nothing) under the host template's environment."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    env = _clean_env()
    env = {k: v for k, v in env.items() if not k.startswith("APEX_FLEET_")}
    env.update({k: v for _, k, v in _parse_env(TEMPLATES[host])})
    env.update(overrides)
    r = subprocess.run([node, "deploy/fleet_supervisor.mjs", "--dry-run-plan"], cwd=ROOT, capture_output=True, text=True,
                       encoding="utf-8", timeout=120, env=env)
    assert r.returncode == 0, r.stderr
    plan = json.loads(r.stdout)
    assert plan["mode"] == "DRY_RUN_PLAN" and plan["fleet_live_armed"] is False
    assert plan["summary"]["live_armed_effective"] == 0
    return plan


def _supervised(plan: dict) -> set[str]:
    return {b["id"] for b in plan["bots"] if b["plan"] == "SUPERVISE"}


@pytest.mark.parametrize(("host", "overrides", "expected"), [
    ("tokyo", {}, TOKYO_V25_SLEEVES),
    ("tokyo", {"APEX_FLEET_PROFILE": "tokyo-v3"}, TOKYO_V3_SLEEVES),  # the documented v3 swap: change the profile only
    ("eu", {}, EU_SLEEVES),
])
def test_template_supervisor_plan_runs_exactly_the_host_sleeves(host, overrides, expected):
    """Wave 61 A9: tokyo-mev + an ONLY list naming sui_mev_bot left sui_mev_bot DISABLED on the Tokyo host."""
    plan = _supervisor_plan(host, **overrides)
    assert _supervised(plan) == expected
    assert plan["summary"]["supervised"] == len(expected)
    if host == "tokyo":
        assert "sui_mev_bot" in _supervised(plan)


def test_preflight_profile_mirror_matches_supervisor():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    script = ("const p=await import(process.argv[1]);const s=await import(process.argv[2]);"
              "const out={};for(const k of Object.keys(p.FLEET_PROFILE_BOTS))"
              "out[k]=[[...p.FLEET_PROFILE_BOTS[k]].sort(),[...(s.VPS_PROFILES[k]??[])].sort()];"
              "console.log(JSON.stringify(out));")
    r = subprocess.run([node, "--input-type=module", "-e", script, PREFLIGHT.as_uri(),
                        (ROOT / "deploy" / "fleet_supervisor.mjs").as_uri()],
                       cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120, env=_clean_env())
    assert r.returncode == 0, r.stderr
    pairs = json.loads(r.stdout)
    assert {"tokyo", "tokyo-v3", "tokyo-mev", "tokyo-sui", "tokyo-atom", "eu-solana-meme"} <= set(pairs)
    for profile, (mirror, supervisor) in pairs.items():
        assert mirror == supervisor, profile


def test_preflight_fails_fleet_only_outside_profile(tmp_path):
    """The pre-A9 Tokyo pairing (tokyo-mev + an ONLY list naming sui_mev_bot) is a template FAIL and a runtime WARN."""
    (tmp_path / "deploy" / "env_templates").mkdir(parents=True)
    shutil.copy2(BOOTSTRAP, tmp_path / "deploy" / BOOTSTRAP.name)
    old_only = ",".join(sorted(TOKYO_V25_SLEEVES))
    text = TEMPLATES["tokyo"].read_text(encoding="utf-8")
    text = text.replace("APEX_FLEET_PROFILE=tokyo\n", "APEX_FLEET_PROFILE=tokyo-mev\n")
    text = text.replace("APEX_FLEET_ONLY=\n", f"APEX_FLEET_ONLY={old_only}\n")
    assert "APEX_FLEET_PROFILE=tokyo-mev\n" in text and f"APEX_FLEET_ONLY={old_only}\n" in text
    (tmp_path / "deploy" / "env_templates" / TEMPLATES["tokyo"].name).write_text(text, encoding="utf-8")
    report = json.loads(_run_preflight("--host", "tokyo", "--json", root=tmp_path).stdout)
    [tpl] = _checks_by(report, "template_env")
    assert tpl["status"] == "FAIL"
    assert [f for f in tpl["findings"] if "APEX_FLEET_PROFILE=tokyo-mev excludes it" in f] == [
        "APEX_FLEET_ONLY names sui_mev_bot but APEX_FLEET_PROFILE=tokyo-mev excludes it: the supervisor intersects them, "
        "so sui_mev_bot never runs"]
    env = _clean_env()
    env.update({"APEX_FLEET_PROFILE": "tokyo-mev", "APEX_FLEET_ONLY": old_only})
    [c] = _checks_by(json.loads(_run_preflight("--host", "tokyo", "--json", env=env).stdout), "runtime_region")
    assert c["status"] == "WARN" and any("FLEET_ONLY_OUTSIDE_PROFILE: sui_mev_bot" in f for f in c["findings"])
    env["APEX_FLEET_PROFILE"] = "tokyo"
    [c] = _checks_by(json.loads(_run_preflight("--host", "tokyo", "--json", env=env).stdout), "runtime_region")
    assert c["status"] == "PASS"


def test_kit_has_zero_secret_findings_under_security_audit_patterns(tmp_path):
    """W66: checked-in *.env.example templates are scanned by the audit as-is; scan copies with neutral names too."""
    deploy = tmp_path / "deploy"
    deploy.mkdir()
    for host, path in TEMPLATES.items():
        assert not security_audit.is_excluded_path(path.relative_to(ROOT))  # read by the audit as-is
        shutil.copy2(path, deploy / f"stage1_7_{host}_template.example")
    shutil.copy2(BOOTSTRAP, deploy / BOOTSTRAP.name)
    shutil.copy2(PREFLIGHT, deploy / PREFLIGHT.name)
    findings, scanned = security_audit.check_hardcoded_secrets(tmp_path)
    assert scanned == 4
    assert findings == [], [f.to_dict() for f in findings]


def test_kit_files_are_lane_a():
    import importlib.util

    spec = importlib.util.spec_from_file_location("check_lane_guard", ROOT / "scripts" / "check_lane_guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    owned = ["deploy/stage1_7_vps_bootstrap.sh", "deploy/preflight_stage1_7_vps.mjs",
             "deploy/env_templates/stage1_7_tokyo.env.example", "deploy/env_templates/stage1_7_eu.env.example"]
    for rel in owned:
        assert rel not in mod.LANE_B_EXACT, rel
        assert not any(rel.startswith(p) for p in mod.LANE_B_PREFIXES), rel

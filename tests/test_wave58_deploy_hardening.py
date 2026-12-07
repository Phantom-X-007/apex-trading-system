"""Wave 58 PR-B10 (Lane B): production VPS / Docker / systemd hardening for the Stage 1 zero-collateral fleet (S1-D audit).

Offline, zero keys, zero orders, nothing armed. Every bot id, arming key, sealed file and PGA chain id below is read from the code
that owns it (deploy/fleet_supervisor.mjs, mev_bot/verify_launch_lock.mjs, pga_gas_optimizer/pga_runner.mjs), never retyped:
  1. `.dockerignore` keeps env files, keys, wallets, runtime state, git metadata, node_modules and tests out of every build context and
     admits every Dockerfile COPY source, every sealed launch file and every tracked bot runtime file (Moby: the last match wins).
  2. `deploy/Dockerfile` `fleet` target: Node 22 pinned from the sealed mev_bot/setup_tokyo_vps.sh, `npm ci --omit=dev` from the lockfile,
     pinned-solc artifacts verified against launch_lock.json, the Linux apex_napi addon, non-root, no secret; Python `runtime` stays last.
  3. `deploy/compose.yml` fleet-supervisor: that image with no repository bind mount, an optional external env_file, every arming flag "0"
     by default (master pinned), the bots' real Stage 1 names, and a /health JSON healthcheck run against the real supervisor's server.
  4. `deploy/systemd/*.service`: `/usr/bin/env node` with a PATH aligned to setup_tokyo_vps.sh, hardening, APEX_FLEET_HOST_ID=%H, secret
     files outside the checkout, multi-host /halt documented.
  5. The sealed launch kit still verifies and the change set is pure Lane B.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import check_lane_guard as LG
from scripts import verify_image_pins as VIP

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "deploy" / "Dockerfile"
COMPOSE = ROOT / "deploy" / "compose.yml"
SYSTEMD = ROOT / "deploy" / "systemd"
SUPERVISOR = ROOT / "deploy" / "fleet_supervisor.mjs"
SETUP_VPS = ROOT / "mev_bot" / "setup_tokyo_vps.sh"
NODE = shutil.which("node")
GIT = shutil.which("git")
SED = shutil.which("sed") or next((p for p in (r"C:\Program Files\Git\usr\bin\sed.exe",) if Path(p).is_file()), None)
SECRET_NAME = re.compile(r"KEY|SECRET|TOKEN|PASSWORD|MNEMONIC|SEED", re.IGNORECASE)


def _fleet() -> list[dict[str, str]]:
    """id / entry / arming key of every bot in the supervisor's own FLEET table."""
    rows = re.findall(r'botSpec\(\{ id: "([a-z0-9_]+)",.*?entry: "([^"]+)".*?liveArmedKey: "([A-Z0-9_]+)"', SUPERVISOR.read_text(encoding="utf-8"))
    assert len(rows) == 11
    return [{"id": i, "entry": e, "key": k} for i, e, k in rows]


def _sealed_files() -> list[str]:
    src = (ROOT / "mev_bot" / "verify_launch_lock.mjs").read_text(encoding="utf-8")
    files = re.findall(r'"([^"]+)"', src.split("export const SEALED_FILES = [", 1)[1].split("];", 1)[0])
    assert len(files) == 18 and "mev_bot/setup_tokyo_vps.sh" in files
    return files


def _node_pin() -> tuple[str, str]:
    text = SETUP_VPS.read_text(encoding="utf-8")
    (version,) = re.findall(r'^NODE_VERSION="(v22\.\d+\.\d+)"$', text, re.M)
    (sha,) = re.findall(r'^NODE_SHA256_X64="([0-9a-f]{64})"$', text, re.M)
    return version, sha


# ================================================================================== 1. .dockerignore (Moby: the last matching rule wins)
def _moby_regex(pattern: str) -> re.Pattern[str]:
    out, i = ["^"], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        else:
            out.append({"*": "[^/]*", "?": "[^/]"}.get(pattern[i], re.escape(pattern[i])))
            i += 1
    return re.compile("".join(out) + "$")


def _dockerignore_rules() -> list[tuple[bool, re.Pattern[str]]]:
    rules = []
    for raw in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negate = line.startswith("!")
        pattern = line[1:].strip().strip("/") if negate else line.strip("/")
        assert "[" not in pattern, f"character classes are not modelled here: {line}"
        rules.append((negate, _moby_regex(pattern)))
    return rules


def _ignored(rel: str, rules: list[tuple[bool, re.Pattern[str]]]) -> bool:
    parts = rel.replace("\\", "/").strip("/").split("/")
    prefixes = ["/".join(parts[: k + 1]) for k in range(len(parts))]
    ignored = False
    for negate, rx in rules:
        if any(rx.match(p) for p in prefixes):
            ignored = not negate
    return ignored


def _instructions(text: str) -> list[str]:
    """Dockerfile instructions with continuation lines joined and comments dropped."""
    out, buf = [], ""
    for raw in text.splitlines():
        line = raw.strip()
        if not buf and (not line or line.startswith("#")):
            continue
        if line.endswith("\\"):
            buf += line[:-1] + " "
            continue
        out.append((buf + line).strip())
        buf = ""
    return out


def _copy_sources(instructions: list[str]) -> list[str]:
    sources = []
    for inst in instructions:
        tokens = inst.split()
        if tokens[0].upper() in ("COPY", "ADD") and not any(t.startswith("--from=") for t in tokens):
            sources += [t for t in tokens[1:] if not t.startswith("--")][:-1]
    return sources


EXCLUDED = (
    ".env", "deploy/.env", "deploy/.env.example", "mev_bot/.env", "mev_bot/.env.local", "mev_bot/.envrc", "sui_mev_bot/.env",
    "keepers_evm/.env.production", "sol_jito_bot/prod.env", "deploy/mev-fleet.env", "mev_bot/.npmrc",
    "hypercore_evm_arb/.env~", "sui_mev_bot/.envrc", "mev_bot/v3/.env~", "pga_gas_optimizer/.env.swp", "contracts/.envrc",
    "state/paper/GLOBAL_HALT", "state/mainnet/ARMED", "state/mainnet/arm.key", "data/hl/tape/trades/2026-12-01/00.csv.gz", "logs/apex.log",
    ".git/config", "mev_bot/.git/HEAD", "mev_bot/node_modules/ethers/package.json", "sol_jito_bot/node_modules/x/index.js",
    "mev_bot/artifacts/ApexAtomicFlashExecutor.json", "mev_bot/cache/solc.json", "mev_bot/edr-cache/fork.bin",
    "mev_bot/test/unit/v3_fast_keeper.test.mjs", "sui_mev_bot/test/sui_keeper.test.mjs", "meme_jito_bot/tests/x.mjs",
    "mev_bot/operator.key", "contracts/deployer.pem", "apex/leaked.key", "mev_bot/hot.wallet", "mev_bot/signer.p12",
    "sui_mev_bot/sui.keystore", "mev_bot/keystore/UTC--2026-12-03T00-00-00.000Z--0000", "sol_jito_bot/id.json",
    "meme_jito_bot/bot-keypair.json", "mev_bot/wallet_backup.json", "keepers_evm/secrets.json", "apex/gcp_credentials.json",
    "mev_bot/id_ed25519", "mev_bot/.ssh/id_rsa", "apex/__pycache__/cli.cpython-313.pyc", "rust/apex-napi/apex_napi.node",
    "rust/apex-napi/target/release/libapex_napi.so", "deploy/compose.yml", "deploy/README_VPS_FLEET.md", "tests/test_wave58_deploy_hardening.py",
)
ADMITTED = (
    "deploy/fleet_supervisor.mjs", "deploy/multichain_route_cache_engine.mjs", "deploy/multiregion_vps_orchestrator.mjs",
    "contracts/ApexAtomicFlashExecutorV3.sol", "contracts/ApexRedStoneAtomAdapter.sol", "mev_bot/launch_lock.json",
    "mev_bot/v3/v3_fast_keeper.mjs", "mev_bot/v3/atom_oev_solver.mjs", "rust/apex-napi/index.mjs", "rust/apex-napi/fleet_twins.mjs",
    "apex/data/funding.py", "apex/hl_wallets.py", "sol_jito_bot/sol_rpc_safety.mjs", "requirements.lock", "pyproject.toml",
)


def test_dockerignore_keeps_secrets_state_and_tests_out_and_admits_everything_the_images_copy() -> None:
    rules = _dockerignore_rules()
    for rel in EXCLUDED:
        assert _ignored(rel, rules), f".dockerignore must exclude {rel}"
    assert "**/.env*" in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()     # every dotenv-shaped name, any depth
    dockerfile = _instructions(DOCKERFILE.read_text(encoding="utf-8"))
    templates = [f"{d}/env.example" for d in {b["entry"].split("/")[0] for b in _fleet()} if (ROOT / d / "env.example").is_file()]
    assert len(templates) == 11                                                     # the bots' templates have no leading dot and stay in
    must_admit = [*_copy_sources(dockerfile), *_sealed_files(), *(b["entry"] for b in _fleet()), *ADMITTED, *templates]
    for rel in must_admit:
        assert not _ignored(rel, rules), f".dockerignore drops {rel}, which an image needs"
        assert (ROOT / rel).exists(), f"COPY source / required file {rel} does not exist"
    if GIT:
        dirs = sorted({b["entry"].split("/")[0] for b in _fleet()} | {"contracts"})
        tracked = subprocess.run([GIT, "-C", str(ROOT), "ls-files", "-z", *dirs], capture_output=True, check=True).stdout.decode()
        for rel in filter(None, tracked.split("\0")):
            is_test = rel.split("/")[1] in ("test", "tests")
            assert _ignored(rel, rules) == is_test, f"{rel}: only a bot's tests may stay out of the fleet image"


# ================================================================================== 2. deploy/Dockerfile
def _stages() -> dict[str, list[str]]:
    stages: dict[str, list[str]] = {}
    current = ""
    for inst in _instructions(DOCKERFILE.read_text(encoding="utf-8")):
        m = re.fullmatch(r"FROM\s+(?:--platform=(\S+)\s+)?(\S+)\s+AS\s+([a-z0-9-]+)", inst, re.I)
        if inst.upper().startswith("FROM "):
            assert m, inst
            current = m.group(3)
            stages[current] = [inst]
        else:
            stages[current].append(inst)
    return stages


def test_dockerfile_fleet_target_is_self_contained_pinned_and_non_root(tmp_path: Path) -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    stages = _stages()
    assert list(stages) == ["rust-builder", "node-runtime", "fleet-build", "fleet", "runtime"]       # the Python runtime stays the default target
    for name, (from_line, *_rest) in stages.items():
        image = from_line.split()[-3]
        if image in stages:
            continue                                                                                   # FROM <an earlier stage>
        assert "--platform=linux/amd64" in from_line and ":" in image and not image.endswith(":latest"), from_line
        # W62 J-4: every external base image is pinned by its multi-arch index digest as well as its tag.
        assert re.fullmatch(r"[a-z0-9./-]+:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}", image), from_line
    # Node: the sealed setup script is the one pin; apart from FROM digests no 64-hex literal may sit in deploy/ (test_deploy_server.py)
    text = re.sub(r"(?m)^(FROM\s.*?@)sha256:[0-9a-f]{64}(?=\s)", r"\1sha256:<digest>", text)
    assert not re.search(r"(?<![0-9a-fA-F])(0x)?[0-9a-fA-F]{64}(?![0-9a-fA-F])", text)
    node = " ".join(stages["node-runtime"])
    assert "COPY mev_bot/setup_tokyo_vps.sh /tmp/node-pin.sh" in node and "sha256sum -c" in node and "--proto '=https'" in node
    assert "https://nodejs.org/dist/$v/node-$v-linux-x64.tar.xz" in node and 'test "$(/opt/node/bin/node --version)" = "$v"' in node
    version, sha = _node_pin()
    if SED:                                                                                            # the Dockerfile's own sed expressions, run on the sealed script
        for expr, want in zip(re.findall(r"sed -n '([^']+)' /tmp/node-pin\.sh", node), (version, sha), strict=True):
            script = tmp_path / "pin.sed"                                                              # -f: no shell or Windows command-line quoting in between
            script.write_bytes(expr.encode("ascii") + b"\n")
            got = subprocess.run([SED, "-n", "-f", str(script), str(SETUP_VPS)], capture_output=True, text=True, check=True).stdout.strip()
            assert got == want, (expr, got)
    # fleet-build: lockfile first, production deps only, no install scripts; the three contracts; the seal is read, never rewritten
    build = stages["fleet-build"]
    i_lock = build.index("COPY mev_bot/package.json mev_bot/package-lock.json ./")
    i_ci = build.index("RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund")
    i_src = build.index("COPY mev_bot /build/mev_bot")
    assert i_lock < i_ci < i_src
    compile_run = build[-1]
    for needle in ("node compile_contract.mjs", "ApexAtomicFlashExecutorV3", "ApexRedStoneAtomAdapter", "node verify_launch_lock.mjs --require-artifact"):
        assert needle in compile_run, needle
    assert "--seal" not in text and "APEX_RESEAL_LOCK" not in text
    # fleet: the node binary (no npm), the supervisor + its two modules, all eleven bots, the addon, gates, non-root, disarmed
    fleet = stages["fleet"]
    assert "COPY --from=node-runtime /opt/node/bin/node /usr/local/bin/node" in fleet
    assert "COPY deploy/fleet_supervisor.mjs deploy/multichain_route_cache_engine.mjs deploy/multiregion_vps_orchestrator.mjs ./deploy/" in fleet
    for bot in {b["entry"].split("/")[0] for b in _fleet()} - {"mev_bot"}:
        assert f"COPY {bot} ./{bot}" in fleet, bot
    assert "COPY --from=fleet-build /build/mev_bot ./mev_bot" in fleet and "COPY --from=fleet-build /build/contracts ./contracts" in fleet
    for f in ("index.mjs", "fleet_twins.mjs", "apex_napi.linux-x64.node"):
        assert f"COPY --from=rust-builder /build/rust/apex-napi/{f} ./rust/apex-napi/{f}" in fleet
    # root makes the user and opens the code to it (a umask-077 checkout keeps 0600 / 0700 through COPY); the gates then run AS `apex`,
    # so the build itself proves the runtime user can read the seal, load the addon and resolve every bot entry
    setup = next(i for i in fleet if i.startswith("RUN useradd"))
    assert "--uid 1000" in setup and "chmod -R a+rX /app /usr/local/bin/node" in setup
    assert not any(gate in setup for gate in ("verify_launch_lock", "nativeLoaded", "--dry-run-plan"))   # no gate runs as root
    i_user = fleet.index("USER apex")
    gates = fleet[i_user + 1]
    assert fleet.index(setup) < i_user and gates.startswith("RUN node mev_bot/verify_launch_lock.mjs --require-artifact")
    for needle in ("m.nativeLoaded !== true", "--dry-run-plan --profile all", "p.summary.supervised === 11", "p.summary.live_armed_effective === 0"):
        assert needle in gates, needle
    assert fleet.count("USER apex") == 1 and fleet[-1] == 'CMD ["node", "deploy/fleet_supervisor.mjs", "--run"]'
    assert "APEX_FLEET_LIVE_ARMED=0" in " ".join(i for i in fleet if i.startswith("ENV"))
    # no stage carries a secret, an env file or tests; the Python runtime keeps its own contract (Audit Y15)
    for inst in _instructions(text):
        if inst.split()[0].upper() in ("ENV", "ARG"):
            assert not SECRET_NAME.search(inst), inst
    for src in _copy_sources(_instructions(text)):
        assert ".env" not in src and not re.search(r"(^|/)tests?(/|$)", src), src
    assert stages["runtime"][-1] == "USER apex" and text.strip().splitlines()[-1] == "USER apex"
    assert "COPY --from=node-runtime /opt/node/bin/node /usr/local/bin/node" in stages["runtime"]
    assert VIP.verify(ROOT)["ok"] is True


# ================================================================================== 3. deploy/compose.yml fleet-supervisor
_VAR = re.compile(r"\$\{([A-Za-z0-9_]+)(?::-((?:[^{}]|\$\{[^{}]*\})*))?\}")


def _interpolate(value: str, env: dict[str, str]) -> str:
    """Compose `${NAME}` / `${NAME:-default}` (one nesting level), with `env` as the whole environment."""
    def sub(m: re.Match[str]) -> str:
        got = env.get(m.group(1), "")
        return got if got != "" else _interpolate(m.group(2) or "", env)
    return _VAR.sub(sub, value)


def _fleet_service() -> dict[str, Any]:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]["fleet-supervisor"]


def test_compose_fleet_supervisor_runs_the_fleet_image_with_only_state_paper_mounted() -> None:
    doc = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    c = doc["services"]["fleet-supervisor"]
    assert c["build"] == {"context": "..", "dockerfile": "deploy/Dockerfile", "target": "fleet"} and c["image"] == "apex-fleet"
    assert doc["x-apex"]["build"]["target"] == "runtime"
    assert c["volumes"] == ["../state/paper:/app/state/paper"]                     # no repository, mev_bot/.env, deploy/.env or state/mainnet
    assert "mev_bot" not in json.dumps(c["volumes"]) and ".env" not in json.dumps(c["volumes"])
    assert c["read_only"] is True and c["cap_drop"] == ["ALL"] and c["security_opt"] == ["no-new-privileges:true"]
    assert c["tmpfs"] == ["/tmp"] and c["user"] == "1000:1000" and c["init"] is True and c["working_dir"] == "/app"
    assert c["command"] == ["node", "deploy/fleet_supervisor.mjs", "--run"] and "ports" not in c and "network_mode" not in c
    # bot secrets only from an optional, external, root-owned file (W69: after the filled zero-secret host template, deploy/.env, which
    # replaced the hand-kept forward list); none of their names under environment:
    assert c["env_file"] == [{"path": ".env", "required": False}, {"path": "${APEX_FLEET_ENV_FILE:-/etc/apex/mev-fleet.env}", "required": False}]
    assert not [k for k in c["environment"] if SECRET_NAME.search(k)]
    assert ":?" not in json.dumps(c)                                                # a profiled service must never block the default six


def test_compose_fleet_supervisor_wires_the_stage1_env_and_stays_disarmed_by_default() -> None:
    env = _fleet_service()["environment"]
    names = {b["key"] for b in _fleet()} | {"APEX_MEV_V3_LIVE_ARMED", "APEX_ATOM_OEV_LIVE_ARMED"}
    assert env["APEX_FLEET_LIVE_ARMED"] == "0"                                      # the master switch is pinned, never interpolated
    for key in names:
        assert env[key] == "${%s:-0}" % key, key
    armed = {k: v for k, v in env.items() if "ARMED" in k}
    assert env["APEX_UNIVERSAL_FLEET_MASTER_ARMED"] == "0"
    assert set(armed) == names | {"APEX_FLEET_LIVE_ARMED", "APEX_UNIVERSAL_FLEET_MASTER_ARMED"}
    sources = "".join(p.read_text(encoding="utf-8") for d in {b["entry"].split("/")[0] for b in _fleet()} for p in (ROOT / d).rglob("*.mjs")
                      if "node_modules" not in p.parts)
    for key in armed.keys() - {"APEX_UNIVERSAL_FLEET_MASTER_ARMED"}:
        assert key in sources or key in SUPERVISOR.read_text(encoding="utf-8"), key
    for outside, want in (({}, "0"), ({"APEX_MEV_LIVE_ARMED": "1", "APEX_FLEET_LIVE_ARMED": "1"}, "1")):
        resolved = {k: _interpolate(str(v), outside) for k, v in armed.items()}
        assert resolved["APEX_FLEET_LIVE_ARMED"] == "0" and resolved["APEX_MEV_LIVE_ARMED"] == want
        assert all(v == "0" for k, v in resolved.items() if k != "APEX_MEV_LIVE_ARMED")
    # PGA: one native USD price per chain the runner knows, and a non-empty chain list (an empty PGA_CHAINS crash-loops the bot)
    pga = (ROOT / "pga_gas_optimizer" / "pga_runner.mjs").read_text(encoding="utf-8")
    chains = re.search(r"DEFAULT_CHAINS = Object\.freeze\(\[([0-9, ]+)\]\)", pga).group(1).replace(" ", "")
    assert env["PGA_CHAINS"] == "${PGA_CHAINS:-%s}" % chains
    assert chains.split(",") == ["999", "43114", "196", "14", "9745", "1", "8453", "42161"]
    per_chain = ("PGA_RPC_URLS", "PGA_WS_URLS", "PGA_NATIVE_USD_MICROS")              # read per chain id by loadConfig: k("<NAME>") = <NAME>_<id>
    for name in per_chain:
        assert f'k("{name}")' in pga, name
    # W69: every per-chain value (and the Arbitrum Timeboost reserve, empty = UNVERIFIED) reaches the bot through env_file: deploy/.env,
    # never a hand-kept `${NAME:-}` forward, which blanked a value set in the secrets file (tests/node/w69_env_forwarding_chain.test.mjs)
    assert not {k for k in env if re.fullmatch(r"PGA_[A-Z_]+_\d+", k)}
    assert "PGA_ARB_EXPRESS_LANE_RESERVE_WEI" not in env
    assert "env.PGA_ARB_EXPRESS_LANE_RESERVE_WEI" in pga and "!reserveRaw" in pga
    # host identity: never a shared default (tests/test_deploy_server.py), so it falls back to this server's own APEX_HOST_ID
    assert env["APEX_FLEET_HOST_ID"] == "${APEX_FLEET_HOST_ID:-${APEX_HOST_ID}}" and "APEX_HOST_ID:-" not in COMPOSE.read_text(encoding="utf-8")
    assert _interpolate(env["APEX_FLEET_HOST_ID"], {"APEX_HOST_ID": "eu-sol-1"}) == "eu-sol-1"
    assert _interpolate(env["APEX_FLEET_HOST_ID"], {"APEX_HOST_ID": "tokyo-1", "APEX_FLEET_HOST_ID": "tokyo-mev-a"}) == "tokyo-mev-a"
    assert env["APEX_FLEET_METRICS_PORT"] == "${APEX_FLEET_METRICS_PORT:-9464}" and env["NODE_ENV"] == "production"


def _docker_compose() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "compose", "version"], capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@pytest.mark.skipif(not _docker_compose(), reason="docker compose is not installed here")
def test_docker_compose_resolves_the_fleet_disarmed_and_pins_the_master_switch(tmp_path: Path) -> None:
    secrets = tmp_path / "mev-fleet.env"
    secrets.write_text("APEX_FLEET_LIVE_ARMED=1\nAPEX_FLEET_HOST_ID=from-env-file\n", encoding="utf-8")
    base = {k: v for k, v in os.environ.items() if "ARMED" not in k.upper() and not k.startswith(("APEX_FLEET", "PGA_"))}

    def fleet_env(extra: dict[str, str]) -> dict[str, str]:
        r = subprocess.run(["docker", "compose", "-f", str(COMPOSE), "--profile", "fleet", "config", "--format", "json"],
                           capture_output=True, text=True, timeout=120, env={**base, "APEX_HOST_ID": "tokyo-test", **extra})
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)["services"]["fleet-supervisor"]["environment"]

    clean = fleet_env({"APEX_FLEET_ENV_FILE": str(tmp_path / "absent.env")})     # optional: a missing file never blocks the start
    assert all(v == "0" for k, v in clean.items() if "ARMED" in k) and clean["APEX_FLEET_HOST_ID"] == "tokyo-test"
    armed = fleet_env({"APEX_FLEET_ENV_FILE": str(secrets), "APEX_MEV_LIVE_ARMED": "1", "APEX_FLEET_LIVE_ARMED": "1"})
    assert armed["APEX_FLEET_LIVE_ARMED"] == "0" and armed["APEX_MEV_LIVE_ARMED"] == "1" and armed["SUI_MEV_LIVE_ARMED"] == "0"
    assert armed["APEX_FLEET_HOST_ID"] == "tokyo-test"                              # environment: wins over the env file


# ---------------------------------------------------------------------------------- the /health healthcheck against the real supervisor server
HARNESS = """
import fs from "node:fs";
import { pathToFileURL } from "node:url";
const [supervisorPath, scenarioPath] = process.argv.slice(2);
const sup = await import(pathToFileURL(supervisorPath).href);
const srv = await sup.startMetricsServer({ supervisor: () => JSON.parse(fs.readFileSync(scenarioPath, "utf8")), host: "127.0.0.1", port: 0 });
process.stdout.write(`${srv.port}\\n`);
process.stdin.resume();
process.stdin.on("end", () => srv.close().then(() => process.exit(0)));
"""


def _snapshot(bots: dict[str, str], *, sup_state: str = "RUNNING", breached: tuple[str, ...] = ()) -> dict[str, Any]:
    """A FleetSupervisor.snapshot()-shaped status: every bot not named is DISABLED (not on this host)."""
    states = {b["id"]: "DISABLED" for b in _fleet()} | bots
    summary: dict[str, int] = {}
    for st in states.values():
        summary[st] = summary.get(st, 0) + 1
    return {
        "schema": "apex.fleet_supervisor.status.v1",
        "supervisor": {"state": sup_state, "profile": "tokyo-mev", "heartbeat_ms": int(time.time() * 1000), "fleet_live_armed": False},
        "global_halt": {"present": sup_state == "GLOBAL_HALTED"},
        "gas_watchdog": {"breached_bots": sorted(breached), "advisory": False, "missing_telemetry_bots": []},
        "summary": summary,
        "bots": {bid: {"state": st, "host_profile": "tokyo", "gas_asset": "ETH", "live_armed_effective": "0", "total_starts": 1, "total_failures": 0,
                       "gas_watchdog": {"status": "GAS_FLOOR_BREACHED", "ok": False, "breached": True} if bid in breached else None}
                 for bid, st in states.items()},
    }


TOKYO3 = ("mev_bot", "pga_gas_optimizer", "hypercore_evm_arb")
SCENARIOS = (
    ("healthy", _snapshot(dict.fromkeys(TOKYO3, "RUNNING")), 0),
    ("one bot restarting", _snapshot({"mev_bot": "RUNNING", "pga_gas_optimizer": "BACKOFF", "hypercore_evm_arb": "RUNNING"}), 0),
    ("not deployed is not required", _snapshot({**dict.fromkeys(TOKYO3, "RUNNING"), "sol_jito_bot": "NOT_DEPLOYED"}), 0),
    ("GLOBAL_HALT", _snapshot(dict.fromkeys(TOKYO3, "GLOBAL_HALTED"), sup_state="GLOBAL_HALTED"), 1),
    ("crash loop", _snapshot({"mev_bot": "RUNNING", "pga_gas_optimizer": "QUARANTINED", "hypercore_evm_arb": "RUNNING"}), 1),
    ("gas floor breach", _snapshot({"mev_bot": "BOT_HALTED", "pga_gas_optimizer": "RUNNING", "hypercore_evm_arb": "RUNNING"}, breached=("mev_bot",)), 1),
    ("halt not yet cleared", _snapshot({"mev_bot": "BOT_HALTED", "pga_gas_optimizer": "RUNNING", "hypercore_evm_arb": "RUNNING"}), 1),
    ("nothing running", _snapshot(dict.fromkeys(TOKYO3, "BACKOFF")), 1),
    ("supervisor stopping", _snapshot(dict.fromkeys(TOKYO3, "RUNNING"), sup_state="STOPPING"), 1),
)


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_compose_fleet_healthcheck_parses_the_real_supervisor_health_json(tmp_path: Path) -> None:
    hc = _fleet_service()["healthcheck"]
    assert hc["test"][:3] == ["CMD", "node", "-e"] and hc["interval"] and hc["retries"] and hc["start_period"]
    code = hc["test"][-1]
    for needle in ("state/paper/fleet_supervisor_status.json", "heartbeat_ms", "/health", "APEX_FLEET_METRICS_PORT", "apex.fleet_supervisor.health.v1"):
        assert needle in code, needle
    assert "apex.fleet_supervisor.health.v1" in SUPERVISOR.read_text(encoding="utf-8")
    harness, scenario = tmp_path / "harness.mjs", tmp_path / "scenario.json"
    harness.write_text(HARNESS, encoding="utf-8")
    status = tmp_path / "state" / "paper" / "fleet_supervisor_status.json"
    status.parent.mkdir(parents=True)
    scenario.write_text(json.dumps(SCENARIOS[0][1]), encoding="utf-8")
    proc = subprocess.Popen([NODE, str(harness), str(SUPERVISOR), str(scenario)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        port = int(proc.stdout.readline())

        def probe(port_: int = port) -> subprocess.CompletedProcess:
            return subprocess.run([NODE, "-e", code], cwd=str(tmp_path), capture_output=True, text=True, timeout=30,
                                  env={**os.environ, "APEX_FLEET_METRICS_PORT": str(port_)})

        for label, snap, want in SCENARIOS:
            # SCENARIOS are built at import; under a long parallel run their heartbeat is minutes old by now (Linux CI, W65 #637)
            snap = {**snap, "supervisor": {**snap["supervisor"], "heartbeat_ms": int(time.time() * 1000)}}
            scenario.write_text(json.dumps(snap), encoding="utf-8")
            status.write_text(json.dumps(snap), encoding="utf-8")
            r = probe()
            assert r.returncode == want, (label, r.stdout, r.stderr)
            assert (want == 0) == ("unhealthy:" not in r.stdout), (label, r.stdout)
        # the status file is the tick loop's own heartbeat: stale, missing or corrupt is unhealthy even with a healthy /health
        scenario.write_text(json.dumps(_snapshot(dict.fromkeys(TOKYO3, "RUNNING"))), encoding="utf-8")
        stale = _snapshot(dict.fromkeys(TOKYO3, "RUNNING"))
        stale["supervisor"]["heartbeat_ms"] -= 300_000
        status.write_text(json.dumps(stale), encoding="utf-8")
        assert probe().returncode == 1
        status.write_text("{broken", encoding="utf-8")
        assert probe().returncode == 1
        status.unlink()
        assert probe().returncode == 1
        status.write_text(json.dumps(_snapshot(dict.fromkeys(TOKYO3, "RUNNING"))), encoding="utf-8")   # a fresh heartbeat (W65 #637)
        assert probe().returncode == 0
    finally:
        proc.stdin.close()
        proc.wait(timeout=15)
    # nothing listening, or something that is not the supervisor's /health on the port
    assert probe(port).returncode == 1

    class _NotTheSupervisor(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = b'{"ok": true, "status": "HEALTHY"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _NotTheSupervisor)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        assert probe(srv.server_address[1]).returncode == 1
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)


# ---------------------------------------------------------------------------------- null gas telemetry (review P0): a disarmed fleet stays healthy
GAS_HARNESS = """
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { execFile } from "node:child_process";
import { pathToFileURL } from "node:url";

const [root, hcFile] = process.argv.slice(2);
const hcCode = fs.readFileSync(hcFile, "utf8");
const imp = (rel) => import(pathToFileURL(path.join(root, rel)).href);
const fleet = await imp("deploy/fleet_supervisor.mjs");
const out = { producers: {}, direct: {}, read: {}, e2e: {} };

// The disarmed payloads exactly as their producers build them: no operator configured, so no RPC call and no reading.
let mevGas = { operatorBalanceWei: null, gasObservedAtMs: null };
try {
  mevGas = await (await imp("mev_bot/hyperevm_common.mjs")).readOperatorGas(null, undefined, Date.now);
  out.producers.mev_bot = "readOperatorGas";
} catch {
  out.producers.mev_bot = "literal";                  // mev_bot/node_modules (ethers) not installed here
}
const probe = await (await imp("hypercore_evm_arb/hypercore_arb_runner.mjs")).probeOperatorBalance(null, {});
out.producers.hypercore_evm_arb = probe.reason;
const PAYLOADS = {
  mev_bot: mevGas,
  hypercore_evm_arb: { operatorBalanceWei: probe.ok ? probe.operatorBalanceWei : null, nativeBalanceBase: probe.ok ? probe.nativeBalanceBase : null },
};
out.payloads = PAYLOADS;

// 1. evaluateGasFloor
const now = Date.now();
const HYPE = { id: "mev_bot", gasAsset: "HYPE" };
const ev = (t, liveArmed) => fleet.evaluateGasFloor(HYPE, t, { liveArmed, now });
for (const [id, p] of Object.entries(PAYLOADS)) {
  out.direct[`${id}_disarmed`] = ev(p, false);
  out.direct[`${id}_armed`] = ev(p, true);
}
for (const [name, v] of [["abc", "abc"], ["minus_one", "-1"], ["nan", NaN], ["negative", -5], ["fraction", 1.5], ["object", {}]]) {
  out.direct[`garbage_${name}_disarmed`] = ev({ operatorBalanceWei: v, gasObservedAtMs: now }, false);
  out.direct[`garbage_${name}_armed`] = ev({ operatorBalanceWei: v, gasObservedAtMs: now }, true);
}
out.direct.valid_armed = ev({ operatorBalanceWei: "600000000000000000", gasObservedAtMs: now }, true);
out.direct.valid_armed_no_timestamp = ev({ operatorBalanceWei: "600000000000000000", gasObservedAtMs: null }, true);
out.direct.below_floor_armed = ev({ operatorBalanceWei: "100", gasObservedAtMs: now }, true);
out.direct.null_asset_fields_disarmed = ev({ gas_balances: { HYPE: null }, HYPE: null }, false);
out.direct.null_asset_fields_armed = ev({ gas_balances: { HYPE: null }, HYPE: null }, true);

// 2. readGasTelemetry and 3. end to end: a real supervisor, child bots writing the payloads, the real /health and the compose healthcheck
const FAST = { tickMs: 25, gracefulStopMs: 1200, crashWindowMs: 3600000, maxCrashesInWindow: 100, backoffBaseMs: 40, backoffMaxMs: 160,
  stableRunMs: 600000, heartbeatStaleMs: 600000, heartbeatGraceMs: 500, statusIntervalMs: 40, eventsMaxBytes: 1048576, eventsKeep: 2, onceTimeoutMs: 15000 };
const botScript = (payload) => `
const fs = require("fs"), path = require("path");
const d = process.env.APEX_FLEET_STATE_DIR;
fs.mkdirSync(d, { recursive: true });
const st = path.join(d, "keeper_status.json");
// Atomic (temp + rename), as every production bot writes its status. A plain writeFileSync truncates first, and the supervisor's
// 25 ms tick then read an empty file now and then: "no reading", so disarmed_garbage flapped back to HEALTHY (CI, 2026-12-06).
const beat = () => {
  try {
    fs.writeFileSync(st + ".tmp", JSON.stringify(Object.assign({ heartbeat_ms: Date.now() }, ${JSON.stringify(payload)})));
    fs.renameSync(st + ".tmp", st);
  } catch {}                                          // Windows: a rename over a file the supervisor is reading; the next beat lands
};
beat();
setInterval(() => { beat(); if (fs.existsSync(path.join(d, "HALT"))) process.exit(3); }, 30);
`;
const fakeBot = (id, payload) => ({ id, label: id, gasAsset: "HYPE", command: process.execPath, args: ["-e", botScript(payload)],
  onceArgs: ["-e", botScript(payload)], statusFile: "keeper_status.json", liveArmedKey: `${id.toUpperCase()}_LIVE_ARMED` });
const cleanEnv = (extra) => {
  const env = {};
  for (const [k, v] of Object.entries(process.env)) if (!/ARMED$/i.test(k) && !k.startsWith("APEX_FLEET_")) env[k] = v;
  return { ...env, ...extra };
};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function waitFor(fn, what) {
  const end = Date.now() + 20000;
  for (;;) {
    let ok = false;
    try { ok = fn(); } catch { ok = false; }
    if (ok) return;
    if (Date.now() > end) throw new Error(`timed out waiting for ${what}`);
    await sleep(25);
  }
}
const getHealth = (port) => new Promise((resolve, reject) => {
  http.get({ host: "127.0.0.1", port, path: "/health" }, (res) => {
    let b = "";
    res.setEncoding("utf8");
    res.on("data", (c) => { b += c; });
    res.on("end", () => resolve({ status: res.statusCode, body: JSON.parse(b) }));
  }).on("error", reject);
});
const runHealthcheck = (cwd, port) => new Promise((resolve) => {
  execFile(process.execPath, ["-e", hcCode], { cwd, timeout: 30000, env: { ...process.env, APEX_FLEET_METRICS_PORT: String(port) } },
    (err, stdout) => resolve({ code: err ? (typeof err.code === "number" ? err.code : 1) : 0, out: String(stdout).trim() }));
});
function setup(payloads, { armed = false } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w58-gas-"));
  const ids = Object.keys(payloads);
  for (const id of ids) {                             // the status as left by the bot's first scan cycle
    const d = path.join(dir, "state", "paper", id);
    fs.mkdirSync(d, { recursive: true });
    fs.writeFileSync(path.join(d, "keeper_status.json"), JSON.stringify({ heartbeat_ms: Date.now(), ...payloads[id] }));
  }
  const cfg = fleet.resolveConfig({ root: dir, fleet: ids.map((id) => fakeBot(id, payloads[id])), tunables: FAST,
    bots: armed ? Object.fromEntries(ids.map((id) => [id, { allowLive: true }])) : undefined });
  const env = cleanEnv(armed ? { APEX_FLEET_LIVE_ARMED: "1", ...Object.fromEntries(ids.map((id) => [`${id.toUpperCase()}_LIVE_ARMED`, "1"])) } : {});
  return { dir, ids, sup: new fleet.FleetSupervisor({ cfg, env, lock: false }) };
}

{
  const { dir, sup } = setup(PAYLOADS);
  out.read.null_only = sup.readGasTelemetry(sup.bots.get("mev_bot"));
  fs.writeFileSync(path.join(dir, "state", "paper", "gas_balances.json"), JSON.stringify({ mev_bot: { operatorBalanceWei: "700000000000000000", observedAtMs: now } }));
  out.read.falls_through_to_shared_file = sup.readGasTelemetry(sup.bots.get("mev_bot"));
  fs.writeFileSync(path.join(dir, "state", "paper", "mev_bot", "keeper_status.json"), JSON.stringify({ operatorBalanceWei: "800000000000000000", gasObservedAtMs: now }));
  out.read.real_reading = sup.readGasTelemetry(sup.bots.get("mev_bot"));
  await sup.shutdown("test");
  try { fs.rmSync(dir, { recursive: true, force: true }); } catch {}
}

const SCENARIOS = {
  disarmed_null: [PAYLOADS, false],
  armed_null: [PAYLOADS, true],
  disarmed_garbage: [{ ...PAYLOADS, mev_bot: { operatorBalanceWei: "abc", gasObservedAtMs: null } }, false],
};
for (const [name, [payloads, armed]] of Object.entries(SCENARIOS)) {
  const { dir, ids, sup } = setup(payloads, { armed });
  const srv = await fleet.startMetricsServer({ supervisor: sup, port: 0 });
  try {
    sup.start();
    await waitFor(() => ids.every((id) => sup.bots.get(id).gasWatchdog) && fs.existsSync(path.join(dir, "state", "paper", "fleet_supervisor_status.json")), `${name} gas`);
    if (!armed) await waitFor(() => ids.every((id) => sup.bots.get(id).state === "RUNNING"), `${name} running`);
    await sleep(200);                                  // a few more ticks: children rewrote their status, gas re-evaluated, status file rewritten
    const health = await getHealth(srv.port);
    const hc = await runHealthcheck(dir, srv.port);
    out.e2e[name] = {
      http: health.status, ok: health.body.ok, status: health.body.status, breached: health.body.gas_floor_breached,
      gas: Object.fromEntries(ids.map((id) => [id, health.body.bots[id].gas_status])),
      states: Object.fromEntries(ids.map((id) => [id, health.body.bots[id].state])),
      healthcheck: hc.code, healthcheck_out: hc.out,
    };
  } finally {
    await srv.close();
    await sup.shutdown("test");
    try { fs.rmSync(dir, { recursive: true, force: true }); } catch {}
  }
}
console.log(JSON.stringify(out));
process.exit(0);
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_null_gas_telemetry_keeps_a_disarmed_fleet_healthy_and_fails_closed_when_armed(tmp_path: Path) -> None:
    # the payloads below are the producers' own: with no operator they write nulls, never a number
    assert "return { operatorBalanceWei: null, gasObservedAtMs: null };" in (ROOT / "mev_bot" / "hyperevm_common.mjs").read_text(encoding="utf-8")
    assert "...state.operatorGas" in (ROOT / "mev_bot" / "keeper_engine.mjs").read_text(encoding="utf-8")
    (tmp_path / "healthcheck.js").write_text(_fleet_service()["healthcheck"]["test"][-1], encoding="utf-8")
    (tmp_path / "gas_harness.mjs").write_text(GAS_HARNESS, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.upper().endswith("ARMED") and not k.startswith("APEX_FLEET_")}
    r = subprocess.run([NODE, str(tmp_path / "gas_harness.mjs"), str(ROOT), str(tmp_path / "healthcheck.js")],
                       capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["producers"]["hypercore_evm_arb"] == "OPERATOR_ADDRESS_NOT_CONFIGURED"
    assert out["producers"]["mev_bot"] in ("readOperatorGas", "literal")
    assert out["payloads"] == {"mev_bot": {"operatorBalanceWei": None, "gasObservedAtMs": None},
                               "hypercore_evm_arb": {"operatorBalanceWei": None, "nativeBalanceBase": None}}
    d = out["direct"]
    for bot in ("mev_bot", "hypercore_evm_arb"):                                  # null = no reading: never a breach while disarmed ...
        assert (d[f"{bot}_disarmed"]["status"], d[f"{bot}_disarmed"]["ok"], d[f"{bot}_disarmed"]["breached"]) == ("UNREPORTED_PAPER", True, False)
        assert (d[f"{bot}_armed"]["status"], d[f"{bot}_armed"]["breached"]) == ("MISSING_TELEMETRY_FAIL_CLOSED", True)    # ... always one when armed
    garbage = {k: v for k, v in d.items() if k.startswith("garbage_")}
    assert len(garbage) == 12 and all((v["status"], v["breached"]) == ("INVALID_TELEMETRY_FAIL_CLOSED", True) for v in garbage.values()), garbage
    assert d["valid_armed"]["status"] == "OK" and d["valid_armed_no_timestamp"]["status"] == "MISSING_TELEMETRY_FAIL_CLOSED"
    assert d["below_floor_armed"]["status"] == "GAS_FLOOR_BREACHED"
    assert d["null_asset_fields_disarmed"]["status"] == "UNREPORTED_PAPER" and d["null_asset_fields_armed"]["status"] == "MISSING_TELEMETRY_FAIL_CLOSED"
    rd = out["read"]
    assert rd["null_only"] is None                                                 # an all-null status holds no reading ...
    assert rd["falls_through_to_shared_file"]["operatorBalanceWei"] == "700000000000000000"   # ... so gas_balances.json is consulted
    assert rd["real_reading"]["operatorBalanceWei"] == "800000000000000000"
    e = out["e2e"]
    assert e["disarmed_null"]["http"] == 200 and e["disarmed_null"]["ok"] is True and e["disarmed_null"]["status"] == "HEALTHY"
    assert e["disarmed_null"]["breached"] == [] and set(e["disarmed_null"]["gas"].values()) == {"UNREPORTED_PAPER"}
    assert set(e["disarmed_null"]["states"].values()) == {"RUNNING"} and e["disarmed_null"]["healthcheck"] == 0, e["disarmed_null"]
    assert e["armed_null"]["http"] == 503 and e["armed_null"]["status"] == "GAS_FLOOR_BREACHED" and e["armed_null"]["healthcheck"] == 1
    assert set(e["armed_null"]["gas"].values()) == {"MISSING_TELEMETRY_FAIL_CLOSED"} and set(e["armed_null"]["states"].values()) == {"BOT_HALTED"}
    assert e["disarmed_garbage"]["http"] == 503 and e["disarmed_garbage"]["healthcheck"] == 1 and e["disarmed_garbage"]["breached"] == ["mev_bot"]
    assert e["disarmed_garbage"]["gas"] == {"mev_bot": "INVALID_TELEMETRY_FAIL_CLOSED", "hypercore_evm_arb": "UNREPORTED_PAPER"}


# ================================================================================== 4. deploy/systemd/*.service
def _unit(path: Path) -> dict[str, dict[str, list[str]]]:
    raw = path.read_bytes()
    assert b"\r" not in raw and raw.endswith(b"\n"), f"{path.name}: LF line endings only"
    sections: dict[str, dict[str, list[str]]] = {}
    current: dict[str, list[str]] = {}
    for line in raw.decode("utf-8").splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if text.startswith("[") and text.endswith("]"):
            current = sections.setdefault(text[1:-1], {})
            continue
        key, _, value = text.partition("=")
        current.setdefault(key, []).append(value)
    return sections


SERVICES = sorted(p.name for p in SYSTEMD.glob("*.service"))


@pytest.mark.parametrize("name", SERVICES)
def test_systemd_units_find_node_like_setup_tokyo_vps_and_are_hardened(name: str) -> None:
    script = SETUP_VPS.read_text(encoding="utf-8")
    assert 'ln -sf "/opt/node/current/bin/$b" "/usr/local/bin/$b"' in script and '"$(/usr/local/bin/node -v)"' in script
    svc = _unit(SYSTEMD / name)["Service"]
    env = svc.get("Environment", [])
    assert "PATH=/usr/local/bin:/usr/bin:/bin" in env                               # /usr/local/bin first: where setup_tokyo_vps.sh links node
    assert "APEX_FLEET_HOST_ID=%H" in env
    for key in ("NoNewPrivileges", "PrivateTmp"):
        assert svc[key] in (["yes"], ["true"]), (name, key)
    users = {"apex-mev-fleet.service": "apex-mev", "apex-telegram-killswitch.service": "apex-telegram",
             "apex-frontier-refresh.service": "apex-frontier"}
    assert svc["ProtectSystem"] == ["strict"] and svc["User"] == [users[name]] and svc["CapabilityBoundingSet"] == [""]
    assert svc["KillSignal"] == ["SIGTERM"] and svc["TimeoutStopSec"] == ["30"]
    state_path = "/home/apex/apex-trading-system/state"
    assert (state_path if name == "apex-frontier-refresh.service" else state_path + "/paper") in svc["ReadWritePaths"]
    for key, values in svc.items():
        if key.startswith("Exec"):
            for v in values:
                assert "/usr/bin/node" not in v and "/usr/local/bin/node" not in v, (name, key, v)
                if re.search(r"(^|/|\s)node(\s|$)", v):
                    assert v.startswith("/usr/bin/env node "), (name, key, v)
    for f in svc.get("EnvironmentFile", []):                                       # optional, root-owned, outside the checkout, never a glob
        assert f.startswith("-/etc/apex/") and f.endswith(".env") and "*" not in f and "/home/" not in f, (name, f)
    if svc["Type"] == ["simple"]:
        assert svc["Restart"] == ["on-failure"] and svc["RestartSec"] == ["5"], name
    assert not any("ARMED" in v and not v.endswith("=0") for v in env), name


def test_fleet_and_killswitch_units_run_the_supervisor_and_document_multi_host_halt() -> None:
    fleet = _unit(SYSTEMD / "apex-mev-fleet.service")["Service"]
    assert fleet["ExecStart"] == ["/usr/bin/env node deploy/fleet_supervisor.mjs --run"]
    assert fleet["EnvironmentFile"] == ["-/etc/apex/fleet.env", "-/etc/apex/mev-fleet.env"]
    assert "APEX_FLEET_LIVE_ARMED=0" in fleet["Environment"] and fleet["RestartPreventExitStatus"] == ["2 3"]
    for name in ("apex-mev-fleet.service", "apex-telegram-killswitch.service"):
        text = (SYSTEMD / name).read_text(encoding="utf-8")
        for needle in ("Multi-host /halt", "GLOBAL_HALT", "getUpdates", "APEX_FLEET_HOST_ID=%H"):
            assert needle in text, (name, needle)
    assert "never stops another VPS" in (SYSTEMD / "apex-mev-fleet.service").read_text(encoding="utf-8")
    assert "OWN bot token" in (SYSTEMD / "apex-telegram-killswitch.service").read_text(encoding="utf-8")


# ================================================================================== 5. sealed kit + lane
def test_the_sealed_launch_kit_is_untouched() -> None:
    lock = json.loads((ROOT / "mev_bot" / "launch_lock.json").read_text(encoding="utf-8"))
    sealed = _sealed_files()
    assert lock["lockedFileCount"] == 18 and sorted(lock["files"]) == sorted(sealed)
    for rel in sealed:                                                              # verify_launch_lock.mjs's own hash: sha256 of the LF-normalised text
        text = (ROOT / rel).read_text(encoding="utf-8").replace("\r\n", "\n")
        assert hashlib.sha256(text.encode("utf-8")).hexdigest() == lock["files"][rel], rel
    if NODE:
        r = subprocess.run([NODE, str(ROOT / "mev_bot" / "verify_launch_lock.mjs")], capture_output=True, text=True, timeout=60)
        assert r.returncode == 0 and "18/18" in r.stdout, r.stdout + r.stderr


CHANGED = (
    ".dockerignore", "deploy/Dockerfile", "deploy/compose.yml", "deploy/fleet_supervisor.mjs", "deploy/systemd/apex-mev-fleet.service",
    "deploy/systemd/apex-telegram-killswitch.service", "deploy/systemd/apex-frontier-refresh.service", "docs/LEAN_PRO_GOLIVE_RUNBOOK.md",
    "tests/test_wave58_deploy_hardening.py", "tests/test_wave57_deploy_kit_hardening.py", "tests/test_deploy_server.py",
    "tests/test_wave44b_telegram_11bot_and_deploy_profiles.py", "tests/test_wave49_s7a_vps_tradeplan_saas_sdk.py",
)


def test_this_change_set_is_pure_lane_b_and_leaves_the_lane_a_fleet_tests_alone() -> None:
    res = LG.evaluate_paths(CHANGED, pr_labels=["lane-b"], require_lane_b_label=True)
    assert res["ok"] is True and res["verdict"] == "PASS_LANE_B" and res["lane_a_files"] == []
    assert LG.evaluate_paths(CHANGED, pr_labels=[], require_lane_b_label=True)["verdict"] == "FAIL_MISSING_LANE_B_LABEL"
    mixed = LG.evaluate_paths([*CHANGED, "deploy/test/soak_all_bots.test.mjs"], pr_labels=["lane-b"], require_lane_b_label=True)
    assert mixed["verdict"] == "FAIL_MIXED_A+B"

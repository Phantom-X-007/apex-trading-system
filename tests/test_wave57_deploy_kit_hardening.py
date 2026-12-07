"""Wave 57 Batch A1 (Pure Lane A) — Deploy Kit, Docker/Compose/Systemd, Wheel, Drive Mirror & Launcher Hardening tests.

Strictly offline, read-only against repo state, zero live orders, zero secrets:
  1. Moby `.dockerignore` matcher verifying every non-`--from` COPY source in `deploy/Dockerfile`
     is admitted while Cargo `target/`, `state/`, `.env`, and keys stay excluded.
  2. `deploy/Dockerfile` copies `rust/apex-napi/fleet_twins.mjs` (matching static import in `index.mjs`)
     and pins every `FROM` image without `:latest`.
  3. `deploy/compose.yml` commercial-terminal (`app` + `caddy-terminal`, upstream from `APEX_APP_PORT`,
     fail-closed empty/loopback `APEX_TERMINAL_ORIGIN_HOST`), strict `fleet-supervisor` mount isolation
     (Wave 58 S1-D: the 11 bots, shared deploy files, contracts and rust/apex-napi baked into the `fleet` image; ONLY
     `state/paper` mounted, rw), external `env_file:` for telegram & testnet secrets, approved HyperEVM/PGA/HyperCore RPC
     env vars with every `*_ARMED` flag `"0"` by default (master pinned), and behavioral tests for the `app` and
     `telegram-killswitch` healthchecks.
  4. `deploy/systemd/` hardening (`apex-mev-fleet.service` ReadOnlyPaths `state/mainnet`, Python units
     `ExecStartPre` `.venv/bin/python` check) and doc alignment (`deploy/README.md`,
     `deploy/COMMERCIAL_TERMINAL_DEPLOYMENT.md`, `deploy/README_VPS_FLEET.md`).
  5. `deploy/tomorrow_golive_launch.mjs` Phase 4 Solana relay benchmark path existence.
  6. `APEX Control Center.bat` shared `scripts/python_path.ps1` resolution & early crash capture.
  7. `pyproject.toml` + `apex/cli.py` `apex --open` routing & wheel `apex/app/static/**` package data.
  8. `scripts/mirror_brain_to_drive.ps1` strict docs-only (`*.md`/`*.txt`) allowlist & reparse-point refusal.
  9. `deploy/windows/apex_preflight_health.ps1` positional `state/ledger` arg for `apex.fund.ledger_verify`.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

from apex import cli as apex_cli
from apex.app import server as app_server
from apex.fund import ledger_verify
from scripts import verify_image_pins as VIP

ROOT = Path(__file__).resolve().parents[1]
PWSH = shutil.which("powershell.exe") or shutil.which("pwsh")
SH = shutil.which("sh") or (r"C:\Program Files\Git\bin\sh.exe" if Path(r"C:\Program Files\Git\bin\sh.exe").is_file() else None)
NODE = shutil.which("node")


# ============================================================================
# 1. Exact Moby `.dockerignore` pattern matcher (`deploy-kit-01`)
# ============================================================================
def _moby_pattern_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate one cleaned Moby `.dockerignore` glob pattern to an anchored regex."""
    i, n = 0, len(pattern)
    out = ["^"]
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                i += 2
                if i < n and pattern[i] == "/":
                    # `**/` matches zero or more leading path segments
                    out.append("(?:.*/)?")
                    i += 1
                else:
                    out.append(".*")
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pattern[j] in ("!", "^"):
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(ch))
                i += 1
            else:
                cls = pattern[i + 1 : j]
                if cls.startswith("!"):
                    cls = "^" + cls[1:]
                out.append("[" + cls + "]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def _load_dockerignore_rules(path: Path) -> list[tuple[bool, str, re.Pattern[str]]]:
    """Parse `.dockerignore` into `(is_exclusion, cleaned_pattern, compiled_regex)`."""
    rules: list[tuple[bool, str, re.Pattern[str]]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        exclusion = False
        if line.startswith("!"):
            exclusion = True
            line = line[1:].strip()
        line = line.strip("/")
        if not line:
            continue
        rules.append((exclusion, line, _moby_pattern_to_regex(line)))
    return rules


def _moby_is_ignored(rel_path: str, rules: list[tuple[bool, str, re.Pattern[str]]]) -> bool:
    """Evaluate Moby `MatchesOrParentMatches` (last matching rule wins, checking path and all parent prefixes)."""
    norm = rel_path.replace("\\", "/").strip("/")
    parts = norm.split("/")
    prefixes = ["/".join(parts[:k]) for k in range(1, len(parts) + 1)]
    ignored = False
    for exclusion, _raw, rx in rules:
        if any(rx.match(p) for p in prefixes):
            ignored = not exclusion
    return ignored


def _dockerfile_context_copy_sources(dockerfile: Path) -> list[str]:
    """Return every source path from `COPY`/`ADD` instructions without `--from=`."""
    sources: list[str] = []
    buf = ""
    for raw in dockerfile.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            buf += line[:-1] + " "
            continue
        inst = (buf + line).strip()
        buf = ""
        upper = inst.upper()
        if not (upper.startswith("COPY ") or upper.startswith("ADD ")):
            continue
        tokens = inst.split()[1:]
        if any(t.startswith("--from=") for t in tokens):
            continue
        non_flags = [t for t in tokens if not t.startswith("--")]
        # Last token is the container destination; everything before it is a build-context source.
        sources.extend(non_flags[:-1])
    return sources


def test_dockerignore_admits_all_dockerfile_copy_sources_and_excludes_target_state_secrets() -> None:
    dockerignore = ROOT / ".dockerignore"
    dockerfile = ROOT / "deploy" / "Dockerfile"
    rules = _load_dockerignore_rules(dockerignore)
    raw_lines = [ln.strip() for ln in dockerignore.read_text(encoding="utf-8").splitlines() if ln.strip()]

    # Explicitly allowlists rust, apex-core, apex-napi after !pyproject.toml and excludes rust/**/target
    assert raw_lines.index("!pyproject.toml") < raw_lines.index("!rust")
    assert "!rust/apex-core" in raw_lines and "!rust/apex-napi" in raw_lines
    assert "rust/**/target" in raw_lines

    copy_sources = _dockerfile_context_copy_sources(dockerfile)
    assert "rust/apex-core" in copy_sources and "rust/apex-napi" in copy_sources
    for src in copy_sources:
        assert not _moby_is_ignored(src, rules), f"Dockerfile COPY source {src!r} is excluded by .dockerignore"

    # Concrete files needed for the multi-stage Rust + Python build must be admitted
    admitted = (
        "rust",
        "rust/apex-core/Cargo.toml",
        "rust/apex-core/src/lib.rs",
        "rust/apex-napi/Cargo.toml",
        "rust/apex-napi/Cargo.lock",
        "rust/apex-napi/src/lib.rs",
        "rust/apex-napi/index.mjs",
        "rust/apex-napi/fleet_twins.mjs",
        "apex/app/server.py",
        "apex/app/static/v2/index.html",
        "configs/xauusd.yaml",
        "scripts/hl_tick.py",
        "scripts/prune_data.py",
        "deploy/requirements.txt",
        "requirements.lock",
        "pyproject.toml",
    )
    for rel in admitted:
        assert not _moby_is_ignored(rel, rules), f"expected build context to admit {rel!r}"

    # Cargo build artifacts, state, secrets, keys, tests, and unrelated rust files must stay excluded
    excluded = (
        "rust/apex-core/target",
        "rust/apex-core/target/release/libapex_core.rlib",
        "rust/apex-napi/target/release/libapex_napi.so",
        "rust/target/debug/build.out",
        "rust/apex-napi/apex_napi.node",
        "rust/.env",
        "rust/other_crate/Cargo.toml",
        "state/mainnet/ARMED",
        "state/mainnet/arm.key",
        "state/app/token",
        "deploy/.env",
        ".env",
        "apex/.env",
        "apex/.env.local",
        "apex/leaked.key",
        "configs/cert.pem",
        "mev_bot/.env",
        "tests/test_wave57_deploy_kit_hardening.py",
        "apex/__pycache__/cli.cpython-313.pyc",
    )
    for rel in excluded:
        assert _moby_is_ignored(rel, rules), f"expected .dockerignore to exclude {rel!r}"


# ============================================================================
# 2. `deploy/Dockerfile` runtime `fleet_twins.mjs` & pinned tags (`deploy-kit-10`)
# ============================================================================
def test_dockerfile_copies_fleet_twins_and_refuses_latest_tags() -> None:
    dockerfile = ROOT / "deploy" / "Dockerfile"
    text = dockerfile.read_text(encoding="utf-8")
    assert "COPY --from=rust-builder /build/rust/apex-napi/fleet_twins.mjs ./rust/apex-napi/fleet_twins.mjs" in text

    # Every local `./...` static import in rust/apex-napi/index.mjs must be copied into the runtime stage
    napi_index = (ROOT / "rust" / "apex-napi" / "index.mjs").read_text(encoding="utf-8")
    local_imports = re.findall(r'from\s+["\']\./([^"\']+)["\']', napi_index)
    assert "fleet_twins.mjs" in local_imports
    for imp in local_imports:
        assert f"./rust/apex-napi/{imp}" in text, f"missing runtime COPY for rust/apex-napi/{imp}"

    # Every FROM base image must specify an explicit non-:latest tag (Wave 58 S1-D: five stages; `FROM node-runtime AS fleet-build`
    # builds on an earlier stage, not on a registry image)
    from_lines = [ln.strip() for ln in text.splitlines() if ln.strip().upper().startswith("FROM ")]
    stage_names = [ln.split()[-1] for ln in from_lines]
    assert stage_names == ["rust-builder", "node-runtime", "fleet-build", "fleet", "runtime"]
    for ln in from_lines:
        tokens = [t for t in ln.split()[1:] if not t.startswith("--")]
        image = tokens[0]
        if image in stage_names:
            continue
        assert ":" in image and not image.endswith(":latest"), f"unpinned or :latest base image: {ln}"

    assert VIP.verify(ROOT)["ok"] is True


# ============================================================================
# 3. `deploy/compose.yml` commercial-terminal, fleet isolation, env_file & healthchecks
# ============================================================================
def _load_compose() -> dict[str, Any]:
    return yaml.safe_load((ROOT / "deploy" / "compose.yml").read_text(encoding="utf-8"))


def test_compose_commercial_terminal_starts_app_and_rejects_empty_or_loopback_origin_host() -> None:
    doc = _load_compose()
    s = doc["services"]
    assert "commercial-terminal" in s["app"]["profiles"]
    assert "app" in (s["caddy-terminal"].get("depends_on") or {})
    env = s["caddy-terminal"]["environment"]
    assert env["APEX_TERMINAL_UPSTREAM"] == "${APEX_TERMINAL_UPSTREAM:-127.0.0.1:${APEX_APP_PORT:-8766}}"
    assert env["APEX_TERMINAL_ORIGIN_HOST"] == "${APEX_TERMINAL_ORIGIN_HOST:-}"

    guard = s["caddy-terminal"]["command"][-1]
    assert 'test -n "$$APEX_TERMINAL_DOMAIN"' in guard
    assert 'test -n "$$APEX_TERMINAL_ORIGIN_HOST"' in guard
    assert "127.*" in guard and "localhost" in guard

    if SH:
        script = guard.replace("$$", "$").replace(
            "exec caddy run --config /etc/caddy/Caddyfile --adapter caddyfile",
            "echo ALLOWED",
        )
        for domain, origin, expected_rc in (
            ("", "tokyo-1.tailnet.ts.net", 2),
            ("terminal.example.com", "", 2),
            ("terminal.example.com", "127.0.0.1", 2),
            ("terminal.example.com", "127.0.0.1:8766", 2),
            ("terminal.example.com", "localhost", 2),
            ("terminal.example.com", "LOCALHOST:8766", 2),
            ("terminal.example.com", "[::1]:8766", 2),
            ("terminal.example.com", "0.0.0.0:8766", 2),
            ("terminal.example.com", "tokyo-1.tailnet.ts.net", 0),
        ):
            r = subprocess.run(
                [SH, "-c", script],
                env={**os.environ, "APEX_TERMINAL_DOMAIN": domain, "APEX_TERMINAL_ORIGIN_HOST": origin},
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            assert r.returncode == expected_rc, (domain, origin, r.stdout, r.stderr)


def test_compose_fleet_supervisor_mount_isolation_and_rpc_env_mapping() -> None:
    s = _load_compose()["services"]
    fleet = s["fleet-supervisor"]
    vols = fleet["volumes"]

    # Must NEVER mount whole repo, whole state, state/mainnet, state/app, or deploy directory
    for forbidden_src in ("..", "../state", "../state/mainnet", "../state/app", "../deploy", "./.env"):
        assert not any(str(v).split(":")[0] == forbidden_src for v in vols), f"forbidden mount {forbidden_src}"

    # Wave 58 (S1-D): ../state/paper:/app/state/paper is the ONLY mount; the code comes from the `fleet` image, never a bind mount
    # (a ../mev_bot mount put mev_bot/.env, the hot key, in front of every spawned bot)
    assert vols == ["../state/paper:/app/state/paper"]
    assert fleet["build"]["target"] == "fleet"

    # Every one of the 11 bots in fleet_supervisor.mjs, the shared supervisor modules, contracts and rust/apex-napi are baked into that image
    sup_src = (ROOT / "deploy" / "fleet_supervisor.mjs").read_text(encoding="utf-8")
    bot_ids = re.findall(r'botSpec\(\{ id: "([a-z0-9_]+)"', sup_src)
    assert len(bot_ids) == 11
    dockerfile = (ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")
    fleet_stage = dockerfile.split(" AS fleet\n", 1)[1].split("\nFROM ", 1)[0]
    for bot_id in bot_ids:
        assert f"COPY {bot_id} ./{bot_id}" in fleet_stage or f"COPY --from=fleet-build /build/{bot_id} ./{bot_id}" in fleet_stage, bot_id
    for required in (
        "COPY deploy/fleet_supervisor.mjs deploy/multichain_route_cache_engine.mjs deploy/multiregion_vps_orchestrator.mjs ./deploy/",
        "COPY --from=rust-builder /build/rust/apex-napi/index.mjs ./rust/apex-napi/index.mjs",
        "COPY --from=fleet-build /build/contracts ./contracts",
    ):
        assert required in fleet_stage, required

    # W69: the RPC / WS endpoints reach the container through env_file: (the filled host template, deploy/.env, then the secrets
    # file), never a `${NAME:-}` forward under environment:, which blanked a value the secrets file set. environment: keeps only the
    # non-empty defaults; every *_ARMED "0" by default (master pinned), zero keys
    env = fleet["environment"]
    assert fleet["env_file"][0] == {"path": ".env", "required": False}
    for rpc_var in ("APEX_HYPEREVM_RPC_URL", "APEX_HYPEREVM_RPC_URLS", "APEX_HYPEREVM_WS_URL", "APEX_HYPEREVM_INDEX_RPC_URL",
                    "PGA_RPC_URLS_999", "PGA_WS_URLS_999", "HYPERCORE_ARB_RPC_URLS", "HYPERCORE_ARB_WS_URLS"):
        assert rpc_var not in env, f"{rpc_var} must come from env_file:, not a blanking forward"
    for default_var in ("PGA_CHAINS", "HYPERCORE_ARB_PGA_ADVISORY_FILE"):
        assert default_var in env and ":-}" not in env[default_var], default_var
    armed = {k: v for k, v in env.items() if "ARMED" in k}
    master_keys = {"APEX_FLEET_LIVE_ARMED", "APEX_UNIVERSAL_FLEET_MASTER_ARMED"}
    assert len(armed) == 15 and all(armed[k] == "0" for k in master_keys)
    assert all(armed[k] == "${%s:-0}" % k for k in armed.keys() - master_keys)
    for secret_key in ("APEX_OPERATOR_KEY", "APEX_DEPLOYER_KEY", "HL_MAINNET_AGENT_KEY", "HL_TESTNET_KEY", "APEX_TELEGRAM_BOT_TOKEN"):
        assert secret_key not in env


def test_compose_app_healthcheck_verifies_http_200_and_apex_ping_identity() -> None:
    hc_code = _load_compose()["services"]["app"]["healthcheck"]["test"][-1]
    assert "/api/ping" in hc_code and "apex-control-center" in hc_code

    state: dict[str, Any] = {"status": 200, "body": json.dumps(app_server.ping()).encode("utf-8")}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(state["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(state["body"])))
            self.end_headers()
            self.wfile.write(state["body"])

        def log_message(self, *args: Any) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        run_hc = lambda: subprocess.run(
            [sys.executable, "-X", "specialize=0", "-c", hc_code],
            env={**os.environ, "APEX_APP_PORT": str(port)},
            capture_output=True,
            timeout=15,
            check=False,
        ).returncode

        # 1. Valid 200 + apex-control-center -> healthy (0)
        assert run_hc() == 0
        # 2. HTTP 200 but wrong app -> unhealthy (1)
        state["body"] = b'{"app": "other-service"}'
        assert run_hc() == 1
        # 3. HTTP 200 but non-JSON HTML -> unhealthy (1)
        state["body"] = b"<html>nope</html>"
        assert run_hc() == 1
        # 4. HTTP 403 even with valid body -> unhealthy (1)
        state["status"] = 403
        state["body"] = json.dumps(app_server.ping()).encode("utf-8")
        assert run_hc() == 1
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)


def test_compose_telegram_healthcheck_fails_on_stale_or_consecutive_failures(tmp_path: Path) -> None:
    hc_code = _load_compose()["services"]["telegram-killswitch"]["healthcheck"]["test"][-1]
    hb = tmp_path / "state" / "paper" / "telegram_killswitch" / "heartbeat.json"

    run_hc = lambda: subprocess.run(
        [sys.executable, "-X", "specialize=0", "-c", hc_code],
        cwd=str(tmp_path),
        capture_output=True,
        timeout=15,
        check=False,
    ).returncode

    # Missing heartbeat -> fail
    assert run_hc() == 1

    hb.parent.mkdir(parents=True)
    # Healthy fresh heartbeat -> pass
    hb.write_text(json.dumps({"last_poll_ok": True, "consecutive_failures": 0}), encoding="utf-8")
    assert run_hc() == 0

    # Transient failure (<5) -> pass
    hb.write_text(json.dumps({"last_poll_ok": False, "consecutive_failures": 4}), encoding="utf-8")
    assert run_hc() == 0

    # Persistent failure (last_poll_ok false and consecutive_failures >= 5) -> fail
    hb.write_text(json.dumps({"last_poll_ok": False, "consecutive_failures": 5}), encoding="utf-8")
    assert run_hc() == 1

    hb.write_text(json.dumps({"last_poll_ok": False, "consecutive_failures": 12}), encoding="utf-8")
    assert run_hc() == 1

    # Corrupt JSON -> fail
    hb.write_text("{bad json", encoding="utf-8")
    assert run_hc() == 1

    # Stale mtime (>180s) even with last_poll_ok=True -> fail
    hb.write_text(json.dumps({"last_poll_ok": True, "consecutive_failures": 0}), encoding="utf-8")
    old = time.time() - 300
    os.utime(hb, (old, old))
    assert run_hc() == 1


# ============================================================================
# 4. Systemd units & deployment docs (`deploy-kit-02/03/07/11/14`, `bot-fleet-06/07`)
# ============================================================================
def test_readme_commercial_and_fleet_docs_cover_arm_key_ufw_npm_ci_venv_and_arming() -> None:
    readme = (ROOT / "deploy" / "README.md").read_text(encoding="utf-8")
    assert "--exclude=state/mainnet/arm.key" in readme
    assert "state/mainnet/arm.key" in readme
    assert "npm --prefix mev_bot ci --omit=dev" in readme
    assert "sudo ufw allow 80,443/tcp" in readme
    assert "APEX_TERMINAL_ORIGIN_HOST" in readme
    assert "--profile commercial-terminal up -d app caddy-terminal" in readme
    assert "python3.13 -m venv .venv && .venv/bin/pip install --only-binary :all: -r deploy/requirements.txt -c requirements.lock" in readme
    assert "/etc/apex/telegram.env" in readme
    assert "/etc/apex/testnet.env" in readme

    com = (ROOT / "deploy" / "COMMERCIAL_TERMINAL_DEPLOYMENT.md").read_text(encoding="utf-8")
    assert "sudo ufw allow 80,443/tcp" in com
    assert "APEX_TERMINAL_ORIGIN_HOST" in com
    assert "--profile commercial-terminal up -d app caddy-terminal" in com

    fleet_doc = (ROOT / "deploy" / "README_VPS_FLEET.md").read_text(encoding="utf-8")
    assert "APEX_FLEET_LIVE_ARMED=1" in fleet_doc
    assert "APEX_MEV_LIVE_ARMED=1" in fleet_doc
    assert "--config /etc/apex/fleet.json" in fleet_doc
    assert "npm --prefix mev_bot ci --omit=dev" in fleet_doc
    assert "python3.13 -m venv .venv && .venv/bin/pip install --only-binary :all: -r deploy/requirements.txt -c requirements.lock" in fleet_doc
    assert "/etc/apex/telegram.env" in fleet_doc


# ============================================================================
# 5. `deploy/tomorrow_golive_launch.mjs` Phase 4 benchmark path (`golive-readiness-10`)
# ============================================================================
def test_tomorrow_golive_launch_phase4_benchmark_script_exists() -> None:
    mjs = ROOT / "deploy" / "tomorrow_golive_launch.mjs"
    src = mjs.read_text(encoding="utf-8")
    assert "sol_jito_bot/benchmark_solana_relay.mjs" not in src
    expected_cmd = (
        "node deploy/benchmark_solana_relay.mjs --mode live-shadow --region eu "
        "--duration-sec 1800 --emit-intel-snapshot state/intel/solana_speed_stack.json"
    )
    assert expected_cmd in src
    assert (ROOT / "deploy" / "benchmark_solana_relay.mjs").is_file()

    if NODE:
        clean_env = {k: v for k, v in os.environ.items() if not k.upper().endswith("ARMED")}
        r = subprocess.run(
            [NODE, str(mjs), "--dry-run-manifest", "--phase", "4", "--json"],
            cwd=str(ROOT),
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert r.returncode == 0, r.stderr
        doc = json.loads(r.stdout)
        p4 = doc["lean_pro_plan"]["phases"][0]
        assert p4["benchmark_command"] == expected_cmd


# ============================================================================
# 6. `APEX Control Center.bat` shared interpreter resolution & crash capture (`deploy-kit-15`)
# ============================================================================
def test_apex_control_center_bat_uses_python_path_and_surfaces_early_crash(tmp_path: Path) -> None:
    bat = ROOT / "APEX Control Center.bat"
    raw = bat.read_bytes()
    assert raw.count(b"\r\n") == raw.count(b"\n") and raw.isascii()
    src = raw.decode("ascii")
    assert "scripts\\python_path.ps1" in src
    assert "Get-ApexPython" in src
    assert "launcher_crash.log" in src
    assert "exit /b %RC%" in src

    if sys.platform == "win32":
        # Create an isolated temp repo copy with a failing python stub to verify crash capture + nonzero exit
        fake_repo = tmp_path / "repo"
        (fake_repo / "scripts").mkdir(parents=True)
        (fake_repo / "apex" / "app").mkdir(parents=True)
        shutil.copy2(bat, fake_repo / "APEX Control Center.bat")
        shutil.copy2(ROOT / "scripts" / "python_path.ps1", fake_repo / "scripts" / "python_path.ps1")
        # Deliberately crash on `python -m apex.app --open` with exit 7 and clear stderr message
        (fake_repo / "apex" / "__init__.py").write_text("", encoding="utf-8")
        (fake_repo / "apex" / "app" / "__init__.py").write_text("", encoding="utf-8")
        (fake_repo / "apex" / "app" / "__main__.py").write_text(
            "import sys; sys.stderr.write('SIMULATED_EARLY_CRASH\\n'); sys.exit(7)\n",
            encoding="utf-8",
        )
        env = {
            **os.environ,
            "APEX_PYTHON": sys.executable,
            "APEX_NONINTERACTIVE": "1",
            "PYTHONPATH": str(fake_repo),
        }
        r = subprocess.run(
            ["cmd.exe", "/c", str(fake_repo / "APEX Control Center.bat")],
            cwd=str(fake_repo),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert r.returncode == 7, (r.returncode, r.stdout, r.stderr)
        crash_log = fake_repo / "state" / "app" / "launcher_crash.log"
        assert crash_log.is_file()
        log_text = crash_log.read_text(encoding="utf-8")
        assert "SIMULATED_EARLY_CRASH" in log_text and "exit 7" in log_text


# ============================================================================
# 7. `pyproject.toml` wheel static UI data & `apex --open` routing (Codex Audit 5)
# ============================================================================
def test_pyproject_package_data_and_apex_open_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    scripts = cfg["project"]["scripts"]
    assert scripts["apex"] == "apex.cli:main"
    assert scripts["apex-app"] == "apex.app.server:main"

    pkg_data = cfg["tool"]["setuptools"]["package-data"]
    assert "apex.app" in pkg_data
    assert any("static" in pat for pat in pkg_data["apex.app"])

    # Verify real setuptools package-data discovery resolves apex/app/static/** without writing build/ into repo
    from setuptools.config.pyprojecttoml import apply_configuration
    from setuptools.dist import Distribution

    dist = Distribution()
    prev_cwd = os.getcwd()
    try:
        os.chdir(ROOT)
        apply_configuration(dist, ROOT / "pyproject.toml")
        build_py = dist.get_command_obj("build_py")
        build_py.ensure_finalized()
        data_files = list(build_py.data_files)
    finally:
        os.chdir(prev_cwd)

    discovered: set[str] = set()
    for pkg, _src_dir, _build_dir, filenames in data_files:
        if pkg == "apex.app":
            discovered.update(f.replace("\\", "/") for f in filenames)
    for required_asset in (
        "static/index.html",
        "static/sw.js",
        "static/v2/index.html",
        "static/v2/app.js",
        "static/icons/apex.ico",
    ):
        assert required_asset in discovered, f"wheel package-data missing apex/app/{required_asset}"

    # Verify `apex --open`, `apex --port 8766 --open`, and `apex app --open` route to apex.app.server.main
    seen: list[list[str]] = []
    monkeypatch.setattr(app_server, "main", lambda argv=None: (seen.append(list(argv or [])), 0)[1])
    assert apex_cli.main(["--open"]) == 0
    assert apex_cli.main(["--port", "8766", "--open"]) == 0
    assert apex_cli.main(["--port=8766", "--no-health"]) == 0
    assert apex_cli.main(["app", "--open", "--port", "8766", "--no-health"]) == 0
    assert seen == [
        ["--open"],
        ["--port", "8766", "--open"],
        ["--port=8766", "--no-health"],
        ["--port", "8766", "--open", "--no-health"],
    ]


# ============================================================================
# 8. `scripts/mirror_brain_to_drive.ps1` docs-only allowlist & reparse points
# ============================================================================
def test_mirror_brain_to_drive_enforces_docs_allowlist_and_skips_reparse_points(tmp_path: Path) -> None:
    script = ROOT / "scripts" / "mirror_brain_to_drive.ps1"
    src = script.read_text(encoding="utf-8")
    assert "*.md *.txt" in src
    assert " /XJ " in src
    assert "ReparsePoint" in src
    for banned in ("*.py", "*.js", "*.mjs", "*.ps1", "*.sh"):
        assert banned in src, f"missing defense-in-depth exclusion {banned}"

    if sys.platform != "win32" or not PWSH:
        return

    # Isolated fake repository to run `-Apply` safely with real files and an NTFS directory junction
    fake_repo = tmp_path / "fake_repo"
    (fake_repo / "scripts").mkdir(parents=True)
    (fake_repo / "docs" / "audit" / "codex").mkdir(parents=True)
    shutil.copy2(script, fake_repo / "scripts" / "mirror_brain_to_drive.ps1")
    (fake_repo / "AGENTS.md").write_text("# agents\n", encoding="utf-8")
    (fake_repo / "docs" / "guide.md").write_text("# guide\n", encoding="utf-8")
    (fake_repo / "docs" / "notes.txt").write_text("notes\n", encoding="utf-8")
    (fake_repo / "docs" / "audit" / "codex" / "test_audit_stress.py").write_text("print('code')\n", encoding="utf-8")
    (fake_repo / "docs" / "script.mjs").write_text("export {};\n", encoding="utf-8")
    (fake_repo / "docs" / "helper.ps1").write_text("Write-Host hi\n", encoding="utf-8")
    (fake_repo / "docs" / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (fake_repo / "docs" / "arm.key").write_text("KEY\n", encoding="utf-8")

    # External secret directory linked into docs/ via an NTFS Junction (reparse point)
    outside = tmp_path / "outside_secret"
    outside.mkdir()
    (outside / "secret_via_junction.md").write_text("DO_NOT_COPY\n", encoding="utf-8")
    junction = fake_repo / "docs" / "linked_secret"
    mkj = subprocess.run(
        [PWSH, "-NoProfile", "-Command", f"New-Item -ItemType Junction -Path '{junction}' -Target '{outside}' | Out-Null"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert mkj.returncode == 0, mkj.stderr

    dest = tmp_path / "drive_mirror"
    r = subprocess.run(
        [PWSH, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(fake_repo / "scripts" / "mirror_brain_to_drive.ps1"), "-Dest", str(dest), "-Apply"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r.returncode == 0, r.stdout + "\n" + r.stderr

    # Allowed docs ARE mirrored
    assert (dest / "AGENTS.md").is_file()
    assert (dest / "docs" / "guide.md").is_file()
    assert (dest / "docs" / "notes.txt").is_file()

    # Code scripts, secrets, and junction targets are NEVER mirrored
    assert not (dest / "docs" / "audit" / "codex" / "test_audit_stress.py").exists()
    assert not (dest / "docs" / "script.mjs").exists()
    assert not (dest / "docs" / "helper.ps1").exists()
    assert not (dest / "docs" / ".env").exists()
    assert not (dest / "docs" / "arm.key").exists()
    assert not (dest / "docs" / "linked_secret").exists()
    assert not (dest / "docs" / "linked_secret" / "secret_via_junction.md").exists()

    # Destination itself being a Junction must be REFUSED
    dest_junc = tmp_path / "drive_junc"
    subprocess.run(
        [PWSH, "-NoProfile", "-Command", f"New-Item -ItemType Junction -Path '{dest_junc}' -Target '{outside}' | Out-Null"],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    r_refuse = subprocess.run(
        [PWSH, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(fake_repo / "scripts" / "mirror_brain_to_drive.ps1"), "-Dest", str(dest_junc)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r_refuse.returncode != 0
    assert "Refused" in (r_refuse.stdout + r_refuse.stderr)


# ============================================================================
# 9. `deploy/windows/apex_preflight_health.ps1` ledger_verify positional arg (`deploy-kit-09`)
# ============================================================================
def test_windows_preflight_passes_positional_ledger_dir_not_invalid_flag(tmp_path: Path) -> None:
    ps1 = ROOT / "deploy" / "windows" / "apex_preflight_health.ps1"
    src = ps1.read_text(encoding="utf-8")
    assert "--ledger" not in src
    assert 'Join-Path $ResolvedRoot "state\\ledger"' in src
    assert "-m apex.fund.ledger_verify $ledgerDir" in src

    # Prove `apex.fund.ledger_verify` rejects the old `--ledger` flag (argparse exit 2)
    # and accepts a positional ledger directory cleanly (no argparse error).
    with pytest.raises(SystemExit) as bad_exc:
        ledger_verify.main(["--ledger", str(tmp_path / "ledger.jsonl")])
    assert bad_exc.value.code == 2

    empty_dir = tmp_path / "ledger"
    empty_dir.mkdir()
    # Positional folder is accepted by argparse (returns exit 1 for empty ledger, NOT argparse SystemExit 2)
    rc = ledger_verify.main([str(empty_dir)])
    assert rc == 1

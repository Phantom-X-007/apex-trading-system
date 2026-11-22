"""Adversarial regression tests for Pre-Go-Live Cybersecurity Hardening Wave 1 (2026-11-22 Red-Team Audit):
- H-01: controls.py pinned wheel-only qr_support install + strict _job_env() secret stripping
- H-03: deploy/compose.yml tick service mounts ../state/mainnet:/app/state/mainnet:ro (Y07 parity)
- M-03: stream.py security headers on 200 SSE and 503 responses
- M-04: testnet_check.make_exchange guards privatePostExchange, private_post_exchange, request, and fetch2
- M-07: remote.py enforces 0o600 atomically before replace for viewers.json and remote.json
- L-04: scripts/mirror_brain_to_drive.ps1 enforces trailing separator boundary, /SL symlink safety, and secret exclusions
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest
import yaml

from apex.app import controls as C
from apex.app import data as D
from apex.app import remote as R
from apex.live import testnet_check as tc
from tests.test_app import TOKEN, _req, root, server  # noqa: F401
from tests.test_stream import fake_poller  # noqa: F401
from tests.test_testnet_check import offline

REPO_ROOT = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------------------------------------ H-01
def test_h01_qr_support_uses_only_binary_and_requirements_lock():
    cmd = C.JOBS["qr_support"]["cmd"]()
    assert "--only-binary" in cmd
    idx = cmd.index("--only-binary")
    assert cmd[idx + 1] == ":all:"
    assert "-c" in cmd
    c_idx = cmd.index("-c")
    lock_arg = Path(cmd[c_idx + 1])
    assert lock_arg.name == "requirements.lock"
    assert lock_arg == D.ROOT / "requirements.lock"
    assert (REPO_ROOT / "requirements.lock").is_file()
    assert cmd[-1] == "segno"
    assert "--user" not in cmd


def test_h01_job_env_strips_sensitive_vars_and_keeps_system_vars(monkeypatch):
    sensitive = {
        "HL_TESTNET_KEY": "0x" + "11" * 32,
        "HL_TESTNET_ADDRESS": "0x" + "22" * 20,
        "APEX_STACK_TESTNET": "stack_combo",
        "HL_MAINNET_AGENT_KEY": "0x" + "33" * 32,
        "HL_MAINNET_ADDRESS": "0x" + "44" * 20,
        "APEX_ALERT_URL": "https://ntfy.sh/apex-private-topic-xyz",
        "APEX_HEARTBEAT_URL": "https://hc-ping.com/secret-uuid",
        "APEX_NTFY_TOKEN": "tk_secret_ntfy",
        "OPENAI_API_KEY": "sk-test-secret",
        "AWS_SECRET_ACCESS_KEY": "aws-super-secret",
        "DB_PASSWORD": "pw-value",
        "PGPASSWD": "pg-pw",
        "GOOGLE_APPLICATION_CREDENTIALS": "/tmp/creds.json",
        "PROXY_AUTH_HEADER": "Basic abc123",
        "custom_bearer_token": "tok-lower",
    }
    safe_vars = {
        "PATH": os.environ.get("PATH", "/usr/bin"),
        "PYTHONPATH": str(REPO_ROOT),
        "TEMP": os.environ.get("TEMP", "/tmp"),
        "TMP": os.environ.get("TMP", "/tmp"),
        "HOME": os.environ.get("HOME", "/home/apex"),
        "USERPROFILE": os.environ.get("USERPROFILE", r"C:\Users\apex"),
        "APPDATA": os.environ.get("APPDATA", r"C:\Users\apex\AppData\Roaming"),
        "LOCALAPPDATA": os.environ.get("LOCALAPPDATA", r"C:\Users\apex\AppData\Local"),
        "COMSPEC": os.environ.get("COMSPEC", r"C:\Windows\System32\cmd.exe"),
        "PATHEXT": os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD"),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
    }
    for k, v in {**sensitive, **safe_vars}.items():
        monkeypatch.setenv(k, v)

    env = C._job_env()
    env_upper = {k.upper() for k in env}
    for k in sensitive:
        assert k.upper() not in env_upper, f"sensitive env var leaked to job subprocess: {k}"
    for k in safe_vars:
        assert k.upper() in env_upper, f"normal system env var stripped unexpectedly: {k}"
    assert env["PYTHONIOENCODING"] == "utf-8"


# ------------------------------------------------------------------------------------------------ H-03
def test_h03_compose_tick_and_non_mainnet_services_mount_state_mainnet_readonly():
    compose = yaml.safe_load((REPO_ROOT / "deploy" / "compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]

    tick_vols = services["tick"]["volumes"]
    assert "../state/mainnet:/app/state/mainnet:ro" in tick_vols
    assert "../state:/app/state" in tick_vols

    # Every non-privileged continuous service must keep the Y07 read-only mainnet shield.
    for name in ("recorder", "tick", "watch", "outcome-trades", "outcome-books", "quiet-alert", "twin", "fullrate"):
        assert "../state/mainnet:/app/state/mainnet:ro" in services[name]["volumes"], name

    # Privileged / owner-control / real-money services intentionally retain writable state/mainnet.
    for name in ("owner", "mainnet", "app"):
        assert "../state/mainnet:/app/state/mainnet:ro" not in services[name]["volumes"], name


# ------------------------------------------------------------------------------------------------ M-03
def test_m03_sse_200_and_503_responses_carry_security_headers(server, fake_poller):
    # 200 SSE response
    req = urllib.request.Request(
        f"http://127.0.0.1:{server.port}/api/stream",
        headers={"Host": f"127.0.0.1:{server.port}", "X-APEX-Token": TOKEN},
    )
    with urllib.request.urlopen(req, timeout=5) as r:
        assert r.status == 200
        assert r.headers.get("X-Content-Type-Options") == "nosniff"
        assert r.headers.get("X-Frame-Options") == "DENY"
        assert r.headers.get("Referrer-Policy") == "no-referrer"
        assert r.headers.get("Content-Security-Policy") == "default-src 'none'; frame-ancestors 'none'"
        assert r.headers.get("Cache-Control") == "no-store"
        r.read()

    # 503 response when stream slots are exhausted
    fake_poller.max_streams = 0
    code, body, hdrs = _req(server, "/api/stream", headers={"X-APEX-Token": TOKEN})
    assert code == 503 and b"once=1" in body
    assert hdrs.get("X-Content-Type-Options") == "nosniff"
    assert hdrs.get("X-Frame-Options") == "DENY"
    assert hdrs.get("Referrer-Policy") == "no-referrer"
    assert hdrs.get("Retry-After") == "30"


# ------------------------------------------------------------------------------------------------ M-04
def test_m04_testnet_make_exchange_guards_snake_case_request_and_fetch2(monkeypatch):
    sent = []

    class StandInEx:
        def __init__(self, cfg):
            self.urls = {"api": {"public": tc.HL_TESTNET_API, "private": tc.HL_TESTNET_API}}
            self.options = dict(cfg.get("options") or {})

        def set_sandbox_mode(self, on):
            self.options["sandboxMode"] = bool(on)

        def privatePostExchange(self, request, *a, **k):
            sent.append(("camel", request))
            return {"status": "ok"}

        def private_post_exchange(self, request, *a, **k):
            sent.append(("snake", request))
            return {"status": "ok"}

        def request(self, path, api="public", method="GET", params=None, *a, **k):
            sent.append(("request", path, params))
            return {"status": "ok"}

        def fetch2(self, path, api="public", method="GET", params=None, *a, **k):
            sent.append(("fetch2", path, params))
            return {"status": "ok"}

    ex = tc.make_exchange("0x" + "11" * 20, "0x" + "22" * 32, factory=StandInEx)

    # All forbidden non-order actions blocked across ALL four entry points
    for kind in ("withdraw3", "usdSend", "approveAgent", "approveBuilderFee", "setReferrer", "updateLeverage", "spotSend", None):
        payload = {"action": {"type": kind}}
        for call in (
            lambda p=payload: ex.privatePostExchange(p),
            lambda p=payload: ex.private_post_exchange(p),
            lambda p=payload: ex.request("exchange", "private", "POST", p),
            lambda p=payload: ex.request("/exchange", "private", "POST", p),
            lambda p=payload: ex.request("exchange?x=1", "private", "POST", p),
            lambda p=payload: ex.fetch2("exchange", "private", "POST", p),
            lambda p=payload: ex.fetch2("/EXCHANGE/", "private", "POST", p),
        ):
            with pytest.raises(RuntimeError, match="refusing"):
                call()

    # Non-dict / empty params on /exchange must fail closed
    for call in (
        lambda: ex.request("exchange", "private", "POST", None),
        lambda: ex.fetch2("exchange", "private", "POST", "raw-string"),
        lambda: ex.private_post_exchange(None),
    ):
        with pytest.raises(RuntimeError, match="refusing"):
            call()

    # Disallowed trigger orders (take-profit) blocked across snake-case, request, and fetch2
    tp_order = {
        "action": {
            "type": "order",
            "grouping": "na",
            "orders": [{"a": 3, "b": False, "p": "120000", "s": "0.01", "r": True, "t": {"trigger": {"isMarket": True, "triggerPx": "120000", "tpsl": "tp"}}}],
        }
    }
    for call in (
        lambda: ex.private_post_exchange(tp_order),
        lambda: ex.request("exchange", "private", "POST", tp_order),
        lambda: ex.fetch2("exchange", "private", "POST", tp_order),
    ):
        with pytest.raises(RuntimeError, match="refusing"):
            call()

    assert sent == []

    # Valid public info call and valid plain testnet order / cancelByCloid still pass
    plain_order = {"action": {"type": "order", "grouping": "na", "orders": [{"a": 3, "b": True, "p": "70000", "s": "0.001", "r": False, "t": {"limit": {"tif": "Alo"}}}]}}
    cancel_req = {"action": {"type": "cancelByCloid", "cancels": [{"asset": 3, "cloid": "0x" + "a" * 32}]}}
    assert ex.request("info", "public", "POST", {"type": "allMids"}) == {"status": "ok"}
    assert ex.private_post_exchange(plain_order) == {"status": "ok"}
    assert ex.request("exchange", "private", "POST", cancel_req) == {"status": "ok"}
    assert ex.fetch2("exchange", "private", "POST", plain_order) == {"status": "ok"}
    assert len(sent) == 4

    # Re-pointing away from testnet is refused on all guarded paths
    ex.urls["api"]["private"] = "https://api.hyperliquid.xyz"
    for call in (
        lambda: ex.private_post_exchange(plain_order),
        lambda: ex.request("exchange", "private", "POST", plain_order),
        lambda: ex.fetch2("exchange", "private", "POST", plain_order),
    ):
        with pytest.raises(RuntimeError, match="testnet"):
            call()
    assert len(sent) == 4


def test_m04_real_ccxt_exchange_guards_private_post_exchange_request_and_fetch2():
    sent = []
    addr, key = tc.throwaway_key()
    ex = tc.make_exchange(addr, key, offline(sent, [{"status": "ok"}]))
    for call in (
        lambda: ex.private_post_exchange({"action": {"type": "withdraw3"}}),
        lambda: ex.request("exchange", "private", "POST", {"action": {"type": "usdSend"}}),
        lambda: ex.fetch2("exchange", "private", "POST", {"action": {"type": "approveAgent"}}),
    ):
        with pytest.raises(RuntimeError, match="refusing"):
            call()
    assert sent == []


# ------------------------------------------------------------------------------------------------ M-07
def test_m07_remote_save_enforces_0o600_atomically_before_replace(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "VIEWERS", tmp_path / "viewers.json")
    monkeypatch.setattr(R, "REMOTE", tmp_path / "remote.json")
    R._cache.clear()

    events = []
    real_chmod = os.chmod
    real_replace = os.replace

    def spy_chmod(path, mode):
        events.append(("chmod", Path(path).name, mode))
        return real_chmod(path, mode)

    def spy_replace(src, dst):
        events.append(("replace", Path(src).name, Path(dst).name))
        return real_replace(src, dst)

    monkeypatch.setattr(R.os, "chmod", spy_chmod)
    monkeypatch.setattr(R.os, "replace", spy_replace)

    R.add_viewer("Alice")
    assert len(events) == 2
    assert events[0][0] == "chmod" and events[0][1].endswith(".tmp") and events[0][2] == 0o600
    assert events[1][0] == "replace" and events[1][1] == events[0][1] and events[1][2] == "viewers.json"
    assert not list(tmp_path.glob("*.tmp"))
    assert len(R.viewers()) == 1 and R.viewers()[0]["name"] == "Alice"

    events.clear()
    R._save(R.REMOTE, {"on": True, "hosts": ["apex.tail1234.ts.net"]})
    assert len(events) == 2
    assert events[0][0] == "chmod" and events[0][1].endswith(".tmp") and events[0][2] == 0o600
    assert events[1][0] == "replace" and events[1][1] == events[0][1] and events[1][2] == "remote.json"
    assert R.hosts() == ["apex.tail1234.ts.net"]

    if os.name == "posix":
        assert stat.S_IMODE(R.VIEWERS.stat().st_mode) == 0o600
        assert stat.S_IMODE(R.REMOTE.stat().st_mode) == 0o600


def test_m07_remote_save_posix_open_mode_and_chmod_fallback(tmp_path, monkeypatch):
    # Verify POSIX creation path uses os.open(..., 0o600) so secrets are never written world-readable
    opened = []
    real_open = os.open

    def spy_open(path, flags, mode=0o777):
        opened.append((Path(path).name, flags, mode))
        return real_open(path, flags, mode)

    monkeypatch.setattr(R.os, "name", "posix")
    monkeypatch.setattr(R.os, "open", spy_open)
    target = tmp_path / "viewers_posix.json"
    R._save(target, {"viewers": [{"id": "1", "name": "Bob", "token": "secret"}]})
    assert len(opened) == 1
    assert opened[0][0].endswith(".tmp") and opened[0][2] == 0o600
    assert json.loads(target.read_text(encoding="utf-8"))["viewers"][0]["name"] == "Bob"

    # Safe fallback when os.chmod raises OSError (e.g. restricted FS / Windows edge case)
    monkeypatch.setattr(R.os, "chmod", lambda p, m: (_ for _ in ()).throw(OSError("chmod unsupported")))
    target2 = tmp_path / "remote_fallback.json"
    R._save(target2, {"on": False, "hosts": []})
    assert json.loads(target2.read_text(encoding="utf-8")) == {"on": False, "hosts": []}
    assert not list(tmp_path.glob("*.tmp"))


# ------------------------------------------------------------------------------------------------ L-04
def test_l04_mirror_script_enforces_separator_boundary_symlinks_and_secret_exclusions():
    script = REPO_ROOT / "scripts" / "mirror_brain_to_drive.ps1"
    src = script.read_text(encoding="utf-8")

    # Separator boundary fix: must not use bare $DestFull.StartsWith($RepoRoot, ...)
    assert "$DestFull.StartsWith($RepoRoot" not in src
    assert "DirectorySeparatorChar" in src
    assert "TrimEnd" in src

    # Every robocopy call (both dry-run and apply) must enforce /SL and all secret exclusions
    robo_lines = [ln.strip() for ln in src.splitlines() if ln.strip().lower().startswith("robocopy ")]
    assert len(robo_lines) == 2
    for ln in robo_lines:
        assert " /SL " in ln, f"missing /SL symlink guard: {ln}"
        for pat in ("*.key", "*.pem", "*.p12", "*.pfx", ".env*", "mainnet.env", "token*", "viewers.json", "remote.json", "run.ps1"):
            assert pat in ln, f"missing secret exclusion {pat!r} in: {ln}"


def test_l04_mirror_script_powershell_boundary_behavior(tmp_path):
    ps = shutil.which("powershell.exe") or shutil.which("pwsh")
    if not ps or sys.platform != "win32":
        pytest.skip("Windows PowerShell not available")

    script = REPO_ROOT / "scripts" / "mirror_brain_to_drive.ps1"

    # 1) Exact repo root and subdirectory inside repo must be REFUSED
    for bad_dest in (str(REPO_ROOT), str(REPO_ROOT) + "\\", str(REPO_ROOT / "docs")):
        r = subprocess.run(
            [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), "-Dest", bad_dest],
            capture_output=True, text=True, timeout=30,
        )
        assert r.returncode != 0, f"expected refusal for {bad_dest}"
        assert "Refused" in (r.stderr + r.stdout)

    # 2) Sibling folder whose name shares $RepoRoot as a string prefix must NOT collide (dry-run only!)
    sibling = str(REPO_ROOT) + "-sibling-dryrun-check"
    assert not Path(sibling).exists()
    r_ok = subprocess.run(
        [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), "-Dest", sibling],
        capture_output=True, text=True, timeout=30,
    )
    assert r_ok.returncode == 0, f"sibling path was falsely refused: {r_ok.stderr}\n{r_ok.stdout}"
    assert "DRY-RUN" in r_ok.stdout
    assert not Path(sibling).exists()  # dry-run must not create destination folder

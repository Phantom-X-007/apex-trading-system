"""Regression tests for Workstream W7:
- Audit Y18 / GO_LIVE_CHECKLIST C10: deploy/compose.yml owner service does not recursively chown the entire 400 GB /app/data tape
- Audit Y20: scripts/fund_tick.py writes health.json durably (write_durable + .bak + retry on Windows PermissionError)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))


def test_y18_owner_service_does_not_unconditionally_recursive_chown_data():
    doc = yaml.safe_load((ROOT / "deploy" / "compose.yml").read_text(encoding="utf-8"))
    cmd = doc["services"]["owner"]["command"]
    text = cmd if isinstance(cmd, str) else " ".join(cmd)
    assert "/app/reports" in text and "/app/state" in text and "/app/logs" in text
    assert "chown -R 1000:1000 /app/data" not in text, "unconditional chown -R on /app/data blocks mainnet start on a 400 GB tape"
    assert "! -user 1000" in text


def test_y20_fund_tick_write_health_is_durable_with_backup_and_retries_permission_error(tmp_path, monkeypatch):
    import fund_tick as ft
    from apex import fsutil

    health = tmp_path / "health.json"
    monkeypatch.setattr(ft, "HEALTH", health)

    # Simulate a transient Windows PermissionError while the Control Center reads health.json
    real_replace = fsutil.os.replace
    attempts = {"n": 0}

    def flaky_replace(src, dst):
        if Path(dst) == health and attempts["n"] == 0:
            attempts["n"] += 1
            raise PermissionError("file in use by Control Center")
        return real_replace(src, dst)

    monkeypatch.setattr(fsutil.os, "replace", flaky_replace)
    monkeypatch.setattr(fsutil.time, "sleep", lambda s: None)

    ft.write_health(True, {"reason": "ok"})
    assert health.exists() and health.with_name("health.json.bak").exists()
    data = json.loads(health.read_text(encoding="utf-8"))
    assert data["reason"] == "ok" and data["consecutive_errors"] == 0
    assert attempts["n"] == 1

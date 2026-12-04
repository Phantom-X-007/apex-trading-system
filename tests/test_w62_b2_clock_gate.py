"""W62: the VPS clock gate refuses a start at 50 ms, alarms at 5 ms, and a 5-minute timer checks drift while the fleet runs.

The 5 ms gate, as the fleet unit's ExecStartPre, could keep the fleet down over a few ms of routine NTS slew. The gate script
is extracted verbatim from deploy/stage1_7_vps_bootstrap.sh and run against a fake `chronyc`.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from tests.test_wave60_a3_stage1_7_vps_kit import _bash

ROOT = Path(__file__).resolve().parents[1]
BOOT = ROOT / "deploy" / "stage1_7_vps_bootstrap.sh"
TEXT = BOOT.read_text(encoding="utf-8")


def _gate_script() -> str:
    m = re.search(r"^CLOCK_GATE_SCRIPT='(.*?)'\n\nclock_gate\(\)", TEXT, re.S | re.M)
    assert m, "CLOCK_GATE_SCRIPT block not found"
    return m.group(1)


def test_thresholds_and_runtime_drift_timer_are_wired():
    assert 'MAX_CLOCK_OFFSET_S="0.050"' in TEXT and 'CLOCK_ALARM_OFFSET_S="0.005"' in TEXT
    script = _gate_script()
    assert 'max="${APEX_CLOCK_MAX_OFFSET_S:-0.050}"' in script and 'alarm="${APEX_CLOCK_ALARM_OFFSET_S:-0.005}"' in script
    # the runtime check: a oneshot service + 5-minute timer, enabled by the bootstrap, running the same script in --watch mode
    assert "ExecStart=/usr/local/sbin/apex-clock-gate --watch" in TEXT
    assert "OnUnitActiveSec=5min" in TEXT and "WantedBy=timers.target" in TEXT
    assert 'write_file "$CLOCK_DRIFT_SERVICE" 644' in TEXT and 'write_file "$CLOCK_DRIFT_TIMER" 644' in TEXT
    assert "run systemctl enable --now apex-clock-drift.timer" in TEXT
    # the drift check alarms only: nothing in it stops, restarts or halts a service
    drift_units = TEXT[TEXT.index("CLOCK_DRIFT_SERVICE_CONTENT="):TEXT.index("CLOCK_DRIFT_TIMER_CONTENT=")]
    code = "\n".join(ln for ln in (drift_units + "\n" + script).splitlines() if not ln.lstrip().startswith("#"))
    for forbidden in ("systemctl stop", "systemctl restart", "GLOBAL_HALT", "FLATTEN", "kill "):
        assert forbidden not in code, forbidden
    # still never on the kill-switch path
    assert "apex-telegram-killswitch.service.d" not in TEXT


def _posix(p: Path) -> str:
    """A path PATH can hold under Git Bash too: C:/x becomes /c/x (the drive colon would split PATH)."""
    s = p.as_posix()
    return f"/{s[0].lower()}{s[2:]}" if os.name == "nt" and re.match(r"^[A-Za-z]:/", s) else s


def _fake_chronyc(bin_dir: Path, offset: str, leap: str = "Normal") -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    f = bin_dir / "chronyc"
    f.write_bytes((
        "#!/usr/bin/env bash\n"
        'case "$*" in\n'
        '  *waitsync*) exit 0 ;;\n'
        '  *tracking*) printf "Reference ID    : 00000000 ()\\n'
        f'System time     : {offset} seconds fast of NTP time\\n'
        f'Leap status     : {leap}\\n" ;;\n'
        "esac\n").encode("utf-8"))
    f.chmod(0o755)


@pytest.mark.parametrize("offset,mode,code,state", [
    ("0.001000000", "gate", 0, "ok"),
    ("0.010000000", "gate", 0, "alarm"),       # 10 ms: was a refused start under the 5 ms gate; now an alarm that keeps nothing down
    ("-0.049000000", "gate", 0, "alarm"),
    ("0.060000000", "gate", 1, "blocked"),
    ("0.010000000", "watch", 0, "alarm"),
    ("0.060000000", "watch", 1, "blocked"),     # the timer's oneshot shows failed; it stops nothing
])
def test_the_gate_refuses_at_50_ms_and_alarms_at_5_ms(tmp_path, offset, mode, code, state):
    bash = _bash()
    if not bash:
        pytest.skip("no POSIX bash on this host")
    bin_dir = tmp_path / "bin"
    _fake_chronyc(bin_dir, offset)
    gate = tmp_path / "apex-clock-gate"
    gate.write_bytes((_gate_script() + "\n").encode("utf-8"))
    status = tmp_path / "lib" / "clock_drift.json"
    env = {k: v for k, v in os.environ.items() if not k.startswith("APEX_")}
    env["APEX_CLOCK_DRIFT_STATUS"] = status.as_posix()
    cmd = f'export PATH="{_posix(bin_dir)}:$PATH"; bash "{gate.as_posix()}"' + (" --watch" if mode == "watch" else "")
    cp = subprocess.run([bash, "-c", cmd], capture_output=True, text=True, timeout=60, env=env)
    assert cp.returncode == code, cp.stderr
    rec = json.loads(status.read_text(encoding="utf-8"))
    assert rec["state"] == state and rec["mode"] == mode and rec["gate_s"] == "0.050" and rec["alarm_s"] == "0.005"
    if state == "alarm":
        assert "ALARM" in cp.stderr and "nothing is stopped" in cp.stderr


def test_the_read_only_preflight_agrees_fail_at_50_ms_warn_at_5_ms(tmp_path):
    """deploy/preflight_stage1_7_vps.mjs runs right after the gate in the bootstrap; at 5 ms it would have failed what the gate passes."""
    import shutil
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH")
    mod = (ROOT / "deploy" / "preflight_stage1_7_vps.mjs").resolve().as_uri()
    script = tmp_path / "clock.mjs"
    script.write_text(
        "Object.defineProperty(process, 'platform', { value: 'linux' });\n"
        f"const m = await import({json.dumps(mod)});\n"
        "const out = {};\n"
        "for (const off of ['0.001', '0.010', '0.049', '0.051']) {\n"
        "  const r = m.checkClock(() => ({ status: 0, stdout: `System time     : ${off} seconds slow of NTP time\\nLeap status     : Normal\\n` }));\n"
        "  out[off] = r.status;\n"
        "}\n"
        "console.log(JSON.stringify({ out, max: m.MAX_CLOCK_OFFSET_S, alarm: m.CLOCK_ALARM_OFFSET_S }));\n", encoding="utf-8")
    cp = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert cp.returncode == 0, cp.stderr
    got = json.loads(cp.stdout.strip().splitlines()[-1])
    assert got["max"] == 0.05 and got["alarm"] == 0.005
    assert got["out"] == {"0.001": "PASS", "0.010": "WARN", "0.049": "WARN", "0.051": "FAIL"}


def test_an_unsynchronised_clock_is_refused(tmp_path):
    bash = _bash()
    if not bash:
        pytest.skip("no POSIX bash on this host")
    bin_dir = tmp_path / "bin"
    _fake_chronyc(bin_dir, "0.000100000", leap="Not synchronised")
    gate = tmp_path / "apex-clock-gate"
    gate.write_bytes((_gate_script() + "\n").encode("utf-8"))
    status = tmp_path / "clock_drift.json"
    env = {**os.environ, "APEX_CLOCK_DRIFT_STATUS": status.as_posix()}
    cp = subprocess.run([bash, "-c", f'export PATH="{_posix(bin_dir)}:$PATH"; bash "{gate.as_posix()}"'],
                        capture_output=True, text=True, timeout=60, env=env)
    assert cp.returncode == 1 and json.loads(status.read_text(encoding="utf-8"))["state"] == "unsynced"

"""W62 B2 (Lane B): the fleet supervisor hands each EVM bot only its own key variables.

Runs tests/node/w62_evm_child_key_env.test.mjs (pure buildChildEnv() calls, nothing armed, no network) and pins the
policy source: no EVM bot policy admits the shared /^APEX_EVM_/ or /^FLASHBOTS_/ secret namespaces any more.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
SUPERVISOR = ROOT / "deploy" / "fleet_supervisor.mjs"


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not re.search(r"ARMED|^APEX_FLEET_", k, re.I)}


def test_evm_policies_admit_no_shared_key_namespace() -> None:
    src = SUPERVISOR.read_text(encoding="utf-8")
    assert "EVM_RELAY_SHARED" not in src
    assert "/^APEX_EVM_/" not in src and "/^FLASHBOTS_/" not in src
    for bot in ("keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot", "oracle_rebase_bot", "stablecoin_depeg_bot"):
        assert re.search(rf"^  {bot}: evmBotPolicy\(", src, re.M), bot
    assert b"\r\n" not in SUPERVISOR.read_bytes()


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_node_evm_child_key_env_suite() -> None:
    proc = subprocess.run([NODE, "--test", "--test-reporter=tap", str(ROOT / "tests/node/w62_evm_child_key_env.test.mjs")],
                          cwd=ROOT, env=_clean_env(), capture_output=True, text=True, timeout=300, check=False)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-4000:]
    assert re.search(r"^# fail 0$", out, re.M), out[-2000:]

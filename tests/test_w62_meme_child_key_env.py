"""W62 B2 (Lane B): the fleet supervisor never hands sol_jito_bot's APEX_SOL_* key to meme_jito_bot.

Runs tests/node/w62_meme_child_key_env.test.mjs (pure buildChildEnv() calls, nothing armed, no network) and pins the
meme_jito_bot policy source and the meme loader's own key names.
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
MEME_EXECUTOR = ROOT / "meme_jito_bot" / "meme_live_executor.mjs"


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not re.search(r"ARMED|^APEX_FLEET_", k, re.I)}


def test_meme_policy_and_loader_use_its_own_key() -> None:
    src = SUPERVISOR.read_text(encoding="utf-8")
    assert re.search(r"^  meme_jito_bot: secretPolicy\(\[/\^MEME_JITO_/, \.\.\.SOLANA_PROVIDERS\]\),", src, re.M)
    meme = MEME_EXECUTOR.read_text(encoding="utf-8")
    assert 'MEME_KEY_ENV = "MEME_JITO_PRIVATE_KEY"' in meme and 'MEME_KEY_FILE_ENV = "MEME_JITO_PRIVATE_KEY_FILE"' in meme
    assert "keyLoader = loadMemeKeypair," in meme
    for path in (SUPERVISOR, MEME_EXECUTOR):
        assert b"\r\n" not in path.read_bytes()


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_node_meme_child_key_env_suite() -> None:
    proc = subprocess.run([NODE, "--test", "--test-reporter=tap", str(ROOT / "tests/node/w62_meme_child_key_env.test.mjs")],
                          cwd=ROOT, env=_clean_env(), capture_output=True, text=True, timeout=300, check=False)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-4000:]
    assert re.search(r"^# fail 0$", out, re.M), out[-2000:]

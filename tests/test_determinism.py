"""The same inputs give the same orders, in the same sequence and sizes, whatever Python's hash seed. Set iteration order changes with
PYTHONHASHSEED, so a pass that built its order list from a set would send a different sequence each run (and on a thin book the sequence
decides which order finds the depth). Two passes of the testnet copy on the stand-in exchange, in two fresh interpreters with different
seeds, must agree exactly. Stand-in exchange only: nothing reaches a network."""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SCRIPT = r'''
import json, sys, tempfile
from pathlib import Path
import pandas as pd
from tests import test_testnet_handoff as H
from tests import test_stack_exec as X
import pytest
from apex.live import stack_exec as s
mp = pytest.MonkeyPatch()
d = Path(tempfile.mkdtemp())
for k in ("APEX_STACK_TESTNET", "HL_TESTNET_ADDRESS", "HL_TESTNET_KEY"):     # as test_stack_exec's autouse fixture: no venue, no live lock
    mp.delenv(k, raising=False)
mp.setattr(s, "margin_modes", lambda *a, **k: {})
mp.setattr(s, "usdc_rates", lambda *a, **k: {"supply": 0.03, "borrow": 0.05})
mp.setattr(s, "LOCK", d / ".lock")
ex = X.FakeEx()
out = []
for i, force in enumerate((False, True)):
    r = H.go(d, ex, X.SAT + i * X.HOUR, force=force)
    out.append({"status": r["status"], "equity": round(float(r.get("equity") or 0), 6)})
print(json.dumps({"sent": ex.sent, "pos": {k: round(v, 9) for k, v in sorted(ex.pos.items())}, "runs": out}))
'''


def _run(seed: str, cwd: Path) -> dict:
    env = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": str(ROOT)}
    for k in ("APEX_STACK_TESTNET", "HL_TESTNET_ADDRESS", "HL_TESTNET_KEY"):
        env.pop(k, None)
    p = subprocess.run([sys.executable, "-c", SCRIPT], cwd=cwd, env=env, capture_output=True, text=True, timeout=300)    # a scratch folder:
    # the runner's relative paths (state/testnet/... switches, locks) land there, never in the repository's state
    assert p.returncode == 0, p.stderr[-2000:]
    return json.loads(p.stdout.strip().splitlines()[-1])


def test_two_hash_seeds_send_the_same_orders_in_the_same_order(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    a, b = _run("1", tmp_path / "a"), _run("2", tmp_path / "b")
    assert a["sent"] and a == b

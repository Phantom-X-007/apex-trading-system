"""The live pill on every v2 page (static/v2/live.js) is green only while prices are actually being read.

Audit 2026-11-21, finding A4: with the exchange unreachable since the app started (the PC's DNS or Hyperliquid timeouts, both seen on the
owner's PC), the stream kept arriving with mids_at null and the pill showed a green, pulsing "LIVE · updated 1 s ago" above figures that
were never priced. pillState is run in Node on synthetic snapshots; skipped where Node is not installed.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

LIVE_JS = Path(__file__).resolve().parents[1] / "apex/app/static/v2/live.js"


def _node():
    for c in (shutil.which("node"), "/usr/bin/node", "/opt/node22/bin/node"):
        if c and Path(c).exists():
            return c
    pytest.skip("Node is required to run the live pill's function")


def test_the_pill_is_never_green_without_a_price():
    s = LIVE_JS.read_text(encoding="utf-8")
    fn = s[s.index("function pillState("):s.index("/* end pillState */")]
    script = r'''
const assert = require('node:assert/strict');
const isNum = (v) => typeof v === "number" && isFinite(v);
const STALE_MS = 12000, DEAD_MS = 25000, T = 1_800_000_000_000;
const nowMs = () => T;
function agoS(ms) { return Math.round((T - ms) / 1000) + " s ago"; }
eval(FN);
let [k, text] = pillState({mids_at: {testnet: null, mainnet: null}}, "testnet", T - 1000, T - 1000, T, "stream");
assert.equal(k, "warn", "no price read yet must not be green: " + text);
assert.match(text, /no price/i);
[k, text] = pillState({mids_at: {testnet: T - 2000}}, "testnet", T - 1000, T - 1000, T, "stream");
assert.equal(k, "ok"); assert.match(text, /^LIVE/);
[k, text] = pillState({mids_at: {mainnet: T - 60000}}, null, T - 1000, T - 1000, T, "stream");
assert.equal(k, "warn"); assert.match(text, /prices 60 s ago/);
[k] = pillState({mids_at: {testnet: T - 2000}}, "testnet", T - 60000, T - 60000, T, "stream");
assert.equal(k, "bad");
'''
    r = subprocess.run([_node(), "-e", "const FN = " + json.dumps(fn) + ";\n" + script], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-1500:]

"""Run the browser cache functions against synthetic storage; never start the app. From the earlier GPT audit pass (docs/audit/codex), finding A1."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest


def test_api_responses_never_persist_or_cross_sessions():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for the browser storage regression")
    source = (Path(__file__).parents[1] / "apex/app/static/v2/app.js").read_text(encoding="utf-8")
    cache = source[source.index("function saveCache("):source.index("/* ------------------------------------------------------------------------------------------ network:")]
    script = r'''
const assert = require('node:assert/strict');
const items = new Map([
  ['apex2.c:/api/phone', JSON.stringify({at: 1, body: {owner_url: 'synthetic-secret'}})],
  ['apex2.c:/api/desk', JSON.stringify({at: 1, body: {raw: 'owner-only'}})],
  ['apex2.money', '"paper"'],
]);
const localStorage = {get length() {return items.size}, key(i) {return [...items.keys()][i]},
 getItem(k) {return items.get(k) ?? null}, setItem(k,v) {items.set(k,v)}, removeItem(k) {items.delete(k)}};
const DATA = {}, VIEWER = true, CACHE_MAX = 900000, slim = (k,b) => b;
eval(CACHE);
loadCache();
assert.deepEqual(DATA, {}, 'viewer must not load privileged data from a previous owner session');
assert.equal([...items.keys()].some(k => k.startsWith('apex2.c:')), false, 'legacy answers must be purged');
assert.equal(items.get('apex2.money'), '"paper"', 'preferences must survive');
for (const path of ['/api/phone', '/api/desk', '/api/audit', '/api/overview']) saveCache(path, {token: 'synthetic-secret'});
assert.equal(items.size, 1, 'API answers must remain in page memory only');
'''
    result = subprocess.run([node, "-e", "const CACHE = " + json.dumps(cache) + ";\n" + script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr

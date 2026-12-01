"""The v2 page's kept copy (localStorage) never carries the owner's answers into a view-only session, and never keeps links or tokens.

Audit 2026-11-21, finding A1 (first reported by the earlier GPT pass, docs/audit/codex/test_audit_app_cache.py): every API answer the owner's
page read, /api/phone with the owner link and the team links among them, was kept in localStorage under one shelf, and a view-only link
opened later in the same browser loaded it all (Home's "What happened" listed the owner's control log). The page's own functions are run in
Node against a fake localStorage; the app is never started. Skipped where Node is not installed.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parents[1] / "apex/app/static/v2/app.js"
NET = "/* ------------------------------------------------------------------------------------------ network:"


def _node():
    for c in (shutil.which("node"), "/usr/bin/node", "/opt/node22/bin/node"):
        if c and Path(c).exists():
            return c
    pytest.skip("Node is required to run the page's storage functions")


def _cache_src() -> str:
    s = APP_JS.read_text(encoding="utf-8")
    return s[s.index("function slim("):s.index(NET)]


def _api_src() -> str:
    s = APP_JS.read_text(encoding="utf-8")
    return s[s.index("async function api("):s.index("async function post(")]


def _wire_consts() -> str:
    """The page's own Wave 42-F wire constants (the header name, the edition ids and the licensed GET paths), as declared in app.js."""
    s = APP_JS.read_text(encoding="utf-8")
    lines = [ln for ln in s.splitlines() if ln.startswith(("const WIRE_EDITION_HEADER = ", "const LICENSED_WIRE_PATHS = "))]
    assert len(lines) == 2, lines
    return "\n".join(lines) + "\n"


PRELUDE = r'''
const assert = require('node:assert/strict');
function storage(entries) {
  const items = new Map(entries);
  return {items, get length() {return items.size}, key(i) {return [...items.keys()][i] ?? null},
    getItem(k) {return items.has(k) ? items.get(k) : null}, setItem(k, v) {items.set(k, String(v))}, removeItem(k) {items.delete(k)}};
}
const SECRET = JSON.stringify({at: 1, body: {owner: {url: 'https://pc.ts.net/?t=OWNER-SECRET'}}});
const AUDIT = JSON.stringify({at: 1, body: {audit: [{action: 'mainnet.halt', ok: true}]}});
const OVER = JSON.stringify({at: 1, body: {health: {bad: []}}});
function run(viewer, entries) {
  const localStorage = storage(entries);
  const DATA = {}, VIEWER = viewer, CACHE_MAX = 900000;
  eval(CACHE);
  return {localStorage, DATA, saveCache, loadCache, purgeCache: typeof purgeCache === 'function' ? purgeCache : null};
}
'''


def _run(script: str, extra: str = "") -> None:
    src = "const CACHE = " + json.dumps(_cache_src()) + ";\n" + extra + PRELUDE + script
    r = subprocess.run([_node(), "-e", src], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-2000:]


def test_a_view_only_link_loads_and_keeps_nothing_of_the_owners():
    _run(r'''
const legacy = [['apex2.c:/api/phone', SECRET], ['apex2.c:/api/audit?n=40', AUDIT], ['apex2.c.owner:/api/overview', OVER], ['apex2.money', '"live"']];
const v = run(true, legacy);
v.loadCache();
assert.deepEqual(v.DATA, {}, 'a view-only link must not load what an owner session kept');
assert.deepEqual([...v.localStorage.items.keys()], ['apex2.money'], 'every kept answer is cleared; preferences stay');
for (const p of ['/api/overview', '/api/desk', '/api/phone']) v.saveCache(p, {x: 1});
assert.deepEqual([...v.localStorage.items.keys()], ['apex2.money'], 'a view-only link keeps no answer on the device');
''')


def test_the_owner_keeps_ordinary_answers_but_never_links_tokens_or_the_control_log():
    _run(r'''
const o = run(false, [['apex2.c:/api/overview', OVER], ['apex2.c.owner:/api/phone', SECRET], ['apex2.c.owner:/api/overview', OVER]]);
o.loadCache();
assert.ok(o.DATA['/api/overview'] && o.DATA['/api/overview'].cached, 'the owner still opens from the kept copy');
assert.equal(o.DATA['/api/phone'], undefined, 'a kept Phones answer is never loaded');
assert.equal(o.localStorage.items.has('apex2.c:/api/overview'), false, 'the old shared shelf is cleared');
for (const p of ['/api/phone', '/api/audit?n=40', '/api/audit?n=300', '/api/log?name=x', '/api/account/raw', '/api/latency']) o.saveCache(p, {token: 'OWNER-SECRET'});
const kept = [...o.localStorage.items.entries()].map(([k, v]) => k + v).join('\n');
assert.equal(kept.includes('OWNER-SECRET'), false, 'links, tokens and the control log stay in page memory only: ' + kept);
o.saveCache('/api/desk', {live: {equity: 1}});
assert.ok(o.localStorage.items.has('apex2.c.owner:/api/desk'));
''')


def test_a_refused_link_clears_the_kept_copy():
    api = _api_src()
    _run(r'''
const o = run(false, [['apex2.c.owner:/api/desk', OVER], ['apex2.money', '"live"']]);
globalThis.localStorage = o.localStorage;
globalThis.purgeCache = o.purgeCache;
const TOKEN = 'old';
globalThis.fetch = async () => ({ok: false, status: 401, json: async () => ({error: 'unauthorized'})});
eval(API);
api('/api/desk').then(() => assert.fail('a 401 must throw'), () => {
  assert.deepEqual([...o.localStorage.items.keys()], ['apex2.money'], 'a 401 clears every kept answer');
}).catch((e) => { console.error(e); process.exit(1); });
''', extra="const API = " + json.dumps(api) + ";\n")


# ------------------------------------------------------------------------------------------------ Wave 42-F: the APEX TERMINAL edition
# The edition switch of the page (wireEdition) is stood in for by EDITION; the constants are the page's own (_wire_consts).
EDITION = "let EDITION = 'terminal';\nglobalThis.wireEdition = () => EDITION;\n"


def test_the_apex_terminal_edition_keeps_no_answer_on_the_device():
    _run(r'''
const o = run(false, [['apex2.money', '"live"']]);
for (const p of ['/api/overview', '/api/apex2', '/api/options']) o.saveCache(p, {usd_rate_map: {rows: []}, edition: 'terminal'});
assert.deepEqual([...o.localStorage.items.keys()], ['apex2.money'], 'a licensed (APEX TERMINAL) answer is never kept on the device');
EDITION = 'full';
o.saveCache('/api/overview', {health: {bad: []}});
assert.ok(o.localStorage.items.has('apex2.c.owner:/api/overview'), 'back in the full edition the owner keeps ordinary answers again');
''', extra=_wire_consts() + EDITION)


def test_api_in_apex_terminal_sends_the_edition_header_and_never_asks_outside_the_licence():
    api = _api_src()
    _run(r'''
const o = run(false, [['apex2.money', '"live"']]);
globalThis.localStorage = o.localStorage;
globalThis.purgeCache = o.purgeCache;
const TOKEN = 'owner';
let synced = 0;
globalThis.syncWireEdition = () => { synced += 1; };
const calls = [];
globalThis.fetch = async (url, opts) => { calls.push({url, headers: Object.assign({}, opts.headers)}); return {ok: true, status: 200, json: async () => ({ok: true})}; };
eval(API);
(async () => {
  await api('/api/overview');
  assert.deepEqual(calls[0], {url: '/api/overview', headers: {'X-APEX-Token': 'owner', 'X-APEX-Edition': 'terminal'}});
  await api('/api/candles', {coin: 'BTC'});
  assert.equal(calls[1].url, '/api/candles?coin=BTC');
  assert.equal(calls[1].headers['X-APEX-Edition'], 'terminal');
  for (const p of ['/api/services', '/api/controls', '/api/mainnet', '/api/desk', '/api/phone', '/api/runners']) {
    await assert.rejects(api(p), /APEX TERMINAL licence/, p);
  }
  assert.equal(calls.length, 2, 'a path outside the licence is never asked for: ' + JSON.stringify(calls));
  EDITION = 'full';
  await api('/api/services');
  assert.deepEqual(calls[2], {url: '/api/services', headers: {'X-APEX-Token': 'owner'}}, 'the full edition sends no edition header');
  assert.equal(synced, 9, 'every read first syncs the edition (drops answers read under the other one)');
})().catch((e) => { console.error(e); process.exit(1); });
''', extra="const API = " + json.dumps(api) + ";\n" + _wire_consts() + EDITION)

"""W63 E2 / E8 / E4 follow-up (client part, Pure Lane A, v26.10.2 / apex-shell-v26-10-2).

- E2: the owner's investor preview is read from the server's <meta name="apex-preview" content="investor"> (owner pages only), so the
  page's reads carry X-APEX-View-As (the viewer projection), a banner says so with Exit, Exit leaves ?preview, and HALT / FLATTEN (and
  disarm) stay reachable and are sent with the owner's authority.
- E8: ?t=<token> leaves the address bar at the top of app.js, unconditionally; the classic page strips it unconditionally too.
- E4 follow-up: a risk reduction whose connection was reset is sent once more; nothing else is resent.
The functions are evaluated in node from the shipped files, not copies.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from apex.app import version as V

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "apex" / "app" / "static"
APP = (STATIC / "v2" / "app.js").read_text(encoding="utf-8")
LIVE = (STATIC / "v2" / "live.js").read_text(encoding="utf-8")
CLASSIC = (STATIC / "app.js").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed")


def _fn(src: str, head: str) -> str:
    """The source of a top-level function, from its head to the first closing brace at column 0."""
    i = src.index(head)
    j = src.index("\n}\n", i)
    return src[i:j + 2]


def _line(src: str, head: str) -> str:
    i = src.index(head)
    return src[i:src.index("\n", i)]


def _node(js: str) -> dict:
    out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


@needs_node
def test_link_token_is_stripped_from_the_address_bar():
    js = _fn(APP, "function stripLinkToken(") + """
const calls = [];
const hist = { state: {k: 1}, replaceState(s, t, u) { calls.push([s, u]); } };
const a = stripLinkToken({ href: "https://pc.ts.net/v2/?t=SECRET&edition=terminal#/home" }, hist);
const b = stripLinkToken({ href: "https://pc.ts.net/v2/?edition=terminal" }, hist);
const c = stripLinkToken({ href: "https://pc.ts.net/?t=SECRET" }, hist);
console.log(JSON.stringify({ a, b, c, calls }));
"""
    r = _node(js)
    assert r["a"] is True and r["b"] is False and r["c"] is True
    assert [u for _, u in r["calls"]] == ["/v2/?edition=terminal#/home", "/"]
    assert all("SECRET" not in u for _, u in r["calls"])
    assert APP.index("stripLinkToken(location, history);") < APP.index("const view = $(\"#view\");")   # before anything renders


def test_classic_page_strips_the_token_unconditionally():
    block = CLASSIC[CLASSIC.index("// Audit A18 / W63 E8"):]
    block = block[:block.index("} catch (_) {}")]
    assert 'sp.delete("t")' in block and "hasManifest" not in block and "standalone" not in block
    assert "hasManifest" not in APP


@needs_node
def test_exit_leaves_the_preview_query_and_never_keeps_a_token():
    js = _fn(APP, "function previewExitUrl(") + """
console.log(JSON.stringify([
  previewExitUrl("https://pc/?preview=investor"),
  previewExitUrl("https://pc/v2/?preview=investor&edition=terminal#/risk"),
  previewExitUrl("https://pc/v2/?view_as=viewer&t=SECRET"),
  previewExitUrl("https://pc/v2/#/home"),
]));
"""
    assert _node(js) == ["/", "/v2/?edition=terminal#/risk", "/v2/", None]


def test_preview_comes_from_the_server_meta_for_an_owner_page_only():
    line = _line(APP, "const IS_PREVIEW = ")
    assert line.startswith('const IS_PREVIEW = ROLE === "owner" && (meta("apex-preview") === "investor"')
    assert 'meta[name="apex-preview"]' in LIVE and "\"owner\"" in LIVE[LIVE.index("function isInvestorPreview"):][:600]


@needs_node
def test_kill_controls_stay_reachable_in_the_preview_and_nothing_else():
    pre = "const IS_PREVIEW = true, VIEWER = true;\n"
    js = pre + _line(APP, "const isRiskReduction = ") + "\n" + _line(APP, "const KILL_IN_PREVIEW = ") + """
console.log(JSON.stringify([
  KILL_IN_PREVIEW("mainnet.halt", {value: true}), KILL_IN_PREVIEW("mainnet.flatten", {value: true}),
  KILL_IN_PREVIEW("runner.halt", {target: "x", value: true}), KILL_IN_PREVIEW("runner.flatten", {target: "x", value: true}),
  KILL_IN_PREVIEW("mainnet.disarm", {}),
  KILL_IN_PREVIEW("mainnet.halt", {value: false}), KILL_IN_PREVIEW("runner.halt", {value: "true"}),
  KILL_IN_PREVIEW("mainnet.arm", {value: true}), KILL_IN_PREVIEW("testnet.gear", {value: 3}), KILL_IN_PREVIEW("job.run", {target: "x"}),
]));
"""
    assert _node(js) == [True] * 5 + [False] * 5
    assert "(VIEWER && !KILL_IN_PREVIEW(action, params)) || UI.edition" in _line(APP, "const act = ")
    assert 'if (!h || (VIEWER && !IS_PREVIEW) || UI.edition === "terminal") return "";' in APP
    assert "const stopAll = VIEWER && !IS_PREVIEW ?" in APP
    assert "if (VIEWER && !KILL_IN_PREVIEW(action, params)) { toast(\"View only\"" in APP


@needs_node
def test_preview_reads_carry_view_as_and_risk_reductions_go_as_the_owner():
    js = "const TOKEN = 'tok'; let IS_PREVIEW = true; const sent = [];\n" \
         "global.fetch = async (path, init) => { sent.push(init.headers); return { json: async () => ({ ok: true }) }; };\n" \
         + _fn(APP, "async function post(") + _line(APP, "let POST_AS_OWNER = ") + "\n" + _fn(APP, "function sendControl(") + """
(async () => {
  await post("/api/control", { action: "testnet.gear" });
  const p = sendControl({ action: "mainnet.halt" }, true);
  const after = POST_AS_OWNER;                     // reset as soon as the call returns its promise
  await p;
  await sendControl({ action: "testnet.gear" }, false);
  IS_PREVIEW = false;
  await post("/api/control", { action: "mainnet.halt" });
  sent.push({ after });
  console.log(JSON.stringify(sent));
})();
"""
    a, b, c, d, flag = _node(js)
    assert a.get("X-APEX-View-As") == "viewer" and "X-APEX-View-As" not in b
    assert c.get("X-APEX-View-As") == "viewer" and "X-APEX-View-As" not in d and flag == {"after": False}
    assert all(h["X-APEX-Token"] == "tok" for h in (a, b, c, d))


@needs_node
def test_a_risk_reduction_is_retried_once_on_a_connection_reset_and_nothing_else_is():
    js = "let IS_PREVIEW = false; let script = []; let calls = 0; const used = [];\n" \
         "async function step(name) { calls++; used.push(name); const s = script.shift(); if (s === 'reset') throw new TypeError('Failed to fetch'); return s; }\n" \
         "const sendControl = (body, asOwner) => step(asOwner ? 'owner' : 'post');\n" \
         + _line(APP, "const RISK_RETRY_DELAY_MS = ") + "\n" + _fn(APP, "async function postControl(") + """
const nosleep = async () => {};
async function run(seq, risk) { script = seq.slice(); calls = 0; try { const r = await postControl({}, risk, nosleep); return [calls, r]; } catch (e) { return [calls, "threw"]; } }
(async () => {
  const out = [];
  out.push(await run(["reset", { ok: true }], true));          // reset, then answered: one retry
  out.push(await run(["reset", "reset"], true));               // reset twice: one retry, then UNCONFIRMED to the caller
  out.push(await run([{ ok: false, error: "HTTP 503" }], true));  // an HTTP answer is reported, not resent
  out.push(await run(["reset", { ok: true }], false));         // any other control is never resent
  out.push(await run([{ ok: true }], true));
  IS_PREVIEW = true; used.length = 0;
  await run(["reset", { ok: true }], true); await run([{ ok: true }], false);
  out.push(used);                                               // in the preview: a reduction (and its retry) as the owner's, others via post
  console.log(JSON.stringify(out));
})();
"""
    assert _node(js) == [[2, {"ok": True}], [2, "threw"], [1, {"ok": False, "error": "HTTP 503"}], [1, "threw"], [1, {"ok": True}],
                         ["owner", "owner", "post"]]
    assert "res = await postControl({ action, params: clean }, isRiskReduction(action, clean));" in APP


@needs_node
def test_preview_banner_is_built_without_html_and_offers_exit():
    js = _fn(APP, "function previewBanner(") + _fn(APP, "function previewBannerEl(") + r"""
function node(tag) { return { tag, kids: [], attrs: {}, textContent: "", className: "", id: "",
  appendChild(k) { this.kids.push(k); return k; }, setAttribute(k, v) { this.attrs[k] = v; } }; }
const main = node("div"); main.firstChild = null; main.insertBefore = function (k) { this.kids.unshift(k); };
let made = null;
const doc = { querySelector: (s) => (s === ".main" ? main : null), getElementById: (id) => (made && id === made.id ? made : null),
  createElement: node, createTextNode: (t) => ({ text: t }) };
made = previewBanner(doc);
const again = previewBanner(doc);
const stub = previewBanner({ querySelector: () => ({}) });   // a DOM without getElementById/createElement: no banner, no throw
const btn = made.kids[1];
console.log(JSON.stringify({ role: made.attrs.role, id: made.id, again, stub, exit: btn.attrs["data-exit-preview"], label: btn.textContent,
  text: made.kids[0].kids[0].textContent + made.kids[0].kids[1].text, n: main.kids.length }));
"""
    r = _node(js)
    assert r["role"] == "status" and r["id"] == "preview-banner" and r["again"] is None and r["stub"] is None and r["n"] == 1
    assert r["exit"] == "1" and r["label"] == "Exit preview"
    assert r["text"].startswith("Investor preview") and "HALT and FLATTEN still work" in r["text"]
    body = _fn(APP, "function previewBanner(") + _fn(APP, "function previewBannerEl(")
    assert "innerHTML" not in body and "insertAdjacentHTML" not in body
    assert ".preview-banner {" in (STATIC / "v2" / "app.css").read_text(encoding="utf-8")


def test_exit_navigates_without_the_preview_query():
    i = APP.index('if (e.target.closest("[data-exit-preview]")) {')
    block = APP[i:i + 700]
    assert "previewExitUrl(location.href)" in block and "location.replace(out)" in block


def test_version_and_shell_bumped_in_lockstep():
    assert V.VERSION == "26.10.2" and V.SHELL == "apex-shell-v26-10-2"
    assert f'const SHELL = "{V.SHELL}";' in (STATIC / "sw.js").read_text(encoding="utf-8")


def test_no_browser_storage_added_for_the_preview():
    added = re.findall(r"(?:localStorage|sessionStorage|indexedDB)\.\w+\(", _fn(APP, "function previewBannerEl(") + _fn(APP, "function stripLinkToken(")
                       + _fn(APP, "async function postControl(") + _fn(APP, "function previewExitUrl("))
    assert added == []


def test_classic_confirm_dialog_escapes_the_runner_name():
    # d.effect is written to #cf-body.innerHTML; the runner name comes from server data (#617 review P1)
    classic = (STATIC / "app.js").read_text(encoding="utf-8")
    i = classic.index("function describe(action, p) {")
    body = classic[i:classic.index("\n}\n", i)]
    assert "state/hl_core_exec/${esc(p.target)}/" in body
    assert "state/hl_core_exec/${p.target}" not in body

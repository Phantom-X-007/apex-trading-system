"""APEX Control Center 2.0 (apex/app/static/v2): served beside the classic page with the same token, reads only routes the server has,
sends exactly the controls the classic page sends (with the classic page's own confirmation text and typed phrases) and no other, has a
place for every classic page, and loads nothing from outside. Owner, 2026-11-20: "make sure nothing is lost from the first panel"."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from apex.app import apex2_data as A2
from apex.app import controls as C
from apex.app import server as S
from tests.test_app import TOKEN, _req, root, server  # noqa: F401  (fixtures)

STATIC = Path(__file__).resolve().parents[1] / "apex" / "app" / "static"
V2 = STATIC / "v2"
JS = (V2 / "app.js").read_text(encoding="utf-8")
OLD_JS = (STATIC / "app.js").read_text(encoding="utf-8")
CK = {"Cookie": f"{S.COOKIE}={TOKEN}"}


def _v2_actions() -> set:
    m = re.search(r"const V2_ACTIONS = \[([^\]]*)\]", JS)
    assert m, "V2_ACTIONS list not found"
    return set(re.findall(r'"([a-z_.]+)"', m.group(1)))


def _called_actions(js: str) -> set:
    """Every action named in an act(...) or control(...) call, or a data-act attribute written literally."""
    return set(re.findall(r'\b(?:act|control)\(\s*"([a-z_]+\.[a-z_]+|[a-z_]+)"', js)) | set(re.findall(r'data-act="([a-z_.]+)"', js))


# ------------------------------------------------------------------------------------------------ served with the token
def test_v2_is_served_with_the_token_and_its_files_only(server):
    for path in ("/", "/v2", "/v2/", "/v2/index.html"):
        assert _req(server, path)[0] == 401                                  # no cookie: the locked page
        code, body, h = _req(server, path, headers=CK)
        assert code == 200 and h["Content-Type"].startswith("text/html")
        html = body.decode("utf-8")
        assert f'<meta name="apex-token" content="{TOKEN}">' in html and "{{TOKEN}}" not in html
        assert '<meta name="apex-role" content="owner">' in html
        assert re.search(r'src="/v2/chart\.js\?v=\d+"', html)
        assert re.search(r'src="/v2/depth\.js\?v=\d+"', html)
        assert re.search(r'src="/v2/app\.js\?v=\d+"', html) and re.search(r'href="/v2/app\.css\?v=\d+"', html)
        assert re.search(r'src="/v2/live\.js\?v=\d+"', html) and re.search(r'href="/v2/live\.css\?v=\d+"', html)   # the live layer, versioned the same way
        assert re.search(r'href="/v2/terminal\.css\?v=\d+"', html)
        assert "APEX Terminal" in html and "Classic view" not in html       # unified single control panel
    code, body, h = _req(server, "/v2/app.js?v=1")
    assert code == 200 and h["Content-Type"].startswith("text/javascript") and b"V2_ACTIONS" in body and "immutable" in h["Cache-Control"]
    assert _req(server, "/v2/app.css")[0] == 200
    assert _req(server, "/v2/chart.js")[0] == 200
    assert _req(server, "/v2/terminal.css")[0] == 200
    for bad in ("/v2/DATA_MAP.md", "/v2/../server.py", "/v2/%2e%2e/server.py", "/v2/nope.js"):
        assert _req(server, bad)[0] == 404
    code, body, _ = _req(server, "/?classic=1", headers=CK)                  # explicit legacy fallback still reachable when requested
    assert code == 200 and b"/static/app.js?v=" in body


def test_the_bundled_fonts_are_served_as_woff2_and_their_licences_ship_with_them(server):
    """2026-11-21: Inter and JetBrains Mono are not installed on Windows, so the page ships its faces (static/v2/fonts) and fetches none."""
    css = (V2 / "app.css").read_text(encoding="utf-8")
    urls = re.findall(r'url\("(/v2/fonts/[^"?]+)(\?v=[^"]+)?"\)', css)
    assert len(urls) >= 4
    for path, ver in urls:
        f = V2 / path[len("/v2/"):]
        assert f.is_file() and f.read_bytes()[:4] == b"wOF2", path
        code, body, h = _req(server, path + ver)                                  # no cookie needed, as for app.js
        assert code == 200 and h["Content-Type"] == "font/woff2" and body == f.read_bytes() and "immutable" in h["Cache-Control"]
    assert css.count("@font-face") == len(urls) and css.count("font-display: swap") == len(urls)
    for fam in ("Inter", "Archivo", "JetBrainsMono"):
        assert "SIL Open Font License" in (V2 / "fonts" / f"LICENSE-{fam}.txt").read_text(encoding="utf-8")
    assert _req(server, "/v2/fonts/LICENSE-Inter.txt")[0] == 404 and _req(server, "/v2/fonts/nope.woff2")[0] == 404
    assert _req(server, "/v2/fonts/../../server.py")[0] == 404
    assert "font-variant-numeric: tabular-nums" in css and "--num: \"Archivo\"" in css


def test_the_header_the_page_sends_is_the_classic_one():
    assert "document.querySelector(`meta[name=\"${n}\"]`)" in JS and 'meta("apex-token")' in JS
    assert JS.count('"X-APEX-Token": TOKEN') == 2                            # GET and POST, as the classic page
    assert "localStorage" in JS and "try {" in JS                              # the kept copy is guarded


def test_the_apex2_route_answers_with_the_token(server, tmp_path, monkeypatch):
    monkeypatch.setattr(A2, "SHADOW", tmp_path / "none")
    monkeypatch.setattr(A2, "LIQ", tmp_path / "none.json")
    A2._cache.clear()
    assert _req(server, "/api/apex2")[0] == 401
    code, body, _ = _req(server, "/api/apex2", headers={"X-APEX-Token": TOKEN})
    d = json.loads(body)
    assert code == 200 and d["liquidation"] is None and d["trials"] > 0 and {v["name"] for v in d["venues"]} >= {"hyperliquid", "binance"}


# ------------------------------------------------------------------------------------------------ reads only what the server has
def test_every_api_path_the_page_reads_is_a_server_route():
    paths = set(re.findall(r'"(/api/[a-zA-Z0-9_/-]+)"', JS))
    assert paths, "no API paths found"
    routes = set(S.routes())
    posts = {"/api/control", "/api/shutdown"}
    special = {"/api/phone"}                                                   # served before the routes table: owner only, it carries the links
    missing = sorted(p for p in paths if p not in routes and p not in posts and p not in special)
    assert not missing, f"v2 reads paths the server does not serve: {missing}"
    assert set(re.findall(r'post\(\s*"([^"]+)"', JS)) == posts == set(re.findall(r'post\(\s*"([^"]+)"', OLD_JS))
    old = set(re.findall(r'"(/api/[a-zA-Z0-9_/]+)"', OLD_JS))                  # parity: every read of the classic page is read here too
    assert old <= paths, f"the classic page reads what v2 does not: {sorted(old - paths)}"


# ------------------------------------------------------------------------------------------------ no new control
def test_v2_sends_exactly_the_classic_pages_controls():
    allowed, classic = _v2_actions(), _called_actions(OLD_JS) - {"action"}
    named = set(re.findall(r'"([a-z_]+(?:\.[a-z_]+)?)"', JS)) & set(C.ACTIONS)      # every control action the page names anywhere
    assert named <= allowed, f"named but not in V2_ACTIONS: {named - allowed}"
    assert allowed == classic, f"missing here: {classic - allowed}; not in the classic page: {allowed - classic}"
    assert allowed <= set(C.ACTIONS)
    assert "if (!V2_ACTIONS.includes(action))" in JS                           # the page itself refuses anything else


def test_every_classic_control_action_is_sent_from_a_v2_panel():
    sent = _called_actions(JS) - {"action"}
    classic = _called_actions(OLD_JS) - {"action"}
    assert classic <= sent, f"a classic control with no button here: {sorted(classic - sent)}"
    assert sent <= classic, f"v2 sends an action the classic page does not: {sorted(sent - classic)}"


def _case(js: str, action: str) -> str:
    m = re.search(r'case "' + re.escape(action) + r'":( \{)?\n(.*?)(?=\n    case "|\n    default:)', js, re.S)
    assert m, f"no describe case for {action}"
    return m.group(2).strip()


def test_the_confirmation_text_and_phrases_are_the_classic_pages():
    for a in _v2_actions() - {"health.refresh"}:                              # the classic page has no own text for health.refresh either
        assert _case(JS, a) == _case(OLD_JS, a), a
    old_phrases = re.findall(r'^  "([a-z_.]+)": \((?:p)?\) =>', OLD_JS, re.M)
    assert old_phrases and set(old_phrases) == set(re.findall(r'^  "([a-z_.]+)": \((?:p)?\) =>', JS, re.M))
    assert "testnet.reset" in old_phrases                                     # the phrase the server asks for (controls.py), 2026-11-20
    for a in old_phrases:                                                     # every typed phrase, the classic page's own line
        line = re.search(r'^  "' + re.escape(a) + r'": .*$', JS, re.M).group(0)
        assert line in OLD_JS, a
    body = lambda js, name: re.search(r"function " + name + r"\(.*?\n}\n", js, re.S).group(0)
    assert body(JS, "confirmDialog").replace('    $("#cf-ok").className = d.level === "danger" ? "" : d.level === "caution" ? "" : "";\n', "") == \
        body(OLD_JS, "confirmDialog").replace('    $("#cf-ok").className = d.level === "danger" ? "" : d.level === "caution" ? "" : "";\n', "")


def test_no_order_or_money_moving_path():
    low = JS.lower()
    for word in ("/exchange", "withdraw(", "placeorder", "\"order\""):
        assert word not in low, word
    # arming is the classic page's flow: the phrase the server names, typed in the confirmation box (PHRASE["mainnet.arm"] is p._phrase)
    assert 'act("mainnet.arm", { _phrase: m.arm_phrase, _cap: c.cap_usd }' in JS and 'act("mainnet.arm", { _phrase: m.arm_phrase, _cap: c.cap_usd }' in OLD_JS
    # the mainnet settings carry the classic page's three fields and nothing else (no stop, limit or weight can be written)
    calls = re.findall(r'control\("mainnet\.config", \{ value: \{ (.*?) \} \}\)', JS)
    assert len(calls) == 1 and re.findall(r"(\w+):", calls[0]) == ["address", "agent_address", "cap_usd"]


# ------------------------------------------------------------------------------------------------ nothing from outside this PC
@pytest.mark.parametrize("name", [
    "index.html", "chart.js", "depth.js", "app.js", "app.css", "live.js", "live.css", "terminal.css",
    "wow_skin.css", "ticker_tape.js", "pro_widgets.js", "cockpit_viz.js", "sim_studio.js", "war_room_viz.js",
    "admin_console.js", "arsenal_viz.js", "venue_hub.js", "predictions_viz.js", "intel_workbench.js",
    "alert_triage.js", "edition_studio.js", "frontier_os.css", "atelier_gallery.js", "atelier_os.css", "desk_feeds_viz.js",
    "liquidation.js", "liquidation.css",
])
def test_nothing_is_loaded_from_another_host(name):
    text = (V2 / name).read_text(encoding="utf-8")
    for url in re.findall(r"(?:https?:)?//[A-Za-z0-9.\-]+(?::\d+)?", text):
        host = url.split("//", 1)[1].split(":")[0]
        # the classic Phones page's own outgoing link (opened by the owner in a new tab) and a placeholder: nothing is fetched from either
        if name == "app.js" and host in ("tailscale.com", "hc-ping.com"):
            continue
        assert host in ("127.0.0.1", "localhost"), f"{name} names {url}"
    assert "fetch(\"http" not in text and "url(http" not in text
    assert "@import" not in text and "fonts.googleapis" not in text
    if name == "index.html":
        assert re.findall(r'<script[^>]*src="([^"]+)"', text) == [
            "/v2/chart.js", "/v2/depth.js", "/v2/ticker_tape.js", "/v2/pro_widgets.js",
            "/v2/cockpit_viz.js", "/v2/sim_studio.js", "/v2/war_room_viz.js", "/v2/admin_console.js",
            "/v2/arsenal_viz.js", "/v2/venue_hub.js", "/v2/predictions_viz.js", "/v2/frontier_viz.js",
            "/v2/intel_workbench.js", "/v2/desk_feeds_viz.js", "/v2/liquidation.js", "/v2/alert_triage.js", "/v2/edition_studio.js",
            "/v2/atelier_gallery.js", "/v2/app.js", "/v2/live.js",
        ]
        assert "<script>" not in text                                          # the server's policy allows no inline script


def test_the_page_parses():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    r = subprocess.run([node, "--check", str(V2 / "app.js")], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr


# ------------------------------------------------------------------------------------------------ 2026-11-20: the panels connected
def test_the_new_read_routes_answer_with_the_token(server, tmp_path, monkeypatch):
    for name in ("IDEAS", "SHOCKS"):
        monkeypatch.setattr(A2, name, tmp_path / name.lower())
    A2._cache.clear()
    sent = []
    monkeypatch.setattr(A2, "_default_post", lambda body: sent.append(body) or [{"t": 1, "o": "1", "h": "2", "l": "1", "c": "2", "v": "0"}])
    H = {"X-APEX-Token": TOKEN}
    for path in ("/api/candles?coin=BTC", "/api/ideas", "/api/shocks"):
        assert _req(server, path)[0] == 401
    code, body, _ = _req(server, "/api/shocks", headers=H)
    assert code == 200 and json.loads(body) == []                              # no folder: an empty list
    code, body, _ = _req(server, "/api/ideas", headers=H)
    assert code == 200 and json.loads(body)["missing"] is True
    code, body, _ = _req(server, "/api/candles?coin=ETH&interval=4h", headers=H)
    d = json.loads(body)
    assert code == 200 and d["ok"] and d["interval"] == "4h" and sent[0]["req"]["coin"] == "ETH"
    code, body, _ = _req(server, "/api/candles?coin=..%2Fx", headers=H)
    assert code == 200 and json.loads(body)["ok"] is False and len(sent) == 1


def test_a_view_only_link_gets_shock_addresses_shortened():
    ev = [{"type": "wallet_exit", "coin": "ETH", "links": ["0x" + "d" * 40], "source": "wallet 0x" + "e" * 40}]
    v = S.for_viewer("/api/shocks", ev)
    assert "d" * 40 not in json.dumps(v) and "e" * 40 not in json.dumps(v) and v[0]["links"] == ["0xdddd…dddd"]
    assert ev[0]["links"] == ["0x" + "d" * 40]                                # the owner's answer is not changed


# ------------------------------------------------------------------------------------------------ the money switch
def _top_level_chunks(js: str):
    """(name, text) for each top-level statement of app.js: a function's name, or the object a page is set on (PAGES.home)."""
    out, name, buf = [], "", []
    for ln in js.splitlines(keepends=True):
        if ln[:1] not in ("", " ", "\t", "}", ")", "]", "\n") and not ln.startswith("//") and not ln.startswith("/*"):
            if buf:
                out.append((name, "".join(buf)))
            m = re.match(r"(?:async\s+)?function\s+(\w+)|(?:const|let)\s+(\w+)|(PAGES\.\w+)", ln)
            name = next((g for g in (m.groups() if m else ()) if g), ln[:30])
            buf = []
        buf.append(ln)
    out.append((name, "".join(buf)))
    return out


def test_only_the_account_picker_reads_an_account_of_the_desk():
    """Live is desk.mainnet and Testnet desk.live: only acc() picks between them, by the switch. slim() keeps both in the saved copy;
    the Venues tiles say whether each is reachable (its ok and error), never its figures."""
    readers = {}
    for name, text in _top_level_chunks(JS):
        for m in re.finditer(r"\b(\w+)\.(live|mainnet)\b(\.\w+)?", text):
            if m.group(1) == "RULES":                                           # the rule constants, not an account
                continue
            readers.setdefault(name, set()).add(m.group(0))
    assert set(readers) == {"slim", "acc", "venuesHtml"}, readers
    assert readers["venuesHtml"] == {"dk.live"}
    v = dict(_top_level_chunks(JS))["venuesHtml"]
    assert re.findall(r"\bL\.(\w+)", v) and set(re.findall(r"\bL\.(\w+)", v)) <= {"ok", "error"}
    a = dict(_top_level_chunks(JS))["acc"]
    assert 'const a = dk ? (m === "live" ? dk.mainnet : dk.live) : null;' in a


def test_in_paper_mode_home_never_reads_the_desks_live_account_figures():
    a = dict(_top_level_chunks(JS))["acc"]
    paper = re.search(r'if \(m === "paper"\) \{(.*?)\n  \}\n', a, re.S).group(1)
    assert not re.search(r"\.(live|mainnet)\b|read_ms|windows|\bdk\.risk\b", paper)
    assert set(re.findall(r"\bdk\.(\w+)", paper)) == {"open", "trades", "closed"}          # the paper books' own ledgers, filtered to the book
    assert paper.count(".book === name") == 3
    rk = dict(_top_level_chunks(JS))["riskOf"]
    p_branch = re.search(r'if \(A\.money === "paper"\) \{(.*?)\n  \}', rk, re.S).group(1)
    assert "deskRisk" not in p_branch and "dk." not in p_branch and "/api/desk" not in p_branch
    home = dict(_top_level_chunks(JS))["PAGES.home"]
    assert 'D("/api/desk")' not in home and "acc()" in home                          # Home's figures come through acc() only


def test_stops_are_picked_by_the_switch_only():
    chunks = dict(_top_level_chunks(JS))
    users = [n for n, t in chunks.items() if re.search(r"\.stops\b", t)]
    assert users == ["stopsFor"], users
    assert 'const STOPS_OF = { live: "mainnet", testnet: "testnet" };' in JS
    for n in ("PAGES.trade", "stopsProt"):
        assert "stopsFor(UI.money)" in chunks[n]


HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const el = () => ({ innerHTML: "", textContent: "", hidden: false, value: "", open: false, className: "", dataset: {}, style: {},
  classList: { add() {}, remove() {} }, addEventListener() {}, appendChild() {}, focus() {}, showModal() {}, close() {}, remove() {} });
const els = {};
const document = { querySelector: (s) => (s.startsWith("meta") ? { content: s.includes("token") ? "tok" : "" } : (els[s] = els[s] || el())),
  querySelectorAll: () => [], addEventListener() {}, body: el(), hidden: false, activeElement: null, title: "" };
const store = {};
const ctx = { document, window: { addEventListener() {} }, location: { hash: "#/home" }, console,
  localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); }, removeItem: (k) => { delete store[k]; }, key: () => null, get length() { return 0; } },
  fetch: () => new Promise(() => {}), setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, URLSearchParams, Date, Math, JSON, Object, Array, String, Number, isFinite };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8") + "\n;globalThis.__T = { DATA, UI, PAGES };", ctx);
const T = ctx.__T, now = Date.now(), fx = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
for (const [k, v] of Object.entries(fx)) T.DATA[k] = { body: v, at: now };
const out = {};
for (const m of ["live", "testnet", "paper"]) {
  T.UI.money = m;
  out[m] = { home: T.PAGES.home.render({ sec: "home" }), trade: T.PAGES.trade.render({ sec: "trade" }), risk: T.PAGES.risk.render({ sec: "risk" }) };
}
process.stdout.write(JSON.stringify(out));
"""


def _fixtures(now_ms: int) -> dict:
    acct = lambda venue, eq, coin: {"ok": True, "venue": venue, "book": venue, "equity": eq, "read_ms": now_ms, "track_since": "2026-11-01T00:00:00",
                                    "windows": {"track": {"total_pnl": eq / 100}, "1d": {"total_pnl": 1.0}}, "curves": {"track": {"pnl": []}},
                                    "open": [{"coin": coin, "side": "long", "qty": 1, "entry": 1, "mark": 100, "value": 1000, "upnl": 1, "liq": 50}], "feed": [], "closed": []}
    desk = {"testnet_runner": "stack_core", "active": "testnet", "live": acct("Hyperliquid testnet", 11111.0, "TNCOIN"),
            "mainnet": acct("Hyperliquid mainnet", 22222.0, "MNCOIN"),
            "open": [{"book": "paper", "coin": "PPCOIN", "side": "short", "qty": 1, "entry": 1, "mark": 1, "value": 500, "upnl": 0}], "trades": [], "closed": []}
    runners = {"runners": [{"name": "paper", "equity": 33333.0, "start_equity": 30000.0, "return": 0.111, "ran_age_s": 5,
                            "curve": [[now_ms - 86400e3, 30000.0], [now_ms, 33333.0]], "flags": {}},
                           {"name": "stack_core/testnet", "testnet": True, "flags": {}}]}
    a2 = {"venues": [], "trials": 1, "clone_groups": {"groups": []}, "clock": {"measured": False, "source": "h"},
          "stops": {"testnet": {"on": True, "source": "s", "switch": "f", "resting": [{"coin": "TNCOIN", "protects": "long", "qty": 1, "trigger": 80}], "failed": {}},
                    "mainnet": {"on": True, "source": "m", "switch": "c", "resting": [{"coin": "MNCOIN", "protects": "long", "qty": 1, "trigger": 70}], "failed": {}}}}
    return {"/api/desk": desk, "/api/runners": runners, "/api/apex2": a2, "/api/overview": {"health": {"bad": []}, "loops": [], "flags": [], "notices": []}}


def _rendered(tmp_path) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    import time
    (tmp_path / "h.js").write_text(HARNESS, encoding="utf-8")
    (tmp_path / "fx.json").write_text(json.dumps(_fixtures(int(time.time() * 1000))), encoding="utf-8")
    r = subprocess.run([node, str(tmp_path / "h.js"), str(V2 / "app.js"), str(tmp_path / "fx.json")], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _nav(html: str) -> tuple:
    m = re.search(r'Net asset value</abbr></span><span class="big"[^>]*>(.*?)</span>.*?<span class="src[^"]*">(.*?) · ', html, re.S)
    assert m, html[:400]
    return m.group(1), m.group(2)


def test_homes_nav_is_the_equity_of_the_account_it_names(tmp_path):
    out = _rendered(tmp_path)
    assert _nav(out["live"]["home"]) == ("$22,222", "Hyperliquid mainnet account")             # desk.mainnet.equity
    assert _nav(out["testnet"]["home"]) == ("$11,111", "Hyperliquid testnet account")          # desk.live.equity
    assert _nav(out["paper"]["home"]) == ("$33,333", "Paper runner paper, last pass")          # the paper runner's own equity


def test_each_money_shows_its_own_figures_only(tmp_path):
    out = _rendered(tmp_path)
    own = {"live": ("22,222", "MNCOIN"), "testnet": ("11,111", "TNCOIN"), "paper": ("33,333", "PPCOIN")}
    for m, pages in out.items():
        for page, html in pages.items():
            for other, (eq, coin) in own.items():
                if other == m:
                    continue
                assert eq not in html, (m, page, eq)
                assert f"#/coin/{coin}" not in html, (m, page, coin)
        assert f"#/coin/{own[m][1]}" in pages["trade"]
    assert '<td class="n">80 <span' in out["testnet"]["trade"] and '<td class="n">70 <span' in out["live"]["trade"]                   # each copy's own stop in the Stop column
    assert "Stop" not in re.findall(r"<th[^>]*>(.*?)</th>", out["paper"]["trade"])


HARNESS_PAGES = HARNESS.replace('''const out = {};
for (const m of ["live", "testnet", "paper"]) {
  T.UI.money = m;
  out[m] = { home: T.PAGES.home.render({ sec: "home" }), trade: T.PAGES.trade.render({ sec: "trade" }), risk: T.PAGES.risk.render({ sec: "risk" }) };
}''', '''const out = {};
for (const m of ["live", "testnet", "paper"]) {
  T.UI.money = m;
  T.UI.stage = "idea";
  out[m] = { coin: T.PAGES.coin.render({ sec: "coin", coin: "TNCOIN" }), markets: T.PAGES.markets.render({ sec: "markets", tab: "moving" }),
    ideas: T.PAGES.strategies.render({ sec: "strategies", tab: "pipeline" }), research: T.PAGES.strategies.render({ sec: "strategies", tab: "research" }),
    risk: T.PAGES.risk.render({ sec: "risk" }), balances: T.PAGES.treasury.render({ sec: "treasury", tab: "balances" }),
    venues: T.PAGES.treasury.render({ sec: "treasury", tab: "venues" }) };
}''')


def test_the_connected_panels_draw_from_their_reads(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    import time
    now = int(time.time() * 1000)
    fx = _fixtures(now)
    fx["/api/desk"]["live"]["feed"] = [{"t": now - 3600e3, "coin": "TNCOIN", "side": "buy", "qty": 1, "px": 101.0}]
    fx["/api/apex2"].update({"clock": {"measured": True, "skew_s": 0.4, "at": "2026-11-20T08:00:00", "bad": [], "warn_s": 5, "hard_s": 10, "source": "state/fund/health.json"},
        "accounts": {"items": [{"key": "hl_main", "label": "Hyperliquid main account", "status": "connected", "seen": "address: set", "how": "h"}],
                     "counts": {"connected": 1, "demo": 0, "not set up": 0}, "total": 1},
        "ledger": {"source": "state/treasury", "files": ["sweeps.jsonl"], "rows": [{"t": "2026-11-19T00:00:00", "kind": "sweep", "usd": 123.45}], "unreadable": 0},
        "shock_recorder": {"files": 1, "newest": "2026-11-20.jsonl"}})
    fx["/api/candles?coin=TNCOIN&interval=1h"] = {"ok": True, "source": "Hyperliquid mainnet public candles (candleSnapshot)",
                                                   "candles": [[now - 7200e3 + i * 3600e3, 100, 103, 99, 102, 1] for i in range(3)]}
    fx["/api/ideas"] = {"source": "state/ideas", "runs": [{"file": "a.json", "queued": 1, "rejected": 0, "errors": []}], "total": 1, "notes": [],
                        "ideas": [{"name": "wallet_exit", "lens": "propagation", "premise": "skilled wallets leave first", "triage": {"status": "reviewed 7/10", "survival": 7}, "file": "a.json"}]}
    fx["/api/shocks"] = [{"type": "wallet_exit", "coin": "SOL", "size": 2, "source": "wallet book", "detected_at": "2026-11-20T08:00:00Z", "links": ["ETH", {"coin": "BTC", "why": "same holders"}]}]
    fx["/api/strategies"] = {"rows": {}, "stacks": []}
    fx["/api/research"] = {"counts": {}, "studies": [], "clusters": [], "registry": []}
    fx["/api/portfolio"] = {"accounts": []}
    (tmp_path / "h.js").write_text(HARNESS_PAGES, encoding="utf-8")
    (tmp_path / "fx.json").write_text(json.dumps(fx), encoding="utf-8")
    r = subprocess.run([node, str(tmp_path / "h.js"), str(V2 / "app.js"), str(tmp_path / "fx.json")], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    t = out["testnet"]
    assert '<g class="candles">' in t["coin"] and 'class="fm buy"' in t["coin"] and "Price history unavailable" not in t["coin"]
    assert 'class="fm' not in out["live"]["coin"]                                  # the testnet fill is not on the real-money chart
    assert "wallet_exit" in t["markets"] and "#/coin/SOL" in t["markets"] and "#/coin/BTC" in t["markets"]
    assert "wallet_exit" in t["ideas"] and "reviewed 7/10" in t["ideas"] and "skilled wallets leave first" in t["ideas"]
    assert "Idea mill runs" in t["research"]
    assert "+0.4 s" in t["risk"] and "Exchange stop on every leg" in t["risk"] and "Resting now" in t["risk"]
    assert "Paper books rest no order" in out["paper"]["risk"]
    assert "$123.45" in out["live"]["balances"] and "$123.45" not in t["balances"]  # a real-money sweep is not the testnet's
    assert "Your setup checklist" in t["venues"] and "1 of 1 connected" in t["venues"]
    for m in out.values():
        for html in m.values():
            assert "Not connected yet: price history" not in html and "Not connected yet: exchange stops" not in html


def test_a_failed_price_read_says_why_and_draws_no_line(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    import time
    fx = _fixtures(int(time.time() * 1000))
    fx["/api/candles?coin=TNCOIN&interval=1h"] = {"ok": False, "error": "URLError: timed out"}
    (tmp_path / "h.js").write_text(HARNESS_PAGES, encoding="utf-8")
    (tmp_path / "fx.json").write_text(json.dumps(fx), encoding="utf-8")
    r = subprocess.run([node, str(tmp_path / "h.js"), str(V2 / "app.js"), str(tmp_path / "fx.json")], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    coin = json.loads(r.stdout)["testnet"]["coin"]
    assert "Price history unavailable" in coin and "URLError: timed out" in coin and "<svg" not in coin.split("Fills on")[0]


# ------------------------------------------------------------------------------------------------ the help, the keys, readable and tappable
GUIDE = __import__("apex.app.guide", fromlist=["v2_guide"])
SECTION_IDS = re.findall(r'\{ id: "([a-z]+)", label: "', JS)
CSS = (V2 / "app.css").read_text(encoding="utf-8")


def test_every_section_has_plain_english_help_with_all_three_parts():
    assert SECTION_IDS == ["home", "terminal", "trade", "markets", "strategies", "risk", "treasury", "system", "admin"]
    g = GUIDE.v2_guide()
    assert g["order"] == SECTION_IDS and set(g["sections"]) == set(SECTION_IDS)
    for sid in SECTION_IDS:
        h = g["sections"][sid]
        assert len(h["answers"]) > 40 and h["panels"] and h["red"], sid
        for pair in h["panels"] + h["red"]:
            assert len(pair) == 2 and all(isinstance(x, str) for x in pair) and len(pair[0]) > 3 and len(pair[1]) > 30, (sid, pair)
    # the help names the panels the script really draws: a renamed panel must not leave its help describing nothing
    for name in ("Net asset value", "Drawdown", "Exposure", "What needs you", "Open positions", "Recent fills", "Shock feed", "Trial count",
                 "Stop everything", "Exchange stop on every leg", "Stops sized by weight", "Capital rotation", "Your setup checklist", "Status check", "Always running",
                 "All accounts", "Performance", "Closed trades", "Testnet account", "Model books", "Stacks and shares", "Runners", "Forward tests", "Paper scoring",
                 "Stat arb", "Fund and crypto book", "Research and registry", "Exposure", "Execution costs", "Liquidity", "Go live", "Portfolio", "Phones and alerts", "Guide",
                 "Stop the Control Center"):
        assert name.lower() in JS.lower(), f"{name} is not on the page"
        assert any(name.lower() in p[0].lower() for h in g["sections"].values() for p in h["panels"]), f"{name} has no help"


def test_the_help_is_a_route_and_a_drawer_on_every_page(server):
    assert "/api/guide" in S.routes()
    assert _req(server, "/api/guide")[0] == 401
    code, body, _ = _req(server, "/api/guide", headers={"X-APEX-Token": TOKEN})
    assert code == 200 and set(json.loads(body)["sections"]) == set(SECTION_IDS)
    assert 'id="btn-help"' in (V2 / "index.html").read_text(encoding="utf-8")        # one "?" in the header: every page has it
    assert 'kind === "help"' in JS and 'ensure("/api/guide")' in JS and re.search(r'"/api/guide": \d+', JS)


def test_the_keyboard_shortcuts_are_wired_and_shown_in_the_palette():
    keys = dict(re.findall(r"\b([hptmsryxa]): \"([a-z]+)\"", re.search(r"const GO_KEYS = \{([^}]*)\}", JS).group(1)))
    assert keys == {"h": "home", "p": "terminal", "t": "trade", "m": "markets", "s": "strategies", "r": "risk", "y": "treasury", "x": "system", "a": "admin"}
    assert set(keys.values()) == set(SECTION_IDS)
    assert 'e.key === "?"' in JS and 'e.key === "Escape" && UI.drawer' in JS
    assert "g then h p t m s r y x" in (V2 / "index.html").read_text(encoding="utf-8")   # the palette's footer
    assert 'keys: true' in JS and "Keyboard shortcuts" in JS and "g ${keyOfSection(s.id)}" in JS      # and each page's row in the list
    assert [k for k, _ in GUIDE.V2_KEYS][:8] == [f"g then {k}" for k in "hptmsryx"]
    assert "typing" in JS                                                          # never while a box has the keys


def _rules(css: str):
    """(media or None, [selectors], {property: value}) in file order: a small reader for this one stylesheet."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    out, i, n = [], 0, len(css)
    def block(j):                                              # index just past the brace that closes the one opened at j
        d = 0
        while j < n:
            d += css[j] == "{"
            d -= css[j] == "}"
            j += 1
            if d == 0:
                return j
        raise AssertionError("unbalanced braces")
    def decls(body):
        return {k.strip(): v.strip() for k, v in (d.split(":", 1) for d in body.split(";") if ":" in d)}
    while i < n:
        o = css.find("{", i)
        if o < 0:
            break
        head, end = css[i:o].strip(), block(o)
        if head.startswith("@media"):
            inner, k = css[o + 1:end - 1], 0
            for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", inner):
                out.append((head, [x.strip() for x in m.group(1).split(",")], decls(m.group(2))))
        elif not head.startswith("@"):
            out.append((None, [x.strip() for x in head.split(",")], decls(css[o + 1:end - 1])))
        i = end
    return out


def _lum(h: str) -> float:
    c = [int(h[k:k + 2], 16) / 255 for k in (1, 3, 5)]
    c = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def _contrast(a: str, b: str) -> float:
    hi, lo = sorted((_lum(a), _lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_the_wcag_contrast_of_the_text_colours_is_at_least_4_5():
    root = next(d for m, s, d in _rules(CSS) if s == [":root"])
    col = {k[2:]: v for k, v in root.items() if k.startswith("--") and re.fullmatch(r"#[0-9a-fA-F]{6}", v)}
    assert _contrast("#ffffff", "#000000") == pytest.approx(21.0)                  # the formula itself
    surfaces = ["bg", "card", "raise", "hover", "muted-bg"]
    body = ["text", "text2", "soft", "muted"]                                          # body text: the page, a card, a raised row, a hovered row
    for fg in body:
        for bg in surfaces[:4]:
            assert _contrast(col[fg], col[bg]) >= 4.5, f"--{fg} on --{bg}: {_contrast(col[fg], col[bg]):.2f}"
    for fg in ("acid", "acid2", "down", "warn", "info", "danger", "amber"):             # coloured words: links, up and down, warnings
        for bg in ("bg", "card", "raise"):
            assert _contrast(col[fg], col[bg]) >= 4.5, f"--{fg} on --{bg}: {_contrast(col[fg], col[bg]):.2f}"
    for fg, bg in (("acid", "ok-bg"), ("warn", "warn-bg"), ("down", "bad-bg"), ("info", "info-bg"), ("soft", "muted-bg"),       # the pills
                   ("bg", "acid"), ("bg", "danger")):                                  # the chosen button, the confirm button
        assert _contrast(col[fg], col[bg]) >= 4.5, f"--{fg} on --{bg}: {_contrast(col[fg], col[bg]):.2f}"
    # the page and body are painted with the first of these: the same pair the stylesheet and the <style> in index.html state
    page = re.search(r"html,body\{background:(#[0-9a-f]{6});color:(#[0-9a-f]{6})\}", (V2 / "index.html").read_text(encoding="utf-8"))
    assert page and page.group(1) == col["bg"] and page.group(2) == col["text"] and _contrast(page.group(2), page.group(1)) >= 4.5
    # a colour written out in a rule must pass too: the one that failed was .faint, #5d6658 at 3.4
    for m, sels, d in _rules(CSS):
        c = d.get("color", "")
        if re.fullmatch(r"#[0-9a-fA-F]{6}", c):
            assert _contrast(c, col["bg"]) >= 4.5 and _contrast(c, col["card"]) >= 4.5, f"{sels} colour {c}"


PHONE = "@media (max-width: 699px)"
TAPPABLE = ["button", "button.small", ".money button", ".chips button", ".health-line button", ".health-line a", ".tabs a", ".tabbar a", ".need",
            ".list a", ".book-pick select", "input.field", "select.field", ".cmdk li", ".help-btn", "a.aside", "a.line", "summary", "tr.click td"]


def _min_height(selector: str, phone: bool) -> float:
    """The last min-height or height the stylesheet gives exactly this selector (the phone's rules come after the base rules, as in the file)."""
    val = None
    for media, sels, d in _rules(CSS):
        if media not in (None, PHONE if phone else None) or selector not in sels:
            continue
        for k in ("min-height", "height"):
            m = re.fullmatch(r"(\d+(?:\.\d+)?)px", d.get(k, ""))
            if m:
                val = float(m.group(1))
    return val


def test_every_tappable_thing_is_at_least_44px_tall_on_a_phone():
    assert any(m == PHONE for m, _, _ in _rules(CSS)), "no phone media query"
    low = {s: _min_height(s, True) for s in TAPPABLE}
    assert {s: v for s, v in low.items() if v is None or v < 44} == {}, low
    # and nothing in the phone query sets a smaller height than that on a tappable selector
    for media, sels, d in _rules(CSS):
        if media == PHONE:
            for s in sels:
                m = re.fullmatch(r"(\d+(?:\.\d+)?)px", d.get("min-height", ""))
                if m and s in TAPPABLE:
                    assert float(m.group(1)) >= 44, (s, d)


def test_risk_shows_the_stop_sizing_read_only_and_never_a_control_for_it(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    import time
    fx = _fixtures(int(time.time() * 1000))
    fx["/api/apex2"]["stops"]["mainnet"].update({"by_weight": True, "leg_loss": 0.005})
    (tmp_path / "h.js").write_text(HARNESS, encoding="utf-8")
    (tmp_path / "fx.json").write_text(json.dumps(fx), encoding="utf-8")
    r = subprocess.run([node, str(tmp_path / "h.js"), str(V2 / "app.js"), str(tmp_path / "fx.json")], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    text = re.sub(r"<[^>]+>", " ", out["live"]["risk"])
    assert "at most 0.5% of the account per position" in text
    assert "Stops sized by weight" in text and "by_weight" not in out["live"]["risk"]
    assert "Stops sized by weight" not in re.sub(r"<[^>]+>", " ", out["testnet"]["risk"])    # the testnet copy does not read these keys
    assert "exch_stop_by_weight" not in JS and "exch_stop_leg_loss" not in JS                              # nothing in the page can write them
    assert re.findall(r'control\("mainnet\.config", \{ value: \{ (.*?) \} \}\)', JS) == ['address: $("#mn-addr").value.trim(), agent_address: $("#mn-agent").value.trim(), cap_usd: Number($("#mn-cap").value)']
    assert not re.search(r'data-act="[^"]*(?:stop|weight|leg)', JS)


# ------------------------------------------------------------------------------------------------ 2026-11-20: the live layer (live.js)
LIVE_JS = (V2 / "live.js").read_text(encoding="utf-8")


def test_live_js_reads_only_the_stream_and_sends_nothing():
    assert set(re.findall(r'"(/api/[a-zA-Z0-9_/]+)', LIVE_JS)) == {"/api/stream"}
    assert "/api/stream" in S.routes()
    # Wave 42-F: both reads build their URL with streamUrl(), which is STREAM ("/api/stream") plus query parameters only (the poll's
    # once=1, the investor preview's view_as=viewer, APEX TERMINAL's edition=terminal): still the one endpoint, never another.
    assert re.findall(r"\bfetch\(([^,]+),", LIVE_JS) == ["streamUrl()", 'streamUrl("once=1")']
    assert re.findall(r'\bconst STREAM = "([^"]*)";', LIVE_JS) == ["/api/stream"]
    url_fn = LIVE_JS[LIVE_JS.index("function streamUrl(extra) {"):LIVE_JS.index("function streamHeaders(base) {")]
    assert url_fn.count("return ") == 1 and 'return STREAM + (qs.length ? "?" + qs.join("&") : "");' in url_fn
    assert set(re.findall(r'"([^"]*)"', url_fn)) == {"", "view_as=viewer", "edition=terminal", "?", "&"}   # query parameters only
    assert "/api/" not in url_fn and "//" not in url_fn and "http" not in url_fn
    low = LIVE_JS.lower()
    for word in ("method:", "post(", "/api/control", "data-act", "xmlhttprequest", "websocket", "eventsource(", "sendbeacon", "import(", "localstorage"):
        assert word not in low, word
    # both reads carry the page's token, as app.js's do: one header builder, used by the stream and by the poll
    hdr_fn = LIVE_JS[LIVE_JS.index("function streamHeaders(base) {"):LIVE_JS.index("function reconnect() {")]
    assert LIVE_JS.count('"X-APEX-Token": TOKEN') == 1 and '"X-APEX-Token": TOKEN' in hdr_fn
    assert "const hdrs = streamHeaders({ Accept: \"text/event-stream\" });" in LIVE_JS and "{ headers: hdrs," in LIVE_JS
    assert 'fetch(streamUrl("once=1"), { headers: streamHeaders(),' in LIVE_JS
    assert "prefers-reduced-motion" in LIVE_JS and "prefers-reduced-motion" in (V2 / "live.css").read_text(encoding="utf-8")
    assert "requestAnimationFrame" in LIVE_JS and "MutationObserver" in LIVE_JS


def test_live_js_parses():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    r = subprocess.run([node, "--check", str(V2 / "live.js")], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr


# A small DOM: enough HTML parsing, selectors (tag, #id, .class, [attr], [attr="v"], descendant) and events for live.js, run on the
# Trade and Home pages exactly as app.js draws them (rendered first by HARNESS above).
LIVE_HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const VOID = new Set(["br", "img", "input", "meta", "link", "hr", "wbr", "col", "source"]);
const unesc = (s) => s.replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&amp;/g, "&");
class N {
  constructor(tag, text) { this.tagName = tag ? tag.toUpperCase() : "#text"; this.nodes = []; this.parentNode = null; this.attrs = {}; this.text = text || "";
    this.style = { setProperty(k, v) { this[k] = v; } }; this.hidden = false; this.anims = 0; this.ls = {}; }
  get children() { return this.nodes.filter((n) => n.tagName !== "#text"); }
  get firstChild() { return this.nodes[0] || null; }
  get id() { return this.attrs.id || ""; } set id(v) { this.attrs.id = String(v); }
  get className() { return this.attrs.class || ""; } set className(v) { this.attrs.class = String(v); }
  get content() { return this.attrs.content; }
  get dataset() { const d = {}; for (const [k, v] of Object.entries(this.attrs)) if (k.startsWith("data-")) d[k.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase())] = v; return d; }
  get classList() { const n = this; const l = () => n.className.split(/\s+/).filter(Boolean);
    return { contains: (c) => l().includes(c), add: (c) => { if (!l().includes(c)) n.className = l().concat([c]).join(" "); }, remove: (c) => { n.className = l().filter((x) => x !== c).join(" "); } }; }
  setAttribute(k, v) { this.attrs[k] = String(v); } getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  appendChild(c) { if (c.parentNode) c.parentNode.removeChild(c); c.parentNode = this; this.nodes.push(c); return c; }
  insertBefore(c, ref) { if (!ref) return this.appendChild(c); if (c.parentNode) c.parentNode.removeChild(c); c.parentNode = this; this.nodes.splice(this.nodes.indexOf(ref), 0, c); return c; }
  removeChild(c) { const i = this.nodes.indexOf(c); if (i >= 0) this.nodes.splice(i, 1); c.parentNode = null; return c; }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  get textContent() { return this.tagName === "#text" ? unesc(this.text) : this.nodes.map((n) => n.textContent).join(""); }
  set textContent(v) { this.nodes = []; if (String(v)) this.appendChild(new N(null, String(v).replace(/&/g, "&amp;").replace(/</g, "&lt;"))); }
  get innerHTML() { return this.nodes.map((n) => n.outer()).join(""); }
  set innerHTML(h) { this.nodes.forEach((n) => (n.parentNode = null)); this.nodes = []; parse(String(h), this); if (this === VIEW) mutated(); }
  outer() { if (this.tagName === "#text") return this.text; const t = this.tagName.toLowerCase(), a = Object.entries(this.attrs).map(([k, v]) => ` ${k}="${v}"`).join("");
    return VOID.has(t) ? `<${t}${a}>` : `<${t}${a}>${this.innerHTML}</${t}>`; }
  all() { const out = []; const walk = (n) => { for (const c of n.children) { out.push(c); walk(c); } }; walk(this); return out; }
  querySelectorAll(sel) { return this.all().filter((e) => sel.split(",").some((s) => matches(e, s.trim(), this))); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  closest(sel) { for (let e = this; e && e.tagName; e = e.parentNode) if (e.tagName !== "#DOC" && matches(e, sel)) return e; return null; }
  animate() { this.anims++; return {}; }
  addEventListener(k, f) { (this.ls[k] = this.ls[k] || []).push(f); }
  get clientWidth() { return 0; } get clientHeight() { return 0; }
}
function parse(h, root) {
  const st = [root], re = /<!--[\s\S]*?-->|<\/([a-zA-Z][\w:-]*)\s*>|<([a-zA-Z][\w:-]*)((?:\s+[^\s=>\/]+(?:="[^"]*")?)*)\s*(\/?)>|([^<]+)/g;
  let m;
  while ((m = re.exec(h))) {
    const top = st[st.length - 1];
    if (m[1]) { const t = m[1].toUpperCase(); for (let i = st.length - 1; i > 0; i--) if (st[i].tagName === t) { st.length = i; break; } }
    else if (m[2]) { const e = new N(m[2]); for (const a of (m[3] || "").matchAll(/([^\s=]+)(?:="([^"]*)")?/g)) e.attrs[a[1]] = a[2] === undefined ? "" : a[2];
      top.appendChild(e); if (!m[4] && !VOID.has(m[2].toLowerCase())) st.push(e); }
    else if (m[5]) top.appendChild(new N(null, m[5]));
  }
}
function compound(e, s) {
  const m = s.match(/^([a-zA-Z0-9*]*)((?:[#.][\w-]+|\[[^\]]+\])*)$/);
  if (!m) throw new Error("selector not supported: " + s);
  if (m[1] && m[1] !== "*" && e.tagName !== m[1].toUpperCase()) return false;
  for (const p of m[2].match(/[#.][\w-]+|\[[^\]]+\]/g) || []) {
    if (p[0] === "#" && e.id !== p.slice(1)) return false;
    if (p[0] === "." && !e.classList.contains(p.slice(1))) return false;
    if (p[0] === "[") { const a = p.slice(1, -1).match(/^([\w-]+)(?:="?([^"]*)"?)?$/); const v = e.getAttribute(a[1]); if (v === null || (a[2] !== undefined && v !== a[2])) return false; }
  }
  return true;
}
function matches(e, sel, scope) {
  const parts = sel.trim().split(/\s+/);
  if (!compound(e, parts[parts.length - 1])) return false;
  let i = parts.length - 2, a = e.parentNode;
  while (i >= 0 && a && a !== scope && a.tagName !== "#DOC") { if (compound(a, parts[i])) i--; a = a.parentNode; }
  return i < 0;
}
const input = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const DOC = new N("#doc"); DOC.tagName = "#DOC";
parse(`<html><head><meta name="apex-token" content="tok"></head><body><div class="shell"><div class="main"><header class="top">${input.hide ? '<button id="btn-hide" aria-pressed="true"></button>' : ""}<div class="money" id="money"><button data-money="live" aria-pressed="false">Live</button><button data-money="testnet" aria-pressed="true">Testnet</button></div></header><main id="view"></main></div></div><div id="toasts"></div></body></html>`, DOC);
const VIEW = DOC.querySelector("#view");
let observer = null;
function mutated() { if (observer) Promise.resolve().then(observer); }
const document = { querySelector: (s) => DOC.querySelector(s), querySelectorAll: (s) => DOC.querySelectorAll(s), getElementById: (i) => DOC.querySelector("#" + i),
  createElement: (t) => new N(t), body: DOC.querySelector("body"), hidden: false, ls: {}, addEventListener(k, f) { (this.ls[k] = this.ls[k] || []).push(f); } };
const location = { hash: input.hash };
VIEW.innerHTML = input.view;
// the stream: one reader fed by the test's script of events; a second fetch of the stream never answers
const calls = [], chunks = [], waiting = [];
const push = (s) => { const b = Buffer.from(s, "utf8"); if (waiting.length) waiting.shift()({ value: b, done: false }); else chunks.push(b); };
const reader = { read: () => chunks.length ? Promise.resolve({ value: chunks.shift(), done: false }) : new Promise((r) => waiting.push(r)) };
let failStream = input.failStream || 0;
function fetch(url, o) {
  calls.push({ url, token: ((o || {}).headers || {})["X-APEX-Token"] });
  if (url === "/api/stream") {
    if (failStream > 0) { failStream--; return Promise.reject(new Error("refused")); }
    return calls.filter((c) => c.url === "/api/stream").length - (input.failStream || 0) === 1 ? Promise.resolve({ ok: true, status: 200, body: { getReader: () => reader } }) : new Promise(() => {});
  }
  if (url === "/api/stream?once=1") return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(input.events[0]) });
  return Promise.reject(new Error("not served here: " + url));
}
const window = { location, innerWidth: 390, matchMedia: () => ({ matches: !!input.reduced, addEventListener() {} }), addEventListener() {},
  requestAnimationFrame: (f) => setTimeout(() => f(Date.now()), 1) };
class MO { constructor(f) { observer = f; } observe() {} disconnect() { observer = null; out.moDropped = true; } }
const ctx = { document, window, location, fetch, TextDecoder, AbortController, setTimeout, clearTimeout, setInterval, console, Promise, Buffer, MutationObserver: MO,
  Date, Math, JSON, Object, Array, String, Number, Map, Set, isFinite, encodeURIComponent, decodeURIComponent, Infinity };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), ctx);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const frame = (s) => `id: ${s.seq}\nevent: tick\ndata: ${JSON.stringify(s)}\n\n`;
const out = { steps: [] };
const snapDom = (name) => {
  const row = VIEW.querySelectorAll("tr").find((tr) => tr.textContent.includes(input.coin) && tr.querySelector("td"));
  out.steps.push({ name, tape: DOC.querySelector("#lv-tape").innerHTML, state: DOC.querySelector("#lv-state").textContent,
    dot: DOC.querySelector(".lv-dot").className, fund: DOC.querySelector("#lv-fund").textContent, pass: DOC.querySelector("#lv-pass").textContent,
    row: row ? row.innerHTML : null, heads: VIEW.querySelectorAll("th").map((t) => t.textContent),
    kpis: VIEW.querySelectorAll("[data-live]").map((e) => [e.getAttribute("data-live"), e.textContent, e.getAttribute("data-lv-src")]),
    heat: (DOC.querySelector("#lv-heat-box") || { innerHTML: null }).innerHTML, movers: (DOC.querySelector("#lv-movers-box") || { innerHTML: null }).innerHTML,
    toasts: DOC.querySelector("#toasts").children.map((t) => t.textContent), flashes: DOC.all().reduce((n, e) => n + e.anims, 0),
    tipSrc: DOC.querySelectorAll("[data-lv-src]").length });
};
(async () => {
  if (input.failStream) { await sleep(2400); out.calls = calls; await sleep(300); snapDom("polled"); process.stdout.write(JSON.stringify(out)); process.exit(0); }
  push("retry: 3000\n\n" + frame(input.events[0]));
  await sleep(120); snapDom("first");
  push(": keep-alive\n\n" + frame(input.events[1]).slice(0, 40)); await sleep(20); push(frame(input.events[1]).slice(40));   // a frame torn across reads
  await sleep(800); snapDom("second");
  for (const f of document.ls.keydown || []) f({ key: " ", code: "Space", target: document.body, preventDefault() { out.prevented = true; } });
  push(frame(input.events[2])); await sleep(200); snapDom("paused");
  for (const f of document.ls.keydown || []) f({ key: " ", code: "Space", target: document.body, preventDefault() {} });
  await sleep(700); snapDom("resumed");
  VIEW.innerHTML = input.view;                                             // app.js redraws the page and says so: the live parts come back at once
  for (const f of document.ls["apex:render"] || []) f({ detail: { section: "trade", money: "testnet" } });
  snapDom("redrawn");
  out.calls = calls;
  process.stdout.write(JSON.stringify(out));
  process.exit(0);
})().catch((e) => { console.error(e && e.stack || e); process.exit(1); });
"""


def _snap(seq: int, mid: float, fills: list, alerts: list) -> dict:
    now = int(__import__("time").time() * 1000)
    pos = {"coin": "TNCOIN", "side": "long", "qty": 1.0, "entry": 1.0, "mark": 100.0, "mark_live": mid, "upnl": 1.0, "upnl_live": 1.0 + (mid - 100.0),
           "value": 1000.0, "value_live": 10.0 * mid, "pct": mid - 1.0, "liq": 50.0, "liq_dist": (mid - 50) / mid}
    acct = {"ok": True, "venue": "Hyperliquid testnet", "read_ms": now - 5000, "equity": 11111.0, "equity_live": 11111.0 + (mid - 100.0),
            "pnl": 111.11, "pnl_live": 111.11 + (mid - 100.0), "day": 1.0, "day_live": 1.0 + (mid - 100.0), "upnl": 1.0, "upnl_live": 1.0 + (mid - 100.0), "positions": [pos], "fills": fills}
    return {"v": 1, "ok": True, "seq": seq, "at": now, "poll_s": 3, "mids": {"testnet": {"TNCOIN": mid}, "mainnet": {"BTC": 100000.0 + seq * 100}},
            "mids_at": {"testnet": now + seq, "mainnet": now + seq}, "ctx": {"testnet": {"TNCOIN": {"prev": 100.0}}, "mainnet": {"BTC": {"prev": 98000.0}}},
            "ctx_at": {"testnet": now, "mainnet": now}, "top": ["BTC"], "movers24": {"up": [{"coin": "BTC", "ch": 0.05, "px": 103000.0, "vol": 9e9}], "down": [], "of": 1},
            "accounts": {"testnet": acct, "mainnet": {"ok": False, "error": "not connected yet"}}, "alerts": alerts,
            "loops": [{"name": "a", "label": "A", "running": True}], "heart": {"fund": {"age_s": 600}},
            "clock": {"funding_next_ms": now + 1_500_000, "passes": [{"name": "fund", "next_ms": now + 2_000_000, "rule": "r"}]}, "errors": {}, "streams": 1}


def _live_run(tmp_path, page: str, hash_: str, reduced: bool = False, fail_stream: int = 0, hide: bool = False, more_alerts: list = None) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    view = _rendered(tmp_path)["testnet"].get(page, '<div class="row"><section class="card"><h2>Shock feed</h2></section></div>')   # the page as app.js draws it
    f1 = {"id": "f1", "t": "2026-11-20T08:00:00", "coin": "TNCOIN", "side": "buy", "qty": 1.0, "px": 100.0, "usd": 100.0}
    f2 = {"id": "f2", "t": "2026-11-20T08:01:00", "coin": "TNCOIN", "side": "sell", "qty": 0.5, "px": 104.0, "usd": 52.0, "pnl": 2.0}
    al = {"id": "limit:1", "kind": "limit", "level": "bad", "text": "FLATTEN is in force on stack_core"}
    events = [_snap(1, 102.0, [f1], []), _snap(2, 104.0, [f2, f1], [al] + (more_alerts or [])), _snap(3, 99.0, [f2, f1], [al] + (more_alerts or []))]
    (tmp_path / "lh.js").write_text(LIVE_HARNESS, encoding="utf-8")
    (tmp_path / "lin.json").write_text(json.dumps({"view": view, "hash": hash_, "coin": "TNCOIN", "events": events, "reduced": reduced, "failStream": fail_stream, "hide": hide}), encoding="utf-8")
    r = subprocess.run([node, str(tmp_path / "lh.js"), str(V2 / "live.js"), str(tmp_path / "lin.json")], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


# ------------------------------------------------------------------------------------------------ parity with the classic page (2026-11-20)
NAV_HARNESS = HARNESS.split("const T = ctx.__T")[0].replace("globalThis.__T = { DATA, UI, PAGES };", "globalThis.__T = { DATA, UI, PAGES, SECTIONS, OLD_PAGES, OLD_NAMES, oldHash, route, tabsOf, cmdItems };") + r"""
const T = ctx.__T, out = { hashes: {}, places: {}, routes: {}, sections: T.SECTIONS.map((s) => [s.id, T.tabsOf(s).map((t) => t[0])]) };
for (const h of JSON.parse(process.argv[3])) out.hashes[h] = T.oldHash(h);
for (const [k, v] of Object.entries(T.OLD_PAGES)) { ctx.location.hash = v[0]; const R = T.route(); out.places[k] = [v[0], R.sec, R.tab]; }
for (const h of ["#/strategies/runners/stack_core%2Ftestnet", "#/system/docs/docs%2FHL_EDGE.md", "#/system/phones"]) { ctx.location.hash = h; out.routes[h] = T.route(); }
out.cmd = T.cmdItems().map((x) => [x.label, x.go || ""]);
out.home = T.PAGES.home.render({ sec: "home", tab: "overview" });
process.stdout.write(JSON.stringify(out));
"""


def _nav_run(tmp_path, hashes, role=""):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    h = NAV_HARNESS.replace('s.includes("token") ? "tok" : ""', f's.includes("token") ? "tok" : s.includes("role") ? "{role}" : ""')
    (tmp_path / "n.js").write_text(h, encoding="utf-8")
    r = subprocess.run([node, str(tmp_path / "n.js"), str(V2 / "app.js"), json.dumps(hashes)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _plain(html: str) -> str:
    return re.sub(r"<[^>]+>", " ", html or "")


def test_the_live_layer_moves_the_trade_page_in_place(tmp_path):
    out = _live_run(tmp_path, "trade", "#/trade")
    st = {s["name"]: s for s in out["steps"]}
    first, second, paused, resumed, redrawn = st["first"], st["second"], st["paused"], st["resumed"], st["redrawn"]
    assert all(c["token"] == "tok" for c in out["calls"]) and {c["url"] for c in out["calls"]} == {"/api/stream"}
    # the tape: the coin held first, then the top coins; each links to its coin page
    assert 'href="#/coin/TNCOIN"' in first["tape"] and 'href="#/coin/BTC"' in first["tape"] and "102" in _plain(first["tape"])
    assert "+2.00%" in _plain(first["tape"])                                     # 24 h against prevDayPx
    assert first["state"].startswith("LIVE · updated") and "ok" in first["dot"]
    assert re.match(r"Funding \d+:\d\d", first["fund"]) and first["pass"].startswith("Hourly pass ")
    # the position row: mark, P&L and value at the live mid, % from entry and a sparkline in the added column
    assert "Live" in first["heads"]
    row1, row2 = _plain(first["row"]), _plain(second["row"])
    assert " 102 " in row1 and "+$3" in row1 and "$1,020" in row1 and "+10100.00%" in row1
    assert " 104 " in row2 and "+$5" in row2 and 'class="lv-spark up"' in second["row"]
    # the KPIs count to the live figures (the trade page's long side here)
    kp = dict((k, v) for k, v, _ in second["kpis"])
    assert kp.get("long") == "$1,040" and kp.get("short") == "$0" and kp.get("net") == "$1,040"   # app.js's data-live keys
    # a new fill and a tripped limit are toasted once, the fills already there on connect are not
    assert not first["toasts"] and len(second["toasts"]) == 2
    assert any("Sold 0.5 TNCOIN at 104" in t and "realised +$2.00" in t for t in second["toasts"])
    assert any(t.startswith("Limit tripped") and "FLATTEN" in t for t in second["toasts"])
    assert second["flashes"] > first["flashes"]                                   # prices that moved flashed
    # the heatmap: one tile per position, linked to its coin
    assert 'href="#/coin/TNCOIN"' in second["heat"] and "lv-tile long" in second["heat"]
    # space pauses: the third event changes nothing until it is pressed again
    assert out.get("prevented") and paused["state"].startswith("PAUSED")
    assert " 104 " in _plain(paused["row"]) and " 99 " in _plain(resumed["row"]) and len(resumed["toasts"]) == 2
    # app.js redraws the page from scratch: the live column and values are back before it is painted
    assert "Live" in redrawn["heads"] and " 99 " in _plain(redrawn["row"]) and redrawn["heat"]   # synchronously, on apex:render
    assert out.get("moDropped")                                                   # the event is sent: the observer is not needed
    assert first["tipSrc"] > 10                                                   # numbers say where they come from


def test_the_live_layer_on_home_and_markets(tmp_path):
    out = _live_run(tmp_path, "home", "#/home", reduced=True)
    s = {x["name"]: x for x in out["steps"]}["second"]
    kp = {k: (v, src) for k, v, src in s["kpis"]}
    assert kp["nav"][0] == "$11,115" and kp["pnl_reset"][0] == "+$115" and kp["pnl_24h"][0] == "+$5" and kp["gross"][0] == "$1,040"
    assert "drawdown" not in kp                                                    # needs the peak: left as read
    assert "restated at the live mid" in kp["nav"][1] and "equity as read $11,111" in kp["nav"][1]
    assert s["flashes"] == 0 and "pulse" not in s["dot"]                         # reduced motion: no flash, no pulse
    assert 'class="lv-track"' in s["tape"]                                         # and the tape does not scroll
    h = {x["name"]: x for x in _live_run(tmp_path, "home", "#/home", hide=True)["steps"]}["second"]
    hk = {k: v for k, v, _ in h["kpis"]}
    assert hk["nav"] == "$••••" and "11,11" not in " ".join(x[2] or "" for x in h["kpis"])   # the hide-balance switch holds
    m = {x["name"]: x for x in _live_run(tmp_path, "markets", "#/markets")["steps"]}["second"]
    assert 'href="#/coin/BTC"' in m["movers"] and "+5.00%" in _plain(m["movers"]) and "Since you opened this page" in m["movers"]


def test_toasts_of_one_kind_fold_into_one_with_a_count(tmp_path):
    """2026-11-21: three "Status check" toasts stacked over Markets on the owner's PC. Alerts of one kind now fold into one toast that
    shows the newest message and how many there were."""
    hs = [{"id": f"health:{i}", "kind": "health", "level": "warn", "text": f"line {i} needs a look"} for i in range(2)]   # live.js toasts 3 alerts a tick
    second = {x["name"]: x for x in _live_run(tmp_path, "markets", "#/markets", more_alerts=hs)["steps"]}["second"]
    checks = [t for t in second["toasts"] if t.startswith("Status check")]
    assert len(checks) == 1 and "×2" in checks[0] and "line 1 needs a look" in checks[0], second["toasts"]
    assert any(t.startswith("Limit tripped") for t in second["toasts"]) and len(second["toasts"]) == 3   # other kinds keep their own toast
    live = (V2 / "live.js").read_text(encoding="utf-8")
    assert "data-key" in JS and "shown.length > 3" in JS and "data-key" in live and "live.length > 3" in live   # at most three kinds at once
    assert "W.apexToast" in live and "window.apexToast = toast;" in JS                                      # one toast stack for both


def test_the_heatmaps_share_one_diverging_scale_with_a_legend(tmp_path):
    live = (V2 / "live.js").read_text(encoding="utf-8")
    scale = re.search(r"const HEAT = (\{.*?\});", live, re.S).group(1)
    assert scale.split() == re.search(r"const HEAT = (\{.*?\});", JS, re.S).group(1).split()       # live.js and app.js: the same stops
    assert "[0, [28, 33, 27]]" in scale                                                              # charcoal at zero, not a tint of the card
    out = _live_run(tmp_path, "trade", "#/trade")
    heat = {x["name"]: x for x in out["steps"]}["second"]["heat"]
    assert 'class="lv-tile long ht t-' in heat and "background-color:rgb(" in heat and 'class="ht-coin"' in heat
    assert "ht-ramp" in live and "full colour at 5%" in live                                           # the legend states the clamp
    assert 'heatLegend("−1", "+1")' in JS and 'heatLegend("−2%", "+2%", true)' in JS


def test_the_live_layer_polls_when_the_stream_fails(tmp_path):
    out = _live_run(tmp_path, "trade", "#/trade", fail_stream=2)
    urls = [c["url"] for c in out["calls"]]
    assert urls[:3] == ["/api/stream", "/api/stream", "/api/stream?once=1"], urls
    s = out["steps"][0]
    assert s["state"].startswith("POLLING · updated") and " 102 " in _plain(s["row"])
def _classic_pages() -> set:
    return set(re.findall(r"^pages\.(\w+) = ", OLD_JS, re.M))


def test_every_classic_page_key_maps_to_a_v2_place(tmp_path):
    classic = _classic_pages()
    assert {"desk", "overview", "portfolio", "testnet", "golive", "runners", "runner", "forward", "papers", "statarb", "research", "strategies",
            "books", "services", "phones", "logs", "audit", "docs", "guide"} <= classic
    out = _nav_run(tmp_path, [])
    places = out["places"]
    assert set(places) == classic, f"no place for {classic - set(places)}; not a classic page: {set(places) - classic}"
    tabs = dict(out["sections"])
    for page, (hash_, sec, tab) in places.items():
        want = hash_.split("/")
        assert sec == want[1] and (len(want) < 3 or tab == want[2]), (page, hash_, sec, tab)     # the place exists: no fall-back to Home
        assert tab is None or tab in tabs[sec], (page, tab)
    assert (V2 / "PARITY.md").is_file()
    doc = (V2 / "PARITY.md").read_text(encoding="utf-8")
    for page in classic:
        assert f"`{page}`" in doc, f"PARITY.md has no row for the classic page {page}"
    for a in _called_actions(OLD_JS) - {"action"}:
        assert f"`{a}`" in doc, f"PARITY.md has no row for the control {a}"


def test_old_classic_hash_links_redirect_to_their_new_place(tmp_path):
    want = {"#/desk": "#/trade/performance", "#/golive": "#/treasury/golive", "#/overview": "#/home", "#/testnet": "#/trade/testnet",
            "#/runners": "#/strategies/runners", "#/runner/stack_core%2Ftestnet": "#/strategies/runners/stack_core%2Ftestnet",
            "#/runner/stack_core/testnet": "#/strategies/runners/stack_core%2Ftestnet", "#/forward": "#/strategies/forward",
            "#/papers": "#/strategies/papers", "#/statarb": "#/strategies/statarb", "#/research": "#/strategies/research",
            "#/books/crypto_book": "#/strategies/fund/crypto_book", "#/books": "#/strategies/fund", "#/services": "#/system/status",
            "#/phones": "#/system/phones", "#/logs/logs%2Ffund_tick.log": "#/system/logs/logs%2Ffund_tick.log", "#/audit": "#/system/control",
            "#/docs/docs%2FHL_EDGE.md": "#/system/docs/docs%2FHL_EDGE.md", "#/guide": "#/system/guide", "#/portfolio": "#/treasury/portfolio",
            # this page's own addresses (and #/strategies, which is both) are left alone
            "#/home": None, "#/strategies": None, "#/trade/testnet": None, "#/coin/BTC": None, "": None, "#/nothing": None}
    out = _nav_run(tmp_path, list(want))
    assert out["hashes"] == want
    assert out["routes"]["#/strategies/runners/stack_core%2Ftestnet"]["rest"] == ["stack_core/testnet"]
    assert out["routes"]["#/system/docs/docs%2FHL_EDGE.md"]["rest"] == ["docs/HL_EDGE.md"]
    assert "const nh = oldHash(location.hash);" in JS                         # render() sends an old address on before drawing


def test_ctrl_k_says_where_every_classic_page_is_and_home_links_every_section(tmp_path):
    out = _nav_run(tmp_path, [])
    cmd = dict(out["cmd"])
    for name in ("Go live", "Runners", "Forward tests", "Trading desk", "Testnet account", "Paper scoring", "Stat arb", "Control log", "Phones & alerts", "Legacy fund"):
        assert f"Where is {name}?" in cmd, name
    assert cmd["Where is Go live?"] == "#/treasury/golive" and cmd["Where is Runners?"] == "#/strategies/runners"
    covered = {k for _, k in re.findall(r'\["([^"]+)", "(\w+)"\]', re.search(r"const OLD_NAMES = \[(.*?)\];", JS, re.S).group(1))}
    assert covered == _classic_pages() - {"runner"}                              # one runner's page is reached from Runners
    for sid, _ in out["sections"]:
        assert f'href="#/{sid}"' in out["home"], sid                              # Home links to every section's main question
    sec_q = re.findall(r'\{ id: "[a-z]+", label: "[^"]+", title: "[^"]+", q: "([^"]+)"', JS)
    assert len(sec_q) == 9 and all(q + "?" in out["home"] for q in sec_q)


def test_tabs_have_plain_names_and_a_view_only_link_has_no_phones_tab(tmp_path):
    owner, viewer = _nav_run(tmp_path, []), _nav_run(tmp_path, [], role="viewer")
    assert ["system", ["status", "jobs", "phones", "logs", "control", "docs", "guide"]] in owner["sections"]
    assert ["system", ["status", "jobs", "logs", "control", "docs", "guide"]] in viewer["sections"]
    assert "Where is Phones & alerts?" not in dict(viewer["cmd"])
    for label in re.findall(r'\["[a-z]+", "([^"]+)"\]', re.search(r"const SECTIONS = \[(.*?)\];\n", JS, re.S).group(1)):
        assert re.fullmatch(r"[A-Z][a-z]+( [a-z]+)*( [A-Za-z]+)*", label), label            # words, no codes or abbreviations


VIEW_HARNESS = HARNESS.replace('s.includes("token") ? "tok" : ""', 's.includes("token") ? "tok" : s.includes("role") ? "viewer" : ""').replace('''const out = {};
for (const m of ["live", "testnet", "paper"]) {
  T.UI.money = m;
  out[m] = { home: T.PAGES.home.render({ sec: "home" }), trade: T.PAGES.trade.render({ sec: "trade" }), risk: T.PAGES.risk.render({ sec: "risk" }) };
}''', '''globalThis.SECS = null;
const out = {};
for (const m of ["live", "testnet", "paper"]) {
  T.UI.money = m;
  const secs = vm.runInContext("SECTIONS", ctx);
  for (const s of secs) for (const [tab] of (s.tabs || [[null]])) out[m + " " + s.id + "/" + tab] = T.PAGES[s.id].render({ sec: s.id, tab, rest: [] });
}''')


def test_a_view_only_link_sees_the_pages_and_no_control(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    import time
    fx = _fixtures(int(time.time() * 1000))
    fx["/api/mainnet"] = {"config": {"address": "0xabcd…1234", "cap_usd": 5000, "max_dd": .1, "max_day": .03}, "hard_cap": 5000, "arm_phrase": "ARM MAINNET $5000",
                          "readiness": {"items": [{"label": "x", "ok": True}]}, "allocation": {"sleeves": {"a": {"share": .2, "mainnet": .1}}, "proposals": ["a"]}, "book": {"journal": []}}
    fx["/api/testnet"] = {"runner": "stack_core", "runners": ["stack_core", "stack_max"], "gear": 2, "flags": {}, "summary": {}, "status": {}, "gap": {}, "refused": "wrong account"}
    fx["/api/book?name=fund"] = {"control": {}, "strategies": ["xs_carry"], "health": {}, "exposure": {}}
    fx["/api/strategies"] = {"rows": {}, "stacks": [{"name": "s", "parts": ["a"], "shares": {"a": {"share": .1}}, "n": 1, "fully_tested": 0}], "dynamic": {"sleeves": ["a"], "mode": "auto"}}
    (tmp_path / "v.js").write_text(VIEW_HARNESS, encoding="utf-8")
    (tmp_path / "fx.json").write_text(json.dumps(fx), encoding="utf-8")
    r = subprocess.run([node, str(tmp_path / "v.js"), str(V2 / "app.js"), str(tmp_path / "fx.json")], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert len(out) > 60
    for k, html in out.items():
        assert "data-act=" not in html, k                                         # no control button anywhere
        for i in ("gear-set", "tn-switch", "mn-save", "bk-size-set", "ph-add", "pa-save", "pf-save", "btn-stop", "/export/", "/track_record.html"):
            assert i not in html, (k, i)
    assert "wrong account" in out["testnet trade/testnet"] and "0xabcd…1234" in out["live treasury/golive"]      # it still sees what the classic page shows it
    assert "Owner only" in out["live system/control"] and "view-only link" in out["live system/phones"]


def test_the_reset_asks_for_the_phrase_the_server_requires(tmp_path):
    """controls.py asks testnet.reset for "RESET TESTNET"; until 2026-11-20 neither page asked for it, so Reset was refused."""
    assert C.ACTIONS["testnet.reset"]["confirm"]({}) == "RESET TESTNET"
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    h = HARNESS.split("const T = ctx.__T")[0].replace("globalThis.__T = { DATA, UI, PAGES };", "globalThis.__T = { control, els: null };") + r"""
const posts = [];
ctx.fetch = (u, o) => { if (o && o.method === "POST") posts.push(u); return new Promise(() => {}); };
const T = ctx.__T, dlg = document.querySelector("#confirm");
T.control("testnet.reset", {});
setImmediate(() => {
  const out = { phrase: document.querySelector("#cf-phrase").textContent, wrapHidden: document.querySelector("#cf-phrase-wrap").hidden,
                title: document.querySelector("#cf-title").textContent };
  dlg.returnValue = "cancel"; dlg.onclose();                       // cancelled: nothing is sent
  setImmediate(() => { out.posts = posts; process.stdout.write(JSON.stringify(out)); });
});
"""
    (tmp_path / "r.js").write_text(h, encoding="utf-8")
    r = subprocess.run([node, str(tmp_path / "r.js"), str(V2 / "app.js")], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["phrase"] == "RESET TESTNET" and out["wrapHidden"] is False and out["posts"] == []

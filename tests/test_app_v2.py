"""APEX Control Center 2.0 (apex/app/static/v2): served beside the classic page with the same token, reads only routes the server has,
sends only controls the classic page already sends (with the classic page's own confirmation text), and loads nothing from outside."""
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
    for path in ("/v2", "/v2/", "/v2/index.html"):
        assert _req(server, path)[0] == 401                                  # no cookie: the locked page, as for the classic page
        code, body, h = _req(server, path, headers=CK)
        assert code == 200 and h["Content-Type"].startswith("text/html")
        html = body.decode("utf-8")
        assert f'<meta name="apex-token" content="{TOKEN}">' in html and "{{TOKEN}}" not in html
        assert '<meta name="apex-role" content="owner">' in html
        assert re.search(r'src="/v2/app\.js\?v=\d+"', html) and re.search(r'href="/v2/app\.css\?v=\d+"', html)
        assert 'href="/"' in html and "Classic view" in html                 # the way back
    code, body, h = _req(server, "/v2/app.js?v=1")
    assert code == 200 and h["Content-Type"].startswith("text/javascript") and b"V2_ACTIONS" in body and "immutable" in h["Cache-Control"]
    assert _req(server, "/v2/app.css")[0] == 200
    for bad in ("/v2/DATA_MAP.md", "/v2/../server.py", "/v2/%2e%2e/server.py", "/v2/nope.js"):
        assert _req(server, bad)[0] == 404
    code, body, _ = _req(server, "/", headers=CK)                            # the classic page is unchanged, plus its link here
    assert code == 200 and b'href="/v2/"' in body and b"Try the new Control Center" in body and b"/static/app.js?v=" in body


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
    paths = set(re.findall(r'"(/api/[a-zA-Z0-9_/]+)"', JS))
    assert paths, "no API paths found"
    routes = set(S.routes())
    posts = {"/api/control"}
    missing = sorted(p for p in paths if p not in routes and p not in posts)
    assert not missing, f"v2 reads paths the server does not serve: {missing}"
    assert "/api/shutdown" not in paths and "/api/phone" not in paths
    assert set(re.findall(r'post\(\s*"([^"]+)"', JS)) == {"/api/control"}


# ------------------------------------------------------------------------------------------------ no new control
def test_v2_sends_only_controls_the_classic_page_already_has():
    allowed = _v2_actions()
    named = set(re.findall(r'"([a-z_]+(?:\.[a-z_]+)?)"', JS)) & set(C.ACTIONS)      # every control action the page names anywhere
    assert named <= allowed, f"named but not in V2_ACTIONS: {named - allowed}"
    assert _called_actions(JS) - {"action"} <= allowed
    assert allowed <= _called_actions(OLD_JS), f"not in the classic page: {allowed - _called_actions(OLD_JS)}"
    assert allowed <= set(C.ACTIONS)
    never = {"mainnet.arm", "mainnet.approve", "mainnet.config", "mainnet.disarm", "testnet.gear", "testnet.gear_glide", "testnet.force",
             "testnet.reset", "testnet.runner", "testnet.clear_refused", "testnet.leverage_auto", "book.command", "dynamic.mode", "dynamic.switch",
             "phone", "alerts", "portfolio"}
    assert not (allowed & never) and not (named & never)
    assert "if (!V2_ACTIONS.includes(action))" in JS                           # the page itself refuses anything else


def _case(js: str, action: str) -> str:
    m = re.search(r'case "' + re.escape(action) + r'":\n(.*?)(?=\n    case "|\n    default:)', js, re.S)
    assert m, f"no describe case for {action}"
    return m.group(1).strip()


def test_the_confirmation_text_and_phrases_are_the_classic_pages():
    for a in _v2_actions() - {"health.refresh"}:                              # the classic page has no own text for health.refresh either
        assert _case(JS, a) == _case(OLD_JS, a), a
    for a in ("runner.flatten", "mainnet.flatten"):
        line = re.search(r'^  "' + re.escape(a) + r'": .*$', JS, re.M).group(0)
        assert line in OLD_JS, a
    body = lambda js, name: re.search(r"function " + name + r"\(.*?\n}\n", js, re.S).group(0)
    assert body(JS, "confirmDialog").replace('    $("#cf-ok").className = d.level === "danger" ? "" : d.level === "caution" ? "" : "";\n', "") == \
        body(OLD_JS, "confirmDialog").replace('    $("#cf-ok").className = d.level === "danger" ? "" : d.level === "caution" ? "" : "";\n', "")


def test_no_order_or_money_moving_path():
    low = JS.lower()
    for word in ("/exchange", "withdraw(", "placeorder", "\"order\"", "arm_phrase"):
        assert word not in low, word


# ------------------------------------------------------------------------------------------------ nothing from outside this PC
@pytest.mark.parametrize("name", ["index.html", "app.js", "app.css"])
def test_nothing_is_loaded_from_another_host(name):
    text = (V2 / name).read_text(encoding="utf-8")
    for url in re.findall(r"(?:https?:)?//[A-Za-z0-9.\-]+(?::\d+)?", text):
        host = url.split("//", 1)[1].split(":")[0]
        assert host in ("127.0.0.1", "localhost"), f"{name} names {url}"
    assert "@import" not in text and "fonts.googleapis" not in text
    if name == "index.html":
        assert re.findall(r'<script[^>]*src="([^"]+)"', text) == ["/v2/app.js"]
        assert "<script>" not in text                                          # the server's policy allows no inline script


def test_the_page_parses():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    r = subprocess.run([node, "--check", str(V2 / "app.js")], capture_output=True, text=True, timeout=60)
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
    r = subprocess.run([node, str(tmp_path / "h.js"), str(V2 / "app.js"), str(tmp_path / "fx.json")], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _nav(html: str) -> tuple:
    m = re.search(r'Net asset value</abbr></span><span class="big">(.*?)</span>.*?<span class="src[^"]*">(.*?) · ', html, re.S)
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
    r = subprocess.run([node, str(tmp_path / "h.js"), str(V2 / "app.js"), str(tmp_path / "fx.json")], capture_output=True, text=True, timeout=60)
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
    r = subprocess.run([node, str(tmp_path / "h.js"), str(V2 / "app.js"), str(tmp_path / "fx.json")], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    coin = json.loads(r.stdout)["testnet"]["coin"]
    assert "Price history unavailable" in coin and "URLError: timed out" in coin and "<svg" not in coin.split("Fills on")[0]


# ------------------------------------------------------------------------------------------------ the help, the keys, readable and tappable
GUIDE = __import__("apex.app.guide", fromlist=["v2_guide"])
SECTION_IDS = re.findall(r'\{ id: "([a-z]+)", label: "', JS)
CSS = (V2 / "app.css").read_text(encoding="utf-8")


def test_every_section_has_plain_english_help_with_all_three_parts():
    assert SECTION_IDS == ["home", "trade", "markets", "strategies", "risk", "treasury", "system"]
    g = GUIDE.v2_guide()
    assert g["order"] == SECTION_IDS and set(g["sections"]) == set(SECTION_IDS)
    for sid in SECTION_IDS:
        h = g["sections"][sid]
        assert len(h["answers"]) > 40 and h["panels"] and h["red"], sid
        for pair in h["panels"] + h["red"]:
            assert len(pair) == 2 and all(isinstance(x, str) for x in pair) and len(pair[0]) > 3 and len(pair[1]) > 30, (sid, pair)
    # the help names the panels the script really draws: a renamed panel must not leave its help describing nothing
    for name in ("Net asset value", "Drawdown", "Exposure", "What needs you", "Open positions", "Recent fills", "Shock feed", "Trial count",
                 "Stop everything", "Exchange stop on every leg", "Stops sized by weight", "Capital rotation", "Your setup checklist", "Status check", "Always running"):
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
    keys = dict(re.findall(r"\b([htmsryx]): \"([a-z]+)\"", re.search(r"const GO_KEYS = \{([^}]*)\}", JS).group(1)))
    assert keys == {"h": "home", "t": "trade", "m": "markets", "s": "strategies", "r": "risk", "y": "treasury", "x": "system"}
    assert set(keys.values()) == set(SECTION_IDS)
    assert 'e.key === "?"' in JS and 'e.key === "Escape" && UI.drawer' in JS
    assert "g then h t m s r y x" in (V2 / "index.html").read_text(encoding="utf-8")   # the palette's footer
    assert 'keys: true' in JS and "Keyboard shortcuts" in JS and "g ${keyOfSection(s.id)}" in JS      # and each page's row in the list
    assert [k for k, _ in GUIDE.V2_KEYS][:7] == [f"g then {k}" for k in "htmsryx"]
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
    r = subprocess.run([node, str(tmp_path / "h.js"), str(V2 / "app.js"), str(tmp_path / "fx.json")], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    text = re.sub(r"<[^>]+>", " ", out["live"]["risk"])
    assert "at most 0.5% of the account per position" in text
    assert "Stops sized by weight" in text and "by_weight" not in out["live"]["risk"]
    assert "Stops sized by weight" not in re.sub(r"<[^>]+>", " ", out["testnet"]["risk"])    # the testnet copy does not read these keys
    assert "exch_stop_by_weight" not in JS and "exch_stop_leg_loss" not in JS and "mainnet.config" not in JS                              # nothing in the page can write them
    assert not re.search(r'data-act="[^"]*(?:stop|weight|leg)', JS)

"""Wave 44-C: Commercial APEX TERMINAL Developer Ecosystem tests (Pure Lane A).

Covers:
1. Python `TerminalEditionClient` v1.2.0 (`apex/app/client_sdk.py`):
   - 7-route allowlist aligned with Wave 42-A `apex.app.server.LICENSED_ALLOWED_GET_PATHS`
   - Automatic `X-APEX-Edition: terminal` header injection on every request
   - `get_market_overview()` returning strictly public `version`, `now`, `edition`, `usd_rate_map`
   - Real-time SSE `stream_market_ticks(max_events=..., timeout_s=...)` against real `apex.app.server.App`
2. Zero-dependency JS/TypeScript SDK (`sdks/apex-terminal-js/`):
   - `node --check` syntax validation
   - Pre-socket default-deny IP firewall (`code === "APEX_IP_FIREWALL_BLOCKED"`)
   - Exact 0-difference parity with Python `estimate_execution_algo` across all 6 algos
   - Incremental SSE `parseSseChunk` parser & fail-closed JSON validation
   - End-to-end live-server calls + real SSE tick streaming against `apex.app.server.App`
   - Zero dependencies, TypeScript declarations, zero internal routes/addresses/paths/secrets
3. Machine-readable OpenAPI 3.1.0 specification (`docs/api/apex_terminal_openapi_3_1.json`):
   - Exact 7-route parity with `apex.app.server.LICENSED_ALLOWED_GET_PATHS`
   - Strict read-only GET surface, `X-APEX-Token` & `X-APEX-Edition: terminal`, `401`/`403` schemas
   - Top-level `microstructure`, `usd_rate_map`, `mids_at`/`ctx_at`/`clock.funding_next_ms`
   - All `$ref` pointers resolve; zero internal/owner routes, `0x` addresses, OS paths, or secrets
"""
from __future__ import annotations

import io
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from apex.app import apex2_data as A2
from apex.app import arsenal_data as ARD
from apex.app import client_sdk as SDK
from apex.app import data as D
from apex.app import licensing as LIC
from apex.app import orderbook_depth as OD
from apex.app import server as S
from apex.app import stream as ST
from tests.test_app import TOKEN, phones, root, server  # noqa: F401
from tests.test_stream import Fake, _account, _poller
from tests.test_wave42a_server_licensed_rbac_and_prewarm import (
    ADDR,
    PUBLIC_RATE_MAP,
    RATE_POLICY,
    _HeldFake,
    _issue,
    _owner_apex2,
    _owner_overview,
    _rate_map_with_policy,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
JS_SDK_DIR = REPO_ROOT / "sdks" / "apex-terminal-js"
JS_SDK_MAIN = JS_SDK_DIR / "index.mjs"
JS_SDK_TYPES = JS_SDK_DIR / "index.d.ts"
JS_SDK_PKG = JS_SDK_DIR / "package.json"
OPENAPI_PATH = REPO_ROOT / "docs" / "api" / "apex_terminal_openapi_3_1.json"

GOOD_BIDS = [[100.0, 5.0], [99.9, 50.0], [99.5, 2.0]]
GOOD_ASKS = [[100.1, 3.0], [100.2, 70.0], [101.0, 1.0]]
TEST_SECRET = "tok_wave44c_secret_9a8b7c6d"


class _MockResp:
    def __init__(
        self,
        body: Any,
        status: int = 200,
        headers: Optional[Dict[str, str]] = None,
        *,
        support_readline: bool = True,
    ) -> None:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self._buf = io.BytesIO(raw)
        self.status = status
        self.headers = headers if headers is not None else {"Content-Type": "application/json; charset=utf-8"}
        self.closed = False
        if not support_readline:
            self.readline = None  # type: ignore[assignment]

    def getcode(self) -> int:
        return self.status

    def read(self, amt: Optional[int] = None) -> bytes:
        return self._buf.read() if amt is None else self._buf.read(amt)

    def readline(self, amt: int = -1) -> bytes:
        return self._buf.readline(amt)

    def close(self) -> None:
        self.closed = True


class _RecordingOpener:
    def __init__(self, *responses: Any) -> None:
        self._responses = list(responses)
        self.requests: List[Any] = []
        self.headers: List[Dict[str, str]] = []
        self.timeouts: List[float] = []

    def open(self, req: Any, timeout: float = 10.0) -> Any:
        self.requests.append(req)
        self.headers.append({k.lower(): v for k, v in req.header_items()})
        self.timeouts.append(timeout)
        if not self._responses:
            raise AssertionError("opener called without scripted response")
        nxt = self._responses.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt


@pytest.fixture()
def licensed_tok(phones):  # noqa: F811
    R, _, _ = phones
    return _issue(R, "Wave44C Institutional Licensee", role="licensed")


def _run_node(script: str, env_extra: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    import os

    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        env=env,
    )
    assert proc.returncode == 0, f"Node exited {proc.returncode}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip())


# ================================================================================================ 1. Python SDK v1.2.0
def test_python_sdk_version_allowlist_and_edition_header_on_every_request():
    assert SDK.SDK_VERSION == "1.2.0"
    assert set(SDK.LICENSED_TERMINAL_ENDPOINTS) == set(S.LICENSED_ALLOWED_GET_PATHS)
    assert set(SDK.TerminalEditionClient._ALLOWED_ROUTES) == set(S.LICENSED_ALLOWED_GET_PATHS)
    assert len(SDK.LICENSED_TERMINAL_ENDPOINTS) == 7

    sse_body = (
        b"retry: 3000\n\n"
        b": keep-alive\n\n"
        b'id: 1\nevent: tick\ndata: {"v":1,"ok":true,"seq":1,"at":1764547200000,'
        b'"top":["BTC"],"mids":{"mainnet":{"BTC":65000.0}},"mids_at":{"mainnet":1764547200000},'
        b'"ctx":{"mainnet":{"BTC":{"prev":64000.0,"mark":65000.0,"vol":1e9,"fr":0.0001,"oi":10.0}}},'
        b'"ctx_at":{"mainnet":1764547200000},"movers24":{"up":[],"down":[],"of":1},'
        b'"clock":{"funding_next_ms":1764550800000},"edition":"terminal"}\n\n'
    )
    op = _RecordingOpener(
        _MockResp({"app": "apex-control-center", "version": "22.1.0", "now": "2026-12-01T00:00:00Z"}),
        _MockResp({"ok": True, "coin": "BTC", "interval": "1h", "candles": [[1700000000000, 1.0, 2.0, 0.5, 1.5, 10.0]]}),
        _MockResp({"ok": True, "coin": "BTC", "bids": GOOD_BIDS, "asks": GOOD_ASKS, "analytics": OD.book_analytics(GOOD_BIDS, GOOD_ASKS)}),
        _MockResp({"schema_version": "apex.options.v1", "live_order_capable": False}),
        _MockResp({"movers24": {"up": [], "down": [], "of": 0}}),
        _MockResp({"at": "2026-12-01T00:00:00Z", "usd_rate_map": PUBLIC_RATE_MAP}),
        _MockResp({"version": "22.1.0", "now": "2026-12-01T00:00:00Z", "edition": "terminal", "usd_rate_map": PUBLIC_RATE_MAP}),
        _MockResp(sse_body, headers={"Content-Type": "text/event-stream; charset=utf-8"}),
    )
    cfg = SDK.ApexClientConfig(base_url="http://127.0.0.1:8765", token=TEST_SECRET, max_retries=0)
    client = SDK.TerminalEditionClient(cfg, opener=op, sleep=lambda _: None)

    assert client.ping()["app"] == "apex-control-center"
    assert client.get_candles("BTC", "1h")["ok"] is True
    assert client.get_depth("BTC")["microstructure"]["available"] is True
    assert client.get_options_surface()["live_order_capable"] is False
    assert client.get_market_movers()["of"] == 0
    assert client.get_usd_rate_map()["available"] is True
    ov = client.get_market_overview()
    assert set(ov) == {"version", "now", "edition", "usd_rate_map"}
    assert ov["edition"] == "terminal" and ov["usd_rate_map"] == PUBLIC_RATE_MAP
    ticks = list(client.stream_market_ticks(max_events=1, timeout_s=5.0))
    assert len(ticks) == 1 and ticks[0]["mids"] == {"mainnet": {"BTC": 65000.0}}

    assert len(op.headers) == 8
    # Every single request (including /api/ping and /api/stream) sends X-APEX-Edition: terminal
    assert all(h.get("x-apex-edition") == "terminal" for h in op.headers), op.headers
    # /api/ping never transmits token; all 7 authenticated requests do
    assert op.headers[0].get("x-apex-token") is None
    assert all(h.get("x-apex-token") == TEST_SECRET for h in op.headers[1:])
    assert op.headers[-1].get("accept") == "text/event-stream"
    assert op.timeouts[-1] == 5.0


def test_python_get_market_overview_scrubs_owner_and_policy_fields():
    raw_owner_like = {
        "version": "22.1.0",
        "now": "2026-12-01T00:00:00Z",
        "edition": "terminal",
        "runners": [{"name": "stack_max"}],
        "testnet": {"equity": 9999},
        "mainnet": {"armed": False, "address": ADDR},
        "frontier_engines_v22_1": {"engines": 9},
        "usd_rate_map": _rate_map_with_policy(),
    }
    cfg = SDK.ApexClientConfig(base_url="http://127.0.0.1:8765", token=TEST_SECRET, max_retries=0)
    client = SDK.TerminalEditionClient(cfg, opener=_RecordingOpener(_MockResp(raw_owner_like)), sleep=lambda _: None)
    out = client.get_market_overview()
    assert set(out) == {"version", "now", "edition", "usd_rate_map"}
    assert out["usd_rate_map"] == PUBLIC_RATE_MAP
    serialized = json.dumps(out)
    for forbidden in ("runners", "testnet", "mainnet", "frontier_engines_v22_1", ADDR, *RATE_POLICY):
        assert forbidden not in serialized, forbidden

    # Offline feed (no usd_rate_map) returns usd_rate_map=None cleanly
    no_rm = {"version": "22.1.0", "now": "2026-12-01T00:00:00Z", "edition": "terminal"}
    out2 = SDK.TerminalEditionClient(cfg, opener=_RecordingOpener(_MockResp(no_rm)), sleep=lambda _: None).get_market_overview()
    assert out2 == {"version": "22.1.0", "now": "2026-12-01T00:00:00Z", "edition": "terminal", "usd_rate_map": None}

    # Malformed overview fails closed
    for bad in (
        {"now": "2026-12-01T00:00:00Z"},
        {"version": "22.1.0"},
        {"version": "22.1.0", "now": "2026-12-01T00:00:00Z", "edition": "prime"},
        {"version": "22.1.0", "now": "2026-12-01T00:00:00Z", "usd_rate_map": "bad"},
        {"version": "22.1.0", "now": "2026-12-01T00:00:00Z", "usd_rate_map": {"rows": "bad"}},
    ):
        with pytest.raises(SDK.ApexClientError):
            SDK.TerminalEditionClient(cfg, opener=_RecordingOpener(_MockResp(bad)), sleep=lambda _: None).get_market_overview()


def test_python_stream_market_ticks_parses_keepalives_scrubs_and_fails_closed():
    raw_tick = {
        "v": 1,
        "ok": True,
        "seq": 42,
        "at": 1764547200000,
        "top": ["BTC", "ETH"],
        "mids": {"testnet": {"SOL": 70.0}, "mainnet": {"BTC": 60000.0, "ETH": 2000.0, "HELD_SECRET": 1.23}},
        "mids_at": {"testnet": 111, "mainnet": 222},
        "ctx": {
            "testnet": {"SOL": {"prev": 70.0, "mark": 70.0, "vol": 1e8, "fr": 0.0, "oi": 1.0}},
            "mainnet": {
                "BTC": {"prev": 59000.0, "mark": 60000.0, "vol": 2e9, "fr": 0.0001, "oi": 5.0, "internal": "drop"},
                "HELD_SECRET": {"prev": 1.0, "mark": 1.23, "vol": 100.0, "fr": 0.0, "oi": 1.0},
            },
        },
        "ctx_at": {"testnet": 333, "mainnet": 444},
        "movers24": {
            "up": [{"coin": "BTC", "ch": 0.02, "px": 60000.0, "vol": 2e9, "secret": "drop"}],
            "down": [],
            "of": 1,
        },
        "clock": {"funding_next_ms": 1764550800000, "funding_rule": "hourly", "passes": [{"name": "fund"}]},
        "accounts": {"mainnet": {"equity": 999999.0, "address": ADDR}},
        "alerts": [{"text": "internal"}],
        "loops": [{"name": "fast_watch"}],
        "grand_main": {"internal_prop_lab": {"x": 1}},
    }
    sse_payload = (
        b"retry: 3000\r\n\r\n"
        b": keep-alive\r\n\r\n"
        b"id: 42\r\nevent: tick\r\ndata: " + json.dumps(raw_tick).encode("utf-8") + b"\r\n\r\n"
        b": keep-alive\n\n"
        b"event: ignored\ndata: {\"x\":1}\n\n"
        b"id: 43\nevent: tick\ndata: " + json.dumps({**raw_tick, "seq": 43}).encode("utf-8") + b"\n\n"
    )
    cfg = SDK.ApexClientConfig(base_url="http://127.0.0.1:8765", token=TEST_SECRET, max_retries=0)
    # Test both readline() and read()-chunk fallback paths
    for support_readline in (True, False):
        resp = _MockResp(sse_payload, headers={"Content-Type": "text/event-stream"}, support_readline=support_readline)
        client = SDK.TerminalEditionClient(cfg, opener=_RecordingOpener(resp), sleep=lambda _: None)
        ticks = list(client.stream_market_ticks(max_events=2, timeout_s=5.0))
        assert resp.closed is True
        assert len(ticks) == 2
        assert [t["seq"] for t in ticks] == [42, 43]
        t0 = ticks[0]
        assert t0["mids"] == {"mainnet": {"BTC": 60000.0, "ETH": 2000.0}}
        assert t0["mids_at"] == {"mainnet": 222}
        assert t0["ctx"] == {"mainnet": {"BTC": {"prev": 59000.0, "mark": 60000.0, "vol": 2e9, "fr": 0.0001, "oi": 5.0}}}
        assert t0["ctx_at"] == {"mainnet": 444}
        assert t0["movers24"] == {"up": [{"coin": "BTC", "ch": 0.02, "px": 60000.0, "vol": 2e9}], "down": [], "of": 1}
        assert t0["top"] == ["BTC", "ETH"]
        assert t0["clock"] == {"funding_next_ms": 1764550800000}
        assert t0["edition"] == "terminal"
        blob = json.dumps(t0)
        for leak in ("testnet", "HELD_SECRET", "accounts", "alerts", "loops", "passes", "funding_rule", "grand_main", ADDR, "999999"):
            assert leak not in blob, leak

    # Eager validation before any socket
    never = _RecordingOpener()
    client_never = SDK.TerminalEditionClient(cfg, opener=never, sleep=lambda _: None)
    with pytest.raises(ValueError):
        client_never.stream_market_ticks(max_events=-1)
    with pytest.raises(ValueError):
        client_never.stream_market_ticks(max_events=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        client_never.stream_market_ticks(timeout_s=0)
    with pytest.raises(ValueError):
        client_never.stream_market_ticks(timeout_s=float("nan"))
    assert list(client_never.stream_market_ticks(max_events=0)) == []
    assert never.requests == []

    # Missing token fails closed before socket
    no_tok = SDK.TerminalEditionClient(SDK.ApexClientConfig(base_url="http://127.0.0.1:8765", token=""), opener=never)
    with pytest.raises(SDK.ApexClientError) as ei:
        no_tok.stream_market_ticks(max_events=1)
    assert ei.value.status_code == 401 and never.requests == []

    # Malformed JSON / NaN / non-object / wrong content-type fail closed
    bad_frames = [
        (b"event: tick\ndata: {broken json\n\n", {"Content-Type": "text/event-stream"}),
        (b"event: tick\ndata: {\"mids\": NaN}\n\n", {"Content-Type": "text/event-stream"}),
        (b"event: tick\ndata: [1, 2, 3]\n\n", {"Content-Type": "text/event-stream"}),
        (b"event: tick\ndata: {\"truncated\": true", {"Content-Type": "text/event-stream"}),
        (b"{\"not\": \"sse\"}", {"Content-Type": "application/json"}),
    ]
    for payload, hdrs in bad_frames:
        resp = _MockResp(payload, headers=hdrs)
        client = SDK.TerminalEditionClient(cfg, opener=_RecordingOpener(resp), sleep=lambda _: None)
        with pytest.raises(SDK.ApexClientError):
            list(client.stream_market_ticks(max_events=1, timeout_s=5.0))
        assert resp.closed is True


def test_python_live_server_sse_stream_and_overview_with_owner_and_licensed_tokens(
    server, root, monkeypatch, licensed_tok  # noqa: F811
):
    monkeypatch.setattr(
        ST,
        "POLLER",
        _poller(_HeldFake(), None, poll_s=0.05, mids_min_s=0.2, idle_stop_s=0.3, stream_max_s=2.0, keepalive_s=0.2),
    )
    server.routes["/api/overview"] = lambda _q: _owner_overview(root)

    # Test BOTH a licensed token AND the owner token through TerminalEditionClient:
    # because TerminalEditionClient always injects X-APEX-Edition: terminal, even the owner token
    # receives strictly commercial wire-projected responses!
    for tok in (licensed_tok, TOKEN):
        client = SDK.TerminalEditionClient(
            SDK.ApexClientConfig(base_url=f"http://127.0.0.1:{server.port}", token=tok, max_retries=0)
        )
        ticks = list(client.stream_market_ticks(max_events=1, timeout_s=8.0))
        assert len(ticks) == 1
        tick = ticks[0]
        assert tick["edition"] == "terminal"
        assert set(tick["mids"]) == {"mainnet"} and tick["mids"]["mainnet"]
        assert set(tick["mids"]["mainnet"]) <= set(tick["top"])
        assert isinstance(tick["mids_at"]["mainnet"], (int, float))
        assert isinstance(tick["ctx_at"]["mainnet"], (int, float))
        assert isinstance(tick["clock"]["funding_next_ms"], (int, float)) and tick["clock"]["funding_next_ms"] > 0
        blob = json.dumps(tick)
        for leak in ("ZZZ", "testnet", "77777", "accounts", "alerts", "loops", "passes", "install_all_tasks", "heart", "grand_main", ADDR):
            assert leak not in blob, leak
        assert LIC.ip_firewall_violations(tick, "terminal") == []

        ov = client.get_market_overview()
        assert set(ov) == {"version", "now", "edition", "usd_rate_map"}
        assert ov["edition"] == "terminal" and ov["version"] == S.VERSION
        assert ov["usd_rate_map"] == PUBLIC_RATE_MAP
        assert LIC.ip_firewall_violations(ov, "terminal") == []


# ================================================================================================ 2. JS/TS Commercial SDK
def test_js_sdk_syntax_package_json_types_and_zero_leak_hygiene():
    assert JS_SDK_MAIN.is_file() and JS_SDK_TYPES.is_file() and JS_SDK_PKG.is_file()

    # 1. `node --check` passes cleanly
    proc = subprocess.run(["node", "--check", str(JS_SDK_MAIN)], cwd=str(REPO_ROOT), capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr

    # 2. package.json strictly ESM, typed, v1.2.0, zero external dependencies
    pkg = json.loads(JS_SDK_PKG.read_text(encoding="utf-8"))
    assert pkg["type"] == "module"
    assert pkg["version"] == "1.2.0"
    assert pkg["types"] == "./index.d.ts"
    assert "exports" in pkg and pkg["exports"]["."]["import"] == "./index.mjs"
    assert pkg["exports"]["."]["types"] == "./index.d.ts"
    assert not pkg.get("dependencies"), f"JS SDK must have zero dependencies: {pkg.get('dependencies')}"

    # 3. index.d.ts declares every required export & method
    dts = JS_SDK_TYPES.read_text(encoding="utf-8")
    for sym in (
        "SDK_VERSION",
        "LICENSED_ALLOWED_PATHS",
        "TerminalEditionClient",
        "estimateExecutionAlgo",
        "parseSseChunk",
        "checkLicensedEndpoint",
        "ApexIpFirewallError",
        "ApexClientError",
        "getPing",
        "getCandles",
        "getDepth",
        "getOptionsSurface",
        "getMovers24h",
        "getUsdRateMap",
        "getMarketOverview",
        "streamMarketTicks",
    ):
        assert sym in dts, f"missing TypeScript declaration for {sym}"

    # 4. Zero internal owner routes, 0x addresses, OS paths, or secrets in any JS SDK file
    forbidden_substrings = (
        "/api/admin",
        "/api/controls",
        "/api/control",
        "/api/mainnet",
        "/api/testnet",
        "/api/logs",
        "/api/audit",
        "/api/phone",
        "/api/services",
        "/api/war-room",
        "/api/ddq",
        "/api/arsenal",
        "/api/cockpit",
        "/tearsheet.html",
        "C:\\",
        "/Users/",
        "/home/",
        "state/mainnet",
        "state/testnet",
        "state/paper",
        "apex/live/",
    )
    hex_addr_re = re.compile(r"0[xX][0-9a-fA-F]{32,}")
    for path in (JS_SDK_MAIN, JS_SDK_TYPES, JS_SDK_PKG):
        text = path.read_text(encoding="utf-8")
        for needle in forbidden_substrings:
            assert needle not in text, f"forbidden internal reference {needle!r} found in {path.name}"
        assert not hex_addr_re.search(text), f"0x hex address/key found in {path.name}"
        assert LIC.ip_firewall_violations(text, "terminal") == []


def test_js_sdk_pre_socket_ip_firewall_sse_parser_and_algo_parity_with_python():
    # Compute Python ground truth across all 6 algos x 3 urgencies x 4 assets x multiple horizons
    matrix = [
        ("TWAP", 1_000_000, "balanced", 60, "BTC"),
        ("VWAP", 250_000, "passive", 15, "ETH"),
        ("IS", 5_000_000, "aggressive", 240, "SOL"),
        ("POV", 25_000_000, "balanced", 1440, "HYPE"),
        ("ICEBERG", 10_000, "passive", 60, "BTC"),
        ("SOR", 3_000_000, "aggressive", 15, "HYPE"),
        ("TWAP", 500_000, "passive", 30, "ETH"),
        ("VWAP", 2_000_000, "aggressive", 120, "SOL"),
        ("IS", 750_000, "balanced", 600, "BTC"),
        ("POV", 1_500_000, "passive", 180, "HYPE"),
        ("ICEBERG", 4_000_000, "aggressive", 720, "ETH"),
        ("SOR", 100_000, "balanced", 45, "SOL"),
    ]
    py_results = [
        SDK.TerminalEditionClient.estimate_execution_algo(algo, notional, urgency, horizon, asset)
        for algo, notional, urgency, horizon, asset in matrix
    ]

    node_script = f"""
    import {{
      TerminalEditionClient,
      estimateExecutionAlgo,
      LICENSED_ALLOWED_PATHS,
      parseSseChunk,
      SDK_VERSION,
      checkLicensedEndpoint,
    }} from "./sdks/apex-terminal-js/index.mjs";

    let fetchCalls = 0;
    const neverFetch = async () => {{
      fetchCalls += 1;
      throw new Error("network must never be touched");
    }};

    const client = new TerminalEditionClient({{
      baseUrl: "http://127.0.0.1:8765",
      token: "{TEST_SECRET}",
      fetchImpl: neverFetch,
      maxRetries: 0,
    }});

    const blockedPaths = [
      "/api/admin/control-plane",
      "/api/controls",
      "/api/mainnet",
      "/api/..%2flogs",
      "/api/%252e%252e%252flogs",
      "/api/./controls",
      "/api/depth;x=1",
      "//api/logs",
      "/API/%61dmin/control-plane",
      "/api/phone\\\\x",
      "/tearsheet.html",
      "/api/war-room",
      "/api/ddq",
      "/api/overview/extra",
      "api/ping",
      "",
    ];

    const firewallResults = [];
    for (const p of blockedPaths) {{
      let code = null;
      let leaked = false;
      try {{
        await client._getJson(p + "?t={TEST_SECRET}");
      }} catch (err) {{
        code = err.code || null;
        leaked = String(err.message || "").includes("{TEST_SECRET}");
      }}
      firewallResults.push({{ path: p, code, leaked }});
    }}

    // SSE chunk parser: split frames + keepalive + CRLF + malformed JSON fail-closed
    const p1 = parseSseChunk("retry: 3000\\r\\n\\r\\n: keep-alive\\r\\n\\r\\nid: 1\\r\\nevent: tick\\r\\ndata: {{\\"v\\":1,");
    const p2 = parseSseChunk("\\"ok\\":true,\\"seq\\":1}}\\r\\n\\r\\n", p1.remainder);
    let malformedCode = null;
    try {{
      parseSseChunk("event: tick\\ndata: {{not_json\\n\\n");
    }} catch (err) {{
      malformedCode = err.code || err.name;
    }}

    // Estimate 6 algos
    const cases = {json.dumps(matrix)};
    const jsEstimates = cases.map(([algo, notionalUsd, urgency, horizonMin, asset]) =>
      estimateExecutionAlgo({{ algo, notionalUsd, urgency, horizonMin, asset }})
    );

    // Invalid estimator inputs refuse rather than clamp
    let invalidRejected = 0;
    for (const bad of [
      {{ algo: "UNKNOWN", notionalUsd: 1e6 }},
      {{ algo: "TWAP", notionalUsd: 9999 }},
      {{ algo: "TWAP", notionalUsd: 25_000_001 }},
      {{ algo: "TWAP", notionalUsd: Number.NaN }},
      {{ algo: "TWAP", notionalUsd: 1e6, urgency: "panic" }},
      {{ algo: "TWAP", notionalUsd: 1e6, horizonMin: 0 }},
      {{ algo: "TWAP", notionalUsd: 1e6, asset: "DOGE" }},
    ]) {{
      try {{
        estimateExecutionAlgo(bad);
      }} catch {{
        invalidRejected += 1;
      }}
    }}

    // Token redaction in stringification
    const clientStr = client.toString();

    console.log(JSON.stringify({{
      sdkVersion: SDK_VERSION,
      allowedPaths: LICENSED_ALLOWED_PATHS,
      fetchCalls,
      firewallResults,
      sseP1Count: p1.events.length,
      sseP2Events: p2.events,
      sseP2Remainder: p2.remainder,
      malformedCode,
      jsEstimates,
      invalidRejected,
      tokenLeakedInToString: clientStr.includes("{TEST_SECRET}"),
      redactedInToString: clientStr.includes("[REDACTED]"),
      canonDepth: checkLicensedEndpoint("/API/Depth/"),
    }}));
    """
    out = _run_node(node_script)
    assert out["sdkVersion"] == "1.2.0"
    assert set(out["allowedPaths"]) == set(S.LICENSED_ALLOWED_GET_PATHS)
    assert out["fetchCalls"] == 0
    assert all(r["code"] == "APEX_IP_FIREWALL_BLOCKED" and not r["leaked"] for r in out["firewallResults"]), out["firewallResults"]
    assert out["sseP1Count"] == 0
    assert len(out["sseP2Events"]) == 1 and out["sseP2Events"][0]["data"] == {"v": 1, "ok": True, "seq": 1}
    assert out["sseP2Remainder"] == ""
    assert out["malformedCode"] == "APEX_SSE_MALFORMED_JSON"
    assert out["invalidRejected"] == 7
    assert not out["tokenLeakedInToString"] and out["redactedInToString"]
    assert out["canonDepth"] == "/api/depth"

    # Zero-difference deep parity between JS and Python across all 12 test cases (all 6 algos!)
    assert len(out["jsEstimates"]) == len(py_results)
    for idx, (js_est, py_est) in enumerate(zip(out["jsEstimates"], py_results)):
        assert js_est == py_est, f"Mismatch at case {idx} ({matrix[idx]}):\nJS={js_est}\nPY={py_est}"


def test_js_sdk_algo_estimator_matches_edition_studio_and_python_across_all_288_combinations():
    node_script = """
    import fs from "node:fs";
    import vm from "node:vm";
    import { estimateExecutionAlgo } from "./sdks/apex-terminal-js/index.mjs";

    const src = fs.readFileSync("./apex/app/static/v2/edition_studio.js", "utf8");
    const sandbox = { window: {} };
    sandbox.globalThis = sandbox;
    vm.runInNewContext(src, sandbox);
    const studio = sandbox.window.ApexEditionStudio;

    const algos = ["twap", "vwap", "is", "pov", "iceberg", "sor"];
    const urgencies = ["passive", "balanced", "aggressive"];
    const assets = ["BTC", "ETH", "SOL", "HYPE"];
    const horizons = [["15m", 15], ["1h", 60], ["4h", 240], ["1d", 1440]];
    const fields = [
      "participation_pct", "participation_capped", "maker_share_pct",
      "impact_bps", "fee_bps", "spread_cost_bps", "total_cost_bps",
      "sweep_cost_bps", "savings_bps", "savings_usd", "timing_risk_bps",
    ];

    const records = [];
    for (const algo of algos) {
      for (const urgency of urgencies) {
        for (const asset of assets) {
          for (const [hLabel, hMin] of horizons) {
            const ref = studio.computeAlgoPlan({ algo, notional_usd: 1500000, urgency, horizon: hLabel, asset });
            const got = estimateExecutionAlgo({ algo, notionalUsd: 1500000, urgency, horizonMin: hMin, asset });
            for (const f of fields) {
              if (ref[f] !== got[f]) {
                throw new Error(`Mismatch ${algo}/${urgency}/${asset}/${hLabel} field=${f}: studio=${ref[f]} sdk=${got[f]}`);
              }
            }
            if (JSON.stringify(ref.slices) !== JSON.stringify(got.slices)) {
              throw new Error(`Slices mismatch ${algo}/${urgency}/${asset}/${hLabel}`);
            }
            if (JSON.stringify(ref.sor_split) !== JSON.stringify(got.sor_split)) {
              throw new Error(`SOR split mismatch ${algo}/${urgency}/${asset}/${hLabel}`);
            }
            records.push([algo, urgency, asset, hMin, got]);
          }
        }
      }
    }
    console.log(JSON.stringify({ count: records.length, records }));
    """
    out = _run_node(node_script)
    assert out["count"] == 288
    for algo, urgency, asset, h_min, js_est in out["records"]:
        py_est = SDK.estimate_execution_algo(algo, 1_500_000, urgency, h_min, asset)
        assert js_est == py_est, (algo, urgency, asset, h_min)


def test_js_sdk_end_to_end_live_server_all_7_routes_and_sse_stream(
    server, root, monkeypatch, licensed_tok  # noqa: F811
):
    monkeypatch.setattr(
        ST,
        "POLLER",
        _poller(_HeldFake(), None, poll_s=0.05, mids_min_s=0.2, idle_stop_s=0.3, stream_max_s=2.0, keepalive_s=0.2),
    )
    server.routes["/api/overview"] = lambda _q: _owner_overview(root)
    server.routes["/api/apex2"] = lambda _q: _owner_apex2(root)
    monkeypatch.setattr(D, "intel_summary_snapshot", lambda *a, **k: {"master_desks_board": {"usd_rate_map": _rate_map_with_policy()}})

    candles_payload = {
        "ok": True,
        "coin": "BTC",
        "interval": "1h",
        "candles": [[1700000000000, 60000.0, 60500.0, 59800.0, 60200.0, 123.4]],
        "at": "2026-12-01T00:00:00Z",
        "source": "Hyperliquid mainnet public candles (candleSnapshot)",
    }
    depth_payload = {
        "ok": True,
        "coin": "BTC",
        "bids": GOOD_BIDS,
        "asks": GOOD_ASKS,
        "analytics": OD.book_analytics(GOOD_BIDS, GOOD_ASKS),
        "microstructure": OD.microstructure_block(GOOD_BIDS, GOOD_ASKS),
        "at": "2026-12-01T00:00:00Z",
        "source": "Hyperliquid mainnet public l2Book",
    }
    monkeypatch.setattr(A2, "candles", lambda coin, interval="1h", role="owner": candles_payload)
    monkeypatch.setattr(A2, "depth", lambda coin, role="owner": depth_payload)
    server.routes["/api/options"] = lambda _q: ARD.build_options_surface_payload()

    base_url = f"http://127.0.0.1:{server.port}"
    node_script = f"""
    import {{ TerminalEditionClient }} from "./sdks/apex-terminal-js/index.mjs";

    const results = [];
    for (const [label, tok] of [["licensed", "{licensed_tok}"], ["owner_downgraded", "{TOKEN}"]]) {{
      const seenHeaders = [];
      const wrappedFetch = async (url, init) => {{
        seenHeaders.push({{
          url: String(url),
          edition: init?.headers?.["X-APEX-Edition"] || null,
          hasToken: Boolean(init?.headers?.["X-APEX-Token"]),
        }});
        return fetch(url, init);
      }};
      const client = new TerminalEditionClient({{
        baseUrl: "{base_url}",
        token: tok,
        fetchImpl: wrappedFetch,
        maxRetries: 0,
      }});

      const ping = await client.getPing();
      const candles = await client.getCandles("BTC", "1h");
      const depth = await client.getDepth("BTC");
      const options = await client.getOptionsSurface();
      const movers = await client.getMovers24h();
      const rateMap = await client.getUsdRateMap();
      const overview = await client.getMarketOverview();

      const ticks = [];
      for await (const tick of client.streamMarketTicks({{ maxEvents: 1, timeoutMs: 8000 }})) {{
        ticks.push(tick);
      }}

      results.push({{
        label,
        seenHeaders,
        ping,
        candles,
        depth,
        optionsLiveOrderCapable: options.live_order_capable,
        optionsEdition: options.edition,
        optionsHasTailHedge: Object.prototype.hasOwnProperty.call(options, "tail_hedge_plan"),
        movers,
        rateMap,
        overview,
        ticks,
      }});
    }}
    console.log(JSON.stringify({{ results }}));
    """
    out = _run_node(node_script)
    assert len(out["results"]) == 2
    for res in out["results"]:
        hdrs = res["seenHeaders"]
        assert len(hdrs) == 8
        assert all(h["edition"] == "terminal" for h in hdrs), hdrs
        assert hdrs[0]["hasToken"] is False  # /api/ping is public
        assert all(h["hasToken"] is True for h in hdrs[1:])

        assert res["ping"]["app"] == "apex-control-center"
        assert res["candles"]["ok"] is True and res["candles"]["edition"] == "terminal"
        assert res["depth"]["ok"] is True and res["depth"]["microstructure"]["available"] is True
        assert res["optionsLiveOrderCapable"] is False and res["optionsEdition"] == "terminal" and res["optionsHasTailHedge"] is False
        assert isinstance(res["movers"]["of"], int) and res["movers"]["of"] >= 0
        assert res["rateMap"] == {**PUBLIC_RATE_MAP, "available": True}
        assert set(res["overview"]) == {"version", "now", "edition", "usd_rate_map"}
        assert res["overview"]["edition"] == "terminal" and res["overview"]["usd_rate_map"] == PUBLIC_RATE_MAP

        assert len(res["ticks"]) == 1
        tick = res["ticks"][0]
        assert tick["edition"] == "terminal"
        assert set(tick["mids"]) == {"mainnet"} and tick["mids"]["mainnet"]
        assert set(tick["mids"]["mainnet"]) <= set(tick["top"])
        assert isinstance(tick["mids_at"]["mainnet"], (int, float))
        assert isinstance(tick["ctx_at"]["mainnet"], (int, float))
        assert isinstance(tick["clock"]["funding_next_ms"], (int, float)) and tick["clock"]["funding_next_ms"] > 0

        blob = json.dumps(res)
        for leak in ("ZZZ", "testnet", "77777", "accounts", "alerts", "loops", "passes", "install_all_tasks", "heart", "grand_main", ADDR, *RATE_POLICY):
            assert leak not in blob, (res["label"], leak)
        assert LIC.ip_firewall_violations(tick, "terminal") == []
        assert LIC.ip_firewall_violations(res["overview"], "terminal") == []


def test_js_sdk_transport_hardening_and_live_401_redaction(server):  # noqa: F811
    base_url = f"http://127.0.0.1:{server.port}"
    bad_tok = "tok_invalid_secret_401_XYZ"
    node_script = f"""
    import {{ TerminalEditionClient, validateBaseUrl }} from "./sdks/apex-terminal-js/index.mjs";

    const badUrls = [
      "",
      "http://example.com",
      "http://192.168.1.20:8765",
      "http://100.64.0.1:8765",
      "http://127.0.0.2:8765",
      "http://localhost.evil.com:8765",
      "https://user:pass@apex.example.ts.net",
      "https://apex.example.ts.net/?t=secret",
      "https://apex.example.ts.net/#frag",
      "https://0.0.0.0:443",
      "ftp://apex.example.ts.net",
    ];
    let badUrlRejected = 0;
    for (const u of badUrls) {{
      try {{
        validateBaseUrl(u);
      }} catch {{
        badUrlRejected += 1;
      }}
    }}

    const client = new TerminalEditionClient({{
      baseUrl: "{base_url}",
      token: "{bad_tok}",
      maxRetries: 0,
    }});

    let overviewStatus = null;
    let overviewLeaked = false;
    try {{
      await client.getMarketOverview();
    }} catch (err) {{
      overviewStatus = err.statusCode;
      overviewLeaked = String(err.message || "").includes("{bad_tok}");
    }}

    let sseStatus = null;
    let sseLeaked = false;
    try {{
      for await (const _t of client.streamMarketTicks({{ maxEvents: 1, timeoutMs: 3000 }})) {{
        // should not yield
      }}
    }} catch (err) {{
      sseStatus = err.statusCode;
      sseLeaked = String(err.message || "").includes("{bad_tok}");
    }}

    console.log(JSON.stringify({{
      badUrlRejected,
      totalBadUrls: badUrls.length,
      overviewStatus,
      overviewLeaked,
      sseStatus,
      sseLeaked,
    }}));
    """
    out = _run_node(node_script)
    assert out["badUrlRejected"] == out["totalBadUrls"]
    assert out["overviewStatus"] == 401 and out["overviewLeaked"] is False
    assert out["sseStatus"] == 401 and out["sseLeaked"] is False


# ================================================================================================ 3. OpenAPI 3.1.0 Spec
def _resolve_ref(doc: Dict[str, Any], ref: str) -> Any:
    assert ref.startswith("#/"), f"external $ref disallowed in self-contained commercial spec: {ref}"
    cur: Any = doc
    for part in ref[2:].split("/"):
        assert isinstance(cur, dict) and part in cur, f"broken $ref {ref!r} at segment {part!r}"
        cur = cur[part]
    return cur


def _walk_refs(node: Any) -> List[str]:
    refs: List[str] = []
    if isinstance(node, dict):
        if "$ref" in node and isinstance(node["$ref"], str):
            refs.append(node["$ref"])
        for v in node.values():
            refs.extend(_walk_refs(v))
    elif isinstance(node, list):
        for v in node:
            refs.extend(_walk_refs(v))
    return refs


def test_openapi_3_1_spec_is_valid_exact_7_routes_and_zero_leaks():
    raw_text = OPENAPI_PATH.read_text(encoding="utf-8")
    spec = json.loads(raw_text)

    assert spec["openapi"] == "3.1.0"
    assert spec["info"]["version"] == "1.2.0"

    # Exact 7-route match with server.LICENSED_ALLOWED_GET_PATHS
    assert set(spec["paths"].keys()) == set(S.LICENSED_ALLOWED_GET_PATHS)
    assert len(spec["paths"]) == 7

    # Strictly read-only HTTP GET surface
    for route, path_item in spec["paths"].items():
        methods = {k.lower() for k in path_item.keys() if k.lower() in {"get", "post", "put", "patch", "delete", "options", "trace"}}
        assert methods == {"get"}, (route, methods)
        op = path_item["get"]
        param_refs = [p.get("$ref") for p in op.get("parameters", []) if isinstance(p, dict)]
        assert "#/components/parameters/ApexEditionHeader" in param_refs, route
        if route == "/api/ping":
            assert op.get("security") == []
        else:
            assert op.get("security") == [{"ApexTokenAuth": []}], route
            assert "401" in op["responses"] and "403" in op["responses"], route

    # Security scheme & edition header parameter
    sec_scheme = spec["components"]["securitySchemes"]["ApexTokenAuth"]
    assert sec_scheme["type"] == "apiKey" and sec_scheme["in"] == "header" and sec_scheme["name"] == "X-APEX-Token"
    ed_param = spec["components"]["parameters"]["ApexEditionHeader"]
    assert ed_param["in"] == "header" and ed_param["name"] == "X-APEX-Edition"
    assert ed_param["schema"]["const"] == "terminal"

    # Wave 41-D top-level microstructure on /api/depth, Wave 42-A usd_rate_map & SSE fields
    schemas = spec["components"]["schemas"]
    assert "microstructure" in schemas["DepthOkResponse"]["properties"]
    assert "microstructure" in schemas["DepthOkResponse"]["required"]
    assert "usd_rate_map" in schemas["MarketOverviewResponse"]["properties"]
    assert "usd_rate_map" in schemas["TerminalApex2Response"]["properties"]
    assert set(schemas["MarketOverviewResponse"]["properties"]) == {"version", "now", "edition", "usd_rate_map"}

    stream_content = spec["paths"]["/api/stream"]["get"]["responses"]["200"]["content"]
    assert "text/event-stream" in stream_content and "application/json" in stream_content
    stream_props = schemas["StreamSnapshot"]["properties"]
    for req_field in ("mids", "mids_at", "ctx", "ctx_at", "movers24", "top", "clock", "edition"):
        assert req_field in stream_props, req_field
    assert set(stream_props["mids"]["properties"]) == {"mainnet"}
    assert set(stream_props["mids_at"]["properties"]) == {"mainnet"}
    assert set(stream_props["ctx_at"]["properties"]) == {"mainnet"}
    assert set(schemas["StreamClock"]["properties"]) == {"funding_next_ms"}

    # Every $ref resolves cleanly
    all_refs = _walk_refs(spec)
    assert len(all_refs) >= 20
    for ref in all_refs:
        _resolve_ref(spec, ref)

    # Zero internal/owner routes, 0x addresses, OS paths, secrets, or firewalled labels
    forbidden_in_spec = (
        "/api/admin",
        "/api/controls",
        "/api/control",
        "/api/mainnet",
        "/api/testnet",
        "/api/logs",
        "/api/audit",
        "/api/phone",
        "/api/services",
        "/api/war-room",
        "/api/ddq",
        "/api/arsenal",
        "/api/cockpit",
        "/api/predictions",
        "/api/venues/connectivity",
        "/tearsheet.html",
        "tail_hedge_plan",
        "skew_arb_signal",
        "frontier_engines_v22_1",
        "internal_prop_lab",
        "live_launch_hub",
        "C:\\",
        "/Users/",
        "/home/",
        "state/mainnet",
        "state/testnet",
        "state/paper",
    )
    for needle in forbidden_in_spec:
        assert needle not in raw_text, f"forbidden internal reference {needle!r} found in OpenAPI spec"
    assert not re.search(r"0[xX][0-9a-fA-F]{32,}", raw_text)
    assert LIC.ip_firewall_violations(spec, "terminal") == []

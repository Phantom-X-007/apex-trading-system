"""Offline deterministic tests for APEX's Read-Only Terminal Client SDK & White-Label Tenant Packaging Generator.

Zero real sockets: every HTTP interaction uses an injectable fake opener and deterministic sleep recorder.
"""
from __future__ import annotations

from dataclasses import is_dataclass
import gzip
import io
import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest

from apex.app import brand as BR
from apex.app import licensing as LIC
from apex.app.client_sdk import (
    ApexClientConfig,
    ApexClientError,
    ApexTerminalClient,
    generate_tenant_bundle,
)


# --------------------------------------------------------------------------- Deterministic offline fake HTTP opener
class _FakeResponse:
    def __init__(
        self,
        body: bytes,
        status: int = 200,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self._buf = io.BytesIO(body)
        self.status = status
        self.headers = headers or {"Content-Type": "application/json; charset=utf-8"}
        self.closed = False

    def getcode(self) -> int:
        return self.status

    def read(self, amt: Optional[int] = None) -> bytes:
        return self._buf.read() if amt is None else self._buf.read(amt)

    def close(self) -> None:
        self.closed = True


class _RecordingOpener:
    """Injectable fake opener recording every urllib.request.Request with zero real sockets."""

    def __init__(self, outcomes: Sequence[Any]) -> None:
        self._outcomes = list(outcomes)
        self.requests: List[urllib.request.Request] = []
        self.timeouts: List[float] = []

    def open(self, req: urllib.request.Request, timeout: float = 10.0) -> Any:
        self.requests.append(req)
        self.timeouts.append(timeout)
        if not self._outcomes:
            raise AssertionError("fake opener received more requests than scripted outcomes")
        nxt = self._outcomes.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        if callable(nxt):
            return nxt(req, timeout)
        return nxt


def _json_resp(obj: Any, status: int = 200, headers: Optional[Dict[str, str]] = None) -> _FakeResponse:
    return _FakeResponse(
        json.dumps(obj).encode("utf-8"),
        status=status,
        headers=headers or {"Content-Type": "application/json; charset=utf-8"},
    )


def _http_error(url: str, code: int, reason: str, body: str = "") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url=url,
        code=code,
        msg=reason,
        hdrs={"Content-Type": "text/plain"},
        fp=io.BytesIO(body.encode("utf-8")),
    )


def _sample_page(*, include_treasury_ledger: bool = True) -> Dict[str, Any]:
    page: Dict[str, Any] = {
        "at": "2026-11-22T07:00:00+00:00",
        "venues": [{"name": "hyperliquid", "order_path": "live"}],
        "trials": 42,
        "investor_tearsheet": {
            "at": "2026-11-22T07:00:00+00:00",
            "ledger_present": True,
            "ledger_lines": 128,
            "ledger_books": ["hl_core", "full_stack_b"],
            "ledger_first_t": "2026-10-01T00:00:00+00:00",
            "ledger_last_t": "2026-11-22T06:00:00+00:00",
            "ledger_head_prefix": "a1b2c3d4e5f6",
            "fills_chaining_on": True,
            "anchors": "DigiCert + Sectigo RFC 3161 + Bitcoin OpenTimestamps",
            "custody": "Self-custodied API wallets (withdrawals disabled on exchange)",
        },
    }
    if include_treasury_ledger:
        page["ledger"] = {"source": "state/treasury", "files": ["2026-11.jsonl"], "rows": [], "unreadable": 0}
    return page


# --------------------------------------------------------------------------- 1. Config & URL validation
def test_dataclasses_and_accepted_urls():
    assert is_dataclass(ApexClientConfig)
    assert is_dataclass(ApexClientError)

    c_loopback_ip = ApexClientConfig(base_url="http://127.0.0.1:8765/", token="tok-1")
    assert c_loopback_ip.base_url == "http://127.0.0.1:8765"

    c_localhost = ApexClientConfig(base_url="http://LOCALHOST:8766/", token="tok-2")
    assert c_localhost.base_url == "http://localhost:8766"

    c_https = ApexClientConfig(base_url="https://apex.example.ts.net/", token="tok-3")
    assert c_https.base_url == "https://apex.example.ts.net"

    c_https_port = ApexClientConfig(base_url="https://apex.example.ts.net:8443", token="tok-4")
    assert c_https_port.base_url == "https://apex.example.ts.net:8443"


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "http://example.com",
        "http://example.com:8765",
        "http://apex.example.ts.net",
        "http://192.168.1.20:8765",
        "http://100.64.0.1:8765",
        "http://0.0.0.0:8765",
        "http://127.0.0.2:8765",
        "http://localhost.evil.com:8765",
        "http://127.0.0.1.evil.com:8765",
        "ftp://apex.example.ts.net",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "https://user:pass@apex.example.ts.net",
        "https://apex.example.ts.net/?t=secret-token",
        "https://apex.example.ts.net/#frag",
        "https://0.0.0.0:443",
        "https://apex.example.ts.net/api/../../etc",
        "https://apex.example.ts.net:99999",
        "https://apex.example.ts.net\r\nX-Injected: 1",
    ],
)
def test_unencrypted_remote_and_malformed_urls_rejected(bad_url: str):
    with pytest.raises(ValueError):
        ApexClientConfig(base_url=bad_url, token="super-secret-token")


def test_config_rejects_crlf_token_and_bad_limits():
    with pytest.raises(ValueError):
        ApexClientConfig(base_url="http://127.0.0.1:8765", token="abc\r\nX-Evil: 1")
    with pytest.raises(ValueError):
        ApexClientConfig(base_url="http://127.0.0.1:8765", token="ok", timeout_s=0)
    with pytest.raises(ValueError):
        ApexClientConfig(base_url="http://127.0.0.1:8765", token="ok", max_retries=-1)
    with pytest.raises(ValueError):
        ApexClientConfig(base_url="http://127.0.0.1:8765", token="ok", backoff_s=-0.5)


# --------------------------------------------------------------------------- 2. Token redaction & zero leakage
def test_token_never_appears_in_repr_str_or_errors():
    secret = "apex_live_viewer_secret_987654321_XYZ"
    encoded_secret = urllib.parse.quote(secret, safe="")
    cfg = ApexClientConfig(base_url="https://apex.example.ts.net", token=secret, max_retries=0)
    opener = _RecordingOpener(
        [
            _http_error(
                f"https://apex.example.ts.net/api/apex2?t={secret}",
                401,
                f"unauthorized for X-APEX-Token: {secret}",
                body=f"bad bearer {secret} / encoded {encoded_secret}",
            ),
            urllib.error.URLError(f"proxy refused X-APEX-Token={secret} on ?t={secret}"),
        ]
    )
    client = ApexTerminalClient(cfg, opener=opener, sleep=lambda _: None)

    for text in (repr(cfg), str(cfg), repr(client), str(client)):
        assert secret not in text
        assert "[REDACTED]" in text

    with pytest.raises(ApexClientError) as exc_info:
        client.get_page()
    err = exc_info.value
    assert err.status_code == 401
    assert err.retryable is False
    for text in (err.message, str(err), repr(err), str(err.args), err.endpoint or ""):
        assert secret not in text
        assert encoded_secret not in text
    assert "[REDACTED]" in err.message

    with pytest.raises(ApexClientError) as exc_info2:
        client.get_page()
    err2 = exc_info2.value
    assert err2.status_code is None
    for text in (err2.message, str(err2), repr(err2)):
        assert secret not in text
    assert "[REDACTED]" in err2.message


# --------------------------------------------------------------------------- 3. Strictly read-only surface
def test_client_has_zero_post_order_or_control_methods():
    assert ApexTerminalClient.READ_ONLY is True
    assert ApexTerminalClient.ALLOWED_METHODS == ("GET",)

    forbidden_substrings = (
        "post",
        "put",
        "patch",
        "delete",
        "order",
        "trade",
        "arm",
        "disarm",
        "halt",
        "flatten",
        "control",
        "shutdown",
        "execute",
        "submit",
        "cancel",
    )
    attr_names = [name for name in dir(ApexTerminalClient) if not name.startswith("__")]
    for name in attr_names:
        lower = name.lower()
        for bad in forbidden_substrings:
            assert bad not in lower, f"forbidden mutating/control attribute found on ApexTerminalClient: {name}"


# --------------------------------------------------------------------------- 4. Endpoints, headers & transient 503 retry
def test_ping_get_page_depth_candles_tearsheet_and_headers():
    token = "viewer-token-abc123456"
    html_doc = "<!DOCTYPE html><html lang='en'><head><title>Tear Sheet</title></head><body>OK</body></html>"
    opener = _RecordingOpener(
        [
            _json_resp({"app": "apex-control-center", "version": "1.0.0", "now": "2026-11-22T07:00:00Z"}),
            _json_resp(_sample_page(include_treasury_ledger=True)),
            _json_resp({"ok": True, "coin": "BTC", "bids": [[95000.5, 2.5]], "asks": [[95001.0, 1.25]]}),
            _json_resp({"ok": True, "coin": "ETH", "interval": "4h", "candles": [[1732200000000, 3200.0, 3250.0, 3190.0, 3240.0, 1200.5]]}),
            _FakeResponse(html_doc.encode("utf-8"), status=200, headers={"Content-Type": "text/html; charset=utf-8"}),
            _json_resp(_sample_page(include_treasury_ledger=False)),
        ]
    )
    cfg = ApexClientConfig(base_url="https://apex.example.ts.net", token=token, timeout_s=7.5)
    client = ApexTerminalClient(cfg, opener=opener, sleep=lambda _: None)

    ping_res = client.ping()
    assert ping_res["app"] == "apex-control-center"

    page_res = client.get_page()
    assert page_res["trials"] == 42

    depth_res = client.get_depth("BTC")
    assert depth_res["ok"] is True and depth_res["bids"][0] == [95000.5, 2.5]

    candles_res = client.get_candles("ETH", interval="4h")
    assert candles_res["ok"] is True and len(candles_res["candles"]) == 1

    tearsheet_res = client.get_tearsheet_html()
    assert tearsheet_res == html_doc

    ledger_res = client.get_ledger_snapshot()
    assert ledger_res["ledger_present"] is True
    assert ledger_res["ledger_lines"] == 128
    assert ledger_res["ledger_head_prefix"] == "a1b2c3d4e5f6"
    assert ledger_res["treasury_ledger_visible"] is False
    assert ledger_res["treasury_ledger"] is None

    assert len(opener.requests) == 6
    assert all(req.get_method() == "GET" and req.data is None for req in opener.requests)
    assert all(t == 7.5 for t in opener.timeouts)

    # /api/ping is unauthenticated: bearer token must NOT be sent
    assert opener.requests[0].full_url == "https://apex.example.ts.net/api/ping"
    assert opener.requests[0].get_header("X-apex-token") is None

    # All authenticated endpoints carry exact X-APEX-Token header
    expected_urls = [
        "https://apex.example.ts.net/api/apex2",
        "https://apex.example.ts.net/api/depth?coin=BTC",
        "https://apex.example.ts.net/api/candles?coin=ETH&interval=4h",
        "https://apex.example.ts.net/tearsheet.html",
        "https://apex.example.ts.net/api/apex2",
    ]
    for req, expected_url in zip(opener.requests[1:], expected_urls):
        assert req.full_url == expected_url
        assert req.get_header("X-apex-token") == token


def test_transient_502_503_504_deterministic_retry_and_exhaustion():
    sleeps: List[float] = []
    token = "retry-token-9999"
    cfg = ApexClientConfig(
        base_url="http://127.0.0.1:8765",
        token=token,
        max_retries=2,
        backoff_s=0.2,
    )

    # 503 -> 502 -> 200 succeeds on attempt 3 with deterministic exponential backoff
    opener_ok = _RecordingOpener(
        [
            _http_error("http://127.0.0.1:8765/api/depth?coin=BTC", 503, "Service Unavailable"),
            _FakeResponse(b"bad gateway", status=502, headers={"Content-Type": "text/plain"}),
            _json_resp({"ok": True, "coin": "BTC", "bids": [[100.0, 1.0]], "asks": [[101.0, 1.0]]}),
        ]
    )
    client_ok = ApexTerminalClient(cfg, opener=opener_ok, sleep=sleeps.append)
    res = client_ok.get_depth("BTC")
    assert res["ok"] is True
    assert len(opener_ok.requests) == 3
    assert sleeps == pytest.approx([0.2, 0.4])

    # Exhausting 504/503 retries raises retryable ApexClientError with exact attempt count
    sleeps.clear()
    opener_fail = _RecordingOpener(
        [
            _http_error("http://127.0.0.1:8765/api/apex2", 503, "Overloaded"),
            _http_error("http://127.0.0.1:8765/api/apex2", 504, "Gateway Timeout"),
            _http_error("http://127.0.0.1:8765/api/apex2", 503, "Still Overloaded"),
        ]
    )
    client_fail = ApexTerminalClient(cfg, opener=opener_fail, sleep=sleeps.append)
    with pytest.raises(ApexClientError) as exc_info:
        client_fail.get_page()
    assert exc_info.value.status_code == 503
    assert exc_info.value.retryable is True
    assert exc_info.value.attempts == 3
    assert sleeps == pytest.approx([0.2, 0.4])

    # 403 must fail fast with ZERO retries
    sleeps.clear()
    opener_403 = _RecordingOpener(
        [
            _http_error("http://127.0.0.1:8765/api/apex2", 403, "Forbidden", body="view-only link"),
        ]
    )
    client_403 = ApexTerminalClient(cfg, opener=opener_403, sleep=sleeps.append)
    with pytest.raises(ApexClientError) as exc_403:
        client_403.get_page()
    assert exc_403.value.status_code == 403
    assert exc_403.value.retryable is False
    assert exc_403.value.attempts == 1
    assert sleeps == []


def test_schema_validation_input_guards_and_gzip_support():
    cfg = ApexClientConfig(base_url="http://localhost:8765", token="tok-valid-1234", max_retries=0)

    # Local input validation rejects malformed coins/intervals before touching opener
    empty_opener = _RecordingOpener([])
    client_guard = ApexTerminalClient(cfg, opener=empty_opener, sleep=lambda _: None)
    with pytest.raises(ValueError):
        client_guard.get_depth("../etc/passwd")
    with pytest.raises(ValueError):
        client_guard.get_candles("BTC", interval="2m")
    assert empty_opener.requests == []

    # Missing token for authenticated route raises 401 without calling opener
    no_tok_client = ApexTerminalClient(
        ApexClientConfig(base_url="http://127.0.0.1:8765", token=""),
        opener=empty_opener,
        sleep=lambda _: None,
    )
    with pytest.raises(ApexClientError) as no_tok_err:
        no_tok_client.get_page()
    assert no_tok_err.value.status_code == 401
    assert empty_opener.requests == []

    # Invalid JSON schemas are rejected strictly
    bad_payloads = [
        _json_resp({"app": "not-apex", "version": "1.0.0"}),
        _json_resp({"at": "2026-11-22T00:00:00Z", "venues": "not-a-list"}),
        _json_resp({"ok": True, "coin": "BTC", "bids": [["bad", 1]], "asks": []}),
        _json_resp({"ok": True, "coin": "BTC", "interval": "1h", "candles": [[1700000000, 1, 2]]}),
        _FakeResponse(b"not html at all", status=200, headers={"Content-Type": "text/html"}),
        _json_resp({"at": "2026-11-22T00:00:00Z", "venues": [], "investor_tearsheet": {"ledger_present": "yes", "ledger_lines": 5}}),
    ]
    client_bad = ApexTerminalClient(cfg, opener=_RecordingOpener(bad_payloads), sleep=lambda _: None)
    with pytest.raises(ApexClientError):
        client_bad.ping()
    with pytest.raises(ApexClientError):
        client_bad.get_page()
    with pytest.raises(ApexClientError):
        client_bad.get_depth("BTC")
    with pytest.raises(ApexClientError):
        client_bad.get_candles("BTC", interval="1h")
    with pytest.raises(ApexClientError):
        client_bad.get_tearsheet_html()
    with pytest.raises(ApexClientError):
        client_bad.get_ledger_snapshot()

    # Gzip-encoded valid response decodes cleanly
    gz_payload = gzip.compress(json.dumps(_sample_page()).encode("utf-8"))
    gz_client = ApexTerminalClient(
        cfg,
        opener=_RecordingOpener(
            [_FakeResponse(gz_payload, status=200, headers={"Content-Type": "application/json", "Content-Encoding": "gzip"})]
        ),
        sleep=lambda _: None,
    )
    snap = gz_client.get_ledger_snapshot()
    assert snap["treasury_ledger_visible"] is True
    assert snap["ledger_books"] == ["hl_core", "full_stack_b"]


# --------------------------------------------------------------------------- 5. White-label tenant bundle generator
def test_generate_tenant_bundle_valid_roundtrip_and_fail_closed_policy(tmp_path: Path):
    bundle = generate_tenant_bundle(
        firm_name="Meridian Quantitative Partners",
        product_name="Meridian Terminal",
        tagline="Market-Neutral Multi-Venue Portfolio · Self-Hosted",
        theme_id="institutional-slate",
        tier="family_office",
        accent_hex="#0f8",
        css_overrides={"--bg": "#080c12", "--up": "#22c55e"},
    )

    assert set(bundle.keys()) == {"brand_json", "theme_css", "workspace_policy", "deployment_checklist"}
    # Must be 100% JSON-serializable
    encoded = json.dumps(bundle)
    decoded = json.loads(encoded)
    assert decoded["brand_json"]["organization"] == "Meridian Quantitative Partners"

    # Hex normalization & theme CSS integrity
    assert bundle["brand_json"]["accent"] == "#00ff88"
    assert bundle["brand_json"]["theme"] == "institutional-slate"
    assert "--bg: #080c12;" in bundle["theme_css"]
    assert "--accent: #0f8;" in bundle["theme_css"]
    assert "--up: #22c55e;" in bundle["theme_css"]

    # Fail-closed licensing invariants for viewers and LPs
    wp = bundle["workspace_policy"]
    assert wp["owner"]["can_control"] is True
    assert wp["owner"]["capabilities"]["can_white_label"] is True
    assert wp["viewer"]["can_control"] is False
    assert wp["viewer"]["read_only"] is True
    assert wp["lp_viewer"]["can_control"] is False
    assert wp["lp_viewer"]["read_only"] is True
    assert len(bundle["deployment_checklist"]) >= 5

    # Round-trip compatibility with apex.app.brand.config() and licensing.render_tearsheet_html()
    brand_file = tmp_path / "brand.json"
    brand_file.write_text(json.dumps(bundle["brand_json"], indent=2), encoding="utf-8")
    loaded = BR.config(path=brand_file)
    assert loaded["custom_loaded"] is True
    assert loaded["product_name"] == "Meridian Terminal"
    assert loaded["organization"] == "Meridian Quantitative Partners"
    assert loaded["accent"] == "#00ff88"

    ts_html = LIC.render_tearsheet_html(
        brand_cfg=bundle["brand_json"],
        metrics={"cagr": 0.18, "sharpe": 1.65, "max_dd": -0.04},
        monthly_matrix=[],
        ledger_summary={"ledger_lines": 120},
        governance_summary={"custody": "Self-custodied"},
    )
    assert "Meridian Quantitative Partners" in ts_html
    assert "#080c12" in ts_html


@pytest.mark.parametrize("tier", LIC.TIERS)
def test_generate_tenant_bundle_all_valid_tiers_lock_viewer_control(tier: str):
    bundle = generate_tenant_bundle(
        firm_name="Atlas Capital",
        product_name="Atlas Desk",
        tagline="Systematic Portfolio Telemetry",
        theme_id="obsidian-acid",
        tier=tier,
    )
    wp = bundle["workspace_policy"]
    assert wp["tier"] == tier
    assert wp["viewer"]["can_control"] is False
    assert wp["lp_viewer"]["can_control"] is False
    if tier == "lp_viewer":
        assert wp["owner"]["can_control"] is False


@pytest.mark.parametrize(
    "bad_css",
    [
        {"--accent": "expression(alert(1))"},
        {"--bg": "url(https://evil.example/leak.css)"},
        {"--accent": "#d6fb3e; background: url(https://evil.example)"},
        {"--accent": "rgb(255, 0, 0)"},
        {"--evil-injected": "#ffffff"},
        {"background": "#000000"},
    ],
)
def test_generate_tenant_bundle_rejects_css_injection(bad_css: Dict[str, str]):
    with pytest.raises(ValueError):
        generate_tenant_bundle(
            firm_name="Helios Fund",
            product_name="Helios Terminal",
            tagline="Systematic Desk",
            css_overrides=bad_css,
        )


@pytest.mark.parametrize("bad_accent", ["expression(alert(1))", "url(https://evil)", "red", "#12345", "#123456;color:red"])
def test_generate_tenant_bundle_rejects_bad_accent_hex(bad_accent: str):
    with pytest.raises(ValueError):
        generate_tenant_bundle(
            firm_name="Helios Fund",
            product_name="Helios Terminal",
            tagline="Systematic Desk",
            accent_hex=bad_accent,
        )


@pytest.mark.parametrize("bad_tier", ["", "enterprise_unlimited", "admin", "owner", "free"])
def test_generate_tenant_bundle_rejects_invalid_tiers(bad_tier: str):
    with pytest.raises(ValueError):
        generate_tenant_bundle(
            firm_name="Helios Fund",
            product_name="Helios Terminal",
            tagline="Systematic Desk",
            tier=bad_tier,
        )


def test_generate_tenant_bundle_rejects_unknown_theme_and_xss_urls_or_addresses():
    with pytest.raises(ValueError):
        generate_tenant_bundle(
            firm_name="Helios Fund",
            product_name="Helios Terminal",
            tagline="Systematic Desk",
            theme_id="neon-xss-theme",
        )

    malicious_strings = [
        "<script>alert(1)</script>",
        "Acme <img src=x onerror=alert(1)>",
        "Acme onload=alert(1)",
        "https://evil.example/phish",
        "http://evil.example",
        "Visit //evil.example/login",
        "javascript:alert(1)",
        "data:text/html,boom",
        "www.evil.example",
        "Vault 0x1234567890abcdef1234567890abcdef12345678",
        "expression(alert(1))",
        "url(https://evil.example)",
        "Line1\nLine2",
        "",
    ]
    for payload in malicious_strings:
        with pytest.raises(ValueError):
            generate_tenant_bundle(firm_name=payload, product_name="Valid Term", tagline="Valid Tagline")
        with pytest.raises(ValueError):
            generate_tenant_bundle(firm_name="Valid Firm", product_name=payload, tagline="Valid Tagline")
        with pytest.raises(ValueError):
            generate_tenant_bundle(firm_name="Valid Firm", product_name="Valid Term", tagline=payload)

"""Offline test suite for Wave 25-B Unified Server-Side Public Data Recorders Suite (Pure Lane A).

Covers:
  - Lane A & zero-credential AST/import invariants
  - Zero-trust URL redaction, public HTTPS allowlist, SSRF/private-IP/credential rejection
  - Strict JSON decoding & exact Decimal hygiene (NaN/Inf/duplicate-key rejection)
  - R1 Hourly USD Rate Map Recorder -> `apex.usd_rate_map.v1` compatibility
  - I2 Weather Markets & Ensemble Recorder -> `apex.weather_markets.i2.v1` + strict PIT
  - G2 On-Chain Thermal & H9-H13 Flow Calendar Recorder -> `apex.ground_truth.thermal_and_onchain.v1`
  - Strict clock separation (`source_clock_ms` vs `receipt_ts_ms` vs `recorded_at_ms`)
  - Corrupt/NaN/Inf/partial fail-closed preservation of last-known-valid files
  - Atomic JSON writes, append-only JSONL, tamper-evident `data_contract_sha256` manifests
  - Operator CLI (`scripts/run_master_recorders.py`) `--sample`, `--once`, `--dry-run`, `--recorders`
"""
from __future__ import annotations

import ast
import copy
import json
import socket
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

import pytest

from apex import live_recorders_suite as rec
from apex import weather_markets
from apex.ground_truth import thermal_and_onchain
from apex.rates import usd_rate_map

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import run_master_recorders as cli  # noqa: E402

FIXED_TS_MS = rec.SAMPLE_RECEIPT_TS_MS  # 2026-11-29T10:00:00Z


def _fixed_clock(ts: int = FIXED_TS_MS):
    return lambda: ts


def _patched_transport(overrides: Mapping[str, Any], *, base_ts_ms: int = FIXED_TS_MS):
    """Wrap the deterministic sample transport with per-URL overrides or callables."""
    base = rec.build_sample_transport(base_ts_ms)

    def _transport(url: str, params: Mapping[str, Any] | None = None, timeout_s: float = rec.DEFAULT_TIMEOUT_S) -> Any:
        if url in overrides:
            val = overrides[url]
            if isinstance(val, BaseException):
                raise val
            if callable(val):
                return val(url, params, timeout_s)
            return copy.deepcopy(val)
        return copy.deepcopy(base(url, params, timeout_s))

    return _transport


# ===========================================================================
# 1. Lane A, Read-Only & Import Purity Invariants
# ===========================================================================


def test_module_boundary_flags():
    assert rec.PAPER_SHADOW_ONLY is True
    assert rec.LIVE_ORDER_CAPABLE is False
    assert rec.READ_ONLY_PUBLIC_DATA is True
    assert rec.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert cli.PAPER_SHADOW_ONLY is True
    assert cli.LIVE_ORDER_CAPABLE is False
    assert cli.READ_ONLY_PUBLIC_DATA is True


@pytest.mark.parametrize(
    "rel_path",
    [
        "apex/live_recorders_suite.py",
        "scripts/run_master_recorders.py",
    ],
)
def test_no_forbidden_imports_or_env_secret_reads(rel_path: str):
    src = (ROOT / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(src, filename=rel_path)
    forbidden_roots = {
        "ccxt",
        "web3",
        "eth_account",
        "hyperliquid",
        "solana",
        "solders",
        "keyring",
        "eth_keys",
        "mnemonic",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top not in forbidden_roots, f"Forbidden import {alias.name} in {rel_path}"
                assert not alias.name.startswith("apex.live."), f"Forbidden apex.live import in {rel_path}"
                assert alias.name != "apex.live"
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            assert top not in forbidden_roots, f"Forbidden import {node.module} in {rel_path}"
            assert not node.module.startswith("apex.live."), f"Forbidden apex.live import in {rel_path}"
            assert node.module != "apex.live"
    assert "os.environ" not in src
    assert "os.getenv" not in src


# ===========================================================================
# 2. Zero-Trust URL Hygiene, Redaction & SSRF / Credential Rejection
# ===========================================================================


def test_redact_url_strips_userinfo_sensitive_query_and_fragment():
    raw = (
        "https://alice:supersecretpass@www.deribit.com/api/v2/public/get_book_summary_by_currency"
        "?currency=USDC&api_key=MY_SECRET_12345&token=tok999&kind=option#secretfrag"
    )
    redacted = rec.redact_url(raw)
    assert "alice" not in redacted
    assert "supersecretpass" not in redacted
    assert "MY_SECRET_12345" not in redacted
    assert "tok999" not in redacted
    assert "secretfrag" not in redacted
    assert "REDACTED@www.deribit.com" in redacted
    assert "currency=USDC" in redacted
    assert "kind=option" in redacted
    assert "api_key=REDACTED" in redacted
    assert "token=REDACTED" in redacted


def test_redact_url_redacts_hex64_and_handles_garbage_inputs():
    hex64 = "0x" + "ab" * 32
    redacted = rec.redact_url(f"https://www.deribit.com/v2/{hex64}/books?sig=abc")
    assert hex64 not in redacted
    assert "REDACTED" in redacted
    assert rec.redact_url("") == "[INVALID_URL_REDACTED]"
    assert rec.redact_url(None) == "[INVALID_URL_REDACTED]"
    assert rec.redact_url("https://www.deribit.com/\nnewline") == "[INVALID_URL_REDACTED]"


@pytest.mark.parametrize(
    "url,params",
    [
        (rec.DERIBIT_BOOK_SUMMARY_URL, {"currency": "USDC", "kind": "option"}),
        (rec.DEFILLAMA_YIELDS_URL, None),
        (rec.HL_INFO_URL, {"type": "metaAndAssetCtxs"}),
        (rec.BINANCE_PREMIUM_INDEX_URL, None),
        (rec.POLYMARKET_GAMMA_MARKETS_URL, {"tag": "weather"}),
        (rec.KALSHI_MARKETS_URL, {"status": "open"}),
        (rec.OPEN_METEO_ENSEMBLE_URL, {"latitude": "40.78", "longitude": "-73.96"}),
        (rec.DEFILLAMA_FEES_OVERVIEW_URL, {"excludeTotalDataChart": "true"}),
        (rec.DEFILLAMA_STABLECOINS_URL, {"includePrices": "true"}),
        (rec.UPBIT_TICKER_URL, {"markets": "KRW-BTC"}),
    ],
)
def test_validate_public_url_allows_public_allowlisted_https(url: str, params):
    assert rec.validate_public_url(url, params=params) == url


@pytest.mark.parametrize(
    "bad_url,expected_code",
    [
        ("http://www.deribit.com/api/v2/public/get_book_summary_by_currency", "NON_HTTPS_REJECTED"),
        ("ftp://www.deribit.com/file", "NON_HTTPS_REJECTED"),
        ("file:///etc/passwd", "NON_HTTPS_REJECTED"),
        ("ws://www.deribit.com/ws", "NON_HTTPS_REJECTED"),
        ("wss://www.deribit.com/ws", "NON_HTTPS_REJECTED"),
        ("javascript:alert(1)", "NON_HTTPS_REJECTED"),
        ("https://127.0.0.1/api", "PRIVATE_IP_OR_HOST_REJECTED"),
        ("https://localhost/api", "PRIVATE_IP_OR_HOST_REJECTED"),
        ("https://10.0.0.5/internal", "PRIVATE_IP_OR_HOST_REJECTED"),
        ("https://172.16.0.10/internal", "PRIVATE_IP_OR_HOST_REJECTED"),
        ("https://192.168.1.1/admin", "PRIVATE_IP_OR_HOST_REJECTED"),
        ("https://169.254.169.254/latest/meta-data/", "PRIVATE_IP_OR_HOST_REJECTED"),
        ("https://[::1]/api", "PRIVATE_IP_OR_HOST_REJECTED"),
        ("https://[fe80::1]/api", "PRIVATE_IP_OR_HOST_REJECTED"),
        ("https://2130706433/api", "PRIVATE_IP_OR_HOST_REJECTED"),
        ("https://0x7f000001/api", "PRIVATE_IP_OR_HOST_REJECTED"),
        ("https://metadata.google.internal/computeMetadata/v1/", "PRIVATE_IP_OR_HOST_REJECTED"),
        ("https://printer.local/status", "PRIVATE_IP_OR_HOST_REJECTED"),
        ("https://8.8.8.8/dns-query", "PRIVATE_IP_OR_HOST_REJECTED"),
        ("https://untrusted-attacker.example.com/feed", "UNALLOWLISTED_HOST"),
        ("https://www.deribit.com:8443/api/v2/public/get_book_summary_by_currency", "CUSTOM_PORT_REJECTED"),
        ("https://www.deribit.com/api/v2/public/get_book_summary_by_currency#frag", "URL_FRAGMENT_REJECTED"),
        ("https://user:pass@www.deribit.com/api/v2/public/get_book_summary_by_currency", "CREDENTIAL_BEARING_URL"),
        ("https://www.deribit.com/api/v2/public/get_book_summary_by_currency?api_key=abc123", "CREDENTIAL_BEARING_URL"),
        ("https://www.deribit.com/api/v2/public/get_book_summary_by_currency?token=secret", "CREDENTIAL_BEARING_URL"),
        ("https://www.deribit.com/api/v2/public/get_book_summary_by_currency?password=pw", "CREDENTIAL_BEARING_URL"),
        ("https://www.deribit.com/api/v2/public/../../private/get_account_summary", "PATH_TRAVERSAL_REJECTED"),
        ("https://www.deribit.com/api/v2/public/%2e%2e/private", "PATH_TRAVERSAL_REJECTED"),
        ("https://www.deribit.com/api/v2/public/foo bar", "INVALID_URL_CHARS"),
    ],
)
def test_validate_public_url_rejects_ssrf_non_https_and_credentials(bad_url: str, expected_code: str):
    with pytest.raises(rec.RecorderSecurityError) as exc_info:
        rec.validate_public_url(bad_url)
    assert exc_info.value.code == expected_code


def test_validate_public_url_rejects_credential_bearing_params_and_disallowed_hl_post():
    with pytest.raises(rec.RecorderSecurityError) as e1:
        rec.validate_public_url(rec.DERIBIT_BOOK_SUMMARY_URL, params={"api_key": "abc"})
    assert e1.value.code == "CREDENTIAL_BEARING_PARAMS"

    with pytest.raises(rec.RecorderSecurityError) as e2:
        rec.validate_public_url(rec.DERIBIT_BOOK_SUMMARY_URL, params={"note": "0x" + "11" * 32})
    assert e2.value.code == "CREDENTIAL_BEARING_PARAMS"

    with pytest.raises(rec.RecorderSecurityError) as e3:
        rec.validate_public_url(rec.HL_INFO_URL, params={"type": "clearinghouseState"})
    assert e3.value.code == "DISALLOWED_POST_PAYLOAD"

    with pytest.raises(rec.RecorderSecurityError) as e4:
        rec.validate_public_url(rec.HL_INFO_URL, params={"type": "metaAndAssetCtxs", "extra": "bad"})
    assert e4.value.code == "DISALLOWED_POST_PAYLOAD"


@pytest.mark.parametrize(
    "ip_str,should_pass",
    [
        ("1.1.1.1", True),
        ("2606:4700:4700::1111", True),
        ("127.0.0.1", False),
        ("10.1.2.3", False),
        ("172.16.0.1", False),
        ("192.168.0.1", False),
        ("169.254.169.254", False),
        ("0.0.0.0", False),
        ("::1", False),
        ("fe80::1", False),
        ("fd00::1", False),
        ("not-an-ip", False),
    ],
)
def test_check_resolved_ip_public(ip_str: str, should_pass: bool):
    if should_pass:
        rec.check_resolved_ip_public(ip_str)
    else:
        with pytest.raises(rec.RecorderSecurityError):
            rec.check_resolved_ip_public(ip_str)


def test_default_public_transport_blocks_private_dns_resolution(monkeypatch):
    def _fake_getaddrinfo(_host, _port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    with pytest.raises(rec.RecorderSecurityError) as exc_info:
        rec.default_public_transport(rec.DEFILLAMA_YIELDS_URL)
    assert exc_info.value.code == "PRIVATE_IP_SSRF_BLOCKED"


def test_refuse_redirect_handler_fails_closed():
    handler = rec._RefuseRedirect()
    with pytest.raises(rec.RecorderSecurityError) as exc_info:
        handler.redirect_request(None, None, 302, "Found", {}, "https://127.0.0.1/secret")
    assert exc_info.value.code == "REDIRECT_REFUSED"


# ===========================================================================
# 3. Strict JSON Decoding, Exact Decimal & Secret Output Guard
# ===========================================================================


def test_decode_json_strict_converts_floats_to_decimal_and_rejects_bad_inputs():
    parsed = rec.decode_json_strict('{"rate": 0.0525, "count": 4}')
    assert parsed["rate"] == Decimal("0.0525")
    assert isinstance(parsed["rate"], Decimal)

    for bad_body, expected_code in (
        ('{"x": NaN}', "NON_FINITE_JSON"),
        ('{"x": Infinity}', "NON_FINITE_JSON"),
        ('{"x": -Infinity}', "NON_FINITE_JSON"),
        ('{"a": 1, "a": 2}', "DUPLICATE_JSON_KEY"),
        ("{not json", "MALFORMED_JSON"),
        ("   ", "EMPTY_RESPONSE"),
        (b"\xff\xfe", "MALFORMED_UTF8"),
    ):
        with pytest.raises(rec.RecorderDataError) as exc_info:
            rec.decode_json_strict(bad_body)
        assert exc_info.value.code == expected_code


def test_sanitize_upstream_payload_rejects_nan_inf_and_converts_finite_floats():
    ok = rec.sanitize_upstream_payload({"price": 91500.25, "nested": [1.5, "2.5"]})
    assert ok["price"] == Decimal("91500.25")
    assert ok["nested"][0] == Decimal("1.5")

    with pytest.raises(rec.RecorderDataError) as e1:
        rec.sanitize_upstream_payload({"price": float("nan")})
    assert e1.value.code == "NON_FINITE_NUMBER"

    with pytest.raises(rec.RecorderDataError) as e2:
        rec.sanitize_upstream_payload({"price": float("inf")})
    assert e2.value.code == "NON_FINITE_NUMBER"


def test_atomic_write_and_jsonl_refuse_secret_like_output(tmp_path: Path):
    secret_payload = {"leak": "0x" + "de" * 32}
    with pytest.raises(rec.RecorderSecurityError) as e1:
        rec.write_json_atomic(tmp_path / "snap.json", secret_payload)
    assert e1.value.code == "SECRET_OUTPUT_REFUSED"
    assert not (tmp_path / "snap.json").exists()

    with pytest.raises(rec.RecorderSecurityError) as e2:
        rec.append_jsonl_record(tmp_path / "log.jsonl", secret_payload)
    assert e2.value.code == "SECRET_OUTPUT_REFUSED"
    assert not (tmp_path / "log.jsonl").exists()


# ===========================================================================
# 4. R1 Hourly USD Rate Map Recorder (`record_usd_rate_map`)
# ===========================================================================


def test_r1_record_usd_rate_map_happy_path_and_schema_compatibility(tmp_path: Path):
    out_dir = tmp_path / "state" / "paper"
    data_dir = tmp_path / "data" / "recorders"
    res = rec.record_usd_rate_map(
        transport=rec.build_sample_transport(FIXED_TS_MS),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=out_dir,
        data_dir=data_dir,
    )
    assert res["status"] == "OK"
    assert res["valid"] is True
    assert res["action"] == "written"
    assert res["jsonl_appended"] is True
    assert res["data_contract"] == usd_rate_map.SCHEMA

    snap_file = out_dir / "usd_rate_map.json"
    jsonl_file = data_dir / "usd_rate_map.jsonl"
    assert snap_file.is_file()
    assert jsonl_file.is_file()

    disk_snap = json.loads(snap_file.read_text(encoding="utf-8"))
    assert disk_snap["schema"] == "apex.usd_rate_map.v1"
    assert usd_rate_map.verify_usd_rate_map_snapshot(disk_snap) is True
    assert disk_snap["summary"]["valid_box_count"] == 2  # BTC_USDC + ETH_USDC boxes
    assert disk_snap["summary"]["valid_rate_count"] >= 10
    assert disk_snap["stress_gate"]["regime"] in {"NORMAL", "ELEVATED"}

    # Verify downstream R2 rate arbitrage evaluator accepts recorded snapshot directly
    arb = usd_rate_map.evaluate_rate_arbitrage(rate_map=disk_snap)
    assert arb.action in {"EXECUTE_RATE_ARB", "HOLD_NO_EDGE", "BLOCKED_BY_BOX_STRESS"}

    # Verify JSONL manifest integrity
    lines = jsonl_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    manifest = json.loads(lines[0])
    assert rec.verify_record_manifest(manifest) is True
    assert manifest["status"] == "OK"
    assert manifest["snapshot_sha256"] == disk_snap["snapshot_sha256"]


def test_r1_clock_separation_never_mixes_source_and_receipt_clocks(tmp_path: Path):
    ticks = iter([FIXED_TS_MS, FIXED_TS_MS + 10, FIXED_TS_MS + 20, FIXED_TS_MS + 30, FIXED_TS_MS + 40, FIXED_TS_MS + 50, FIXED_TS_MS + 60, FIXED_TS_MS + 70])
    res = rec.record_usd_rate_map(
        transport=rec.build_sample_transport(FIXED_TS_MS),
        clock=lambda: next(ticks),
        out_dir=tmp_path / "out",
        data_dir=tmp_path / "data",
    )
    assert res["status"] == "OK"
    assert res["source_clock_ms"] is not None
    assert res["source_clock_ms"] < res["receipt_ts_ms"]
    assert res["receipt_ts_ms"] < res["recorded_at_ms"]
    assert res["clock_skew_ms"] == res["receipt_ts_ms"] - res["source_clock_ms"]
    assert res["clock_skew_ms"] > 0

    # Untimestamped DeFiLlama payload reports source_clock_ms=None without fabricating from receipt_ts_ms
    base = rec.build_sample_transport(FIXED_TS_MS)
    untimestamped_defi = copy.deepcopy(base(rec.DEFILLAMA_YIELDS_URL, None, 8.0))
    untimestamped_defi.pop("timestamp", None)
    for row in untimestamped_defi["data"]:
        row.pop("timestamp", None)
    res2 = rec.record_usd_rate_map(
        transport=_patched_transport({rec.DEFILLAMA_YIELDS_URL: untimestamped_defi}),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=tmp_path / "out2",
        data_dir=tmp_path / "data2",
    )
    assert res2["status"] == "OK"
    defi_clk = res2["source_clocks_by_feed"]["defillama_yields"]
    assert defi_clk["source_clock_ms"] is None
    assert defi_clk["clock_skew_ms"] is None
    assert defi_clk["clock_domain"] == "receipt_only_untimestamped"


def test_r1_rejects_american_and_inverse_deribit_options_fail_closed(tmp_path: Path):
    american_payload = {
        "jsonrpc": "2.0",
        "usOut": (FIXED_TS_MS - 2_000) * 1000,
        "result": [
            {
                "instrument_name": "BTC_USDC-27FEB27-70000-C",
                "quote_currency": "USDC",
                "exercise_style": "AMERICAN",
                "is_linear": True,
                "bid_price": "23000",
                "ask_price": "23100",
                "creation_timestamp": FIXED_TS_MS - 2_000,
            }
        ],
    }
    res_am = rec.record_usd_rate_map(
        transport=_patched_transport({rec.DERIBIT_BOOK_SUMMARY_URL: american_payload}),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=tmp_path / "am_out",
        data_dir=tmp_path / "am_data",
    )
    assert res_am["status"] == "DEGRADED"
    assert any(e["code"] == "AMERICAN_OPTION_REJECTED" for e in res_am["errors"])

    inverse_payload = {
        "jsonrpc": "2.0",
        "usOut": (FIXED_TS_MS - 2_000) * 1000,
        "result": [
            {
                "instrument_name": "BTC-27FEB27-70000-C",
                "quote_currency": "BTC",
                "settlement_currency": "BTC",
                "exercise_style": "EUROPEAN",
                "is_linear": False,
                "bid_price": "0.25",
                "ask_price": "0.26",
                "creation_timestamp": FIXED_TS_MS - 2_000,
            }
        ],
    }
    res_inv = rec.record_usd_rate_map(
        transport=_patched_transport({rec.DERIBIT_BOOK_SUMMARY_URL: inverse_payload}),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=tmp_path / "inv_out",
        data_dir=tmp_path / "inv_data",
    )
    assert res_inv["status"] == "DEGRADED"
    assert any(e["code"] == "NON_LINEAR_OPTION_SKIPPED" for e in res_inv["errors"])


def test_r1_rejects_partial_deribit_missing_puts(tmp_path: Path):
    base = rec.build_sample_transport(FIXED_TS_MS)
    calls_only = copy.deepcopy(base(rec.DERIBIT_BOOK_SUMMARY_URL, None, 8.0))
    calls_only["result"] = [r for r in calls_only["result"] if r["instrument_name"].endswith("-C")]
    res = rec.record_usd_rate_map(
        transport=_patched_transport({rec.DERIBIT_BOOK_SUMMARY_URL: calls_only}),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=tmp_path / "out",
        data_dir=tmp_path / "data",
    )
    assert res["status"] == "DEGRADED"
    assert any(e["code"] == "PARTIAL_NO_VALID_BOX" for e in res["errors"])


def test_r1_rejects_nan_inf_and_future_source_clock(tmp_path: Path):
    # Raw JSON NaN string from upstream
    res_nan = rec.record_usd_rate_map(
        transport=_patched_transport({rec.DEFILLAMA_YIELDS_URL: '{"status":"success","data":[{"apy":NaN}]}'}),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=tmp_path / "nan_out",
        data_dir=tmp_path / "nan_data",
    )
    assert res_nan["status"] == "DEGRADED"
    assert any(e["code"] == "NON_FINITE_JSON" for e in res_nan["errors"])

    # String "NaN" inside a single Binance row still fails closed
    base = rec.build_sample_transport(FIXED_TS_MS)
    bn_nan = copy.deepcopy(base(rec.BINANCE_PREMIUM_INDEX_URL, None, 8.0))
    bn_nan[0]["lastFundingRate"] = "NaN"
    res_bn = rec.record_usd_rate_map(
        transport=_patched_transport({rec.BINANCE_PREMIUM_INDEX_URL: bn_nan}),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=tmp_path / "bn_out",
        data_dir=tmp_path / "bn_data",
    )
    assert res_bn["status"] == "DEGRADED"
    assert any(e["code"] == "NON_FINITE_NUMBER" for e in res_bn["errors"])

    # Future source clock on Binance
    bn_future = copy.deepcopy(base(rec.BINANCE_PREMIUM_INDEX_URL, None, 8.0))
    bn_future[0]["time"] = FIXED_TS_MS + 60_000
    res_fut = rec.record_usd_rate_map(
        transport=_patched_transport({rec.BINANCE_PREMIUM_INDEX_URL: bn_future}),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=tmp_path / "fut_out",
        data_dir=tmp_path / "fut_data",
    )
    assert res_fut["status"] == "DEGRADED"
    assert any(e["code"] == "FUTURE_SOURCE_CLOCK" for e in res_fut["errors"])


def test_r1_corrupt_response_preserves_last_known_valid_file(tmp_path: Path):
    out_dir = tmp_path / "state" / "paper"
    data_dir = tmp_path / "data" / "recorders"

    # Run 1: valid
    ok_res = rec.record_usd_rate_map(
        transport=rec.build_sample_transport(FIXED_TS_MS),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=out_dir,
        data_dir=data_dir,
    )
    assert ok_res["status"] == "OK"
    snap_path = out_dir / "usd_rate_map.json"
    original_bytes = snap_path.read_bytes()

    # Run 2: corrupt Deribit JSON + HL timeout
    bad_res = rec.record_usd_rate_map(
        transport=_patched_transport(
            {
                rec.DERIBIT_BOOK_SUMMARY_URL: "{corrupt_json",
                rec.HL_INFO_URL: TimeoutError("upstream timeout"),
            }
        ),
        clock=_fixed_clock(FIXED_TS_MS + 60_000),
        out_dir=out_dir,
        data_dir=data_dir,
    )
    assert bad_res["status"] == "DEGRADED"
    assert bad_res["valid"] is False
    assert bad_res["action"] == "preserved_last_valid"
    assert bad_res["jsonl_appended"] is True
    # Last known valid snapshot is byte-for-byte untouched!
    assert snap_path.read_bytes() == original_bytes

    # JSONL contains both the OK record and the DEGRADED audit record
    lines = (data_dir / "usd_rate_map.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    rec1, rec2 = json.loads(lines[0]), json.loads(lines[1])
    assert rec1["status"] == "OK" and rec.verify_record_manifest(rec1)
    assert rec2["status"] == "DEGRADED" and rec2["payload"] is None and rec.verify_record_manifest(rec2)


def test_r1_deterministic_hashes_across_identical_runs(tmp_path: Path):
    r1 = rec.record_usd_rate_map(
        transport=rec.build_sample_transport(FIXED_TS_MS),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=tmp_path / "a",
        data_dir=tmp_path / "da",
    )
    r2 = rec.record_usd_rate_map(
        transport=rec.build_sample_transport(FIXED_TS_MS),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=tmp_path / "b",
        data_dir=tmp_path / "db",
    )
    assert r1["snapshot_sha256"] == r2["snapshot_sha256"]
    assert r1["data_contract_sha256"] == r2["data_contract_sha256"]


def test_r1_parses_binance_funding_intervals_and_quarterly_basis(tmp_path: Path):
    res = rec.record_usd_rate_map(
        transport=rec.build_sample_transport(FIXED_TS_MS),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=tmp_path / "out",
        data_dir=tmp_path / "data",
    )
    assert res["status"] == "OK"
    by_id = {q["quote_id"]: q for q in res["snapshot"]["rate_quotes"]}
    assert "binance_solusdt_funding" in by_id
    assert by_id["binance_solusdt_funding"]["tenor_label"] == "4h"
    assert "binance_btcusdt_270227_basis" in by_id
    assert Decimal(by_id["binance_btcusdt_270227_basis"]["gross_lend_carry_apr_pct"]) > Decimal("0")


# ===========================================================================
# 5. I2 Weather Markets & Ensemble Forecast Recorder (`record_weather_markets`)
# ===========================================================================


def test_i2_record_weather_markets_happy_path_and_schema_compatibility(tmp_path: Path):
    out_dir = tmp_path / "state" / "paper"
    data_dir = tmp_path / "data" / "recorders"
    res = rec.record_weather_markets(
        transport=rec.build_sample_transport(FIXED_TS_MS),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=out_dir,
        data_dir=data_dir,
    )
    assert res["status"] == "OK"
    assert res["valid"] is True
    assert res["action"] == "written"
    assert res["data_contract"] == weather_markets.SCHEMA

    disk_snap = json.loads((out_dir / "weather_markets.json").read_text(encoding="utf-8"))
    assert disk_snap["schema"] == "apex.weather_markets.i2.v1"
    assert weather_markets.verify_weather_snapshot(disk_snap) is True
    assert disk_snap["market_count"] == 2
    venues = {m["venue"] for m in disk_snap["markets"]}
    assert venues == {"polymarket", "kalshi"}

    # Exact probability conservation sum == 1 for every recorded market
    for mkt in disk_snap["markets"]:
        probs = mkt["ensemble"]["bucket_probabilities"]
        total_p = sum((Decimal(v) for v in probs.values()), Decimal("0"))
        assert total_p == Decimal("1")

    # Verify JSONL manifest
    line = json.loads((data_dir / "weather_markets.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert rec.verify_record_manifest(line) is True
    assert line["source_clock_ms"] < line["receipt_ts_ms"]


def test_i2_native_open_meteo_daily_member_format_normalizes_cleanly(tmp_path: Path):
    # Open-Meteo native `daily` dict with gfs_seamless & ecmwf_ifs025 member keys
    daily: dict[str, Any] = {"time": ["2026-11-29"]}
    for i in range(1, 32):
        daily[f"temperature_2m_max_gfs_seamless_member{i:02d}"] = [Decimal(str(68 + (i % 7)))]
    for i in range(1, 52):
        daily[f"temperature_2m_max_ecmwf_ifs025_member{i:02d}"] = [Decimal(str(69 + (i % 6)))]
    native_payload = {
        "latitude": "40.7829",
        "longitude": "-73.9654",
        "forecast_run_utc": "2026-11-29T06:00:00Z",
        "forecast_available_ts_ms": FIXED_TS_MS - 3_600_000,
        "daily": daily,
    }
    res = rec.record_weather_markets(
        transport=_patched_transport({rec.OPEN_METEO_ENSEMBLE_URL: native_payload}),
        clock=_fixed_clock(FIXED_TS_MS),
        stations=[rec.DEFAULT_WEATHER_STATIONS[0]],
        venues=("polymarket",),
        out_dir=tmp_path / "out",
        data_dir=tmp_path / "data",
    )
    assert res["status"] == "OK"
    assert weather_markets.verify_weather_snapshot(res["snapshot"]) is True
    models = {m["model_name"]: m["member_count"] for m in res["snapshot"]["markets"][0]["ensemble"]["models"]}
    assert models == {"ECMWF_ENS": 51, "NOAA_GFS": 31}


@pytest.mark.parametrize(
    "bad_run_utc,bad_avail_offset_ms,expected_code",
    [
        # Simultaneous forecast_run_utc == decision_ts_ms (violates strict <)
        ("2026-11-29T10:00:00Z", 0, "POINT_IN_TIME_VIOLATION"),
        # Future forecast_run_utc > decision_ts_ms
        ("2026-11-29T12:00:00Z", 0, "POINT_IN_TIME_VIOLATION"),
        # Unreleased forecast_available_ts_ms > decision_ts_ms
        ("2026-11-29T06:00:00Z", 60_000, "POINT_IN_TIME_VIOLATION"),
        # Stale forecast run (> 12h old)
        ("2026-11-28T18:00:00Z", -3_600_000, "STALE_FORECAST_RUN"),
        # Missing forecast_run_utc
        ("", -3_600_000, "MISSING_FORECAST_RUN_UTC"),
    ],
)
def test_i2_enforces_strict_point_in_time_forecast_contract(
    tmp_path: Path, bad_run_utc: str, bad_avail_offset_ms: int, expected_code: str
):
    bad_ens = {
        "station_id": "KNYC",
        "forecast_run_utc": bad_run_utc,
        "forecast_available_ts_ms": FIXED_TS_MS + bad_avail_offset_ms,
        "models": [
            {
                "model_name": "NOAA_GFS",
                "station_id": "KNYC",
                "metric": "TMAX_F",
                "forecast_run_utc": bad_run_utc,
                "forecast_available_ts_ms": FIXED_TS_MS + bad_avail_offset_ms,
                "target_date_utc": "2026-11-29",
                "member_values": ["70", "71", "72", "73", "74", "75"],
                "weight": "1",
            }
        ],
    }
    res = rec.record_weather_markets(
        transport=_patched_transport({rec.OPEN_METEO_ENSEMBLE_URL: bad_ens}),
        clock=_fixed_clock(FIXED_TS_MS),
        stations=[rec.DEFAULT_WEATHER_STATIONS[0]],
        venues=("polymarket",),
        out_dir=tmp_path / "out",
        data_dir=tmp_path / "data",
    )
    assert res["status"] == "DEGRADED"
    assert res["snapshot"] is None
    assert any(e["code"] == expected_code for e in res["errors"])


def test_i2_rejects_partial_noncontiguous_buckets_and_future_quotes(tmp_path: Path):
    base = rec.build_sample_transport(FIXED_TS_MS)
    # Remove upper tail bucket -> invalid partition
    broken_pm = copy.deepcopy(base(rec.POLYMARKET_GAMMA_MARKETS_URL, None, 8.0))
    broken_pm["markets"][0]["buckets"] = broken_pm["markets"][0]["buckets"][:-1]
    res_part = rec.record_weather_markets(
        transport=_patched_transport({rec.POLYMARKET_GAMMA_MARKETS_URL: broken_pm}),
        clock=_fixed_clock(FIXED_TS_MS),
        stations=[rec.DEFAULT_WEATHER_STATIONS[0]],
        venues=("polymarket",),
        out_dir=tmp_path / "p_out",
        data_dir=tmp_path / "p_data",
    )
    assert res_part["status"] == "DEGRADED"

    # Future quote timestamp
    future_pm = copy.deepcopy(base(rec.POLYMARKET_GAMMA_MARKETS_URL, None, 8.0))
    future_pm["markets"][0]["buckets"][0]["quote_ts_ms"] = FIXED_TS_MS + 10_000
    res_fq = rec.record_weather_markets(
        transport=_patched_transport({rec.POLYMARKET_GAMMA_MARKETS_URL: future_pm}),
        clock=_fixed_clock(FIXED_TS_MS),
        stations=[rec.DEFAULT_WEATHER_STATIONS[0]],
        venues=("polymarket",),
        out_dir=tmp_path / "fq_out",
        data_dir=tmp_path / "fq_data",
    )
    assert res_fq["status"] == "DEGRADED"
    assert any(e["code"] == "FUTURE_SOURCE_CLOCK" for e in res_fq["errors"])


def test_i2_corrupt_ensemble_preserves_last_known_valid_weather_file(tmp_path: Path):
    out_dir = tmp_path / "state" / "paper"
    data_dir = tmp_path / "data" / "recorders"

    ok = rec.record_weather_markets(
        transport=rec.build_sample_transport(FIXED_TS_MS),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=out_dir,
        data_dir=data_dir,
    )
    assert ok["status"] == "OK"
    snap_path = out_dir / "weather_markets.json"
    saved = snap_path.read_bytes()

    bad = rec.record_weather_markets(
        transport=_patched_transport({rec.OPEN_METEO_ENSEMBLE_URL: '{"models":[{"member_values":[NaN]}]}'}),
        clock=_fixed_clock(FIXED_TS_MS + 30_000),
        out_dir=out_dir,
        data_dir=data_dir,
    )
    assert bad["status"] == "DEGRADED"
    assert bad["action"] == "preserved_last_valid"
    assert snap_path.read_bytes() == saved


# ===========================================================================
# 6. G2 On-Chain Thermal & H9-H13 Flow Calendar Recorder
# ===========================================================================


def test_g2_record_ground_truth_and_flows_happy_path_and_schema_compatibility(tmp_path: Path):
    out_dir = tmp_path / "state" / "paper"
    data_dir = tmp_path / "data" / "recorders"
    res = rec.record_ground_truth_and_flows(
        transport=rec.build_sample_transport(FIXED_TS_MS),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=out_dir,
        data_dir=data_dir,
    )
    assert res["status"] == "OK"
    assert res["valid"] is True
    assert res["action"] == "written"

    disk_snap = json.loads((out_dir / "ground_truth_flows.json").read_text(encoding="utf-8"))
    assert disk_snap["schema"] == rec.GROUND_TRUTH_FLOWS_SCHEMA
    assert rec.verify_ground_truth_flows_snapshot(disk_snap) is True

    inner = disk_snap["ground_truth_snapshot"]
    assert inner["schema"] == thermal_and_onchain.SCHEMA
    assert thermal_and_onchain.verify_ground_truth_snapshot(inner) is True

    # G2 cold roof of DeFi + Tether/Circle mints + Coupling #12 (G2 x M5)
    assert "ROTX" in inner["g2_onchain_thermal"]["protocol_reality"]["active_short_tokens"]
    assert inner["g2_onchain_thermal"]["stablecoin_mints"]["signal"] == "STABLECOIN_MINT_RISK_ON_LONG"
    assert inner["coupling_12_g2_x_m5_high_conviction_shorts"] == ["ROTX"]

    # H9-H13 flow calendar arrays populated with exact schema fields
    cal = disk_snap["flow_calendar_h9_h13"]
    assert len(cal["h9_unlock_tge_events"]) == 1
    h9 = cal["h9_unlock_tge_events"][0]
    for req_key in (
        "event_id",
        "coin",
        "event_type",
        "announced_at_ms",
        "tge_timestamp_ms",
        "entry_price",
        "unlock_supply_pct_float",
        "unlock_notional_usd",
        "adv_24h_usd",
        "orderbook_depth_usd",
        "hl_funding_rate_hourly",
        "premarket_premium_pct",
    ):
        assert req_key in h9
    assert len(cal["h10_spot_delisting_events"]) == 1
    assert len(cal["h11_index_rebalance_events"]) == 1
    assert len(cal["h12_deribit_expiry_pins"]) == 1
    assert len(cal["h13_korea_premium_and_listings"]) == 2

    # Verify H13 Kimchi premium math: 129,360,000 / 1380 = 93,739.1304 vs 91,500 -> +2.4471%
    btc_h13 = next(r for r in cal["h13_korea_premium_and_listings"] if r["coin"] == "BTC")
    assert Decimal(btc_h13["kimchi_premium_pct"]) == Decimal("2.4471")


def test_g2_handles_stablecoin_redemption_burn_without_false_mint_event(tmp_path: Path):
    base = rec.build_sample_transport(FIXED_TS_MS)
    burn_sc = copy.deepcopy(base(rec.DEFILLAMA_STABLECOINS_URL, None, 8.0))
    # Net burn on both USDT (-$500M) and USDC (-$100M)
    burn_sc["peggedAssets"][0]["circulating"]["peggedUSD"] = "133500000000"
    burn_sc["peggedAssets"][1]["circulating"]["peggedUSD"] = "41900000000"

    res = rec.record_ground_truth_and_flows(
        transport=_patched_transport({rec.DEFILLAMA_STABLECOINS_URL: burn_sc}),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=tmp_path / "out",
        data_dir=tmp_path / "data",
    )
    assert res["status"] == "OK"
    deltas = {d["stablecoin"]: Decimal(d["net_delta_24h_usd"]) for d in res["snapshot"]["stablecoin_treasury_deltas"]}
    assert deltas["USDT"] == Decimal("-500000000")
    assert deltas["USDC"] == Decimal("-100000000")
    mints = res["snapshot"]["ground_truth_snapshot"]["g2_onchain_thermal"]["stablecoin_mints"]
    assert mints["events"] == []
    assert mints["signal"] == "NEUTRAL"


def test_g2_rejects_future_calendar_and_corrupt_fees_without_clobbering(tmp_path: Path):
    out_dir = tmp_path / "state" / "paper"
    data_dir = tmp_path / "data" / "recorders"

    ok = rec.record_ground_truth_and_flows(
        transport=rec.build_sample_transport(FIXED_TS_MS),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=out_dir,
        data_dir=data_dir,
    )
    assert ok["status"] == "OK"
    snap_path = out_dir / "ground_truth_flows.json"
    saved = snap_path.read_bytes()

    # Future H9 announcement timestamp
    base = rec.build_sample_transport(FIXED_TS_MS)
    bad_em = copy.deepcopy(base(rec.DEFILLAMA_EMISSIONS_URL, None, 8.0))
    bad_em["emissions"][0]["announced_at_ms"] = FIXED_TS_MS + 3_600_000
    bad_em["emissions"][0]["tge_timestamp_ms"] = FIXED_TS_MS + 7_200_000
    res_fut = rec.record_ground_truth_and_flows(
        transport=_patched_transport({rec.DEFILLAMA_EMISSIONS_URL: bad_em}),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=out_dir,
        data_dir=data_dir,
    )
    assert res_fut["status"] == "DEGRADED"
    assert res_fut["action"] == "preserved_last_valid"
    assert any(e["code"] == "FUTURE_SOURCE_CLOCK" for e in res_fut["errors"])
    assert snap_path.read_bytes() == saved

    # Corrupt NaN in DeFiLlama fees
    res_nan = rec.record_ground_truth_and_flows(
        transport=_patched_transport({rec.DEFILLAMA_FEES_OVERVIEW_URL: '{"protocols":[{"total7d":Infinity}]}'}),
        clock=_fixed_clock(FIXED_TS_MS + 10_000),
        out_dir=out_dir,
        data_dir=data_dir,
    )
    assert res_nan["status"] == "DEGRADED"
    assert snap_path.read_bytes() == saved


def test_g2_rejects_inverted_h9_tge_before_announcement(tmp_path: Path):
    base = rec.build_sample_transport(FIXED_TS_MS)
    inv_em = copy.deepcopy(base(rec.DEFILLAMA_EMISSIONS_URL, None, 8.0))
    inv_em["emissions"][0]["announced_at_ms"] = FIXED_TS_MS - 3_600_000
    inv_em["emissions"][0]["tge_timestamp_ms"] = FIXED_TS_MS - 7_200_000
    res = rec.record_ground_truth_and_flows(
        transport=_patched_transport({rec.DEFILLAMA_EMISSIONS_URL: inv_em}),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=tmp_path / "out",
        data_dir=tmp_path / "data",
    )
    assert res["status"] == "DEGRADED"
    assert any(e["code"] == "INVALID_H9_ORDER" for e in res["errors"])


# ===========================================================================
# 7. Atomic Writes, Append-Only JSONL, Tamper Detection & Suite Isolation
# ===========================================================================


def test_atomic_write_leaves_no_tmp_files_and_jsonl_appends_monotonically(tmp_path: Path):
    out_dir = tmp_path / "state" / "paper"
    data_dir = tmp_path / "data" / "recorders"

    for step in range(3):
        ts = FIXED_TS_MS + step * 60_000
        r = rec.record_usd_rate_map(
            transport=rec.build_sample_transport(ts),
            clock=_fixed_clock(ts),
            out_dir=out_dir,
            data_dir=data_dir,
        )
        assert r["status"] == "OK"

    leftover_tmps = list(out_dir.glob("*.tmp"))
    assert leftover_tmps == []
    lines = (data_dir / "usd_rate_map.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    parsed = [json.loads(line) for line in lines]
    assert [p["recorded_at_ms"] for p in parsed] == [
        FIXED_TS_MS,
        FIXED_TS_MS + 60_000,
        FIXED_TS_MS + 120_000,
    ]
    assert all(rec.verify_record_manifest(p) for p in parsed)


def test_manifest_and_ground_truth_flows_tamper_detection(tmp_path: Path):
    res = rec.record_ground_truth_and_flows(
        transport=rec.build_sample_transport(FIXED_TS_MS),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=tmp_path / "out",
        data_dir=tmp_path / "data",
    )
    assert rec.verify_record_manifest(res["manifest"]) is True
    assert rec.verify_ground_truth_flows_snapshot(res["snapshot"]) is True

    # Tamper manifest field
    bad_manifest = copy.deepcopy(res["manifest"])
    bad_manifest["status"] = "DEGRADED"
    assert rec.verify_record_manifest(bad_manifest) is False

    # Tamper inner ground_truth_snapshot
    bad_snap = copy.deepcopy(res["snapshot"])
    bad_snap["ground_truth_snapshot"]["coupling_12_g2_x_m5_high_conviction_shorts"] = []
    assert rec.verify_ground_truth_flows_snapshot(bad_snap) is False

    # Tamper outer summary field
    bad_outer = copy.deepcopy(res["snapshot"])
    bad_outer["summary"]["h9_event_count"] = 999
    assert rec.verify_ground_truth_flows_snapshot(bad_outer) is False


def test_run_master_recorders_isolates_one_degraded_recorder_from_others(tmp_path: Path):
    out_dir = tmp_path / "state" / "paper"
    data_dir = tmp_path / "data" / "recorders"

    # Break ONLY I2 (Polymarket weather), leaving R1 & G2 healthy
    transport = _patched_transport({rec.POLYMARKET_GAMMA_MARKETS_URL: ConnectionResetError("reset")})
    report = rec.run_master_recorders(
        recorders=("r1", "i2", "g2"),
        transport=transport,
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=out_dir,
        data_dir=data_dir,
    )
    assert report["all_ok"] is False
    assert report["succeeded"] == ["r1", "g2"]
    assert report["degraded"] == ["i2"]
    assert (out_dir / "usd_rate_map.json").is_file()
    assert (out_dir / "ground_truth_flows.json").is_file()
    assert not (out_dir / "weather_markets.json").exists()
    assert (out_dir / rec.SUITE_STATUS_FILE).is_file()


def test_parse_recorder_selection_aliases_and_errors():
    assert rec.parse_recorder_selection("all") == ("r1", "i2", "g2")
    assert rec.parse_recorder_selection("r1,i2,g2") == ("r1", "i2", "g2")
    assert rec.parse_recorder_selection("usd_rate_map,weather,flows") == ("r1", "i2", "g2")
    assert rec.parse_recorder_selection("g2,r1,g2") == ("g2", "r1")
    with pytest.raises(ValueError):
        rec.parse_recorder_selection("")
    with pytest.raises(ValueError):
        rec.parse_recorder_selection("unknown_recorder")


# ===========================================================================
# 8. Operator CLI (`scripts/run_master_recorders.py`)
# ===========================================================================


def test_cli_sample_mode_writes_all_three_recorders_and_exits_zero(tmp_path: Path, capsys):
    out_dir = tmp_path / "state" / "paper"
    data_dir = tmp_path / "data" / "recorders"

    rc = cli.main(["--sample", "--out-dir", str(out_dir), "--data-dir", str(data_dir)])
    assert rc == 0
    stdout = capsys.readouterr().out.strip()
    summary = json.loads(stdout)
    assert summary["all_ok"] is True
    assert summary["sample_mode"] is True
    assert summary["dry_run"] is False
    assert summary["succeeded"] == ["r1", "i2", "g2"]
    assert summary["degraded"] == []

    for fname in ("usd_rate_map.json", "weather_markets.json", "ground_truth_flows.json", rec.SUITE_STATUS_FILE):
        assert (out_dir / fname).is_file()
    for fname in ("usd_rate_map.jsonl", "weather_markets.jsonl", "ground_truth_flows.jsonl"):
        lines = (data_dir / fname).read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        assert rec.verify_record_manifest(json.loads(lines[0])) is True


def test_cli_dry_run_writes_zero_files(tmp_path: Path, capsys):
    out_dir = tmp_path / "state" / "paper"
    data_dir = tmp_path / "data" / "recorders"

    rc = cli.main(["--sample", "--dry-run", "--out-dir", str(out_dir), "--data-dir", str(data_dir)])
    assert rc == 0
    summary = json.loads(capsys.readouterr().out.strip())
    assert summary["all_ok"] is True
    assert summary["dry_run"] is True
    assert all(row["action"] == "dry_run" for row in summary["recorders"].values())
    assert not out_dir.exists()
    assert not data_dir.exists()


def test_cli_subset_recorders_flag(tmp_path: Path, capsys):
    out_dir = tmp_path / "out"
    data_dir = tmp_path / "data"
    rc = cli.main(["--sample", "--recorders", "r1,g2", "--out-dir", str(out_dir), "--data-dir", str(data_dir)])
    assert rc == 0
    summary = json.loads(capsys.readouterr().out.strip())
    assert summary["succeeded"] == ["r1", "g2"]
    assert (out_dir / "usd_rate_map.json").is_file()
    assert (out_dir / "ground_truth_flows.json").is_file()
    assert not (out_dir / "weather_markets.json").exists()


def test_cli_once_mode_with_injected_degraded_transport_exits_one(tmp_path: Path, capsys):
    out_dir = tmp_path / "out"
    data_dir = tmp_path / "data"
    bad_transport = _patched_transport({rec.DERIBIT_BOOK_SUMMARY_URL: RuntimeError("network down")})
    rc = cli.main(
        ["--once", "--recorders", "r1", "--out-dir", str(out_dir), "--data-dir", str(data_dir)],
        transport=bad_transport,
        clock=_fixed_clock(FIXED_TS_MS),
    )
    assert rc == 1
    summary = json.loads(capsys.readouterr().out.strip())
    assert summary["all_ok"] is False
    assert summary["degraded"] == ["r1"]


@pytest.mark.parametrize(
    "bad_argv",
    [
        ["--sample", "--once"],
        ["--sample", "--recorders", "nonexistent"],
        ["--sample", "--timeout-s", "0"],
        ["--sample", "--timeout-s", "999"],
        ["--sample", "--timeout-s", "nan"],
    ],
)
def test_cli_rejects_invalid_arguments_with_exit_2(bad_argv: list[str]):
    with pytest.raises(SystemExit) as exc_info:
        cli.main(bad_argv)
    assert exc_info.value.code == 2

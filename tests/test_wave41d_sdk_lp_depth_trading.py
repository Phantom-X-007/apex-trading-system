"""Wave 41-D: commercial SDK, investor LP tear sheet, server-side L2 microstructure and trading-desk read efficiency.

Pure Lane A. Offline and deterministic: no sockets (injectable fake opener), no network, no real state/ directory (tmp_path roots),
no order path. Covers apex/app/orderbook_depth.py, client_sdk.py, lp_monthly_report.py, analytics_pro.py and trading.py (read side only).
"""
from __future__ import annotations

import ast
import inspect
import io
import json
import math
import os
import random
import time
import urllib.request
import warnings
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import numpy as np
import pandas as pd
import pytest

from apex.app import analytics_pro as AP
from apex.app import apex2_data as A2
from apex.app import client_sdk as SDK
from apex.app import lp_monthly_report as LP
from apex.app import orderbook_depth as OD
from apex.app import trading as T

BPS = 10_000.0


def _strict_json(obj: Any) -> str:
    """json.dumps that refuses NaN/Inf: what a browser's JSON.parse would choke on."""
    return json.dumps(obj, allow_nan=False)


# ===================================================================================================== orderbook_depth.microstructure
GOOD_BIDS = [[100.0, 5.0], [99.9, 50.0], [99.5, 2.0], [98.0, 900.0]]
GOOD_ASKS = [[100.1, 3.0], [100.2, 70.0], [101.0, 1.0], [103.0, 800.0]]


def test_microstructure_exact_math_on_a_known_book():
    ms = OD.microstructure_block(GOOD_BIDS, GOOD_ASKS)
    bid, ask, bsz, asz = 100.0, 100.1, 5.0, 3.0
    mid = (bid + ask) / 2
    micro = (ask * bsz + bid * asz) / (bsz + asz)                       # the volume-weighted touch, spec formula
    assert ms["available"] is True and ms["reason"] is None and ms["band_bp"] == 25.0
    assert ms["mid"] == pytest.approx(mid, rel=1e-15)
    assert ms["microprice"] == pytest.approx(micro, rel=1e-12)
    assert ms["microprice_skew_bp"] == pytest.approx((micro - mid) / mid * BPS, rel=1e-9)
    assert ms["imbalance_top"] == pytest.approx((bsz - asz) / (bsz + asz), rel=1e-15)
    # +-25 bp of mid=100.05 is [99.79975, 100.30025]: bids 100.0 and 99.9; asks 100.1 and 100.2
    bid_usd = 100.0 * 5.0 + 99.9 * 50.0
    ask_usd = 100.1 * 3.0 + 100.2 * 70.0
    assert ms["bid_usd_25bp"] == pytest.approx(bid_usd)
    assert ms["ask_usd_25bp"] == pytest.approx(ask_usd)
    assert ms["imbalance_25bp"] == pytest.approx((bid_usd - ask_usd) / (bid_usd + ask_usd))
    assert ms["largest_bid_wall"] == {"px": 99.9, "usd": pytest.approx(99.9 * 50.0),
                                      "distance_bp": pytest.approx(abs(99.9 - mid) / mid * BPS)}
    assert ms["largest_ask_wall"]["px"] == 100.2
    assert ms["largest_ask_wall"]["usd"] == pytest.approx(100.2 * 70.0)
    _strict_json(ms)


def test_microprice_identity_with_the_documented_obi_relation():
    """Module docstring identity: micro_price == mid + 0.5 * spread * obi_1, and the old micro_price field agrees."""
    out = OD.book_analytics(GOOD_BIDS, GOOD_ASKS)
    ms = out["microstructure"]
    assert ms["microprice"] == pytest.approx(out["mid"] + 0.5 * out["spread_usd"] * out["obi_1"], rel=1e-12)
    assert ms["microprice"] == pytest.approx(out["micro_price"], rel=1e-12)
    assert ms["imbalance_top"] == pytest.approx(out["obi_1"], rel=1e-12)


def test_book_analytics_keeps_every_legacy_field_and_adds_microstructure():
    out = OD.book_analytics(GOOD_BIDS, GOOD_ASKS)
    legacy = {"best_bid", "best_ask", "best_bid_sz", "best_ask_sz", "mid", "spread_usd", "spread_bp", "crossed", "micro_price", "obi_1",
              "obi_5", "obi_20", "bid_depth_usd", "ask_depth_usd", "bid_levels", "ask_levels", "kyle_lambda_bp_per_100k", "impact_table",
              "depth_curve"}
    assert legacy <= set(out) and "microstructure" in out
    assert out["spread_bp"] == pytest.approx((100.1 - 100.0) / 100.05 * BPS)
    assert {"vwap", "slippage_bp", "fill_pct"} <= set(out["impact_table"][0]["buy"])
    _strict_json(out)


def test_consolidated_books_carry_microstructure_too():
    cons = OD.consolidate_books({"a": {"bids": GOOD_BIDS, "asks": GOOD_ASKS, "fee_bp": 4.5},
                                 "b": {"bids": [[100.0, 1.0]], "asks": [[100.1, 1.0]], "fee_bp": 5.0}})
    assert cons["analytics"]["microstructure"]["available"] is True


@pytest.mark.parametrize("bids,asks,reason", [
    ([], [], "empty_book"),
    (None, None, "empty_book"),
    ([[100, 1]], [], "one_sided_book"),
    ([], [[100, 1]], "one_sided_book"),
    ([[101.0, 1.0]], [[100.0, 1.0]], "crossed_book"),
    ([[100.0, 1.0]], [[100.0, 2.0]], "locked_book"),
    ([[float("nan"), 1.0]], [[100.0, 1.0]], "one_sided_book"),             # a NaN price is discarded, leaving one side
    ([[100.0, float("inf")]], [[100.1, float("nan")]], "empty_book"),
    ([[100.0, -1.0], [0.0, 5.0]], [[100.1, 0.0]], "empty_book"),
    ("garbage", {"px": 1}, "empty_book"),
])
def test_microstructure_fails_closed_never_zero(bids, asks, reason):
    ms = OD.microstructure_block(bids, asks)
    assert ms["available"] is False and ms["reason"] == reason
    for key in ("mid", "microprice", "microprice_skew_bp", "imbalance_top", "imbalance_25bp", "bid_usd_25bp", "ask_usd_25bp",
                "largest_bid_wall", "largest_ask_wall"):
        assert ms[key] is None, key                                           # None, never a fabricated 0.0
    _strict_json(ms)
    _strict_json(OD.book_analytics(bids, asks))                               # and the full payload still serialises


def test_microstructure_empty_band_is_undefined_not_balanced():
    # touch is 400 bp wide, so no level sits inside +-25 bp of mid: the band holds nothing on either side
    ms = OD.microstructure_block([[98.0, 1.0]], [[102.0, 1.0]])
    assert ms["available"] is True
    assert ms["bid_usd_25bp"] == 0.0 and ms["ask_usd_25bp"] == 0.0
    assert ms["imbalance_25bp"] is None                                       # 0 / 0 is undefined, not "perfectly balanced"
    assert ms["largest_bid_wall"] is None and ms["largest_ask_wall"] is None
    assert ms["imbalance_top"] == 0.0 and ms["microprice"] == pytest.approx(100.0)


def test_band_edges_are_inclusive_and_walls_prefer_the_touch_on_ties():
    mid = 100.0
    reach = mid * 25.0 / BPS                                                   # exactly 0.25
    bids = [[99.99, 10.0], [mid - reach, 10.0], [mid - reach - 0.01, 1000.0]]  # the 1000-lot is just outside the band
    asks = [[100.01, 10.0], [mid + reach, 10.0], [mid + reach + 0.01, 1000.0]]
    ms = OD.microstructure_block(bids, asks)
    assert ms["bid_usd_25bp"] == pytest.approx(99.99 * 10 + (mid - reach) * 10)
    assert ms["ask_usd_25bp"] == pytest.approx(100.01 * 10 + (mid + reach) * 10)
    assert ms["largest_bid_wall"]["px"] == 99.99                              # 999.9 USD beats 997.5; the 1000-lot is out of band
    big = OD.microstructure_block([[99.99, 10.0], [99.98, 10.0 * 99.99 / 99.98]], [[100.01, 1.0]])
    assert big["largest_bid_wall"]["px"] == 99.99                              # equal USD notional: nearest the touch wins
    assert OD.microstructure_block(bids, asks, band_bp=float("nan"))["band_bp"] == 25.0
    assert OD.microstructure_block(bids, asks, band_bp=-3)["band_bp"] == 25.0


def test_microstructure_survives_overflow_scale_books():
    huge = 1e154                                                               # each level is 1e308 USD: finite, but two of them overflow
    ms = OD.microstructure_block([[huge, huge], [huge * 0.9999999, huge]], [[huge * 1.0000001, huge], [huge * 1.0000002, huge]])
    _strict_json(ms)                                                           # no Inf/NaN may leave the function
    assert ms["available"] is True
    assert ms["bid_usd_25bp"] is None and ms["ask_usd_25bp"] is None           # the band total overflowed: withheld, not Inf
    assert ms["imbalance_25bp"] is None
    assert ms["microprice"] == pytest.approx(huge, rel=1e-6)
    assert ms["largest_bid_wall"] is None and ms["largest_ask_wall"] is None
    beyond = OD.microstructure_block([[1e160, 1e160]], [[1.1e160, 1e160]])     # px*sz = 1e320 overflows: those levels never enter the book
    assert beyond["available"] is False and beyond["reason"] == "empty_book"


def _js_reference(bids, asks, band_bps=25.0):
    """Line-for-line port of static/v2/depth.js computeMicroprice + computeOrderbookImbalance (the Wave 39-D client maths)."""
    b = sorted({p: s for p, s in bids}.items(), key=lambda x: -x[0])
    a = sorted({p: s for p, s in asks}.items(), key=lambda x: x[0])
    if not b or not a or b[0][0] >= a[0][0]:
        return None
    mid = b[0][0] + (a[0][0] - b[0][0]) / 2
    (bid, bs), (ask, az) = b[0], a[0]
    scale = max(bs, az)
    bw, aw = bs / scale, az / scale
    px = mid + ((ask - bid) / 2) * ((bw - aw) / (bw + aw))
    rng = mid * (band_bps / BPS)

    def side(levels, limit, sign):
        total, wall = 0.0, None
        for p, s in levels:
            if sign * (p - limit) > 0:
                break
            usd = p * s
            total += usd
            if wall is None or usd > wall[1]:
                wall = (p, usd, abs(p - mid) / mid * BPS)
        return total, wall

    bt, bwl = side(b, mid - rng, -1)
    at, awl = side(a, mid + rng, 1)
    return {"microprice": px, "skew": (px - mid) / mid * BPS, "bid_total": bt, "ask_total": at, "bid_wall": bwl, "ask_wall": awl,
            "top": (bw - aw) / (bw + aw)}


def test_microstructure_matches_the_wave39d_depth_js_maths_on_random_books():
    rng = random.Random(41_004)
    checked = 0
    for _ in range(300):
        mid = rng.uniform(0.5, 90_000.0)
        tick = mid * rng.uniform(1e-5, 4e-4)
        n = rng.randint(1, 25)
        bids = [[mid - tick * (i + 1) * rng.uniform(0.6, 1.4) - tick * 0.5, rng.uniform(0.01, 500.0)] for i in range(n)]
        asks = [[mid + tick * (i + 1) * rng.uniform(0.6, 1.4) + tick * 0.5, rng.uniform(0.01, 500.0)] for i in range(n)]
        ref, got = _js_reference(bids, asks), OD.microstructure_block(bids, asks)
        assert ref is not None and got["available"] is True
        checked += 1
        assert got["microprice"] == pytest.approx(ref["microprice"], rel=1e-12)
        assert got["microprice_skew_bp"] == pytest.approx(ref["skew"], rel=1e-8, abs=1e-9)
        assert got["bid_usd_25bp"] == pytest.approx(ref["bid_total"], rel=1e-12)
        assert got["ask_usd_25bp"] == pytest.approx(ref["ask_total"], rel=1e-12)
        assert got["imbalance_top"] == pytest.approx(ref["top"], rel=1e-12, abs=1e-15)
        if ref["bid_wall"]:
            assert got["largest_bid_wall"]["px"] == ref["bid_wall"][0]
            assert got["largest_bid_wall"]["distance_bp"] == pytest.approx(ref["bid_wall"][2], rel=1e-12)
        else:
            assert got["largest_bid_wall"] is None
        if ref["ask_wall"]:
            assert got["largest_ask_wall"]["px"] == ref["ask_wall"][0]
        # invariants of the definition itself
        assert max(p for p, _ in bids) <= got["microprice"] <= min(p for p, _ in asks)
        assert abs(got["imbalance_top"]) <= 1.0
        if got["imbalance_25bp"] is not None:
            assert -1.0 <= got["imbalance_25bp"] <= 1.0
        assert (got["imbalance_top"] > 0) == (got["microprice_skew_bp"] > 0) or abs(got["imbalance_top"]) < 1e-12
    assert checked == 300


def test_microstructure_microprice_always_sits_inside_the_spread():
    rng = random.Random(7)
    for _ in range(500):
        bid = rng.uniform(1, 1e6)
        ask = bid * (1 + rng.uniform(1e-7, 1e-2))
        ms = OD.microstructure_block([[bid, rng.uniform(1e-6, 1e6)]], [[ask, rng.uniform(1e-6, 1e6)]])
        assert bid <= ms["microprice"] <= ask


def test_depth_payload_microstructure_prefers_the_servers_block_and_falls_back():
    payload = {"ok": True, "coin": "BTC", "bids": GOOD_BIDS, "asks": GOOD_ASKS, "analytics": OD.book_analytics(GOOD_BIDS, GOOD_ASKS)}
    assert OD.depth_payload_microstructure(payload) == payload["analytics"]["microstructure"]
    no_analytics = {"ok": True, "bids": GOOD_BIDS, "asks": GOOD_ASKS}
    assert OD.depth_payload_microstructure(no_analytics)["available"] is True
    assert OD.depth_payload_microstructure({"ok": False, "error": "x"}) ["reason"] == "depth_unavailable"
    assert OD.depth_payload_microstructure(None)["available"] is False
    assert OD.depth_payload_microstructure({"ok": "yes", "bids": GOOD_BIDS, "asks": GOOD_ASKS})["available"] is False


@pytest.fixture
def depth_cache_restored():
    saved = dict(A2._cache)
    try:
        yield
    finally:
        A2._cache.clear()
        A2._cache.update(saved)


def test_api_depth_payload_now_carries_the_microstructure_block(depth_cache_restored):
    def post(body):
        assert body == {"type": "l2Book", "coin": "TSTMSA"}
        return {"levels": [[{"px": str(p), "sz": str(s), "n": 1} for p, s in GOOD_BIDS],
                           [{"px": str(p), "sz": str(s), "n": 1} for p, s in GOOD_ASKS]]}
    res = A2.depth("TSTMSA", post=post, role="viewer")
    assert res["ok"] is True and res["bids"] and res["asks"]                   # existing response fields are all still there
    assert {"mid", "spread_bp", "impact_table", "depth_curve"} <= set(res["analytics"])
    ms = res["analytics"]["microstructure"]
    assert ms["available"] is True and ms["microprice"] == pytest.approx((100.1 * 5 + 100.0 * 3) / 8)
    _strict_json(res)


# ===================================================================================================== client_sdk: APEX TERMINAL firewall
class _Resp:
    def __init__(self, obj: Any, status: int = 200, headers: Optional[Dict[str, str]] = None):
        self._buf = io.BytesIO(obj if isinstance(obj, bytes) else json.dumps(obj).encode("utf-8"))
        self.status = status
        self.headers = headers or {"Content-Type": "application/json"}

    def getcode(self):
        return self.status

    def read(self, amt=None):
        return self._buf.read() if amt is None else self._buf.read(amt)

    def close(self):
        pass


class _Opener:
    def __init__(self, *outcomes: Any):
        self.outcomes = list(outcomes)
        self.urls: List[str] = []
        self.headers: List[Dict[str, str]] = []

    def open(self, req: urllib.request.Request, timeout: float = 10.0):
        self.urls.append(req.full_url)
        self.headers.append({k.lower(): v for k, v in req.header_items()})
        if not self.outcomes:
            raise AssertionError("opener called but no outcome scripted: the firewall should have refused first")
        return _Resp(self.outcomes.pop(0))


class _NeverOpener:
    def __init__(self):
        self.calls = 0

    def open(self, req, timeout=10.0):
        self.calls += 1
        raise AssertionError(f"network touched for {req.full_url}")


TOKEN = "tok_licensee_SECRET_9f8e7d"


def _client(*outcomes: Any, opener: Any = None) -> SDK.TerminalEditionClient:
    cfg = SDK.ApexClientConfig(base_url="http://127.0.0.1:8765", token=TOKEN, max_retries=0)
    return SDK.TerminalEditionClient(cfg, opener=opener or _Opener(*outcomes), sleep=lambda s: None)


OWNER_ROUTES = [
    "/api/admin/control-plane", "/api/admin/", "/api/admin/anything/else", "/api/controls", "/api/phone", "/api/logs", "/api/audit",
    "/api/services",
    # the same routes dressed up
    "/API/ADMIN/control-plane", "/api/%61dmin/control-plane", "/api/%2561dmin/control-plane", "/api//admin/control-plane", "//api/logs",
    "/api/logs/", "/api/logs?n=400", "/api/logs#x", "/api/depth/../admin/control-plane", "/api/./controls", "/api/%6Cogs",
    "/api/audit/../audit", "/api/services;x=1", "/api/phone\\x",
    # the rest of the server's OWNER_ONLY set and write routes
    "/api/log", "/api/account/raw", "/api/latency", "/api/docs", "/api/doc", "/api/control", "/api/pods/control", "/api/desk",
    "/api/mainnet", "/api/testnet/live", "/api/runner", "/api/portfolio",
]


@pytest.mark.parametrize("path", OWNER_ROUTES)
def test_terminal_edition_refuses_every_owner_route_before_any_io(path):
    never = _NeverOpener()
    client = _client(opener=never)
    with pytest.raises(PermissionError):
        client._get_json(path)
    with pytest.raises(PermissionError):
        client._get_bytes(path)
    with pytest.raises(PermissionError):
        SDK.check_licensed_endpoint(path)
    assert never.calls == 0


@pytest.mark.parametrize("path", ["/api/overview/extra", "/api/stream/extra", "/api/depthx", "/tearsheet.html", "/", "/api", "/export/monthly_lp_pack.csv",
                                  "/api/venues/connectivity", "/api/ddq", "/api/shocks", "/static/app.js"])
def test_terminal_edition_is_default_deny_outside_the_allowlist(path):
    never = _NeverOpener()
    with pytest.raises(SDK.LicensedEndpointError):
        _client(opener=never)._get_json(path)
    assert never.calls == 0


@pytest.mark.parametrize("bad", ["", None, 5, "api/logs", "/api/logs\x00", "/api/\x1fdepth", "/api/depth;x", "/%2e%2e/api/depth"])
def test_firewall_rejects_malformed_targets(bad):
    with pytest.raises(PermissionError):
        SDK.check_licensed_endpoint(bad)


def test_permission_error_carries_the_path_but_never_the_token():
    with pytest.raises(PermissionError) as ei:
        _client(opener=_NeverOpener())._get_json("/api/logs?t=" + TOKEN)
    assert TOKEN not in str(ei.value) and "owner-only" in str(ei.value)
    assert isinstance(ei.value, SDK.LicensedEndpointError) and isinstance(ei.value, PermissionError)


def test_allowlist_canonicalises_and_is_exactly_the_licensed_surface():
    assert SDK.check_licensed_endpoint("/API/Depth/") == "/api/depth"
    assert SDK.check_licensed_endpoint("/api/candles?coin=BTC") == "/api/candles"
    assert set(SDK.LICENSED_TERMINAL_ENDPOINTS) == {"/api/ping", "/api/candles", "/api/depth", "/api/stream", "/api/options", "/api/apex2", "/api/overview"}
    assert not (set(SDK.LICENSED_TERMINAL_ENDPOINTS) & set(SDK.OWNER_ONLY_PATH_PREFIXES))
    for must in ("/api/admin", "/api/controls", "/api/phone", "/api/logs", "/api/audit", "/api/services"):
        assert must in SDK.OWNER_ONLY_PATH_PREFIXES
    assert SDK.TerminalEditionClient.licensed_endpoints() == SDK.LICENSED_TERMINAL_ENDPOINTS
    assert SDK.TerminalEditionClient.EDITION == "terminal" and SDK.TerminalEditionClient.EDITION_NAME == "APEX TERMINAL"


def test_lp_and_owner_surfaces_inherited_from_the_base_client_are_closed():
    never = _NeverOpener()
    client = _client(opener=never)
    for call in (client.get_page, client.get_tearsheet_html, client.get_ledger_snapshot):
        with pytest.raises(PermissionError):
            call()
    assert never.calls == 0


def test_base_client_surface_is_unchanged_and_still_read_only():
    assert SDK.ApexTerminalClient.READ_ONLY is True and SDK.ApexTerminalClient.ALLOWED_METHODS == ("GET",)
    for name in ("ping", "get_page", "get_depth", "get_candles", "get_tearsheet_html", "get_ledger_snapshot"):
        assert callable(getattr(SDK.ApexTerminalClient, name))
    for name in ("generate_tenant_bundle", "redact_token", "validate_base_url", "ApexClientConfig", "ApexClientError", "ALLOWED_INTERVALS"):
        assert name in SDK.__all__
    assert not any(n.startswith(("post", "put", "delete", "patch", "send", "place", "arm")) for n in dir(SDK.TerminalEditionClient) if not n.startswith("_"))
    assert issubclass(SDK.TerminalEditionClient, SDK.ApexTerminalClient)
    assert SDK.SDK_VERSION == "1.2.0"


def test_licensed_reads_hit_only_licensed_routes_with_the_token_in_the_header_only():
    candles = {"ok": True, "coin": "BTC", "interval": "1h", "candles": [[1700000000000, 1.0, 2.0, 0.5, 1.5, 10.0]]}
    depth = {"ok": True, "coin": "BTC", "bids": GOOD_BIDS, "asks": GOOD_ASKS, "analytics": OD.book_analytics(GOOD_BIDS, GOOD_ASKS)}
    op = _Opener({"app": "apex-control-center", "version": "22.0.0"}, candles, depth, {"surface": "svi", "live_order_capable": False})
    c = _client(opener=op)
    assert c.ping()["app"] == "apex-control-center"
    assert c.get_candles("BTC", "1h")["candles"][0][0] == 1700000000000
    d = c.get_depth("BTC")
    assert d["microstructure"]["available"] is True and d["bids"] == GOOD_BIDS and "analytics" in d     # additive: nothing dropped
    assert c.get_options_surface()["surface"] == "svi"
    assert [u.split("?")[0].replace("http://127.0.0.1:8765", "") for u in op.urls] == ["/api/ping", "/api/candles", "/api/depth", "/api/options"]
    assert all(TOKEN not in u for u in op.urls)
    assert op.headers[0].get("x-apex-token") is None                       # /api/ping is public: the token is not even sent
    assert all(h.get("x-apex-token") == TOKEN for h in op.headers[1:])


def test_get_microstructure_falls_back_to_computing_it_from_the_levels():
    depth = {"ok": True, "coin": "ETH", "bids": GOOD_BIDS, "asks": GOOD_ASKS}      # an older server without analytics.microstructure
    ms = _client(depth).get_microstructure("ETH")
    assert ms["available"] is True and ms["imbalance_top"] == pytest.approx(0.25)
    failed = _client({"ok": False, "coin": "ETH", "error": "rate limited"}).get_microstructure("ETH")
    assert failed["available"] is False and failed["reason"] == "depth_unavailable"


def test_market_movers_returns_only_the_movers_never_the_rest_of_the_stream():
    snap = {"v": 1, "ok": True, "accounts": {"testnet": {"equity": 123456.78}}, "alerts": [{"msg": "secret"}],
            "movers24": {"up": [{"coin": "SOL", "ch": 0.12, "px": 190.5, "vol": 3.2e9, "extra": "dropped"}],
                         "down": [{"coin": "DOGE", "ch": -0.08, "px": 0.4, "vol": 1.1e9}], "of": 180}}
    op = _Opener(snap)
    mv = _client(opener=op).get_market_movers()
    assert mv == {"up": [{"coin": "SOL", "ch": 0.12, "px": 190.5, "vol": 3.2e9}], "down": [{"coin": "DOGE", "ch": -0.08, "px": 0.4, "vol": 1.1e9}], "of": 180}
    assert "equity" not in json.dumps(mv) and op.urls[0].endswith("/api/stream?once=1")


@pytest.mark.parametrize("snap", [
    {"ok": True},
    {"movers24": []},
    {"movers24": {"up": [], "down": [], "of": -1}},
    {"movers24": {"up": [], "down": [], "of": True}},
    {"movers24": {"up": [{"coin": "X", "ch": float("nan"), "px": 1, "vol": 1}], "down": [], "of": 1}},
    {"movers24": {"up": "nope", "down": [], "of": 1}},
])
def test_market_movers_rejects_malformed_payloads(snap):
    body = json.dumps(snap).replace("NaN", "null").encode()                # a null ch is just as malformed as a NaN
    with pytest.raises(SDK.ApexClientError):
        _client(body).get_market_movers()


def test_usd_rate_map_is_found_where_the_browser_looks_and_nothing_else_leaks():
    rm = {"status": "OK", "feed_backed": True, "cheapest_borrow_venue": "aave", "cheapest_borrow_apr_pct": 3.1,
          "rows": [{"venue": "aave", "borrow_apr_pct": 3.1}]}
    for page in ({"master_desks_board": {"usd_rate_map": rm}},
                 {"intel_workbench": {"intel_summary": {"master_desks_board": {"usd_rate_map": rm}}}},
                 {"intel_workbench": {"master_desks_board": {"usd_rate_map": rm}}},
                 {"usd_rate_map": rm}):
        page = {**page, "at": "2026-11-30T00:00:00Z", "venues": [], "ledger": {"secret": 1}}
        out = _client(page).get_usd_rate_map()
        assert out["available"] is True and out["cheapest_borrow_venue"] == "aave" and out["rows"][0]["venue"] == "aave"
        assert "ledger" not in out and "venues" not in out
    missing = _client({"at": "x", "venues": []}).get_usd_rate_map()
    assert missing == {"available": False, "status": "MISSING", "rows": []}
    with pytest.raises(SDK.ApexClientError):
        _client({"usd_rate_map": {"rows": "oops"}}).get_usd_rate_map()


def test_options_surface_refuses_a_payload_claiming_order_capability():
    with pytest.raises(SDK.ApexClientError):
        _client({"live_order_capable": True}).get_options_surface()


# ------------------------------------------------------------------------------------------------- the 6-algo estimator
# Goldens evaluated from static/v2/edition_studio.js computeAlgoPlan with node on 2026-11-30 (Math.round half-up included).
ALGO_GOLDEN = {
    ("twap", 1_000_000, "balanced", 60, "BTC"): dict(impact_bps=0.8698, fee_bps=2.85, spread_cost_bps=0.225, total_cost_bps=3.9448, sweep_cost_bps=9.0538,
                                                     savings_bps=5.109, savings_usd=510.9, timing_risk_bps=29.4628, participation_pct=0.12,
                                                     maker_share_pct=55, n=12, last_cum=1, first=(0.083333, 83333.33), sor=[24, 20, 16, 30, 10]),
    ("vwap", 250_000, "passive", 15, "ETH"): dict(impact_bps=1.1923, fee_bps=2.25, spread_cost_bps=0.175, total_cost_bps=3.6173, sweep_cost_bps=8.9827,
                                                  savings_bps=5.3653, savings_usd=134.13, timing_risk_bps=19.4454, participation_pct=0.24,
                                                  maker_share_pct=75, n=6, last_cum=1, first=(0.241938, 60484.6), sor=[22, 20, 17, 31, 10]),
    ("is", 5_000_000, "aggressive", 240, "SOL"): dict(impact_bps=5.571, fee_bps=4.2, spread_cost_bps=1.08, total_cost_bps=10.851, sweep_cost_bps=48.0138,
                                                      savings_bps=37.1628, savings_usd=18581.42, timing_risk_bps=74.2462, participation_pct=1,
                                                      maker_share_pct=10, n=16, last_cum=1, first=(0.202595, 1012976.37), sor=[26, 20, 15, 30, 9]),
    ("pov", 25_000_000, "balanced", 1440, "HYPE"): dict(impact_bps=19.1351, fee_bps=3.15, spread_cost_bps=1.1, total_cost_bps=23.3851, sweep_cost_bps=95,
                                                        savings_bps=71.6149, savings_usd=179037.31, timing_risk_bps=346.4102, participation_pct=4.1667,
                                                        maker_share_pct=45, n=24, last_cum=1, first=(0.065554, 1638858.27), sor=[62, 14, 10, 14, 0]),
    ("iceberg", 10_000, "passive", 60, "BTC"): dict(impact_bps=0.0589, fee_bps=1.65, spread_cost_bps=0.025, total_cost_bps=1.7339, sweep_cost_bps=5.405,
                                                    savings_bps=3.6711, savings_usd=3.67, timing_risk_bps=29.4628, participation_pct=0.0012,
                                                    maker_share_pct=95, n=12, last_cum=1, first=(0.091575, 915.75), sor=[24, 20, 16, 30, 10]),
    ("sor", 3_000_000, "aggressive", 15, "HYPE"): dict(impact_bps=44.6724, fee_bps=3.6855, spread_cost_bps=1.3, total_cost_bps=49.6579, sweep_cost_bps=88.4,
                                                       savings_bps=38.7421, savings_usd=11622.63, timing_risk_bps=35.3553, participation_pct=48,
                                                       maker_share_pct=35, n=6, last_cum=1, first=(0.183333, 550000), sor=[62, 14, 10, 14, 0]),
}


@pytest.mark.parametrize("args", list(ALGO_GOLDEN))
def test_estimate_execution_algo_matches_the_browser_model_exactly(args):
    gold = ALGO_GOLDEN[args]
    got = SDK.estimate_execution_algo(*args)
    for key in ("impact_bps", "fee_bps", "spread_cost_bps", "total_cost_bps", "sweep_cost_bps", "savings_bps", "savings_usd", "timing_risk_bps",
                "participation_pct", "maker_share_pct"):
        assert got[key] == pytest.approx(gold[key], abs=1e-9), key
    assert len(got["slices"]) == gold["n"] and got["slices"][-1]["cumulative"] == gold["last_cum"]
    assert (got["slices"][0]["weight"], got["slices"][0]["notional_usd"]) == pytest.approx(gold["first"], abs=1e-9)
    assert [r["weight_pct"] for r in got["sor_split"]] == pytest.approx(gold["sor"], abs=1e-9)
    assert got["provenance"] == "MODEL_ESTIMATE_NOT_A_QUOTE" and got["order_capable"] is False
    assert got["total_cost_bps"] == pytest.approx(got["impact_bps"] + got["fee_bps"] + got["spread_cost_bps"], abs=2e-4)
    assert got["total_cost_usd"] == pytest.approx(args[1] * got["total_cost_bps"] / BPS, abs=args[1] * 1e-8 + 0.01)   # bps is rounded to 4 dp first
    _strict_json(got)


def test_estimator_is_deterministic_makes_no_network_call_and_covers_all_six_algos():
    assert set(SDK.ALGO_IDS) == {"twap", "vwap", "is", "pov", "iceberg", "sor"}
    never = _NeverOpener()
    client = _client(opener=never)
    seen = set()
    for algo in ("TWAP", "VWAP", "IS", "POV", "ICEBERG", "SOR", " twap ", "Sor"):
        a = client.estimate_execution_algo(algo, 750_000, "balanced", 60)
        b = SDK.TerminalEditionClient.estimate_execution_algo(algo, 750_000, "balanced", 60)
        assert a == b == SDK.estimate_execution_algo(algo, 750_000, "balanced", 60)
        assert sum(s["weight"] for s in a["slices"]) == pytest.approx(1.0, abs=1e-4)
        seen.add(a["inputs"]["algo"])
    assert seen == {"TWAP", "VWAP", "IS", "POV", "ICEBERG", "SOR"} and never.calls == 0


def test_estimator_schedules_have_the_documented_shapes():
    def w(algo, urgency="balanced"):
        return [s["weight"] for s in SDK.estimate_execution_algo(algo, 1_000_000, urgency, 240)["slices"]]
    twap, is_bal, is_agg, ice = w("twap"), w("is"), w("is", "aggressive"), w("iceberg")
    assert len(set(twap)) == 1                                              # even slices
    assert is_bal[0] > is_bal[-1] and is_agg[0] > is_bal[0]                 # IS front-loads, more when aggressive
    assert ice[0] > ice[1] and ice[2] > ice[3]                              # iceberg alternates big and small clips
    vw = w("vwap")
    assert vw[0] > vw[len(vw) // 2] and vw[-1] > vw[len(vw) // 2]           # the volume curve is U-shaped


def test_estimator_horizons_between_the_browser_presets_interpolate_monotonically():
    counts = [len(SDK.estimate_execution_algo("twap", 1_000_000, "balanced", m)["slices"]) for m in (1, 15, 30, 60, 120, 240, 600, 1440, 5000)]
    assert counts[1] == 6 and counts[3] == 12 and counts[5] == 16 and counts[7] == 24
    assert counts == sorted(counts) and counts[0] == 6 and counts[-1] == 24
    assert SDK.estimate_execution_algo("twap", 1_000_000, "balanced", 60)["participation_pct"] > \
        SDK.estimate_execution_algo("twap", 1_000_000, "balanced", 120)["participation_pct"]


@pytest.mark.parametrize("kwargs", [
    dict(algo="XYZ", notional_usd=1e6), dict(algo=None, notional_usd=1e6), dict(algo="", notional_usd=1e6),
    dict(algo="twap", notional_usd=float("nan")), dict(algo="twap", notional_usd=float("inf")), dict(algo="twap", notional_usd=-5e5),
    dict(algo="twap", notional_usd=9_999.99), dict(algo="twap", notional_usd=25_000_001), dict(algo="twap", notional_usd=True),
    dict(algo="twap", notional_usd="1000000"), dict(algo="twap", notional_usd=1e6, urgency="panic"), dict(algo="twap", notional_usd=1e6, urgency=3),
    dict(algo="twap", notional_usd=1e6, horizon_min=0), dict(algo="twap", notional_usd=1e6, horizon_min=-1),
    dict(algo="twap", notional_usd=1e6, horizon_min=float("nan")), dict(algo="twap", notional_usd=1e6, horizon_min=float("inf")),
    dict(algo="twap", notional_usd=1e6, horizon_min=10_081), dict(algo="twap", notional_usd=1e6, asset="DOGE"),
])
def test_estimator_refuses_bad_inputs_instead_of_clamping_or_returning_nan(kwargs):
    with pytest.raises(ValueError):
        SDK.estimate_execution_algo(**kwargs)


def test_estimator_boundaries_are_inclusive_and_always_finite():
    for notional in (10_000, 25_000_000):
        for horizon in (0.001, 7 * 1440):
            for algo in SDK.ALGO_IDS:
                for urgency in ("passive", "balanced", "aggressive"):
                    for asset in ("BTC", "ETH", "SOL", "HYPE"):
                        _strict_json(SDK.estimate_execution_algo(algo, notional, urgency, horizon, asset))


# ===================================================================================================== lp_monthly_report
def _gm(**over):
    gm = {"provenance_tier": "PAPER_SHADOW_ONLY", "mainnet_armed": False, "forward_tick": {}, "verified_study": {},
          "forward_paper_book": {"available": False}, "independent_multi_stack": {}, "execution_roi_monitor": {}, "multi_venue_router": {}}
    gm.update(over)
    return gm


@pytest.fixture
def lp_cockpit(monkeypatch):
    box = {"gm": _gm()}
    monkeypatch.setattr(A2, "_load_grand_main_live_cockpit", lambda *a, **k: box["gm"])
    return box


ADDR = "0x" + "ab" * 20
KEY64 = "0x" + "cd" * 32
SHA64 = "e" * 64


def test_lp_scrubber_masks_addresses_and_withholds_paths():
    s = LP.scrub_text(f"a {ADDR} k {KEY64} w C:\\Users\\User\\apex\\state\\x.json r state/app/brand.json u /Users/me/.ssh/id <apex>/state/y ok estate/zz")
    assert ADDR not in s and KEY64 not in s and "0xabab\u2026abab" in s and "0xcdcd\u2026cdcd" in s
    for leak in ("C:\\", "state/app", "/Users/", "<apex>", "brand.json", "id_rsa"):
        assert leak not in s
    assert s.count(LP.PATH_WITHHELD) == 4 and "estate/zz" in s              # `estate/` is not `state/`
    assert LP.scrub_text(None) == "" and LP.scrub_text(float("nan")) == "nan"
    # URLs are intentionally withheld by LP.scrub_text while non-URL slash ratios / CSS tokens stay intact
    assert LP.scrub_text("12/34 font:14px/1.5 https://example.com/a") == "12/34 font:14px/1.5 [url withheld]"


def test_lp_statement_and_csv_leak_no_address_secret_or_internal_path(tmp_path, lp_cockpit):
    lp_cockpit["gm"] = _gm(
        forward_tick={"ledger_head_sha16": "abcdef0123456789"},
        independent_multi_stack={"stacks": [{"code": "S1", "name": f"Pod {ADDR}", "venues": [KEY64, "hyperliquid"],
                                             "status": "C:\\Users\\User\\apex-trading-system\\state\\run.ps1", "pm_scale_str": "1.0",
                                             "avg_sleeve_sharpe": 1.1, "scaled_pnl_usd": "1500.00"}],
                                 "same_account_netting": {"netting_compression_pct": 40.0}},
        multi_venue_router={"plan_sha256": SHA64, "venue_summary": [{"venue": "hl state/app/brand.json", "planned_notional_usd": "1000",
                                                                     "margin_util_pct": 10, "margin_cap_pct": 50}]},
        verified_study={"real_historical_market_data": True, "cagr_pct": 12.5, "days": 300, "sharpe": 1.4})
    html = LP.render_monthly_lp_html(tmp_path)
    csv_text = json.dumps(LP.build_monthly_lp_csv_rows(tmp_path))
    for blob in (html, csv_text):
        assert ADDR not in blob and KEY64 not in blob
        assert "0xabab\u2026abab" in blob or "0xabab\\u2026abab" in blob
        for leak in ("C:\\\\Users", "C:\\Users", "state/app", "state\\", "run.ps1", "brand.json", str(tmp_path)):
            assert leak not in blob, leak
    assert LP.PATH_WITHHELD in html


def test_lp_provenance_header_and_study_note_never_claim_real_data_unconfirmed(tmp_path, lp_cockpit):
    lp_cockpit["gm"] = _gm(verified_study={"cagr_pct": 10.0, "days": 100})
    html = LP.render_monthly_lp_html(tmp_path)
    assert "data origin not confirmed as real-PC" in html and "Data provenance: NOT_ON_DISK" in html
    lp_cockpit["gm"] = _gm(verified_study={"cagr_pct": 10.0, "days": 100, "real_historical_market_data": True})
    html = LP.render_monthly_lp_html(tmp_path)
    assert "no-mid-fill simulation on real-PC data" in html and "study: REAL_PC_DATA" in html
    lp_cockpit["gm"] = _gm(verified_study={"cagr_pct": 10.0, "days": 100, "real_historical_market_data": "true"})   # a string is not a yes
    assert "data origin not confirmed as real-PC" in LP.render_monthly_lp_html(tmp_path)


def _cherry(origin="LOCAL_REAL_PARQUET", **over):
    def pf(pid, label, oos, cagr, dd, stress, tradeable, tag=None, verdict="OOS_POSITIVE_BUT_NOT_YET_PROMOTABLE"):
        return {"portfolio_id": pid, "label": label, "oos_sharpe": oos, "full_sharpe": oos, "cagr_pct": cagr, "max_dd_pct": dd,
                "cost_stress_2x_sharpe": stress, "tradeable_oos_verified": tradeable, "in_sample_tag": tag, "verdict": verdict}
    doc = {"schema": "apex.max_profit_cherry_pick.v1", "paper_shadow_only": True, "live_order_capable": False, "as_of_ms": 1_795_000_000_000,
           "snapshot_sha256": "a1" * 32, "data_origin": origin,
           "window": {"oos_start_utc": "2024-04-03T00:00:00Z", "oos_end_utc": "2026-10-01T00:00:00Z", "oos_days": 911, "fold_count": 16,
                      "purge_days": 5},
           "portfolios": {
               "P2_OOS_CHERRY_PICKED_ALPHA_1X": pf("P2_OOS_CHERRY_PICKED_ALPHA_1X", "Causal OOS Cherry-Picked Alpha", "1.2972", "5.85", "4.50",
                                                    "0.5795", True),
               "P5_INSAMPLE_ORACLE_CHERRY_PICK": pf("P5_INSAMPLE_ORACLE_CHERRY_PICK", "In-Sample Oracle (UPPER BOUND)", "3.5237", "12.58", "2.77",
                                                    "2.40", False, tag="IN_SAMPLE_UPPER_BOUND", verdict="IN_SAMPLE_UPPER_BOUND_NOT_TRADEABLE")},
           "overfit_audit": {"honest_promotion_verdict": "OOS_POSITIVE_BUT_NOT_YET_PROMOTABLE", "firm_trial_dsr": "0.0172", "cscv_pbo": "0.0000",
                             "oos_retention_ratio": "0.3681", "effective_trials_total": 345}}
    doc.update(over)
    return doc


def _ledger(origin="LOCAL_PARQUET", **over):
    doc = {"schema": "apex.strategy_performance_ledger.v1", "paper_shadow_only": True, "live_order_capable": False, "as_of_ms": 1_795_000_000_000,
           "snapshot_sha256": "b2" * 32, "data_origin": origin,
           "summary": {"row_count": 167, "rows_with_numeric_sharpe": 10, "by_data_provenance": {"REAL_PARQUET_WALKFORWARD": 9, "LIVE_PAPER_TAPE": 24}},
           "strategy_rows": []}
    doc.update(over)
    return doc


def _put(root: Path, name: str, doc: Any) -> None:
    (root / "state").mkdir(parents=True, exist_ok=True)
    (root / "state" / name).write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")


def test_lp_without_evidence_files_says_so_and_invents_no_oos_figure(tmp_path, lp_cockpit):
    html = LP.render_monthly_lp_html(tmp_path)
    assert "data-lp-oos" in html and "not on disk for this statement" in html and "none are estimated" in html
    assert "OOS Sharpe" not in html and "<tbody></tbody>" not in html.split("data-lp-oos")[1]
    rows = [r for r in LP.build_monthly_lp_csv_rows(tmp_path) if r["section"] == "OOS_EVIDENCE"]
    assert len(rows) == 1 and rows[0]["value"] == "NOT_ON_DISK" and rows[0]["provenance"] == "NOT_ON_DISK" and rows[0]["audit_hash"] == ""
    assert LP._collect_oos_evidence(tmp_path)["available"] is False


def test_lp_real_pc_evidence_is_shown_with_provenance_hash_and_the_oracle_flagged(tmp_path, lp_cockpit):
    _put(tmp_path, "max_profit_cherry_pick.json", _cherry())
    _put(tmp_path, "strategy_performance_ledger.json", _ledger())
    html = LP.render_monthly_lp_html(tmp_path)
    card = html.split("data-lp-oos='1'")[1].split("</section>")[0]
    assert "Provenance: <span class='mono accent'>REAL_PC_DATA</span>" in card
    assert "Causal OOS Cherry-Picked Alpha" in card and ">1.30<" in card and "+5.85%" in card and "-4.50%" in card and ">0.58<" in card
    assert "NO: in-sample upper bound" in card and "IN_SAMPLE_UPPER_BOUND_NOT_TRADEABLE" in card
    assert "2024-04-03" in card and "911 OOS days" in card and "16 purged walk-forward folds" in card
    assert "a1a1a1a1a1a1" in card and "b2b2b2b2b2b2" in card and "a1" * 32 not in html           # only the 12-char prefix is shown
    assert "167 rows" in card and "firm-trial DSR 0.0172" in card
    assert card.count("<tr>") == 3 and "No monthly return table is printed" in card                # header + two portfolios in = two rows out, no invented month
    rows = [r for r in LP.build_monthly_lp_csv_rows(tmp_path) if r["section"] == "OOS_EVIDENCE"]
    by = {(r["item"], r["metric"]): r for r in rows}
    sharpe = by[("Causal OOS Cherry-Picked Alpha", "OOS Sharpe")]
    assert (sharpe["value"], sharpe["provenance"], sharpe["audit_hash"]) == ("1.2972", "REAL_PC_DATA:LOCAL_REAL_PARQUET", "a1a1a1a1a1a1")
    assert by[("In-Sample Oracle (UPPER BOUND)", "Tradeable OOS")]["value"] == "NO"
    assert by[("Overfit audit", "Honest promotion verdict")]["value"] == "OOS_POSITIVE_BUT_NOT_YET_PROMOTABLE"
    assert all(r["provenance"] and r["audit_hash"] for r in rows if r["value"] != "" and r["item"] != "Causal OOS evidence files")


@pytest.mark.parametrize("cherry_origin,ledger_origin,expected", [
    ("LOCAL_REAL_PARQUET", "LOCAL_PARQUET", "REAL_PC_DATA"),
    ("CI_DETERMINISTIC_BENCHMARK", "offline_sample", "OFFLINE_MODEL"),
    ("LOCAL_REAL_PARQUET", "CI_DETERMINISTIC_BENCHMARK", "MIXED_REAL_AND_OFFLINE"),
    ("MIXED_LOCAL_REAL_AND_CI_BENCHMARK", "MIXED_LOCAL_REAL_AND_CI_BENCHMARK", "MIXED_REAL_AND_OFFLINE"),
    ("LOCAL_DATA_INSUFFICIENT_FAIL_CLOSED", "LOCAL_DATA_INSUFFICIENT_FAIL_CLOSED", "INSUFFICIENT_DATA"),
])
def test_lp_provenance_classes_never_promote_offline_model_to_real_data(tmp_path, lp_cockpit, cherry_origin, ledger_origin, expected):
    _put(tmp_path, "max_profit_cherry_pick.json", _cherry(cherry_origin))
    _put(tmp_path, "strategy_performance_ledger.json", _ledger(ledger_origin))
    ev = LP._collect_oos_evidence(tmp_path)
    assert ev["provenance"] == expected
    html = LP.render_monthly_lp_html(tmp_path)
    assert f"Data provenance: {expected}" in html
    card = html.split("data-lp-oos='1'")[1].split("</h2>")[0]
    assert f"Provenance: <span class='mono accent'>{expected}</span>" in card
    assert ("REAL_PC_DATA" in card) == (expected == "REAL_PC_DATA")             # a model or mixed source never wears the real-data label


def test_lp_single_available_source_carries_its_own_class(tmp_path, lp_cockpit):
    _put(tmp_path, "strategy_performance_ledger.json", _ledger("CI_DETERMINISTIC_BENCHMARK"))
    ev = LP._collect_oos_evidence(tmp_path)
    assert ev["provenance"] == "OFFLINE_MODEL" and ev["cherry_pick"]["available"] is False and ev["ledger"]["available"] is True
    assert LP.classify_origin("anything-else") == "UNCLASSIFIED" and LP.classify_origin(None) == "UNCLASSIFIED"
    assert LP.classify_origin("local_verified") == "REAL_PC_DATA"


@pytest.mark.parametrize("bad", [
    "{not json", "[]", json.dumps(_cherry(schema="apex.something.else")), json.dumps(_cherry(live_order_capable=True)),
    json.dumps(_cherry(paper_shadow_only=False)), "",
])
def test_lp_invalid_or_live_capable_evidence_is_treated_as_missing(tmp_path, lp_cockpit, bad):
    _put(tmp_path, "max_profit_cherry_pick.json", bad)
    ev = LP._collect_oos_evidence(tmp_path)
    assert ev["available"] is False and ev["provenance"] == "NOT_ON_DISK"
    assert "not on disk for this statement" in LP.render_monthly_lp_html(tmp_path)


def test_lp_missing_metrics_stay_blank_never_zero(tmp_path, lp_cockpit):
    doc = _cherry()
    doc["portfolios"]["P2_OOS_CHERRY_PICKED_ALPHA_1X"].update(oos_sharpe=None, cagr_pct="not-a-number", max_dd_pct=None, cost_stress_2x_sharpe=None)
    _put(tmp_path, "max_profit_cherry_pick.json", doc)
    rows = {(r["item"], r["metric"]): r for r in LP.build_monthly_lp_csv_rows(tmp_path) if r["section"] == "OOS_EVIDENCE"}
    for metric in ("OOS Sharpe", "CAGR (%)", "Max DD (%)", "2x-Cost Sharpe"):
        r = rows[("Causal OOS Cherry-Picked Alpha", metric)]
        assert r["value"] == "" and r["provenance"] == "" and r["audit_hash"] == ""
    card = LP.render_monthly_lp_html(tmp_path).split("data-lp-oos='1'")[1]
    assert "<td class='n'>\u2014</td>" in card


def test_lp_statement_hash_covers_the_evidence(tmp_path, lp_cockpit):
    a = LP._collect_lp_snapshot(tmp_path)["statement_sha256"]
    _put(tmp_path, "max_profit_cherry_pick.json", _cherry())
    assert LP._collect_lp_snapshot(tmp_path)["oos_evidence"]["available"] is True
    assert a != LP._collect_lp_snapshot(tmp_path)["statement_sha256"]


def test_lp_oos_card_never_emits_a_value_div_so_the_no_data_kpi_contract_holds(tmp_path, lp_cockpit):
    import re
    html = LP.render_monthly_lp_html(tmp_path)
    kpis = re.findall(r'<div class="val[^"]*">([^<]*)</div>', html)
    assert kpis and all(v == "\u2014" or v.startswith("\u2014 /") for v in kpis), kpis
    assert "Verified" not in html


# ===================================================================================================== analytics_pro
NAN, INF = float("nan"), float("inf")
IDX = pd.date_range("2026-01-01", periods=6, freq="D")
DEGENERATE: Dict[str, Any] = {
    "none": None, "empty_list": [], "empty_series": pd.Series(dtype=float), "empty_df": pd.DataFrame(), "str": "abc", "bytes": b"123", "int": 5, "float": 0.1,
    "empty_dict": {}, "all_nan": [NAN, NAN, NAN], "all_inf": [INF, -INF], "one": [0.01], "two_same": [0.01, 0.01], "zeros": [0.0] * 10,
    "wipeout": [0.1, -1.0, 0.5, 0.2], "below_wipeout": [0.1, -5.0, 0.2], "huge": [1e308, 1e308, -1e308], "tiny": [1e-320, -1e-320, 1e-320],
    "mixed": [0.01, "x", None, 0.02, True], "bools": [True, False, True], "objects": [object(), object()],
    "df_text": pd.DataFrame({"a": ["x", "y"]}), "df_two_cols": pd.DataFrame({"a": [0.01, 0.02, -0.01], "b": [0.0, 0.01, 0.02]}),
    "dup_dates": pd.Series([0.01, 0.02, -0.01], index=pd.to_datetime(["2026-01-01"] * 3)),
    "tz_aware": pd.Series([0.01, -0.02, 0.03], index=pd.date_range("2026-01-01", periods=3, tz="US/Pacific")),
    "nat_label": pd.Series([0.01, 0.02, 0.03], index=pd.to_datetime(["2026-01-01", None, "2026-01-03"])),
    "all_nat": pd.Series([0.01, 0.02], index=pd.to_datetime([None, None])),
    "bad_date_key": {"2026-01-01": 0.01, "2026-01-02": -0.02, "bad": 0.1},
    "np_0d": np.array(0.01), "np_2d_ambiguous": np.array([[0.01, 0.02], [0.03, 0.04]]), "np_column": np.array([[0.01], [0.02], [-0.01]]),
    "np_empty": np.array([]), "period_index": pd.Series([0.01, 0.02], index=pd.period_range("2026-01", periods=2, freq="M")),
    "generator": (x for x in [0.01, -0.01, 0.02]),
}


@pytest.mark.parametrize("name", list(DEGENERATE))
def test_analytics_pro_never_crashes_warns_or_emits_nan_inf(name):
    def fresh():
        v = DEGENERATE[name]
        return list(v) if inspect.isgenerator(v) else v
    with warnings.catch_warnings():
        warnings.simplefilter("error")                                         # an overflow RuntimeWarning is a failure here
        for fn in (AP.portfolio_metrics, AP.monthly_return_matrix, AP.underwater_series):
            _strict_json(fn(fresh()))
        _strict_json(AP.portfolio_metrics(fresh(), benchmark_returns=[0.01, -0.02, 0.03]))
        _strict_json(AP.portfolio_metrics([0.01, -0.02, 0.03, 0.01], benchmark_returns=fresh()))
        _strict_json([float(x) for x in AP.equity_to_returns(fresh()).tolist()])
        _strict_json(AP.correlation_matrix({"a": fresh(), "b": [0.01, 0.02, 0.03]}))
    m = AP.portfolio_metrics(fresh())
    assert set(m) == set(AP.METRIC_KEYS)


def test_analytics_pro_degenerate_series_report_undefined_not_zero():
    m = AP.portfolio_metrics([0.0] * 10)
    assert m["days"] == 10 and m["sharpe"] is None and m["sortino"] is None and m["calmar"] is None and m["profit_factor"] is None
    assert m["max_dd"] == 0.0 and m["win_rate"] == 0.0 and m["ann_vol"] == 0.0
    one = AP.portfolio_metrics([0.02])
    assert one["days"] == 1 and one["cagr"] is None and one["sharpe"] is None and one["best_day"] == 0.02
    empty = AP.portfolio_metrics([])
    assert empty["days"] == 0 and all(v is None for k, v in empty.items() if k != "days")
    wipe = AP.portfolio_metrics([0.1, -1.0, 0.5, 0.2])
    assert wipe["cagr"] == -1.0 and wipe["max_dd"] == -1.0 and wipe["current_dd"] == -1.0


def test_analytics_pro_nat_labels_are_dropped_not_fatal():
    s = pd.Series([0.01, 0.02, 0.03], index=pd.to_datetime(["2026-01-01", None, "2026-02-03"]))
    assert AP.portfolio_metrics(s)["days"] == 2
    mm = AP.monthly_return_matrix(s)
    assert [r["year"] for r in mm] == [2026] and mm[0]["months"][1] == pytest.approx(0.01) and mm[0]["months"][2] == pytest.approx(0.03)
    assert mm[0]["months"][3] is None                                        # a month with no data is None, never 0.0
    assert [d for d, _ in AP.underwater_series(s)] == ["2026-01-01", "2026-02-03"]
    assert AP.monthly_return_matrix(DEGENERATE["all_nat"]) == [] and AP.underwater_series(DEGENERATE["all_nat"]) == []


def test_analytics_pro_extreme_parameters_stay_json_safe():
    base = [0.01, -0.02, 0.03, 0.015, -0.01]
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for ppy in (0, -5, NAN, INF, "x", None, 252, 1e308, 1):
            for rf in (NAN, INF, "x", 1e308, -1e308, None, 0.04):
                _strict_json(AP.portfolio_metrics(base, rf_annual=rf, periods_per_year=ppy))
    ok = AP.portfolio_metrics(base)
    assert ok["sharpe"] is not None and math.isfinite(ok["sharpe"]) and ok["days"] == 5


def test_analytics_pro_correlation_edge_cases():
    for sm in (None, {}, [], "x", 5, {"a": None}, {"a": [NAN] * 3, "b": [0.01, 0.02, 0.03]}, {1: [0.1, 0.2, 0.3], "x": None}):
        out = AP.correlation_matrix(sm)
        _strict_json(out)
        assert set(out) == {"names", "matrix", "pairs", "overlap_days"}
    c = AP.correlation_matrix({"a": [0.01, 0.02, 0.03, 0.04], "b": [0.04, 0.03, 0.02, 0.01], "flat": [0.0] * 4})
    assert c["matrix"][0][1] == pytest.approx(-1.0) and c["matrix"][0][2] is None and c["matrix"][2][2] is None


# ===================================================================================================== trading.py (read side)
@pytest.fixture
def desk_dirs(tmp_path, monkeypatch):
    app, execd = tmp_path / "app", tmp_path / "hl_core_exec"
    app.mkdir()
    execd.mkdir()
    monkeypatch.setattr(T.D, "APP", app)
    monkeypatch.setattr(T.D, "EXEC", execd)
    T._STATE_TEXT.clear()
    T._SLIP_MEMO.clear()
    yield app, execd
    T._STATE_TEXT.clear()
    T._SLIP_MEMO.clear()


def _age(path: Path, seconds: float = 120.0, bump: int = 0) -> None:
    """Make a file look settled: modified `seconds` ago (and `bump` ns apart from a previous setting, so signatures differ)."""
    ns = time.time_ns() - int(seconds * 1e9) + bump
    os.utime(path, ns=(ns, ns))


class _ReadCounter:
    def __init__(self, monkeypatch, name: str):
        self.n = 0
        real = Path.read_text

        def counting(p, *a, **k):
            if p.name == name:
                self.n += 1
            return real(p, *a, **k)
        monkeypatch.setattr(Path, "read_text", counting)


def test_jload_cached_has_data_jload_semantics(tmp_path):
    cases = {"dict": '{"a": 1}', "list": "[1, 2]", "scalar": "5", "string": '"x"', "broken": "{not json", "empty": "", "nan_literal": '{"a": NaN}',
             "unicode": '{"k": "caf\u00e9"}'}
    for name, text in cases.items():
        p = tmp_path / f"{name}.json"
        p.write_text(text, encoding="utf-8")
        _age(p)
        T._STATE_TEXT.clear()
        assert repr(T._jload_cached(p)) == repr(T.D.jload(p)), name
    assert T._jload_cached(tmp_path / "missing.json") == {}
    (tmp_path / "bad.json").write_bytes(b"\xff\xfe\x00bad")
    assert T._jload_cached(tmp_path / "bad.json") == T.D.jload(tmp_path / "bad.json") == {}
    assert T._jload_cached(tmp_path) == {}                                     # a directory is unreadable, not an exception


def test_desk_json_is_read_once_while_unchanged_and_again_when_it_changes(desk_dirs, monkeypatch):
    app, _ = desk_dirs
    p = app / "desk.json"
    p.write_text(json.dumps({"testnet_since": "2026-11-16T00:00:00Z"}), encoding="utf-8")
    _age(p)
    counter = _ReadCounter(monkeypatch, "desk.json")
    first = T.track_reset(True)
    for _ in range(25):
        assert T.track_reset(True) == first and T.track_since(True) == first["since"]
        T.track_marks(True)
        T.track_base(True)
    assert counter.n == 1                                                      # 100 reads of the reset record, one disk read
    p.write_text(json.dumps({"testnet_since": "2026-11-17T00:00:00Z", "testnet_baseline_equity": 1234.5}), encoding="utf-8")
    _age(p, 90, bump=7)                                                        # new content AND a new signature
    second = T.track_reset(True)
    assert second["since"] == "2026-11-17T00:00:00Z" and second["explicit"] is True and T.track_base(True) == 1234.5
    assert counter.n == 2


def test_rewrite_inside_the_timestamp_granularity_is_never_served_stale(desk_dirs, monkeypatch):
    """Same size, same inode, modified a moment ago: the racy-timestamp case. Every call must see the newest bytes."""
    app, _ = desk_dirs
    p = app / "desk.json"
    counter = _ReadCounter(monkeypatch, "desk.json")
    seen = []
    for day in range(10, 20):
        p.write_text(json.dumps({"testnet_since": f"2026-11-{day}T00:00:00Z"}), encoding="utf-8")   # identical length every time
        seen.append(T.track_reset(True)["since"])
    assert seen == [f"2026-11-{d}T00:00:00Z" for d in range(10, 20)]
    assert counter.n == 10 and not T._STATE_TEXT                               # a file this fresh is never trusted into the cache


def test_cached_reads_hand_back_independent_objects(desk_dirs):
    app, _ = desk_dirs
    p = app / "desk.json"
    doc = {"testnet_since": "2026-11-16T00:00:00Z", "testnet_baseline_positions": {"BTC": [1.0, 2.0]}}
    p.write_text(json.dumps(doc), encoding="utf-8")
    _age(p)
    a = T._jload_cached(p)
    a["testnet_baseline_positions"]["BTC"][0] = 999.0
    a["injected"] = True
    b = T._jload_cached(p)
    assert b == doc
    assert T.track_marks(True) == {"BTC": (1.0, 2.0)}


def test_cache_is_bounded_and_keyed_by_path(tmp_path):
    T._STATE_TEXT.clear()
    for i in range(T._STATE_CACHE_MAX + 20):
        p = tmp_path / f"f{i}.json"
        p.write_text(json.dumps({"i": i}), encoding="utf-8")
        _age(p)
        assert T._jload_cached(p) == {"i": i}
    assert len(T._STATE_TEXT) <= T._STATE_CACHE_MAX
    T._STATE_TEXT.clear()


def test_mainnet_and_testnet_isolation_of_the_reset_readers(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("mainnet must never read the testnet reset record")
    monkeypatch.setattr(T, "_jload_cached", boom)
    monkeypatch.setattr(T.D, "jload", boom)
    assert T.track_reset(False) == {"since": None, "ms": 0, "explicit": False, "error": None}
    assert T.track_since(False) is None and T.track_marks(False) == {} and T.track_base(False) is None


def test_owner_reset_record_still_does_a_fresh_read_modify_write():
    """reset_record is the one place that writes desk.json: it must keep reading the file fresh, never from the cache."""
    src = inspect.getsource(T.reset_record)
    assert 'D.jload(D.APP / "desk.json")' in src and "_jload_cached" not in src


def test_new_cache_helpers_are_read_only():
    forbidden = ("write_text", "write_bytes", "_write_atomic", "_replace_bytes", "replace_retry", "unlink", "mkdir", "os.replace", "os.remove",
                 "urlopen", "_info(", 'open(')
    for fn in (T._jload_cached, T._file_sig, T._settled, T.testnet_slippage, T._cap_ms):
        src = inspect.getsource(fn)
        assert not any(word in src for word in forbidden), (fn.__name__, [w for w in forbidden if w in src])
    tree = ast.parse(inspect.getsource(T))
    names = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    assert {"_jload_cached", "reset_record", "live_account", "desk"} <= names                # nothing was renamed away


def _journal_line(ran: str, **slip) -> str:
    return json.dumps({"ran": ran, "slippage_bp": slip, "orders": [], "big": "x" * 40}) + "\n"


def _slippage_reference(execd: Path, since: str) -> dict:
    """testnet_slippage as it was before 41-D (no memo): the oracle the cached one must equal."""
    vals = []
    since_ms = T.parse_ms(since) or 0
    for f in execd.glob("*/testnet/journal.jsonl"):
        for j in T._read_since(f, since_ms, lambda j: T.parse_ms(j.get("ran")), fields=("ran", "slippage_bp")):
            vals += [float(v) for v in (j.get("slippage_bp") or {}).values() if isinstance(v, (int, float))]
    vals.sort()
    return {"n": len(vals), "mean_bp": (sum(vals) / len(vals)) if vals else None, "median_bp": vals[len(vals) // 2] if vals else None,
            "worst_bp": max(vals, key=abs) if vals else None}


def test_testnet_slippage_is_memoised_until_a_journal_changes(desk_dirs, monkeypatch):
    _, execd = desk_dirs
    for run, rows in (("stack_a", [("2026-11-20T01:00:00Z", {"BTC": 1.0, "ETH": -2.0}), ("2026-11-21T01:00:00Z", {"SOL": 4.0})]),
                      ("stack_b", [("2026-11-22T01:00:00Z", {"BTC": 0.5}), ("2026-10-01T00:00:00Z", {"OLD": 900.0})])):
        j = execd / run / "testnet" / "journal.jsonl"
        j.parent.mkdir(parents=True)
        j.write_text("".join(_journal_line(t, **s) for t, s in sorted(rows)), encoding="utf-8")
        _age(j, 300)
    since = "2026-11-01T00:00:00Z"
    expected = _slippage_reference(execd, since)
    assert expected["n"] == 4 and expected["worst_bp"] == 4.0
    first = T.testnet_slippage(since)
    assert first == expected
    with monkeypatch.context() as m:                                             # unchanged files: the journals must not be read again
        m.setattr(T, "_read_since", lambda *a, **k: (_ for _ in ()).throw(AssertionError("journals re-read though nothing changed")))
        again = T.testnet_slippage(since)
        assert again == expected
        again["n"] = -1                                                          # a caller's edit must not reach the memo
        assert T.testnet_slippage(since)["n"] == 4
    other = T.testnet_slippage("2026-11-21T12:00:00Z")                           # another `since` is another answer
    assert other == _slippage_reference(execd, "2026-11-21T12:00:00Z") and other["n"] == 1
    j = execd / "stack_a" / "testnet" / "journal.jsonl"
    with open(j, "a", encoding="utf-8") as f:                                    # the runner appends a pass: now (unsettled) mtime
        f.write(_journal_line("2026-11-23T01:00:00Z", BTC=-9.0))
    grown = T.testnet_slippage(since)
    assert grown == _slippage_reference(execd, since) and grown["n"] == 5 and grown["worst_bp"] == -9.0
    assert T.testnet_slippage(since) == grown                                    # still correct while the file is too fresh to memoise


def test_testnet_slippage_empty_and_missing_journals(desk_dirs):
    _, execd = desk_dirs
    assert T.testnet_slippage(None) == {"n": 0, "mean_bp": None, "median_bp": None, "worst_bp": None}
    (execd / "x" / "testnet").mkdir(parents=True)
    (execd / "x" / "testnet" / "journal.jsonl").write_text("not json\n\n{}\n", encoding="utf-8")
    assert T.testnet_slippage("2026-11-01T00:00:00Z")["n"] == 0


T0_MS = int(__import__("datetime").datetime(2026, 11, 18, 2, 11, tzinfo=__import__("datetime").timezone.utc).timestamp() * 1000)


@pytest.mark.parametrize("value,expected", [
    (None, None), (True, None), (False, None), ("", None), ("  ", None), ("abc", None), (0, None), (-5, None), ([], None), ({}, None),
    (float("nan"), None), (float("inf"), None), (-float("inf"), None), ("nan", None), ("inf", None), ("-inf", None), ("Infinity", None),
    ("1e999", None), (1e300, None), (10 ** 30, None), (32_503_680_000_000, None), ("9999-12-31T23:59:59Z", None), ("2026-13-45", None),
    (1_700_000_000, 1_700_000_000_000), (1_700_000_000_000, 1_700_000_000_000), ("1700000000", 1_700_000_000_000),
    ("2026-11-18T02:11:00Z", T0_MS), ("2026-11-18 02:11:00 UTC", T0_MS), ("2026-11-18T10:11:00+0800", T0_MS),
    ("2026-11-18T02:11:00.123456789Z", (T0_MS + 123)),
])
def test_parse_ms_never_raises_on_hostile_input(value, expected):
    assert T.parse_ms(value) == expected


def test_a_hostile_desk_json_cannot_break_the_reset_readers(desk_dirs):
    app, _ = desk_dirs
    p = app / "desk.json"
    for i, since in enumerate(("1e999", "1e300", '"9999-12-31T23:59:59Z"', '"inf"', "true", "[]", "{}", "null")):
        p.write_text('{"testnet_since": %s, "testnet_baseline_equity": 1e999, "testnet_baseline_positions": {"BTC": [1e999, 2], "ETH": [1, 1e999], '
                     '"SOL": [3, 4], "X": ["a", 1], "Y": [0, 5]}}' % since, encoding="utf-8")
        _age(p, 100, bump=i + 1)
        r = T.track_reset(True)
        assert r["explicit"] is False and r["since"] == T.TESTNET_SINCE        # an unreadable reset falls back to the built-in date
        assert T.track_base(True) is None and T.track_marks(True) == {}        # and no baseline is trusted with it
    p.write_text('{"testnet_since": "2026-11-16T00:00:00Z", "testnet_baseline_equity": 1e999, "testnet_baseline_positions": '
                 '{"BTC": [1e999, 2], "ETH": [1, 1e999], "SOL": [3, 4], "X": ["a", 1], "Y": [0, 5]}}', encoding="utf-8")
    _age(p, 100, bump=99)
    assert T.track_reset(True)["explicit"] is True
    assert T.track_marks(True) == {"SOL": (3.0, 4.0)}                          # inf/zero/garbage entries dropped, the good one kept
    assert T.track_base(True) is None                                          # an infinite balance is not a balance


def test_stats_and_ledger_edge_cases_do_not_crash():
    empty = T.stats([])
    assert empty["closed"] == 0 and empty["win_rate"] is None and empty["profit_factor"] is None and empty["best"] is None
    allwin = T.stats([{"pnl": 5.0}, {"pnl": 1.0}])
    assert allwin["win_rate"] == 1.0 and allwin["profit_factor"] == float("inf")      # no losses: infinite by definition; the server maps it to null
    led = T.Ledger("t")
    for args in (("t0", "BTC", 1, 0.0, 100.0), ("t0", "BTC", 1, 1.0, 0.0), ("t0", "BTC", 1, -1.0, 100.0)):
        led.fill(*args)                                                         # zero / negative size or price is ignored
    assert led.pos == {} and led.closed == []
    led.fill("t1", "BTC", 1, 2.0, 100.0)
    led.fill("t2", "BTC", -1, 5.0, 110.0)                                       # closes the long and flips short with the remainder
    assert len(led.closed) == 1 and led.closed[0]["pnl"] == pytest.approx(20.0) and led.pos["BTC"]["q"] == pytest.approx(-3.0)
    assert T.is_spot("@107") and T.is_spot("HYPE/USDC") and not T.is_spot("BTC") and not T.is_spot(None)


def test_existing_desk_public_surface_is_unchanged():
    for name in ("desk", "liquidity", "testnet_markets", "mainnet_liquidity", "live_account", "paper_book", "risk_view", "full_stack", "shadow_view",
                 "reset_record", "track_reset", "track_since", "track_marks", "track_base", "testnet_slippage", "strategy_days", "export_rows",
                 "parse_ms", "stats", "Ledger", "TIMINGS", "TESTNET_SINCE", "EPS_USD", "DEPTH_BAND", "book_depth"):
        assert hasattr(T, name), name
    assert list(inspect.signature(T.testnet_slippage).parameters) == ["since"]
    assert list(inspect.signature(T.live_account).parameters) == ["address", "testnet", "info", "label"]

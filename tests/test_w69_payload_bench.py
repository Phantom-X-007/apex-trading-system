"""W69 Control Center payload bench (Pure Lane A): scripts/payload_bench.py measures what a phone and a desktop download to open the
app (wire bytes per request and by type, the service worker's install-time fetches included), offline, on fixture state.

1. Without a browser (these run in Fast Gate): the bench server is the real apex.app.server.App with a counting writer, and the
   bytes it counts are exactly the bytes a client reads (status line, headers, gzip body), over plain HTTP and over the throwaway
   TLS wrapper whose key the bench pins for Chromium; /api/ reads answer fixture JSON from a temporary folder; the viewer and
   OWNER_ONLY 403 path and the API's no-store answers are the server's own and unchanged; classification and totals are exact.
2. With Playwright (skipped where it is not installed, as in CI): one cold load, repeat visit and offline open of the phone page
   matches the server's count against Chromium's CDP encodedDataLength and has no console error or failed request.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import socket
import ssl
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import payload_bench as PB  # noqa: E402

from apex.app import remote as R  # noqa: E402
from apex.app import server as S  # noqa: E402
from apex.app import version as V  # noqa: E402
from scripts import check_lane_guard as LG  # noqa: E402


@pytest.fixture()
def bench(tmp_path, monkeypatch):
    """The bench's fixture folder and module patches (undone by monkeypatch), a plain server and a TLS one."""
    stop = threading.Event()
    answers, tick = PB.fixture_answers(V.VERSION), PB.fixture_tick(V.VERSION)
    root = PB.make_fixture_root(tmp_path / "root")
    errors = PB.patch_app_modules(root, answers, tick, stop, monkeypatch.setattr)
    cp, kp, spki = PB.self_signed(tmp_path)
    plain, tls = PB.BenchServer(answers, None), PB.BenchServer(answers, (cp, kp))
    try:
        yield {"plain": plain, "tls": tls, "cert": cp, "spki": spki, "root": root, "errors": errors}
    finally:
        stop.set()
        plain.close()
        tls.close()


def _raw_get(server: PB.BenchServer, path: str, headers: dict, cafile: Path | None = None) -> bytes:
    """One HTTP/1.1 GET over a raw socket; everything the server wrote, as read."""
    host, port = "127.0.0.1", int(server.base.rsplit(":", 1)[1])
    sock = socket.create_connection((host, port), timeout=10)
    if cafile is not None:
        ctx = ssl.create_default_context(cafile=str(cafile))
        sock = ctx.wrap_socket(sock, server_hostname=host)
    hdr = "".join(f"{k}: {v}\r\n" for k, v in {"Host": f"{host}:{port}", "Connection": "close", **headers}.items())
    sock.sendall(f"GET {path} HTTP/1.1\r\n{hdr}\r\n".encode("ascii"))
    chunks = []
    while True:
        try:
            b = sock.recv(65536)
        except (ConnectionResetError, ssl.SSLEOFError):
            break
        if not b:
            break
        chunks.append(b)
    sock.close()
    return b"".join(chunks)


def _split(raw: bytes) -> tuple[int, dict, bytes]:
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    hdrs = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:])}
    return int(lines[0].split()[1]), hdrs, body


def _row(server: PB.BenchServer, path: str) -> dict:
    rows = [r for r in server.log.since(0) if r.get("path") == path]
    assert rows, path
    return rows[-1]


def _wait_finished(server: PB.BenchServer, path: str) -> dict:
    for _ in range(100):
        row = _row(server, path)
        if row.get("t1") is not None:
            return row
        threading.Event().wait(0.02)
    raise AssertionError(f"{path} never finished")


# ------------------------------------------------------------------------------------------------ 1. the wire count (no browser)
@pytest.mark.parametrize("scheme", ["plain", "tls"])
def test_counted_bytes_are_exactly_what_the_client_reads(bench, scheme):
    srv, ca = bench[scheme], (bench["cert"] if scheme == "tls" else None)
    cookie = {"Cookie": f"{srv.cookie}={PB.TOKEN}", "Accept-Encoding": "gzip"}
    raw = _raw_get(srv, "/v2/", cookie, ca)
    code, hdrs, body = _split(raw)
    assert code == 200 and hdrs["content-type"].startswith("text/html") and hdrs["content-encoding"] == "gzip"
    assert b'name="apex-token"' in gzip.decompress(body)                  # the real page, rendered by the real _page()
    row = _wait_finished(srv, "/v2/")
    assert row["bytes"] == len(raw) and row["status"] == 200 and row["enc"] == "gzip"
    assert PB.classify(row["ctype"], "/v2/") == "html" and PB.origin_of(row) == "page"

    png = "/static/icons/apex-four-vane-192.png"
    raw = _raw_get(srv, png, {}, ca)
    code, hdrs, body = _split(raw)
    assert code == 200 and hdrs["content-type"] == "image/png" and body == (ROOT / "apex/app/static/icons/apex-four-vane-192.png").read_bytes()
    assert _wait_finished(srv, png)["bytes"] == len(raw)

    raw = _raw_get(srv, "/static/bg/apex-bg-1.jpg", {}, ca)              # not in server.py STATIC_SUFFIXES: counted as the 404 it is
    assert _split(raw)[0] == 404 and _wait_finished(srv, "/static/bg/apex-bg-1.jpg")["bytes"] == len(raw)


def test_api_reads_answer_fixtures_with_no_store_and_never_reach_real_state(bench):
    srv = bench["plain"]
    raw = _raw_get(srv, "/api/overview", {"X-APEX-Token": PB.TOKEN})
    code, hdrs, body = _split(raw)
    assert code == 200 and hdrs["cache-control"] == "no-store"
    assert json.loads(body)["version"] == V.VERSION and json.loads(body)["testnet"]["equity_source"] == "runner"
    code, _, body = _split(_raw_get(srv, "/api/candles?coin=BTC", {"X-APEX-Token": PB.TOKEN}))
    assert code == 200 and json.loads(body)["source"] == "payload bench fixture"
    from apex.app import data as D
    assert D.ROOT == bench["root"] and str(D.STATE).startswith(str(bench["root"]))
    assert bench["errors"] == []


def test_owner_only_reads_stay_403_for_a_team_link_and_401_without_a_token(bench):
    srv = bench["plain"]
    R.add_viewer("Payload bench reviewer")
    viewer = R.viewers()[0]["token"]
    for path in S.OWNER_ONLY:
        code, hdrs, _ = _split(_raw_get(srv, path, {"X-APEX-Token": viewer}))
        assert code == 403 and hdrs["cache-control"] == "no-store", path
    assert _split(_raw_get(srv, "/api/overview", {}))[0] == 401
    assert _split(_raw_get(srv, "/api/admin/control-plane", {"X-APEX-Token": PB.TOKEN}))[0] == 200


def test_the_pinned_key_is_the_served_certificate_key(bench):
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    cert = x509.load_pem_x509_certificate(bench["cert"].read_bytes())
    spki = cert.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    assert bench["spki"] == base64.b64encode(hashlib.sha256(spki).digest()).decode("ascii")
    host, port = "127.0.0.1", int(bench["tls"].base.rsplit(":", 1)[1])
    with socket.create_connection((host, port), timeout=10) as raw:
        with ssl.create_default_context(cafile=str(bench["cert"])).wrap_socket(raw, server_hostname=host) as s:
            assert s.getpeercert(binary_form=True) == cert.public_bytes(serialization.Encoding.DER)


def test_classification_and_summary_arithmetic():
    rows = [
        {"path": "/v2/", "ctype": "text/html; charset=utf-8", "bytes": 100, "status": 200, "dest": "document"},
        {"path": "/v2/app.js?v=1", "ctype": "text/javascript; charset=utf-8", "bytes": 50, "status": 200, "dest": "script"},
        {"path": "/v2/app.js", "ctype": "text/javascript; charset=utf-8", "bytes": 49, "status": 200, "dest": "empty"},
        {"path": "/static/art/a.png", "ctype": "image/png", "bytes": 1000, "status": 200, "dest": "empty"},
        {"path": "/static/art/b.webp", "ctype": "image/webp", "bytes": 10, "status": 200, "dest": "image"},
        {"path": "/v2/fonts/x.woff2?v=1", "ctype": "font/woff2", "bytes": 7, "status": 200, "dest": "font"},
        {"path": "/sw.js", "ctype": "text/javascript; charset=utf-8", "bytes": 5, "status": 200, "dest": "serviceworker", "sw": "script"},
        {"path": "/api/overview", "ctype": "application/json; charset=utf-8", "bytes": 3, "status": 200, "dest": "empty"},
        {"path": "/api/stream", "ctype": "text/event-stream; charset=utf-8", "bytes": 2, "status": 200, "dest": "empty"},
        {"path": "/static/bg/x.jpg", "ctype": "text/plain", "bytes": 1, "status": 404, "dest": "image"},
    ]
    s = PB.summarize(rows)
    assert s["bytes"] == sum(r["bytes"] for r in rows) == sum(v["bytes"] for v in s["by_type"].values())
    assert s["requests"] == 10 and s["static_bytes"] == s["bytes"] - 5
    assert {t: v["bytes"] for t, v in s["by_type"].items()} == {"html": 100, "js": 104, "css": 0, "image": 1010, "font": 7, "json": 3, "sse": 2, "other": 1}
    assert s["by_origin"] == {"page": {"bytes": 173, "count": 7}, "sw-fetch": {"bytes": 1049, "count": 2}, "sw-script": {"bytes": 5, "count": 1}}
    assert [f["path"] for f in s["failed"]] == ["/static/bg/x.jpg"]


def test_compare_masks_only_the_app_version_label():
    sig = {"app_version": "26.9.1", "text": "APEX Terminal · v26.9.1 · fonts v5.3.0", "controls": [["a", "#/x", "", "", "V26.9.1 notes", 0, 1]]}
    out = PB._versionless(sig)
    assert out["text"] == "APEX Terminal · v<VERSION> · fonts v5.3.0" and out["controls"][0][4] == "V<VERSION> notes"
    old = PB._versionless({"text": "APEX Terminal · v26.9.0 ok 1.5 x2.3.4", "controls": []})   # a capture from before app_version
    assert old["text"] == "APEX Terminal · <VERSION> ok 1.5 x2.3.4"


def test_fixtures_are_deterministic_json_and_the_bench_is_lane_a():
    a, b = PB.fixture_answers("1.2.3"), PB.fixture_answers("1.2.3")
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True) and json.dumps(PB.fixture_tick("1.2.3"))
    assert set(PB.WORKSPACES.values()) <= {"#/home", "#/home/neural", "#/trade/positions", "#/strategies/stacks", "#/risk/limits",
                                           "#/treasury/venues", "#/admin", "#/system/status"}
    app_js = (ROOT / "apex/app/static/v2/app.js").read_text(encoding="utf-8")
    for href in PB.WORKSPACES.values():                                    # the sweep follows v2/app.js WORKSPACES
        assert f'href: "{href}"' in app_js, href
    res = LG.evaluate_paths(["scripts/payload_bench.py", "tests/test_w69_payload_bench.py"])
    assert res["ok"] and res["verdict"] == "PASS_LANE_A" and res["lane_b_files"] == []
    src = (ROOT / "scripts/payload_bench.py").read_text(encoding="utf-8")
    assert "apex.live" not in src and "8765" not in src                    # never the owner's app, never a live module


# ------------------------------------------------------------------------------------------------ 2. one real cold load (browser)
def test_playwright_phone_cold_repeat_and_offline_are_measured(monkeypatch):
    pytest.importorskip("playwright.sync_api")
    with PB.Harness(monkeypatch.setattr) as h:
        case = PB.run_case(h.browser, h.phone, "prime", "#/home", PB.MOBILE, repeat=True, throttle=False, offline=True)
        assert h.server_errors == []
    cold, rep = case["cold"], case["repeat"]
    assert cold["errors"] == [] and cold["failed"] == [] and cold["csp"] == [] and cold["overflow"] <= 0
    assert cold["sw_active"] is True and cold["view_text"] > 0
    assert cold["bytes"] == sum(v["bytes"] for v in cold["by_type"].values()) > 0
    page_bytes = cold["by_origin"]["page"]["bytes"]
    assert abs(cold["cdp_page_network_bytes"] - page_bytes) <= 0.01 * page_bytes, (cold["cdp_page_network_bytes"], page_bytes)
    assert rep["errors"] == [], rep["errors"]
    assert rep["bytes"] < cold["bytes"] / 10, (rep["bytes"], rep["files"][:5])   # the HTTP cache works: the pinned key is trusted, not ignored
    assert "can't reach the PC" in case["offline_text"]

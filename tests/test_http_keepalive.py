"""The kept-alive post sends what requests.post sends, keeps no cookies, and survives a server that closes idle connections."""
import http.server
import json
import threading
import urllib.error

import pytest
import requests

from apex import hl_outcomes, http_keepalive as ka


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: list = []
    mode = {"close": False, "status": 200, "cookie": False}

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        _Handler.seen.append({"path": self.path, "body": body, "headers": {k.lower(): v for k, v in self.headers.items()},
                              "port": self.client_address[1]})
        out = json.dumps({"echo": json.loads(body or b"null")}).encode()
        self.send_response(_Handler.mode["status"])
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        if _Handler.mode["cookie"]:
            self.send_header("Set-Cookie", "track=1; Path=/")
        if _Handler.mode["close"]:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(out)
        if _Handler.mode["close"]:
            self.close_connection = True

    def log_message(self, *a):
        pass


@pytest.fixture()
def server():
    _Handler.seen = []
    _Handler.mode = {"close": False, "status": 200, "cookie": False}
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    ka.reset()
    yield f"http://127.0.0.1:{srv.server_address[1]}/info"
    ka.reset()
    srv.shutdown()
    srv.server_close()


def test_same_request_and_answer_as_requests_post(server):
    body = {"type": "candleSnapshot", "req": {"coin": "BTC", "interval": "1h", "startTime": 1, "endTime": 2}}
    a = requests.post(server, json=body, timeout=5)
    b = ka.post(server, json=body, timeout=5)
    assert a.json() == b.json() == {"echo": body}
    x, y = _Handler.seen
    assert x["path"] == y["path"] and x["body"] == y["body"]
    assert x["headers"] == y["headers"]                     # the same bytes go out: method, path, headers and body


def test_one_connection_is_reused(server):
    for i in range(4):
        assert ka.post(server, json={"i": i}, timeout=5).json() == {"echo": {"i": i}}
    assert len({s["port"] for s in _Handler.seen}) == 1


def test_no_cookie_is_sent_back(server):
    _Handler.mode["cookie"] = True
    ka.post(server, json={"a": 1}, timeout=5)
    ka.post(server, json={"a": 2}, timeout=5)
    assert all("cookie" not in s["headers"] for s in _Handler.seen)


def test_a_server_closing_each_connection_still_answers_every_call(server):
    _Handler.mode["close"] = True
    assert [ka.post(server, json={"i": i}, timeout=5).json()["echo"]["i"] for i in range(3)] == [0, 1, 2]


def test_a_stale_pooled_connection_is_sent_again_on_a_new_one(server, monkeypatch):
    ka.post(server, json={"i": 0}, timeout=5)
    calls = []
    real = requests.Session.post

    def stale(self, url, **kw):
        calls.append(url)
        raise requests.ConnectionError("Connection aborted: RemoteDisconnected")
    monkeypatch.setattr(requests.Session, "post", stale)
    monkeypatch.setattr(requests, "post", lambda url, **kw: real(requests.Session(), url, **kw))
    assert ka.post(server, json={"i": 1}, timeout=5).json() == {"echo": {"i": 1}}
    assert len(calls) == 1


def test_a_timeout_is_not_sent_again(monkeypatch):
    sent = []

    def slow(self, url, **kw):
        sent.append(url)
        raise requests.ConnectTimeout("timed out")
    monkeypatch.setattr(requests.Session, "post", slow)
    monkeypatch.setattr(requests, "post", lambda *a, **k: sent.append("again"))
    with pytest.raises(requests.ConnectTimeout):
        ka.post("http://127.0.0.1:9/info", json={}, timeout=1)
    assert sent == ["http://127.0.0.1:9/info"]


def test_outcome_reads_fail_as_urlopen_did(server, monkeypatch):
    monkeypatch.setattr(hl_outcomes, "API", server)
    assert hl_outcomes._read({"type": "allMids"}) == {"echo": {"type": "allMids"}}
    _Handler.mode["status"] = 500
    with pytest.raises(urllib.error.URLError):
        hl_outcomes._read({"type": "allMids"})
    monkeypatch.setattr(hl_outcomes, "API", "http://127.0.0.1:9/info")          # nothing listens: a connection fault
    with pytest.raises(urllib.error.URLError):
        hl_outcomes._read({"type": "allMids"})


def test_outcome_timeout_is_a_timeout_error(monkeypatch):
    def slow(url, **kw):
        raise requests.ReadTimeout("read timed out")
    monkeypatch.setattr(hl_outcomes.keepalive, "post", slow)
    with pytest.raises(TimeoutError):
        hl_outcomes._read({"type": "allMids"})

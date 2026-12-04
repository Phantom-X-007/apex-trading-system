"""W62 G-2 (Lane B): the public info reads of apex/live/mainnet.py and apex/live/hl_core_exec.py default to http_keepalive.post (one
kept-alive requests.Session per thread) instead of requests.post (a new TCP + TLS connection per read). The armed loops already passed it;
this covers the callers that used the default (readiness from the hourly tick and --check, arm from the app, dry_run, mainnet_mids).

Proved here on a loopback HTTP server (no venue is contacted): every default is http_keepalive.post; a run of info() / mainnet_mids()
reads goes over ONE connection where requests.post opened one per read; the answers are the same; the caller's timeout reaches the
socket unchanged; info()'s own retry rules (429 / 5xx retried with info_retry on, another 4xx raised at once) are unchanged."""
import http.server
import inspect
import json
import threading

import pytest
import requests

from apex import http_keepalive
from apex.live import hl_core_exec as hx
from apex.live import mainnet as mn


class _Server:
    def __init__(self, plan=None):
        self.ports, self.bodies, self.plan = [], [], list(plan or [])
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                outer.bodies.append(json.loads(self.rfile.read(n)))
                outer.ports.append(self.client_address[1])
                code = outer.plan.pop(0) if outer.plan else 200
                data = json.dumps({"BTC": "97000.5", "ETH": "3100.25", "@1": "1"}).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server(monkeypatch):
    s = _Server()
    monkeypatch.setattr(mn, "MAINNET_API", s.url)
    monkeypatch.setattr(hx, "HL_MAINNET_INFO", s.url + "/info")
    monkeypatch.setattr(hx, "_net_down_until", 0.0)
    http_keepalive.reset()
    yield s
    http_keepalive.reset()
    s.close()


def _defaults(fn):
    return [p.default for p in inspect.signature(fn).parameters.values() if p.name == "post"]


def test_every_info_read_defaults_to_the_kept_alive_post():
    fns = [mn.warm_leverage, mn.arm, mn.info, mn.account_read, mn.readiness, mn.other_hosts_stops, mn.dry_run, mn.one_pass,
           mn.MainnetVenue.__init__, hx.mainnet_mids]
    for fn in fns:
        assert _defaults(fn) == [http_keepalive.post], fn.__qualname__
    assert mn.INFO_POST is hx.INFO_POST is http_keepalive.post
    src = inspect.getsource(mn) + inspect.getsource(hx)
    assert "post: Callable = requests.post" not in src


def test_info_reads_share_one_connection_and_answer_the_same(server):
    got = [mn.info({"type": "allMids"}) for _ in range(5)] + [hx.mainnet_mids() for _ in range(3)]
    assert len(server.ports) == 8 and len(set(server.ports)) == 1                 # one TCP (and, on the venue, one TLS) connection
    assert got[0] == {"BTC": "97000.5", "ETH": "3100.25", "@1": "1"} and got[5] == {"BTC": 97000.5, "ETH": 3100.25}
    before = list(server.ports)
    cold = [mn.info({"type": "allMids"}, requests.post) for _ in range(3)]        # the old default: a new connection every read
    assert len(set(server.ports[len(before):])) == 3 and cold == got[:3]
    assert server.bodies[0] == {"type": "allMids"}


def test_the_callers_timeout_reaches_the_session_unchanged(server, monkeypatch):
    seen = []
    real = requests.Session.post

    def spy(self, url, **kw):
        seen.append(kw.get("timeout"))
        return real(self, url, **kw)
    monkeypatch.setattr(requests.Session, "post", spy)
    mn.info({"type": "allMids"})
    hx.mainnet_mids()
    assert seen == [15, 15]


def test_info_retry_rules_are_unchanged(server, monkeypatch):
    monkeypatch.setattr(mn, "switch_on", lambda key, cfg=None: key == "info_retry")
    server.plan[:] = [503, 429, 200]
    assert mn.info({"type": "allMids"}, pause=lambda s: None)["BTC"] == "97000.5"
    assert len(server.bodies) == 3
    server.plan[:] = [404]
    with pytest.raises(requests.HTTPError):
        mn.info({"type": "allMids"}, pause=lambda s: None)
    assert len(server.bodies) == 4                                                  # another 4xx is never asked again

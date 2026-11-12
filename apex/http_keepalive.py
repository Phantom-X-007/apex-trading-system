"""requests.post over a kept-alive connection, for the hourly ticks' long runs of public reads.

requests.post opens a new connection for every call: a TCP connect, a TLS handshake and a fresh SSL context that loads the CA bundle,
about 0.2 s here before the request is even sent. A run of several hundred paced reads to the same host pays that hundreds of times.
This keeps one requests.Session per thread and sends the same request on it. What is sent and what comes back are the same:
  - no cookies are kept between calls, as with requests.post, so no answer can depend on an earlier one;
  - a connection the server closed while it sat idle fails with ConnectionError before any answer. That request is then sent once more
    exactly as requests.post would send it, on a new connection, so a stale socket can never turn a good read into a failure.
    A timeout is never re-sent: it is raised as before, so a hung venue costs no more time than it did.
Reads only: nothing here is used to place an order.
"""
from __future__ import annotations

import http.cookiejar
import threading

import requests

_local = threading.local()


def session() -> requests.Session:
    s = getattr(_local, "session", None)
    if s is None:
        s = requests.Session()
        s.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))      # keep none: each call stands alone, as requests.post's own session did
        _local.session = s
    return s


def reset() -> None:
    s = getattr(_local, "session", None)
    _local.session = None
    if s is not None:
        s.close()


def post(url, **kw) -> requests.Response:
    try:
        return session().post(url, **kw)
    except requests.ConnectionError as e:
        reset()
        if isinstance(e, requests.Timeout):
            raise
        return requests.post(url, **kw)


def get(url, **kw) -> requests.Response:
    try:
        return session().get(url, **kw)
    except requests.ConnectionError as e:
        reset()
        if isinstance(e, requests.Timeout):
            raise
        return requests.get(url, **kw)

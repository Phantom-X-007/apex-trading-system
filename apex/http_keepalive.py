"""requests.post over a kept-alive connection, for the hourly ticks' long runs of public reads.

requests.post opens a new connection for every call: a TCP connect, a TLS handshake and a fresh SSL context that loads the CA bundle,
about 0.2 s here before the request is even sent. A run of several hundred paced reads to the same host pays that hundreds of times.
This keeps one requests.Session per thread and sends the same request on it. What is sent and what comes back are the same:
  - no cookies are kept between calls, as with requests.post, so no answer can depend on an earlier one;
  - a connection the server closed while it sat idle fails with ConnectionError before any answer. That request is then sent once more
    exactly as requests.post would send it, on a new connection, so a stale socket can never turn a good read into a failure.
    A timeout is never re-sent: it is raised as before, so a hung venue costs no more time than it did.
  - a connection that sat idle for more than IDLE_MAX_S is not used again: the next call opens a new one, as requests.post always did.
Reads only: nothing here is used to place an order.
"""
from __future__ import annotations

import http.cookiejar
import threading
import time

import requests

# The loops that read through here wake every five minutes (the fast watch) or every hour (the testnet copy), and the PC sleeps between.
# A socket left idle that long can be dead without this end having been told (no FIN after a sleep, or a router that dropped it): the
# next request on it would hang until its timeout, and a timeout is not re-sent. So a connection idle for longer than this is closed
# first. A run of reads is milliseconds to seconds apart and keeps its connection.
IDLE_MAX_S = 30.0

_local = threading.local()


def session() -> requests.Session:
    s = getattr(_local, "session", None)
    now = time.time()                                       # the wall clock: it runs on through a sleep, which a monotonic clock may not
    if s is not None and abs(now - getattr(_local, "used", now)) > IDLE_MAX_S:
        reset()
        s = None
    if s is None:
        s = requests.Session()
        s.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))      # keep none: each call stands alone, as requests.post's own session did
        _local.session = s
    _local.used = now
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

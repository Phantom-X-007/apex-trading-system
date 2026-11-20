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
from email.utils import parsedate_to_datetime
from typing import Optional, Tuple

import requests

# The loops that read through here wake every five minutes (the fast watch) or every hour (the testnet copy), and the PC sleeps between.
# A socket left idle that long can be dead without this end having been told (no FIN after a sleep, or a router that dropped it): the
# next request on it would hang until its timeout, and a timeout is not re-sent. So a connection idle for longer than this is closed
# first. A run of reads is milliseconds to seconds apart and keeps its connection.
IDLE_MAX_S = 30.0
# Dead-peer timeout (audit of 2026-11-20). requests waits for ever on a read with no timeout given: a peer that went away without a FIN
# (a PC asleep, a router that dropped the flow) would hang the loop that asked, with no error, until it was killed. Every caller in APEX
# passes its own timeout today; a call that does not gets this one (seconds to connect, and between bytes of the answer).
DEFAULT_TIMEOUT_S = 30.0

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


def date_of(r) -> Optional[float]:
    """The server's time (epoch seconds) from an answer's Date header, None without one."""
    try:
        d = (getattr(r, "headers", None) or {}).get("Date")
        return parsedate_to_datetime(d).timestamp() if d else None
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


# The server's clock as the last Hyperliquid answer had it: (server epoch s, this PC's epoch s when it came). The hourly clock check
# (hl_status.record_clock) reads it, so measuring the PC's clock costs no request of its own (lane E1, 2026-11-18). Memory only.
_clock: Optional[Tuple[float, float]] = None
CLOCK_FRESH_S = 900.0


def _note(url, r, started: Optional[float] = None):
    """Keeps the server's Date against this PC's clock at the answer: the request's start plus its elapsed time (r.elapsed), not the
    moment Python got round to looking, which a slow body or a busy PC pushes later (review of lane E1)."""
    global _clock
    try:
        if "hyperliquid" in str(url):
            t = date_of(r)
            if t is not None:
                el = getattr(r, "elapsed", None)
                here = (started + el.total_seconds()) if started is not None and el is not None else time.time()
                _clock = (t, here)
    except Exception:
        pass
    return r


def server_clock(max_age_s: float = CLOCK_FRESH_S) -> Optional[float]:
    """Hyperliquid's time now, worked out from the last answer's Date header plus the time since it came; None when there is none this
    fresh. The header is to the second, so this is good to about a second, which is all the 5 s check needs."""
    c = _clock
    if c is None or abs(time.time() - c[1]) > max_age_s:
        return None
    return c[0] + (time.time() - c[1])


def _bounded(kw: dict) -> dict:
    """kw with DEFAULT_TIMEOUT_S where the caller gave no timeout (None included: requests reads it as "wait for ever")."""
    return kw if kw.get("timeout") is not None else {**kw, "timeout": DEFAULT_TIMEOUT_S}


def post(url, **kw) -> requests.Response:
    kw = _bounded(kw)
    t0 = time.time()
    try:
        return _note(url, session().post(url, **kw), t0)
    except requests.ConnectionError as e:
        reset()
        if isinstance(e, requests.Timeout):
            raise
        t0 = time.time()
        return _note(url, requests.post(url, **kw), t0)


def get(url, **kw) -> requests.Response:
    kw = _bounded(kw)
    t0 = time.time()
    try:
        return _note(url, session().get(url, **kw), t0)
    except requests.ConnectionError as e:
        reset()
        if isinstance(e, requests.Timeout):
            raise
        t0 = time.time()
        return _note(url, requests.get(url, **kw), t0)

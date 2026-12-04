"""When this PC's DNS cannot resolve a venue's host name, resolve it another way (2026-11-20).

Why: from 2026-11-17 the PC's resolver failed for hours at a time on api.hyperliquid.xyz ("Failed to resolve ... getaddrinfo failed",
68 times in logs/fund_tick.log by 2026-11-20; the testnet copy's start failed 48 of about 80 hourly passes) while other names resolved and
the exchange itself answered. Every read and every order then failed, so positions sat unmanaged. This leaves the system's own lookup in
charge and steps in only when it fails, for the venues and services APEX needs:

1. the system resolver, as always; every answer it gives is remembered (memory, and state/app/dns_cache.json);
2. on a failure, DNS over HTTPS at Cloudflare (1.1.1.1) and then Google (8.8.8.8), reached by their IP addresses, so no lookup is needed
   to reach them, with their certificates checked;
3. failing both, the last address the system resolver gave for that name.

Safe because TLS still checks the venue's certificate against the host name: an address that is not the venue's fails the handshake, so
the worst a wrong answer can do is fail as the lookup already did. Nothing changes for any other name, or when the resolver works.
Installed by apex/__init__.py in every APEX process except under pytest; APEX_NETFIX=0 turns it off.

Never a way past a block (audit V01, applied 2026-12-04): Indonesia's filter blocks some exchanges by name (Bybit and OKX here, and
Binance's live hosts), and a fallback that resolves them abroad would be how APEX gets past that block. Exchange trading/API domains
(FILTERED) are therefore left out of every fallback here, DNS over HTTPS and the remembered address alike: when the PC's own lookup
fails for them, the lookup fails. Hyperliquid and the data/ops hosts keep the fallback. A FILTERED domain comes back only when the owner
writes state/app/NETFIX_FILTERED_OK naming counsel's written answer ("counsel: <reference>") and listing that domain on its own line;
there is deliberately no environment variable for it. Whether a filter or a flaky resolver is behind a failed lookup:
python -m apex.netfix_check (read-only, never resolves a FILTERED name another way).
"""
from __future__ import annotations

import http.client
import json
import os
import socket
import ssl
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

# Hyperliquid and data/ops hosts: the fallback stays (binance.vision is Binance's public data archive and spot testnet, not its live API).
HOSTS = ("hyperliquid.xyz", "hyperliquid-testnet.xyz", "binance.vision", "healthchecks.io",
         "hc-ping.com", "ntfy.sh", "llama.fi", "defillama.com", "github.com", "githubusercontent.com")
# Exchange trading/API domains a national filter may block: never resolved around the PC's own resolver unless FILTER_OK allows that
# domain (audit V01). Checked on every call, so removing the file takes effect at once.
FILTERED = ("binance.com", "bybit.com", "okx.com", "bytick.com", "binance.us")
FILTER_OK = Path("state/app/NETFIX_FILTERED_OK")
DOH = (("1.1.1.1", "/dns-query?name={name}&type=A"), ("8.8.8.8", "/resolve?name={name}&type=A"))
CACHE = Path("state/app/dns_cache.json")
DOH_TIMEOUT_S = 5.0
LOG = Path("logs/netfix.log")

_orig: Optional[Callable] = None
_lock = threading.Lock()
_mem: Dict[str, dict] = {}
_stats = {"system_failed": 0, "doh": 0, "cache": 0}


def _under(h: str, domains) -> Optional[str]:
    return next((d for d in domains if h == d or h.endswith("." + d)), None)


def filter_ok_domains(path: Optional[Path] = None) -> frozenset:
    """FILTERED domains the owner has cleared in writing. The file must name counsel's written answer on a `counsel:` line and list each
    cleared domain on its own line; anything else (missing, unreadable, no counsel reference, unknown domain) clears nothing."""
    try:
        text = Path(path or FILTER_OK).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return frozenset()
    lines = [ln.split("#", 1)[0].strip() for ln in text.splitlines()]
    if not any(ln.lower().startswith("counsel:") and ln.split(":", 1)[1].strip() for ln in lines):
        return frozenset()
    return frozenset(ln.lower().rstrip(".") for ln in lines if ln.lower().rstrip(".") in FILTERED)


def filtered(host) -> bool:
    """True for an exchange trading/API name the fallback must not resolve another way (not cleared in FILTER_OK)."""
    if not isinstance(host, str) or not host:
        return False
    d = _under(host.lower().rstrip("."), FILTERED)
    return d is not None and d not in filter_ok_domains()


def wanted(host) -> bool:
    if not isinstance(host, str) or not host:
        return False
    h = host.lower().rstrip(".")
    if _under(h, HOSTS):
        return True
    return _under(h, FILTERED) is not None and not filtered(h)


def _note(text: str) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        if LOG.exists() and LOG.stat().st_size > 2_000_000:
            LOG.replace(LOG.with_suffix(".log.1"))
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime()) + text + "\n")
    except OSError:
        pass


def _load() -> Dict[str, dict]:
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def remember(host: str, ips: List[str]) -> None:
    if not ips:
        return
    with _lock:
        old = _mem.get(host) or _load().get(host) or {}
        _mem[host] = {"ips": ips, "at": time.time()}
        if old.get("ips") == ips and time.time() - float(old.get("at") or 0) < 3600:
            return                                       # the file is refreshed at most hourly per name
        try:
            disk = _load()
            disk[host] = _mem[host]
            CACHE.parent.mkdir(parents=True, exist_ok=True)
            tmp = CACHE.with_suffix(".tmp")
            tmp.write_text(json.dumps(disk, indent=1), encoding="utf-8")
            tmp.replace(CACHE)
        except OSError:
            pass


def doh(host: str, servers=DOH, timeout: float = DOH_TIMEOUT_S, connect: Optional[Callable] = None) -> List[str]:
    """A records for host from DNS over HTTPS, reached by IP with its certificate checked. [] when none answers."""
    ctx = ssl.create_default_context()
    for ip, path in servers:
        try:
            if connect is not None:
                body = connect(ip, path.format(name=host))
            else:
                c = http.client.HTTPSConnection(ip, 443, timeout=timeout, context=ctx)
                c.request("GET", path.format(name=host), headers={"accept": "application/dns-json"})
                r = c.getresponse()
                body = r.read().decode("utf-8") if r.status == 200 else ""
                c.close()
            ans = [a["data"] for a in (json.loads(body).get("Answer") or []) if a.get("type") == 1]
            if ans:
                return ans
        except Exception:                                 # any failure: the next server, then the cache
            continue
    return []


def _result(ips: List[str], port, family, type_, proto) -> list:
    st = type_ or socket.SOCK_STREAM
    pr = proto or (socket.IPPROTO_TCP if st == socket.SOCK_STREAM else 0)
    return [(socket.AF_INET, st, pr, "", (ip, int(port or 0))) for ip in ips]


def resolve(host, port, family=0, type=0, proto=0, flags=0, system: Optional[Callable] = None, doh_fn: Callable = doh):
    system = system or _orig or socket.getaddrinfo
    try:
        res = system(host, port, family, type, proto, flags)
        if wanted(host):
            remember(host.lower(), sorted({r[4][0] for r in res if r[0] == socket.AF_INET}))
        return res
    except socket.gaierror as e:
        if not wanted(host) or family not in (0, socket.AF_INET):
            raise
        _stats["system_failed"] += 1
        ips = doh_fn(host)
        if ips:
            _stats["doh"] += 1
            remember(host.lower(), ips)
            _note(f"{host}: system lookup failed ({e}); DNS over HTTPS gave {ips}")
            return _result(ips, port, family, type, proto)
        hit = _mem.get(host.lower()) or _load().get(host.lower())
        if hit and hit.get("ips"):
            _stats["cache"] += 1
            _note(f"{host}: system lookup and DNS over HTTPS failed; using the last address seen, {hit['ips']}")
            return _result(hit["ips"], port, family, type, proto)
        raise


def install() -> bool:
    """Wraps socket.getaddrinfo once in this process. False when off (APEX_NETFIX=0, or under pytest)."""
    global _orig
    if os.environ.get("APEX_NETFIX", "1") == "0" or "pytest" in sys.modules:
        return False
    if _orig is not None:
        return True
    _orig = socket.getaddrinfo

    def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        return resolve(host, port, family, type, proto, flags, system=_orig)
    socket.getaddrinfo = getaddrinfo
    return True


def stats() -> dict:
    return dict(_stats)

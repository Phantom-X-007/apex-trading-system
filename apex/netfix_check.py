"""Read-only PC check: is a failed venue lookup a national filter or a flaky resolver? (audit V01, 2026-12-04)

    python -m apex.netfix_check            # a table
    python -m apex.netfix_check --json     # the same as JSON

For Hyperliquid's hosts (never filtered, so a second opinion is fine) it asks the PC's own resolver several times, asks DNS over HTTPS
once for comparison, and checks with a TLS handshake that the address the PC's resolver gave really serves the venue's certificate.
For the exchange domains netfix leaves out of its fallback (apex.netfix.FILTERED) it asks the PC's own resolver only: it never resolves
them another way and never connects to them. It also counts logs/netfix.log lines per venue. It changes nothing: no resolver setting,
no hosts file, no proxy, no VPN, and it gives no advice to use any of them.

Verdicts:
  OK            the PC's resolver answered every time with an address that serves the venue's certificate
  FLAKY         the PC's resolver failed some of the tries and answered others: a flaky resolver or network, not a filter
  RESOLVER_FAIL the PC's resolver failed every try while the name exists: "name not found" points to a filter, a timeout to an outage
  BLOCK_PAGE    the PC's resolver answered with a known block-page or private address: a filter
  MISMATCH      the PC's resolver answered with an address that does not serve the venue's certificate: most likely a filter
  NO_NETWORK    neither the PC's resolver nor the comparison answered
  RESOLVES / NOT_RESOLVED   a filtered exchange domain (system resolver only)
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import re
import socket
import ssl
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

from . import netfix

HL_HOSTS = ("api.hyperliquid.xyz", "api.hyperliquid-testnet.xyz")
FILTERED_PROBES = ("api.binance.com", "fapi.binance.com", "api.bybit.com", "www.okx.com")
BLOCK_PAGE_IPS = frozenset({"202.3.218.137"})          # Internet Positif sinkhole seen for okx.com here (docs/VENUE_AND_COST_RETRIAGE_2026-11-29.md)
NOT_FOUND_ERRNOS = frozenset({socket.EAI_NONAME, 11001})          # 11001 = WSAHOST_NOT_FOUND on Windows
TRIES = 3


def _system() -> Callable:
    return netfix._orig or socket.getaddrinfo                      # the PC's own resolver, never the fallback


def system_lookup(host: str, system: Optional[Callable] = None) -> dict:
    try:
        res = (system or _system())(host, 443, socket.AF_INET, socket.SOCK_STREAM)
        return {"ok": True, "ips": sorted({r[4][0] for r in res})}
    except socket.gaierror as e:
        return {"ok": False, "errno": e.errno, "error": str(e), "not_found": e.errno in NOT_FOUND_ERRNOS}
    except OSError as e:
        return {"ok": False, "errno": getattr(e, "errno", None), "error": str(e), "not_found": False}


def tls_serves(host: str, ip: str, timeout: float = 5.0) -> bool:
    """True when `ip` completes a TLS handshake whose certificate is valid for `host` (no request is sent)."""
    ctx = ssl.create_default_context()
    try:
        with socket.create_connection((ip, 443), timeout=timeout) as raw, ctx.wrap_socket(raw, server_hostname=host):
            return True
    except (OSError, ssl.SSLError):
        return False


def _odd(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return True
    return ip in BLOCK_PAGE_IPS or a.is_private or a.is_reserved or a.is_loopback or a.is_unspecified or a.is_link_local


def check_hl(host: str, system: Optional[Callable] = None, doh_fn: Callable = netfix.doh, tls_fn: Callable = tls_serves,
             tries: int = TRIES) -> dict:
    if netfix.filtered(host):
        raise ValueError(f"{host} is a filtered exchange domain; check_filtered only")
    looks = [system_lookup(host, system) for _ in range(max(1, tries))]
    good = [x for x in looks if x["ok"]]
    ips = sorted({ip for x in good for ip in x["ips"]})
    out = {"host": host, "kind": "hyperliquid", "tries": len(looks), "answered": len(good), "system_ips": ips,
           "errors": sorted({x["error"] for x in looks if not x["ok"]})}
    if good and len(good) < len(looks):
        out["verdict"] = "FLAKY"
    elif good:
        if any(_odd(ip) for ip in ips):
            out["verdict"] = "BLOCK_PAGE"
        else:
            out["tls_ok"] = {ip: bool(tls_fn(host, ip)) for ip in ips}
            out["verdict"] = "OK" if any(out["tls_ok"].values()) else "MISMATCH"
    else:
        ref = doh_fn(host)
        out["comparison_ips"] = ref
        if not ref:
            out["verdict"] = "NO_NETWORK"
        else:
            out["verdict"] = "RESOLVER_FAIL"
            out["points_to"] = "filter (name not found)" if all(x.get("not_found") for x in looks) else "outage (timeouts)"
    return out


def check_filtered(host: str, system: Optional[Callable] = None) -> dict:
    x = system_lookup(host, system)
    out = {"host": host, "kind": "filtered_exchange", "system_ips": x.get("ips", []), "errors": [] if x["ok"] else [x["error"]],
           "fallback_allowed": not netfix.filtered(host)}
    if x["ok"]:
        out["verdict"] = "BLOCK_PAGE" if any(_odd(ip) for ip in x["ips"]) else "RESOLVES"
    else:
        out["verdict"] = "NOT_RESOLVED"
    return out


def log_counts(log: Optional[Path] = None) -> Dict[str, int]:
    pats = {"hyperliquid": r"hyperliquid", "binance.com": r"binance\.com", "bybit": r"bybit|bytick", "okx": r"okx\.com"}
    try:
        text = Path(log or netfix.LOG).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {k: 0 for k in pats}
    lines = text.splitlines()
    return {k: sum(1 for ln in lines if re.search(p, ln, re.I)) for k, p in pats.items()}


def run(hl_hosts: Sequence[str] = HL_HOSTS, filtered_hosts: Sequence[str] = FILTERED_PROBES, **kw) -> dict:
    sys_fn = kw.get("system")
    return {"hyperliquid": [check_hl(h, system=sys_fn, doh_fn=kw.get("doh_fn", netfix.doh), tls_fn=kw.get("tls_fn", tls_serves))
                            for h in hl_hosts],
            "filtered": [check_filtered(h, system=sys_fn) for h in filtered_hosts],
            "netfix_log_lines": log_counts(kw.get("log"))}


def render(rep: dict) -> List[str]:
    out = ["Hyperliquid (PC resolver x%d, comparison only when it fails):" % TRIES]
    for r in rep["hyperliquid"]:
        extra = f" -> {r['points_to']}" if r.get("points_to") else ""
        out.append(f"  {r['host']:<32} {r['verdict']:<14} answered {r['answered']}/{r['tries']} {r['system_ips']}{extra}")
    out.append("Filtered exchange domains (PC resolver only; netfix never resolves these another way):")
    for r in rep["filtered"]:
        out.append(f"  {r['host']:<32} {r['verdict']:<14} {r['system_ips'] or r['errors']}")
    out.append("logs/netfix.log lines: " + ", ".join(f"{k} {v}" for k, v in rep["netfix_log_lines"].items()))
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m apex.netfix_check", description=__doc__.splitlines()[0])
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    rep = run()
    print(json.dumps(rep, indent=1) if a.json else "\n".join(render(rep)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Audit V01 hard line (2026-12-04): no APEX code or app text advises or performs a way past a national filter or venue block.

A server abroad is for latency on venues the owner may legally use, never for reaching a venue the owner is not eligible for. This scans
the shipped code (apex/, scripts/, the app's static JS) for the advice and fallbacks that used to be there, so they cannot come back
quietly. Mentions that *forbid* a workaround ("never routed around", "geoblock is never worked around") are fine and are not matched.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCANNED = [("apex", "*.py"), ("scripts", "*.py"), ("scripts", "*.ps1"), ("apex/app/static", "*.js")]

FORBIDDEN = [
    r"turn on (the )?VPN",
    r"(use|enable|connect) (a|the) VPN",
    r"DNS to (1\.1\.1\.1|8\.8\.8\.8)",
    r"set the PC'?s DNS",
    r"bypass(es)? (the )?(local )?PC('s)? (OKX )?DNS",
    r"unblocks? local DNS",
    r"fetch (via|from) (the )?Tokyo VPS",
    r"Tokyo VPS mirror",
    r"multi-mirror",
    r"fapi[123]\.binance\.com",
    r"RUN IT FROM THE TOKYO VPS",
    r"run (this|it|\S+\.py) from the (Tokyo )?VPS",
    r"hosts? file (edit|entry)|drivers[\\/]+etc[\\/]+hosts",
]
RX = re.compile("|".join(f"(?:{p})" for p in FORBIDDEN), re.I)


def _files():
    me = Path(__file__).resolve()
    for base, pat in SCANNED:
        for p in (ROOT / base).rglob(pat):
            if p.resolve() != me and "node_modules" not in p.parts:
                yield p


def test_no_circumvention_advice_or_fallback_in_shipped_code():
    hits = []
    for p in _files():
        text = p.read_text(encoding="utf-8", errors="replace")
        for i, line in enumerate(text.splitlines(), 1):
            if RX.search(line):
                hits.append(f"{p.relative_to(ROOT).as_posix()}:{i}: {line.strip()[:160]}")
    assert hits == [], "circumvention advice or fallback found (audit V01):\n" + "\n".join(hits)


def test_the_guard_itself_matches_the_old_wording():
    for old in ("if this stays, set the PC's DNS to 1.1.1.1 or turn on the VPN",
                "Owner: Tokyo VPS (bypasses PC OKX DNS block) + accounts",
                "requires server-side VPS to bypass local PC DNS block",
                "Server-side Tokyo/HK VPS deployment (unblocks local DNS issue)",
                "OKX DNS may be geo-blocked on local PC; fetch from Tokyo VPS.",
                "Add multi-mirror public fallback (fapi1/fapi2/fapi3)",
                "RUN IT FROM THE TOKYO VPS.",
                "the ISP's block page: run this from the VPS",
                "run scripts/fetch_bybit_okx_archives.py from the VPS"):
        assert RX.search(old), old
    for fine in ("a block is reported, never routed around", "the geoblock is never worked around (HL_EDGE 17)",
                 "check your network/ISP or use the server", "Tokyo VPS + private RPC + owner go"):
        assert not RX.search(fine), fine


def test_netfix_fallback_leaves_exchange_trading_hosts_out():
    from apex import netfix as N
    assert {"binance.com", "bybit.com", "okx.com"} <= set(N.FILTERED)
    assert not {"binance.com", "bybit.com", "okx.com"} & set(N.HOSTS)
    assert "binance.vision" in N.HOSTS and "hyperliquid.xyz" in N.HOSTS

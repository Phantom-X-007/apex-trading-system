"""Shared fixtures for the W62 B2 prediction-market counsel gate: minted test counsel records and a geoblock answer.

The two records under tests/fixtures/pred_counsel/ are checked-in NEGATIVE fixtures: the transport refuses them by path (under tests/)
and by pin (KNOWN_FIXTURE_COUNSEL_PINS), so a test record can never pass as a live one. counsel_env(venue) instead mints a fresh
record once per test process in a temp directory (jurisdiction SG, valid MINT_OPINION_DATE..MINT_EXPIRY_DATE, which covers the
suites' fixed clock NOW_MS = 2027-01-15 and stays within the 366-day cap; the entity carries a per-process random token, so its pin
is never a known fixture pin), points a transport's env at it and pins its hash. These are test fixtures, not legal opinions.
with_geoblock(handler) answers Polymarket's geoblock GET before delegating everything else to the test's own handler.
"""
from __future__ import annotations

import atexit
import hashlib
import json
import secrets
import shutil
import tempfile
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pred_counsel"
PINS = {
    "polymarket": "e48ec175d44e63ffa42303f88ce710ec5b4c93235c98814fab50da08e6587ff2",
    "kalshi": "675ffb9a09665f8b99fbd16e0270219d4e36375940431f7e265828dc63524149",
}
JURISDICTION = "SG"
GEOBLOCK_URL = "https://polymarket.com/api/geoblock"
MINT_OPINION_DATE = "2026-07-01"
MINT_EXPIRY_DATE = "2027-07-01"
_MINTED: dict = {}


def _mint_dir() -> Path:
    if "dir" not in _MINTED:
        d = Path(tempfile.mkdtemp(prefix="apex-counsel-"))
        atexit.register(shutil.rmtree, d, True)
        _MINTED["dir"], _MINTED["token"] = d, secrets.token_hex(8)
    return _MINTED["dir"]


def mint_record(venue: str) -> tuple:
    """(path, pin) of this process's minted record for a venue (written once)."""
    d = _mint_dir()
    path = d / f"{venue}.json"
    if venue not in _MINTED:
        rec = {"schema": "apex.pred_counsel_record.v1", "venue": venue,
               "entity": f"APEX test entity {_MINTED['token']} (minted test record, not a legal opinion)", "jurisdiction": JURISDICTION,
               "counsel": "Test Counsel LLP (test only)", "opinion_date": MINT_OPINION_DATE, "expiry_date": MINT_EXPIRY_DATE,
               "eligible": True}
        rec["record_sha256"] = hashlib.sha256(json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
                                              .encode("ascii")).hexdigest()
        path.write_text(json.dumps(rec), encoding="utf-8")
        _MINTED[venue] = rec["record_sha256"]
    return path, _MINTED[venue]


def counsel_env(venue: str) -> dict:
    path, pin = mint_record(venue)
    tag = venue.upper()
    return {f"APEX_{tag}_COUNSEL_RECORD": str(path), f"APEX_{tag}_COUNSEL_RECORD_SHA256": pin}


def geoblock_answer(blocked: bool = False, country: str = JURISDICTION):
    return 200, json.dumps({"blocked": blocked, "ip": "203.0.113.7", "country": country, "region": "01"})


def is_geoblock(req) -> bool:
    return getattr(req, "url", None) == GEOBLOCK_URL


def with_geoblock(handler, blocked: bool = False, country: str = JURISDICTION):
    def wrapped(req):
        return geoblock_answer(blocked, country) if is_geoblock(req) else handler(req)
    return wrapped

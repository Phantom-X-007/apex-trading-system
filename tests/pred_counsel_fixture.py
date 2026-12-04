"""Shared fixtures for the W62 B2 prediction-market counsel gate: pinned test counsel records and a geoblock answer.

The two records under tests/fixtures/pred_counsel/ are test fixtures (jurisdiction SG, valid 2026-01-01..2099-12-31), not legal
opinions. counsel_env(venue) points a transport's env at one and pins its hash; with_geoblock(handler) answers Polymarket's geoblock
GET before delegating everything else to the test's own handler.
"""
from __future__ import annotations

import json
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pred_counsel"
PINS = {
    "polymarket": "e48ec175d44e63ffa42303f88ce710ec5b4c93235c98814fab50da08e6587ff2",
    "kalshi": "675ffb9a09665f8b99fbd16e0270219d4e36375940431f7e265828dc63524149",
}
JURISDICTION = "SG"
GEOBLOCK_URL = "https://polymarket.com/api/geoblock"


def counsel_env(venue: str) -> dict:
    tag = venue.upper()
    return {f"APEX_{tag}_COUNSEL_RECORD": str(FIXTURES / f"{venue}.json"), f"APEX_{tag}_COUNSEL_RECORD_SHA256": PINS[venue]}


def geoblock_answer(blocked: bool = False, country: str = JURISDICTION):
    return 200, json.dumps({"blocked": blocked, "ip": "203.0.113.7", "country": country, "region": "01"})


def is_geoblock(req) -> bool:
    return getattr(req, "url", None) == GEOBLOCK_URL


def with_geoblock(handler, blocked: bool = False, country: str = JURISDICTION):
    def wrapped(req):
        return geoblock_answer(blocked, country) if is_geoblock(req) else handler(req)
    return wrapped

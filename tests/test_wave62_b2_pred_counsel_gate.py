"""Wave 62 B2 (Lane B): COUNSEL_ELIGIBILITY_REQUIRED enforced on Polymarket / Kalshi openings.

An opening needs a pinned owner counsel record (and, for Polymarket, a passing live geoblock check through the injected client).
Reductions are never blocked; Deribit / MT5 are untouched. Everything runs on fakes: no socket is opened.
"""
from __future__ import annotations

import json
import pytest

from apex.live import deribit_mt5_pred_transports as T
from tests.pred_counsel_fixture import FIXTURES, GEOBLOCK_URL, PINS, counsel_env, geoblock_answer, is_geoblock
from tests.test_wave52_deribit_mt5_pred_transports import (ENV, FakeHttp, KALSHI_KEY, NOW_MS, PM_MARKET, POLY_ADDR, POLY_KEY,
                                                           POLY_PASS, POLY_SECRET, PolyVenue, ks_open, pm_open, pm_signer)

def record(venue="polymarket", **over):
    rec = {"schema": T.COUNSEL_RECORD_SCHEMA, "venue": venue, "entity": "APEX test entity", "jurisdiction": "SG",
           "counsel": "Fixture Counsel LLP", "opinion_date": "2026-01-01", "expiry_date": "2099-12-31", "eligible": True}
    rec.update(over)
    rec.setdefault("record_sha256", T.counsel_record_sha256(rec))
    return rec


def write(tmp_path, rec, name="rec.json"):
    p = tmp_path / name
    p.write_text(json.dumps(rec), encoding="utf-8")
    return p


def env_for(path, pin, venue="polymarket"):
    tag = venue.upper()
    return {f"APEX_{tag}_TRANSPORT_ARMED": "1", f"APEX_{tag}_COUNSEL_RECORD": str(path), f"APEX_{tag}_COUNSEL_RECORD_SHA256": pin}


class Geo:
    def __init__(self, venue, answer=None):
        self.venue, self.answer, self.geo_calls = venue, answer or geoblock_answer(), 0

    def __call__(self, req):
        if is_geoblock(req):
            self.geo_calls += 1
            assert req.method == "GET" and req.path == "/api/geoblock"
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer
        return self.venue(req)


def pm(tmp_path, env, answer=None, clock=None):
    venue = PolyVenue()
    geo = Geo(FakeHttp(venue), answer)
    t = T.PolymarketClobTransport(address=POLY_ADDR, api_key=POLY_KEY, api_secret=POLY_SECRET, api_passphrase=POLY_PASS,
                                  markets={PM_MARKET.market_id: PM_MARKET}, http=geo, order_signer=pm_signer,
                                  index_path=tmp_path / "pm" / "index.json", allow_network=True, env=env,
                                  clock_s=lambda: (clock or (lambda: NOW_MS))() // 1000, clock_ms=clock or (lambda: NOW_MS))
    return t, venue, geo


def ks(env, clock=None):
    http = FakeHttp(lambda req: (500, ""))
    return T.KalshiRestTransport(key_id=KALSHI_KEY, signer=lambda m: "c2ln", http=http, allow_network=True, env=env,
                                 clock_ms=clock or (lambda: NOW_MS)), http


def test_fixture_records_match_their_pins():
    for venue, pin in PINS.items():
        doc = json.loads((FIXTURES / f"{venue}.json").read_text(encoding="utf-8"))
        assert T.counsel_record_sha256(doc) == doc["record_sha256"] == pin and doc["venue"] == venue


def test_armed_flag_alone_no_longer_arms_polymarket_or_kalshi(tmp_path):
    t, venue, geo = pm(tmp_path, {"APEX_POLYMARKET_TRANSPORT_ARMED": "1"})
    assert t.send(pm_open())["reasons"] == ["COUNSEL_RECORD_MISSING"] and geo.geo_calls == 0 and not venue.orders
    k, http = ks({"APEX_KALSHI_TRANSPORT_ARMED": "1"})
    assert k.send(ks_open())["reasons"] == ["COUNSEL_RECORD_MISSING"] and not http.requests


def test_record_and_geoblock_pass_then_geoblock_is_reused_for_ten_minutes(tmp_path):
    now = [NOW_MS]
    t, venue, geo = pm(tmp_path, dict(ENV["polymarket"]), clock=lambda: now[0])
    assert t.send(pm_open())["accepted"] is True and geo.geo_calls == 1
    now[0] += T.GEOBLOCK_RECHECK_MS - 1
    t.send(pm_open(cloid="apx" + "1" * 29))
    assert geo.geo_calls == 1
    now[0] += 1
    t.send(pm_open(cloid="apx" + "2" * 29))
    assert geo.geo_calls == 2


@pytest.mark.parametrize("answer,reason", [
    (geoblock_answer(blocked=True), "GEOBLOCK_BLOCKED"),
    (geoblock_answer(country="ID"), "GEOBLOCK_JURISDICTION_MISMATCH"),
    ((503, ""), "GEOBLOCK_UNREACHABLE"),
    (ConnectionError("isp block"), "GEOBLOCK_UNREACHABLE"),
    ((200, json.dumps({"blocked": "false", "country": "SG"})), "GEOBLOCK_MALFORMED"),
    ((200, json.dumps({"blocked": False})), "GEOBLOCK_MALFORMED"),
    ((200, "<html>"), "GEOBLOCK_UNREACHABLE"),
])
def test_geoblock_failures_refuse_and_are_never_cached(tmp_path, answer, reason):
    t, venue, geo = pm(tmp_path, dict(ENV["polymarket"]), answer)
    assert t.send(pm_open())["reasons"] == [reason] and not venue.orders
    t.send(pm_open())
    assert geo.geo_calls == 2


def test_reduction_skips_the_gate(tmp_path):
    t, venue, geo = pm(tmp_path, {"APEX_POLYMARKET_TRANSPORT_ARMED": "1"}, geoblock_answer(blocked=True))
    out = t.send(pm_open(side="SELL", reduce_only=True, risk_action="REDUCE"))
    assert "COUNSEL_RECORD_MISSING" not in out["reasons"] and "GEOBLOCK_BLOCKED" not in out["reasons"] and geo.geo_calls == 0


@pytest.mark.parametrize("mutate,reason", [
    (lambda r, p: (r, "0" * 64), "COUNSEL_RECORD_PIN_MISMATCH"),
    (lambda r, p: (r, "not-a-hash"), "COUNSEL_RECORD_PIN_MISSING"),
    (lambda r, p: ({**r, "entity": "edited after signing"}, p), "COUNSEL_RECORD_HASH_MISMATCH"),
    (lambda r, p: (record(eligible=False), T.counsel_record_sha256(record(eligible=False))), "COUNSEL_RECORD_NOT_ELIGIBLE"),
    (lambda r, p: (record("kalshi"), T.counsel_record_sha256(record("kalshi"))), "COUNSEL_RECORD_VENUE_MISMATCH"),
    (lambda r, p: (record(expiry_date="2027-01-15"), T.counsel_record_sha256(record(expiry_date="2027-01-15"))),
     "COUNSEL_RECORD_EXPIRED"),
    (lambda r, p: (record(opinion_date="2027-01-16"), T.counsel_record_sha256(record(opinion_date="2027-01-16"))),
     "COUNSEL_RECORD_NOT_YET_VALID"),
    (lambda r, p: ({**r, "extra": 1}, p), "COUNSEL_RECORD_SCHEMA_INVALID"),
    (lambda r, p: (record(jurisdiction="sg"), T.counsel_record_sha256(record(jurisdiction="sg"))), "COUNSEL_RECORD_SCHEMA_INVALID"),
    (lambda r, p: (record(opinion_date="2026-13-01"), T.counsel_record_sha256(record(opinion_date="2026-13-01"))),
     "COUNSEL_RECORD_SCHEMA_INVALID"),
    (lambda r, p: (record(eligible=1), T.counsel_record_sha256(record(eligible=1))), "COUNSEL_RECORD_SCHEMA_INVALID"),
])
def test_record_checks_fail_closed(tmp_path, mutate, reason):
    base = record()
    rec, pin = mutate(base, base["record_sha256"])
    t, venue, geo = pm(tmp_path, env_for(write(tmp_path, rec), pin))
    assert t.send(pm_open())["reasons"] == [reason] and geo.geo_calls == 0 and not venue.orders


def test_unreadable_record_files(tmp_path):
    for content in (b"{not json", b'{"a": 1, "a": 2}', b'{"x": NaN}', b"x" * (T.COUNSEL_RECORD_MAX_BYTES + 1)):
        p = tmp_path / "bad.json"
        p.write_bytes(content)
        t, _v, _g = pm(tmp_path, env_for(p, "0" * 64))
        assert t.send(pm_open())["reasons"] == ["COUNSEL_RECORD_UNREADABLE"]
    t, _v, _g = pm(tmp_path, env_for(tmp_path / "missing.json", "0" * 64))
    assert t.send(pm_open())["reasons"] == ["COUNSEL_RECORD_UNREADABLE"]


def test_record_is_reread_on_every_opening(tmp_path):
    rec = record()
    p = write(tmp_path, rec)
    t, venue, _geo = pm(tmp_path, env_for(p, rec["record_sha256"]))
    assert t.send(pm_open())["accepted"] is True
    p.write_text(json.dumps({**rec, "eligible": False}), encoding="utf-8")
    assert t.send(pm_open(cloid="apx" + "3" * 29))["reasons"] == ["COUNSEL_RECORD_HASH_MISMATCH"]


def test_kalshi_needs_the_record_but_no_geoblock(tmp_path):
    seen = []

    def handler(req):
        seen.append(req.url)
        body = json.loads(req.body)
        return 201, json.dumps({"order": {"order_id": "o1", "client_order_id": body["client_order_id"], "ticker": body["ticker"],
                                          "status": "resting", "side": "yes", "action": "buy", "fill_count": 0}})
    k = T.KalshiRestTransport(key_id=KALSHI_KEY, signer=lambda m: "c2ln", http=FakeHttp(handler), allow_network=True,
                              env={"APEX_KALSHI_TRANSPORT_ARMED": "1", **counsel_env("kalshi")}, clock_ms=lambda: NOW_MS)
    assert k.send(ks_open())["accepted"] is True and GEOBLOCK_URL not in seen
    rec = record("kalshi", expiry_date="2026-06-30")
    k2, _ = ks(env_for(write(tmp_path, rec), rec["record_sha256"], "kalshi"))
    assert k2.send(ks_open())["reasons"] == ["COUNSEL_RECORD_EXPIRED"]


def test_deribit_and_mt5_unaffected():
    t = T.DeribitV2SignedTransport(allow_network=True, env={"APEX_DERIBIT_TRANSPORT_ARMED": "1"})
    assert t._disarmed_opening(False) is None
    m = T.Mt5BridgeTransport(allow_network=True, env={"APEX_MT5_BRIDGE_ARMED": "1"})
    assert m._disarmed_opening(False) is None


def test_disarmed_still_wins_over_the_record(tmp_path):
    env = dict(ENV["polymarket"])
    env["APEX_POLYMARKET_TRANSPORT_ARMED"] = "0"
    t, _v, geo = pm(tmp_path, env)
    assert t.send(pm_open())["reasons"] == ["TRANSPORT_DISARMED"] and geo.geo_calls == 0

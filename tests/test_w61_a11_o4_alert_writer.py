"""W61 A11: O4 alert writer. Round trip through the order gate's real reader, reductions never blocked, arming, causality."""
from __future__ import annotations

import json
import random
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from apex.desk.execution import Order
from apex.desk.risk import RiskDecision
from apex.liq_desk import o4_alert_writer as w
from apex.liq_desk.cascade_and_radar import O4RadarConfig
from apex.live import order_gate as og

NOW_MS = w.FIXTURE_NOW_MS


def _gate_at(tmp_path: Path, ms: int, path: Path, **kw) -> og.OrderGate:
    now = datetime.fromtimestamp(ms / 1000, tz=timezone.utc).replace(tzinfo=None)
    return og.OrderGate(tmp_path / "gate", now, 1.0, 1000, 0.08, manipulation_alert_path=path, **kw)


def _poll(tmp_path: Path, **kw):
    kw.setdefault("post", w.fixture_post())
    kw.setdefault("clock", w._fixture_clock())
    return w.run_o4_poll(watch=kw.pop("watch", ["BTC", "JELLY"]), shadow_path=tmp_path / "alert.json",
                         history_path=tmp_path / "hist.json", status_path=tmp_path / "status.json",
                         log_path=tmp_path / "log.jsonl", **kw)


def test_gate_age_limit_is_mirrored():
    assert w.GATE_MAX_ALERT_AGE_MS == og.O4_MAX_ALERT_AGE_MS
    assert w.O4WriterConfig().max_input_age_ms < og.O4_MAX_ALERT_AGE_MS


def test_defaults_reuse_the_registered_o4_figures():
    reg, cfg = O4RadarConfig(), w.O4WriterConfig()
    assert cfg.thin_depth_max_usd == reg.thin_depth_max_usd == Decimal("250000")
    assert cfg.pump_alert_pct == reg.pump_pct_alert == Decimal("0.50")
    assert cfg.low_cap_max_mcap_usd == reg.low_cap_max_mcap_usd
    assert cfg.single_account_oi_share_alert == reg.single_account_oi_share_alert


def test_round_trip_through_the_real_gate_reader(tmp_path):
    res = _poll(tmp_path)
    assert res["status"] == "OK" and res["alert"]["o4_vetoed_tokens"] == ["JELLY"]
    path = tmp_path / "alert.json"
    assert w.verify_alert_doc(json.loads(path.read_text(encoding="utf-8")))
    stamp = res["alert"]["now_ms"]
    assert stamp == NOW_MS                                   # the oldest input receipt (ctx read first)
    g = _gate_at(tmp_path, stamp + 5_000, path)
    assert g._read_manipulation_alert() == frozenset({"JELLY"})
    close = Order("JELLY", -1, 2, True, 10, "close")
    jelly_open = Order("JELLY", 1, 1, False, 10, "jelly_open")
    btc_open = Order("BTC", 1, 0.001, False, 10, "btc_open")
    dec = RiskDecision(True, {"JELLY": 0.01, "BTC": 0.0001})
    passed, blocked, summary = g.check([close, jelly_open, btc_open], dec, 1000, {"JELLY": 2})
    assert close in passed and btc_open in passed and jelly_open not in passed
    assert summary["blocked_codes"] == {"JELLY": og.APEX_SELF_DEFENCE_NO_HOLD}


def test_clear_snapshot_allows_opens(tmp_path):
    res = _poll(tmp_path, post=w.fixture_post(jelly_pump=False))
    assert res["alert"]["o4_vetoed_tokens"] == []
    g = _gate_at(tmp_path, res["alert"]["now_ms"] + 1_000, tmp_path / "alert.json")
    assert g._read_manipulation_alert() == frozenset()
    o = Order("JELLY", 1, 1, False, 10, "open")
    passed, blocked, _ = g.check([o], RiskDecision(True, {"JELLY": 0.01}), 1000, {})
    assert passed == [o] and blocked == {}


def test_stale_alert_blocks_openings_but_never_reductions(tmp_path):
    res = _poll(tmp_path, post=w.fixture_post(jelly_pump=False))
    g = _gate_at(tmp_path, res["alert"]["now_ms"] + og.O4_MAX_ALERT_AGE_MS + 1, tmp_path / "alert.json")
    close = Order("BTC", -1, 1, True, 10, "close")
    opening = Order("ETH", 1, 1, False, 10, "open")
    passed, _, summary = g.check([close, opening], RiskDecision(True, {"ETH": 0.01}), 1000, {"BTC": 1})
    assert passed == [close]
    assert summary["blocked_codes"] == {"ETH": og.APEX_MANIPULATION_ALERT_INVALID}


def test_reductions_are_never_blocked_property(tmp_path):
    _poll(tmp_path)
    rng = random.Random(61)
    for i in range(60):
        held = round(rng.uniform(0.5, 5.0), 3) * rng.choice((1, -1))
        qty = round(rng.uniform(0.01, abs(held)), 3)
        g = _gate_at(tmp_path / str(i), NOW_MS + rng.randint(0, 29_000), tmp_path / "alert.json")
        red = Order("JELLY", -1 if held > 0 else 1, qty, True, 10, f"r{i}")
        passed, _, _ = g.check([red], RiskDecision(True, {}), 1000, {"JELLY": held})
        assert passed == [red]


def test_spot_hedge_reduction_on_vetoed_coin_passes(tmp_path):
    post = w.fixture_post()

    def renamed(body):                                        # the hedge coin under attack: HYPE in JELLY's place
        doc = post({**body, "coin": "JELLY"} if body.get("coin") == "HYPE" else body)
        if body["type"] == "metaAndAssetCtxs":
            doc[0]["universe"][1]["name"] = "HYPE"
        return doc
    res = _poll(tmp_path, post=renamed, watch=["BTC", "HYPE"])
    assert res["alert"]["o4_vetoed_tokens"] == ["HYPE"]
    g = _gate_at(tmp_path, NOW_MS + 1_000, tmp_path / "alert.json", spot_qty=3)
    hedge = Order("HYPE", -1, 2, False, 10, "hedge")
    passed, _, _ = g.check([hedge], RiskDecision(True, {"HYPE": -0.01}), 1000, {"HYPE": 0})
    assert passed == [hedge]


def test_watched_coin_without_book_fails_closed_and_live_is_withheld(tmp_path):
    post = w.fixture_post()

    def no_btc_book(body):
        if body.get("type") == "l2Book" and body["coin"] == "BTC":
            raise w.O4WriterError("UNREACHABLE", "x")
        return post(body)
    live = tmp_path / "live" / "radar.json"
    res = _poll(tmp_path, post=no_btc_book, live_target=live)
    assert res["status"] == "DEGRADED"
    assert set(res["alert"]["o4_vetoed_tokens"]) == {"BTC", "JELLY"}
    assert res["alert"]["coins"]["BTC"]["reasons"] == ["DATA_MISSING_FAIL_CLOSED"]
    assert res["action"]["live"].startswith("withheld") and not live.exists()


def test_watched_coin_missing_from_ctx_is_vetoed(tmp_path):
    res = _poll(tmp_path, watch=["BTC", "JELLY", "DOGE"])
    assert "DOGE" in res["alert"]["o4_vetoed_tokens"] and res["status"] == "DEGRADED"


def test_network_is_off_by_default(tmp_path):
    res = w.run_o4_poll(shadow_path=tmp_path / "a.json", history_path=tmp_path / "h.json",
                        status_path=tmp_path / "s.json", log_path=tmp_path / "l.jsonl")
    assert res["status"] == "NO_VALID_INPUT" and res["errors"][0]["code"] == "NETWORK_DISABLED"
    assert not (tmp_path / "a.json").exists()
    assert json.loads((tmp_path / "s.json").read_text())["network_enabled"] is False


def test_arming_needs_flag_env_phrase_and_a_path(tmp_path):
    target = tmp_path / "runner_radar.json"
    assert w.resolve_live_target(False, target, {w.ARM_ENV: w.ARM_PHRASE}) is None
    with pytest.raises(w.O4WriterError, match="NOT_ARMED"):
        w.resolve_live_target(True, target, {})
    with pytest.raises(w.O4WriterError, match="NOT_ARMED"):
        w.resolve_live_target(True, target, {w.ARM_ENV: "1"})
    with pytest.raises(w.O4WriterError, match="NO_LIVE_PATH"):
        w.resolve_live_target(True, None, {w.ARM_ENV: w.ARM_PHRASE})
    assert w.resolve_live_target(True, None, {w.ARM_ENV: w.ARM_PHRASE, w.GATE_PATH_ENV: str(target)}) == target
    with pytest.raises(w.O4WriterError, match="LIVE_EQUALS_SHADOW"):
        w.resolve_live_target(True, w.DEFAULT_SHADOW_PATH, {w.ARM_ENV: w.ARM_PHRASE})


def test_armed_poll_writes_live_file_the_gate_reads(tmp_path):
    live = tmp_path / "runner_radar.json"
    res = _poll(tmp_path, live_target=live)
    assert res["action"]["live"] == "written"
    doc = json.loads(live.read_text(encoding="utf-8"))
    assert doc["writer_mode"] == "ARMED_LIVE" and w.verify_alert_doc(doc)
    assert _gate_at(tmp_path, doc["now_ms"] + 2_000, live)._read_manipulation_alert() == frozenset({"JELLY"})
    with pytest.raises(w.O4WriterError, match="ARM_WITH_FIXTURE_REFUSED"):
        _poll(tmp_path, live_target=live, fixture=True)


def test_shadow_poll_never_touches_the_gate_env_path(tmp_path, monkeypatch):
    gate_path = tmp_path / "runner_radar.json"
    monkeypatch.setenv(w.GATE_PATH_ENV, str(gate_path))
    monkeypatch.setenv(w.ARM_ENV, w.ARM_PHRASE)
    _poll(tmp_path)                                           # no arm_live / live_target: shadow only
    assert not gate_path.exists()


def _ctx(oracle="0.05", mark="0.05", oi="1000", vol="100000", ms=NOW_MS):
    return {"JELLY": {"mark": Decimal(mark), "oracle": Decimal(oracle), "oi_coins": Decimal(oi),
                      "day_ntl_usd": Decimal(vol), "receipt_ms": ms}}


def _thin_book(ms=NOW_MS):
    return {"JELLY": {"bid_depth_usd": Decimal("10000"), "ask_depth_usd": Decimal("12000"), "depth_truncated": False,
                      "receipt_ms": ms}}


def test_window_detectors_are_causal():
    past = {"JELLY": [[NOW_MS - 1_800_000, "0.02", "1000", "100000"]]}
    rep = w.evaluate_o4_alerts(_ctx(), _thin_book(), past, NOW_MS, watch=["JELLY"])
    assert "THIN_BOOK_ORACLE_PUMP" in rep["coins"]["JELLY"]["reasons"]
    future = {"JELLY": past["JELLY"] + [[NOW_MS + 60_000, "0.0001", "1", "1"]]}
    assert w.evaluate_o4_alerts(_ctx(), _thin_book(), future, NOW_MS, watch=["JELLY"]) == rep
    old = {"JELLY": [[NOW_MS - 3_600_001, "0.02", "1000", "100000"]]}      # outside the 60 min window
    assert w.evaluate_o4_alerts(_ctx(), _thin_book(), old, NOW_MS, watch=["JELLY"])["coins"]["JELLY"]["veto"] is False


def test_oi_and_volume_surges_need_a_thin_book():
    past = {"JELLY": [[NOW_MS - 600_000, "0.05", "500", "70000"]]}
    rep = w.evaluate_o4_alerts(_ctx(), _thin_book(), past, NOW_MS, watch=["JELLY"])
    assert rep["coins"]["JELLY"]["reasons"] == ["THIN_BOOK_SUDDEN_OI_OR_VOLUME"]
    deep = {"JELLY": {**_thin_book()["JELLY"], "bid_depth_usd": Decimal("900000"), "ask_depth_usd": Decimal("900000")}}
    assert w.evaluate_o4_alerts(_ctx(), deep, past, NOW_MS, watch=["JELLY"])["o4_vetoed_tokens"] == []


def test_hard_divergence_screens_unwatched_coins_and_stale_inputs_fail_closed():
    rep = w.evaluate_o4_alerts(_ctx(mark="0.0530"), {}, {}, NOW_MS, watch=[])
    assert rep["o4_vetoed_tokens"] == ["JELLY"] and rep["coins"]["JELLY"]["reasons"] == ["ORACLE_DIVERGENCE_HARD"]
    stale = w.evaluate_o4_alerts(_ctx(ms=NOW_MS - 10_001), _thin_book(), {}, NOW_MS, watch=["JELLY"])
    assert stale["coins"]["JELLY"]["reasons"] == ["DATA_MISSING_FAIL_CLOSED"]


def test_concentration_detector_only_with_measured_inputs():
    base = w.evaluate_o4_alerts(_ctx(oi="20000000"), _thin_book(), {}, NOW_MS, watch=["JELLY"])
    assert "SINGLE_ACCOUNT_LOW_CAP_OI_CONCENTRATION" in base["coins"]["JELLY"]["not_evaluated"]
    conc = {"JELLY": {"top_account_oi_usd": "600000", "perp_market_cap_usd": "40000000", "ts_ms": NOW_MS - 60_000}}
    rep = w.evaluate_o4_alerts(_ctx(oi="20000000"), _thin_book(), {}, NOW_MS, watch=["JELLY"], concentration=conc)
    assert "SINGLE_ACCOUNT_LOW_CAP_OI_CONCENTRATION" in rep["coins"]["JELLY"]["reasons"]


def test_truncated_book_is_reread_with_aggregation():
    calls = []

    def post(body):
        calls.append(body.get("nSigFigs"))
        step = Decimal("0.0001") if body.get("nSigFigs") is None else Decimal("0.002")
        mid = Decimal("1")
        lv = lambda sgn: [{"px": str(mid + sgn * step * (i + 1)), "sz": "100", "n": 1} for i in range(20)]
        return {"time": 1, "levels": [lv(-1), lv(1)]}
    book = w.read_book_covering_band(post, "JELLY", lambda: NOW_MS, Decimal("0.02"))
    assert calls == [None, 3] and book["book_nsigfigs"] == 3 and book["depth_truncated"] is False


def test_request_guard_and_seal():
    w.check_request({"type": "metaAndAssetCtxs"})
    w.check_request({"type": "l2Book", "coin": "BTC", "nSigFigs": 2})
    for bad in ({"type": "clearinghouseState", "user": "0x0"}, {"type": "l2Book", "coin": "BTC", "nSigFigs": 5},
                {"type": "exchange"}, "x"):
        with pytest.raises(w.O4WriterError):
            w.check_request(bad)
    rep = w.evaluate_o4_alerts(_ctx(), _thin_book(), {}, NOW_MS, watch=["JELLY"])
    doc = w.build_alert_doc(rep, mode="SHADOW")
    assert w.verify_alert_doc(doc)
    assert not w.verify_alert_doc({**doc, "o4_vetoed_tokens": ["BTC"]})


def test_transitions_are_logged_once(tmp_path):
    _poll(tmp_path)
    _poll(tmp_path)
    rows = [json.loads(x) for x in (tmp_path / "log.jsonl").read_text().splitlines()]
    assert [(r["coin"], r["veto"]) for r in rows] == [("BTC", False), ("JELLY", True)]

"""W61 A12: H6/H8 replay harnesses, Meme Shield 24 h outcome label + 1,000-mint floor,
M8 listing-announcement recorder and the flow calendar's receipt stamp.

All fakes: no network, no data/ folder. Fixtures are synthetic and prove mechanics only;
no number here is a measured result.
"""
from __future__ import annotations

import ast
import json
import random
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest

from apex import detective_funding_replay as R
from apex import detective_h1_h16 as det
from apex import meme_shield as shield
from apex.detective_funding_loops import FundingPrint as F
from apex.meme_desk import listing_recorder as LR
from apex.meme_desk import shield_outcomes as SO
from apex.meme_desk.recorder import Recorder

H = 3_600_000
ROOT = Path(__file__).resolve().parents[1]
NEW_MODULES = ("apex/detective_funding_replay.py", "apex/meme_desk/shield_outcomes.py",
               "apex/meme_desk/listing_recorder.py")


# --------------------------------------------------------------------------- isolation
def test_flags_and_no_live_or_signing_imports():
    for mod in (R, SO, LR):
        assert mod.PAPER_SHADOW_ONLY is True and mod.LIVE_ORDER_CAPABLE is False
        assert mod.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    for rel in NEW_MODULES:
        raw = (ROOT / rel).read_bytes()
        assert b"\r\n" not in raw, rel
        tree = ast.parse(raw.decode("utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            for name in names:
                assert not name.startswith(("apex.live", "ccxt", "solders", "solana", "eth_", "web3")), (rel, name)
    # Only the listing recorder may reach the network, and only through an explicitly passed fetcher.
    for rel in NEW_MODULES[:2]:
        assert "urllib" not in (ROOT / rel).read_text(encoding="utf-8")


# --------------------------------------------------------------------------- H6 fixtures
def _bn(n, rate_fn, start=1, step_h=8):
    return [F(timestamp_ms=step_h * H * k, rate=rate_fn(k), venue="binance", interval_h=step_h)
            for k in range(start, start + n)]


def _hl(n_hours, rate_fn=lambda k: D("0.00001"), start=1):
    return [F(timestamp_ms=H * k, rate=rate_fn(k), venue="hyperliquid") for k in range(start, start + n_hours)]


def _edge_h6(n=130):
    return {"ABC": _bn(n, lambda k: D("0.003") + D(k % 5) / D(10000))}, {"ABC": _hl(n * 8 + 2)}


def test_h6_realized_pnl_matches_hand_calculation():
    a, b = _edge_h6(6)
    out = R.replay_h6_schedule_mismatch(a, b, control_draws=10)
    t = out["trades_sample"][0]
    # Decision after print k=1 (08:00) -> settlement 16:00; short A (A pays more), long B (HL).
    assert t["settlement_ms"] == 16 * H and t["entry_ms"] == 16 * H - 10 * 60_000
    assert t["direction_leg_a"] == -1 and t["n_a_settlements"] == 1 and t["n_b_settlements"] == 1
    gross = (D("0.003") + D("0.0002") - D("0.00001")) * D(10000)  # print k=2 is the one realised
    assert t["gross_bp"] == gross
    assert t["net_maker_bp"] == gross - D("7") - D("2")  # 2*(2.0+1.5) fees + 2 bp basis haircut
    assert t["net_maker_2x_bp"] == gross - D("18")
    assert out["verdict"] == "INSUFFICIENT_SAMPLE"


def test_h6_planted_edge_passes_and_noise_does_not():
    a, b = _edge_h6()
    out = R.replay_h6_schedule_mismatch(a, b)
    assert out["n_trades"] >= R.H6_MIN_PASS_TRADES and out["verdict"] == "PASS"
    assert out["mean_net_maker_2x_bp"] > 0 and out["late_1step_mean_net_maker_bp"] > 0
    rng = random.Random(7)
    signs = [rng.choice((-1, 1)) for _ in range(200)]
    noise = {"ABC": _bn(130, lambda k: D("0.003") * signs[k])}
    out2 = R.replay_h6_schedule_mismatch(noise, b)
    assert out2["verdict"] in ("NO_EDGE", "REAL_BUT_UNTRADEABLE")
    assert out2["mean_net_maker_bp"] < 0


def test_h6_shortened_interval_and_censoring():
    eight = _bn(5, lambda k: D("0.003"))
    four = [F(timestamp_ms=40 * H + 4 * H * k, rate=D("0.004"), venue="binance", interval_h=4) for k in range(1, 9)]
    out = R.replay_h6_schedule_mismatch({"ABC": eight + four}, {"ABC": _hl(70)}, control_draws=10)
    assert out["n_shortened_interval_trades"] >= 3
    # The last leg-A print schedules a settlement past the data end: decided, never booked.
    assert out["n_enter_decisions"] > out["n_trades"]


def test_h6_prefix_hash_ignores_the_future_and_input_order():
    a, b = _edge_h6(60)
    cutoff = 200 * H
    base = R.h6_decision_prefix_sha256(a, b, cutoff_ms=cutoff)
    fut_a = [p if p.timestamp_ms <= cutoff else F(timestamp_ms=p.timestamp_ms, rate=-p.rate, venue="binance",
                                                    interval_h=8) for p in a["ABC"]]
    fut_b = [p for p in b["ABC"] if p.timestamp_ms <= cutoff] + _hl(5, lambda k: D("0.05"), start=2000)
    random.Random(3).shuffle(fut_a)
    random.Random(4).shuffle(fut_b)
    assert R.h6_decision_prefix_sha256({"ABC": fut_a}, {"ABC": fut_b}, cutoff_ms=cutoff) == base
    past = [F(timestamp_ms=p.timestamp_ms, rate=-p.rate, venue="binance", interval_h=8) if p.timestamp_ms < 100 * H
            else p for p in a["ABC"]]
    assert R.h6_decision_prefix_sha256({"ABC": past}, b, cutoff_ms=cutoff) != base


def test_h6_refuses_bad_inputs():
    a, b = _edge_h6(3)
    with pytest.raises(ValueError):
        R.replay_h6_schedule_mismatch(a, b, leg_a_venue="hyperliquid")
    dup = a["ABC"] + [F(timestamp_ms=a["ABC"][0].timestamp_ms, rate=D("0.9"), venue="binance", interval_h=8)]
    with pytest.raises(ValueError):
        R.replay_h6_schedule_mismatch({"ABC": dup}, b)
    with pytest.raises(ValueError):
        R.replay_h6_schedule_mismatch(a, b, slippage_a_rt_bp=0.5)


# --------------------------------------------------------------------------- H8 fixtures
ARCHIVE0 = 1_000 * H


def _listing_universe(n_new=6, *, hot=D("0.001"), mature=D("0.00002")):
    hl = {"OLD": _hl(40 * 24, start=1_000)}
    hedge = {}
    for i in range(n_new):
        first = 1_000 + 10 * 24 + i * 24
        hl[f"NEW{i}"] = _hl(40 * 24, lambda k, f=first: hot + D(k % 3) / D(100000) if k - f < 72 else mature,
                            start=first)
        hedge[f"NEW{i}"] = _bn(40 * 3, lambda k: D("0.0001"), start=first // 8)
    return hl, hedge


def _depth(_coin, _t):
    return D("1000000"), D("1000000")


def test_h8_listing_inference_censors_old_coins():
    hl, _ = _listing_universe(2)
    events = R.infer_listings_from_archive(hl)
    assert [e.coin for e in events] == ["NEW0", "NEW1"]
    assert events[0].listing_ms == (1_000 + 240) * H - H and events[0].known_ms == (1_000 + 240) * H
    with pytest.raises(ValueError):
        R.ListingEvent("X", 10, 5)


def test_h8_replay_mechanics_and_controls():
    hl, hedge = _listing_universe()
    events = R.infer_listings_from_archive(hl)
    out = R.replay_h8_listing_carry(events, hl, hedge, depth_lookup=_depth, depth_assumed=True)
    assert out["n_trades"] >= 30 and out["depth_assumed"] is True
    assert out["listing_beats_mature"] is True and out["mean_net_taker_bp"] > 0
    assert out["verdict"] in ("PASS", "NO_EDGE", "REAL_BUT_UNTRADEABLE")
    t = out["trades_sample"][0]
    # Short HL (positive funding) for 12 h; receive HL funding, pay the hedge's funding.
    assert t["direction_hl"] == -1 and t["exit_ms"] - t["entry_ms"] == 12 * H
    assert t["gross_bp"] == (t["realized_hl_sum"] - t["realized_hedge_sum"]) * D(10000)
    assert t["net_taker_bp"] == t["gross_bp"] - t["cost_taker_bp"]
    assert t["cost_taker_bp"] == D("2") * (D("4.5") + D("5.0")) + D("6") + R.H8_LISTING_BASIS_HAIRCUT_BP


def test_h8_without_recorded_depth_skips_everything():
    hl, hedge = _listing_universe(1)
    out = R.replay_h8_listing_carry(R.infer_listings_from_archive(hl), hl, hedge)
    assert out["n_trades"] == 0 and out["verdict"] == "INSUFFICIENT_SAMPLE"
    assert set(out["skip_reasons"]) == {"DEPTH_NOT_RECORDED"}


def test_h8_prefix_hash_ignores_the_future():
    hl, hedge = _listing_universe(2)
    events = R.infer_listings_from_archive(hl)
    cutoff = (1_000 + 240 + 30) * H
    base = R.h8_decision_prefix_sha256(events, hl, hedge, cutoff_ms=cutoff, depth_lookup=_depth)
    poisoned = {c: [p if p.timestamp_ms <= cutoff else F(timestamp_ms=p.timestamp_ms, rate=D("-0.004"),
                                                        venue="hyperliquid") for p in v] for c, v in hl.items()}
    hedge2 = {c: [p for p in v if p.timestamp_ms <= cutoff] for c, v in hedge.items()}
    assert R.h8_decision_prefix_sha256(events, poisoned, hedge2, cutoff_ms=cutoff, depth_lookup=_depth) == base


def test_cli_refuses_real_data_without_registration(capsys):
    assert R.main(["--run", "h6"]) == 2
    assert "REFUSED" in capsys.readouterr().err
    assert R.main([]) == 0


# --------------------------------------------------------------------------- 24 h outcome label
T0 = 1_800_000_000_000
LAUNCH = shield.Launch(shield.Stamp(500, T0, 0), "mint_create", "MEME", "dev1", D("1000000000"))


def _liq(ms, fdv, real, ref):
    return shield.Liquidity(shield.Stamp(500 + ms // 400, T0 + ms, 0), ref, D(fdv), D(real))


def _holders(ms, n, ref="holders_t"):
    return shield.Holders(shield.Stamp(500 + ms // 400, T0 + ms, 1), ref,
                          tuple((f"w{i}", D("5")) for i in range(n)) + (("pool", D("900")),), excluded=("pool",))


AS_OF = T0 + SO.HORIZON_MS


def test_label_alive_and_each_death_reason():
    ref = _liq(60_000, "100000", "30000", "liq_ref")
    alive = SO.label_dead_at_24h(LAUNCH, [ref, _liq(SO.HORIZON_MS - 600_000, "50000", "20000", "liq_t"),
                                          _holders(SO.HORIZON_MS - 600_000, 40)], as_of_ms=AS_OF)
    assert alive.status == "ALIVE" and alive.dead is False and alive.metrics["terminal_holders"] == "40"
    collapse = SO.label_dead_at_24h(LAUNCH, [ref, _liq(SO.HORIZON_MS - 1, "10000", "20000", "liq_t")], as_of_ms=AS_OF)
    assert collapse.status == "DEAD" and collapse.reasons == ("PRICE_COLLAPSE",)
    drained = SO.label_dead_at_24h(LAUNCH, [ref, _liq(SO.HORIZON_MS - 1, "90000", "0", "liq_t")], as_of_ms=AS_OF)
    assert drained.reasons == ("LIQUIDITY_DRAINED",)
    gone = SO.label_dead_at_24h(LAUNCH, [ref, _liq(SO.HORIZON_MS - 5, "90000", "25000", "liq_t"),
                                         _holders(SO.HORIZON_MS - 5, 9)], as_of_ms=AS_OF)
    assert gone.reasons == ("HOLDERS_GONE",)
    quiet = [ref, _liq(SO.HORIZON_MS - 5, "90000", "25000", "liq_t")]
    assert SO.label_dead_at_24h(LAUNCH, quiet, as_of_ms=AS_OF).status == "ALIVE"   # tape not asserted complete
    assert SO.label_dead_at_24h(LAUNCH, quiet, as_of_ms=AS_OF, tape_complete=True).reasons == ("NO_TRADES_6H",)
    trade = shield.Buy(shield.Stamp(900_000, T0 + SO.HORIZON_MS - H, 0), "late_buy", "b1", D("10"))
    assert SO.label_dead_at_24h(LAUNCH, [*quiet, trade], as_of_ms=AS_OF, tape_complete=True).status == "ALIVE"


def test_label_undetermined_cases():
    ref = _liq(60_000, "100000", "30000", "liq_ref")
    term = _liq(SO.HORIZON_MS - 5, "1", "1", "liq_t")
    assert SO.label_dead_at_24h(LAUNCH, [ref, term], as_of_ms=AS_OF - 1).reasons == ("HORIZON_NOT_REACHED",)
    assert SO.label_dead_at_24h(LAUNCH, [term], as_of_ms=AS_OF).reasons == ("NO_REFERENCE_LIQUIDITY",)
    stale = _liq(SO.HORIZON_MS - SO.TERMINAL_FRESHNESS_MS - 1, "1", "1", "liq_stale")
    lab = SO.label_dead_at_24h(LAUNCH, [ref, stale], as_of_ms=AS_OF)
    assert lab.status == "UNDETERMINED" and lab.reasons == ("NO_TERMINAL_LIQUIDITY",) and lab.dead is None
    late_ref = _liq(SO.REFERENCE_WINDOW_MS + 1, "100000", "30000", "liq_late_ref")
    assert SO.label_dead_at_24h(LAUNCH, [late_ref, term], as_of_ms=AS_OF).reasons == ("NO_REFERENCE_LIQUIDITY",)


def test_label_is_deterministic_and_causal():
    tape = [_liq(60_000, "100000", "30000", "liq_ref"), _liq(SO.HORIZON_MS - 9, "8000", "900", "liq_t"),
            _holders(SO.HORIZON_MS - 9, 3)]
    a = SO.label_dead_at_24h(LAUNCH, tape, as_of_ms=AS_OF)
    b = SO.label_dead_at_24h(LAUNCH, [*reversed(tape), *tape], as_of_ms=AS_OF + 10 * H)   # dupes, order, later as_of
    assert a.label_sha256 == b.label_sha256 and a.status == "DEAD"
    assert a.reasons == ("LIQUIDITY_DRAINED", "PRICE_COLLAPSE", "HOLDERS_GONE")
    proof = SO.prove_label_causality(LAUNCH, tape, as_of_ms=AS_OF)
    assert proof["passed"] is True and proof["status"] == "DEAD"
    clash = shield.Liquidity(tape[0].at, tape[0].ref, D("1"), D("1"))
    with pytest.raises(ValueError):
        SO.label_dead_at_24h(LAUNCH, [*tape, clash], as_of_ms=AS_OF)


def _row(i, score, dead):
    status = "UNDETERMINED" if dead is None else ("DEAD" if dead else "ALIVE")
    lab = SO.OutcomeLabel(f"A{i}", f"r{i}", 0, SO.HORIZON_MS, status, (), {}, (), SO.LABEL_RULE, "x")
    return SO.CalibrationRow(f"A{i}", f"r{i}", score, 0, lab)


def _monotone_rows(n_per_band, reverse=False):
    rows, i = [], 0
    for score, dead_share in ((4, 0.8), (9, 0.5), (12, 0.2)):
        share = 1 - dead_share if reverse else dead_share
        for j in range(n_per_band):
            rows.append(_row(i, score, j < int(share * n_per_band)))
            i += 1
    return rows


def test_calibration_floor_withholds_rates_below_1000():
    rows = _monotone_rows(333)  # 999 determinate
    rows.append(_row(9999, 4, None))
    out = SO.calibrate_dead_at_24h(rows)
    assert out["verdict"] == "INSUFFICIENT_SAMPLE" and out["death_rate_by_band"] is None
    assert out["counts"]["determinate"] == 999 and out["counts"]["undetermined"] == 1 and out["mints_needed"] == 1
    with pytest.raises(ValueError):
        SO.calibrate_dead_at_24h(rows, min_mints=10)


def test_calibration_pass_fail_and_band_floor():
    assert SO.calibrate_dead_at_24h(_monotone_rows(400))["verdict"] == "PASS"
    assert SO.calibrate_dead_at_24h(_monotone_rows(400, reverse=True))["verdict"] == "FAIL"
    lopsided = _monotone_rows(10) + [_row(5000 + i, 4, i % 2 == 0) for i in range(1000)]
    assert SO.calibrate_dead_at_24h(lopsided)["verdict"] == "INSUFFICIENT_BAND_SAMPLE"


def test_meme_shield_monotonicity_verdict_has_the_floor():
    small = [(4, True)] * 9 + [(12, False)] * 9
    out = shield.calibrate_survival_monotonicity(small)
    assert out["monotonic_death_fall"] is True and out["verdict"] == "INSUFFICIENT_SAMPLE"
    assert out["verdict_eligible"] is False and out["min_mints"] == 1000
    big = [(4, i % 5 != 0) for i in range(500)] + [(12, i % 5 == 0) for i in range(500)]
    assert shield.calibrate_survival_monotonicity(big)["verdict"] == "PASS"
    with pytest.raises(ValueError):
        shield.calibrate_survival_monotonicity(small, min_mints=2)


def test_calibration_rows_from_recorder_with_torn_tail(tmp_path):
    path = tmp_path / "scored.jsonl"
    rec = Recorder(path)
    ref = _liq(60_000, "100000", "30000", "liq_ref")
    first = shield.ShieldSnapshot(LAUNCH, shield.Stamp(700, T0 + 90_000, 5), (ref,))
    rec.record_snapshot(first)
    term = _liq(SO.HORIZON_MS - 60_000, "5000", "1000", "liq_t")
    rec.record_snapshot(shield.ShieldSnapshot(LAUNCH, shield.Stamp(10**9, T0 + SO.HORIZON_MS, 0), (ref, term)))
    with path.open("ab") as fh:
        fh.write(b'{"schema":"apex.meme_desk.v1","rec')
    rows, meta = SO.calibration_rows_from_recorder(path, as_of_ms=AS_OF)
    assert meta == {"torn_tail_skipped": True, "snapshots_read": 2}
    assert len(rows) == 1 and rows[0].score == shield.evaluate_exit_triggers(first).score
    assert rows[0].score_decision_ms == T0 + 90_000 and rows[0].label.status == "DEAD"


# --------------------------------------------------------------------------- M8 listing recorder
BINANCE = json.dumps({"code": "000000", "data": {"catalogs": [{"catalogId": 48, "articles": [
    {"id": 1, "code": "c1", "title": "Binance Will List Foo (FOO) with Seed Tag Applied", "releaseDate": 1_790_000_000_000},
    {"id": 2, "code": "c2", "title": "Binance Futures Will Launch USDⓈ-Margined BARUSDT Perpetual Contract",
     "releaseDate": 1_790_000_100_000},
]}]}}).encode()
UPBIT = json.dumps({"success": True, "data": {"notices": [
    {"id": 5001, "title": "[거래] 푸(FOO) KRW 마켓 디지털 자산 추가",
     "listed_at": "2026-12-04T15:00:00.123+09:00"}]}}, ensure_ascii=False).encode("utf-8")
BYBIT = json.dumps({"retCode": 0, "result": {"total": 1, "list": [
    {"title": "New Listing: BAZUSDT Perpetual Contract", "url": "https://announcements.bybit.com/x1",
     "publishTime": 1_790_000_200_000, "dateTimestamp": 1_790_000_199_000}]}}).encode()
OKX = json.dumps({"code": "0", "data": [{"details": [
    {"title": "OKX to list QUX (QUX) for spot trading", "url": "https://www.okx.com/help/q1", "pTime": "1790000300000"}],
    "totalPage": "1"}]}).encode()
COINBASE = json.dumps([{"id": "ZED-USD", "base_currency": "ZED", "quote_currency": "USD"}]).encode()


def test_parsers_classify_and_extract():
    b = LR.parse_binance(BINANCE)
    assert [(n.kind, n.assets) for n in b] == [("listing_spot", ("FOO",)), ("listing_perp", ("BAR",))]
    u = LR.parse_upbit(UPBIT)[0]
    kst_as_utc = int(datetime(2026, 12, 4, 6, 0, 0, tzinfo=timezone.utc).timestamp()) * 1000 + 123
    assert u.assets == ("FOO",) and u.kind == "listing_spot" and u.published_ms == kst_as_utc
    assert LR.parse_bybit(BYBIT)[0].published_ms == 1_790_000_200_000
    assert LR.parse_bybit(BYBIT)[0].kind == "listing_perp" and LR.parse_bybit(BYBIT)[0].assets == ("BAZ",)
    assert LR.parse_okx(OKX)[0].assets == ("QUX",) and LR.parse_okx(OKX)[0].published_ms == 1_790_000_300_000
    cb = LR.parse_coinbase_products(COINBASE)[0]
    assert cb.published_ms is None and cb.assets == ("ZED",)


def test_parsers_fail_closed():
    for parse, bad in ((LR.parse_binance, b'{"data":{}}'), (LR.parse_bybit, b'{"retCode":10001}'),
                       (LR.parse_okx, b'{"code":"0","data":[{}]}'), (LR.parse_coinbase_products, b"{}"),
                       (LR.parse_binance, b"not json"), (LR.parse_okx, b'{"code":"0","data":[NaN]}')):
        with pytest.raises(LR.ListingParseError):
            parse(bad)
    naive = UPBIT.replace(b"+09:00", b"")
    with pytest.raises(LR.ListingParseError):
        LR.parse_upbit(naive)


class FakeNet:
    def __init__(self, bodies):
        self.bodies = dict(bodies)
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        body = self.bodies.get(url)
        if body is None:
            raise OSError("down")
        return body


class FakeClock:
    def __init__(self, start):
        self.t = start

    def __call__(self):
        self.t += 7
        return self.t


SRC = LR.SOURCES["binance_new_listings"].url


def test_network_is_off_by_default(tmp_path):
    rec = LR.ListingRecorder(tmp_path / "l.jsonl")
    res = rec.poll("binance_new_listings")
    assert res.error.startswith("NetworkDisabledError") and res.rows_written == 0
    assert not (tmp_path / "l.jsonl").exists()


def test_poll_records_receipt_and_publication_separately(tmp_path):
    net = FakeNet({SRC: BINANCE})
    clock = FakeClock(1_790_000_500_000)
    rec = LR.ListingRecorder(tmp_path / "l.jsonl", get=net, clock=clock)
    first = rec.poll("binance_new_listings")
    assert first.rows_written == 2 and first.error is None
    rows = rec.rows()
    assert all(r["backlog"] for r in rows) and rows[0]["prev_poll_received_ms"] is None
    assert rows[0]["published_ms"] == 1_790_000_000_000 and rows[0]["received_ms"] == first.received_ms
    assert rows[0]["request_sent_ms"] < rows[0]["received_ms"]
    # Second poll: one new notice; the two known ones are not written again.
    doc = json.loads(BINANCE)
    doc["data"]["catalogs"][0]["articles"].append(
        {"id": 3, "code": "c3", "title": "Binance Will List Neo (NEOX)", "releaseDate": 1_790_000_500_010})
    net.bodies[SRC] = json.dumps(doc).encode()
    second = rec.poll("binance_new_listings")
    assert second.rows_written == 1
    new = rec.rows()[-1]
    assert new["backlog"] is False and new["prev_poll_received_ms"] == first.received_ms and new["seq"] == 3
    lat = LR.latency_rows(rec.rows())
    assert lat == [{"exchange": "binance", "notice_id": "c3", "assets": ["NEOX"], "published_ms": 1_790_000_500_010,
                    "received_ms": second.received_ms,
                    "cross_clock_latency_ms": second.received_ms - 1_790_000_500_010,
                    "poll_gap_ms": second.received_ms - first.received_ms}]
    assert LR.latency_rows(rec.rows(), max_poll_gap_ms=1) == []
    net.bodies.pop(SRC)
    down = rec.poll("binance_new_listings")
    assert down.error == "OSError: down" and len(rec.rows()) == 3


def test_parse_failure_writes_nothing(tmp_path):
    rec = LR.ListingRecorder(tmp_path / "l.jsonl", get=FakeNet({SRC: b'{"data":{}}'}), clock=FakeClock(1))
    res = rec.poll("binance_new_listings")
    assert res.error.startswith("ListingParseError") and res.rows_written == 0


def test_resume_after_torn_line_keeps_chain_and_dedupe(tmp_path):
    path = tmp_path / "l.jsonl"
    net = FakeNet({SRC: BINANCE})
    LR.ListingRecorder(path, get=net, clock=FakeClock(10)).poll("binance_new_listings")
    good = path.read_bytes()
    with path.open("ab") as fh:
        fh.write(b'{"schema":"apex.meme_desk.listing_recorder.v1","seq":3,"tit')
    rec = LR.ListingRecorder(path, get=net, clock=FakeClock(100))
    assert rec.torn_bytes_recovered > 0 and path.read_bytes() == good
    assert Path(str(path) + ".torn").read_bytes().startswith(b'{"schema"')
    assert rec.poll("binance_new_listings").rows_written == 0          # seen ids restored
    doc = json.loads(BINANCE)
    doc["data"]["catalogs"][0]["articles"].append(
        {"id": 4, "code": "c4", "title": "Binance Will List Kay (KAY)", "releaseDate": 1_790_000_900_000})
    net.bodies[SRC] = json.dumps(doc).encode()
    assert rec.poll("binance_new_listings").rows_written == 1
    rows = rec.rows()
    assert [r["seq"] for r in rows] == [1, 2, 3] and rows[2]["prev_row_sha256"] == rows[1]["row_sha256"]


def test_corrupt_middle_row_refuses_to_open(tmp_path):
    path = tmp_path / "l.jsonl"
    LR.ListingRecorder(path, get=FakeNet({SRC: BINANCE}), clock=FakeClock(10)).poll("binance_new_listings")
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(lines[0].replace(b"Foo", b"Fox") + lines[1])
    with pytest.raises(LR.ListingRecorderError):
        LR.ListingRecorder(path)


def test_all_sources_poll_with_fakes(tmp_path):
    bodies = {LR.SOURCES["binance_new_listings"].url: BINANCE, LR.SOURCES["upbit_trade_notices"].url: UPBIT,
              LR.SOURCES["bybit_new_crypto"].url: BYBIT, LR.SOURCES["okx_new_listings"].url: OKX,
              LR.SOURCES["coinbase_products"].url: COINBASE}
    rec = LR.ListingRecorder(tmp_path / "l.jsonl", get=FakeNet(bodies), clock=FakeClock(1_790_001_000_000))
    results = rec.poll_all()
    assert all(r.error is None for r in results) and sum(r.rows_written for r in results) == 6
    assert {r["exchange"] for r in rec.rows()} == {"binance", "upbit", "bybit", "okx", "coinbase"}


# --------------------------------------------------------------------------- flow calendar receipt stamp
def _entry(entry_id, announced, received=None, hole="H10"):
    payload = det.build_sample_inputs(announced)[hole]
    return det.FlowCalendarEntry(entry_id=entry_id, hole=hole, announced_at_ms=announced,
                                 effective_at_ms=announced + H, coin="FOO", payload=payload, received_at_ms=received)


def test_flow_calendar_gates_on_receipt_and_measures_latency():
    t = det.SAMPLE_NOW_MS
    late = _entry("late", t, received=t + 90_000)
    replay = _entry("replay", t)
    cal = det.UnifiedFlowCalendar([late, replay])
    assert [e.entry_id for e in cal.visible_events_at(t)] == ["replay"]
    assert [e.entry_id for e in cal.visible_events_at(t + 90_000)] == ["replay", "late"]
    rows = {r["entry_id"]: r for r in cal.evaluate_at(t + 90_000)["events"]}
    assert rows["late"]["receipt_latency_ms"] == 90_000 and "received_at_ms" not in rows["replay"]
    act = cal.latency_to_act("late", t + 95_000)
    assert act["published_to_receipt_ms"] == 90_000 and act["receipt_to_act_ms"] == 5_000
    assert act["published_to_act_ms"] == 95_000 and act["measurable"] is True
    assert cal.latency_to_act("replay", t)["measurable"] is False
    with pytest.raises(det.DetectiveFileError):
        cal.latency_to_act("late", t + 1)
    rep = cal.latency_report()
    assert rep["unstamped_entries"] == 1 and rep["holes"]["H10"]["median_ms"] == 90_000
    with pytest.raises(det.DetectiveFileError):
        _entry("bad", t, received=-1)


def test_flow_calendar_causality_proof_with_receipt_stamps():
    t = det.SAMPLE_NOW_MS
    entries = [_entry("a", t - 10 * H, received=t - 10 * H + 30_000), _entry("b", t - 5 * H, received=t + 1)]
    proof = det.prove_flow_calendar_h9_h13_causality(entries, [t - 9 * H, t], cutoff_ms=t)
    assert proof["passed"] is True


def test_listing_row_enters_flow_calendar_with_both_clocks(tmp_path):
    rec = LR.ListingRecorder(tmp_path / "l.jsonl", get=FakeNet({SRC: BINANCE}), clock=FakeClock(1_790_000_500_000))
    rec.poll("binance_new_listings")
    row = rec.rows()[0]
    entry = LR.to_flow_calendar_entry(row, hole="H10", effective_at_ms=row["published_ms"] + H,
                                      payload=det.build_sample_inputs(row["published_ms"])["H10"])
    assert entry.announced_at_ms == row["published_ms"] and entry.received_at_ms == row["received_ms"]
    assert entry.known_at_ms == row["received_ms"] and entry.coin == "FOO"
    with pytest.raises(ValueError):
        LR.to_flow_calendar_entry({**row, "published_ms": None}, hole="H10", effective_at_ms=0, payload={})


def test_listing_inference_across_caches_and_local_census(tmp_path):
    import pandas as pd

    root = tmp_path / "data"
    (root / "funding").mkdir(parents=True)
    (root / "funding_raw").mkdir()
    (root / "hl" / "funding_recent").mkdir(parents=True)
    t0 = pd.Timestamp("2024-01-01")
    hrs = lambda start, n: pd.DatetimeIndex([start + pd.Timedelta(hours=h) for h in range(n)])
    pd.DataFrame({"rate": [0.0001] * 30}, index=hrs(t0, 30)).to_parquet(root / "funding" / "hyperliquid_ABC.parquet")
    pd.DataFrame({"rate": [0.0001] * 9}, index=pd.DatetimeIndex([t0 + pd.Timedelta(hours=8 * k) for k in range(9)])
                 ).to_parquet(root / "funding" / "binance_ABCUSDT.parquet")
    r0 = pd.Timestamp("2026-03-25")
    pd.DataFrame({"rate": [0.0001] * 5}, index=hrs(r0, 5)).to_parquet(root / "hl" / "funding_recent" / "OLDR.parquet")
    pd.DataFrame({"rate": [0.0002] * 5}, index=hrs(r0 + pd.Timedelta(days=20), 5)).to_parquet(
        root / "hl" / "funding_recent" / "NEWC.parquet")
    pd.DataFrame({"t": [r0 + pd.Timedelta(hours=4 * k) for k in range(6)], "rate": [0.0003] * 6}).to_parquet(
        root / "funding_raw" / "NEWCUSDT.parquet")
    bn, hl, listings = R.load_recorded_funding(root)
    assert [e.coin for e in listings] == ["NEWC"]           # OLDR starts with its cache: not a listing
    assert listings[0].known_ms == int((r0 + pd.Timedelta(days=20)).value // 1_000_000)
    assert set(hl) == {"ABC", "OLDR", "NEWC"} and set(bn) == {"ABC", "NEWC"}
    assert bn["NEWC"][2].interval_h == 4
    census = R.coverage_census(root)
    assert census["h8_inferred_listings"] == 1 and census["h8_inferred_listings_with_binance_hedge"] == 1
    assert census["kind"] == "coverage_census_no_outcomes"

"""W61 A11: O2 adapter from hl_liq_map snapshots to the O2 engine. Conversion, causality, fail-closed context, idempotent log."""
from __future__ import annotations

import gzip
import json
from decimal import Decimal

import pytest

from apex.liq_desk import o2_liq_map_adapter as a

T = a.FIXTURE_T_MS


def _ctx_fn(ctx, book, trades):
    return lambda c, t, m: a.market_context_from_tape_rows(c, t, m, ctx, book, trades)


def test_bins_become_exact_aggregated_positions():
    mark, pos, notes = a.snapshot_positions(a.fixture_snapshot(), "BTC")
    assert mark == Decimal("60000.0")
    by_id = {p["position_id"]: p for p in pos}
    assert by_id["bin:BTC:LONG:-5"]["liq_px"] == Decimal("60000.0") * (1 + Decimal("-4.5") * Decimal("0.25") / 100)
    assert by_id["bin:BTC:LONG:-5"]["notional_usd"] == Decimal("3000000.0")
    assert by_id["bin:BTC:SHORT:3"]["liq_px"] > mark
    assert notes["unique_wallets_meaning"] == "bins" and notes["leverage_known"] is False
    bad = a.fixture_snapshot()
    bad["map"]["BTC"]["long"]["2"] = 1.0                     # a long bin above the mark cannot exist
    with pytest.raises(a.O2AdapterError, match="BAD_SNAPSHOT"):
        a.snapshot_positions(bad, "BTC")


def test_fixture_runs_the_engine_end_to_end():
    out = a.process_snapshot(a.Path("f.json.gz"), doc=a.fixture_snapshot(), context_fn=_ctx_fn(*a.fixture_tape_rows()))
    btc = out["coins"]["BTC"]
    assert btc["status"] == "OK"
    assert btc["o2_front_run_magnet"]["action"] == "SHORT_INTO_LONG_CLUSTER"
    assert btc["o2_liquidation_map"]["nearest_dense_long"]["bucket_index"] == -3
    assert btc["market_context"]["provenance"]["depth_truncated"] is True
    assert a.verify_doc(out) and not a.verify_doc({**out, "t_ms": out["t_ms"] + 1})


def test_rows_after_the_snapshot_change_nothing():
    ctx, book, trades = a.fixture_tape_rows()
    base = a.process_snapshot(a.Path("f.json.gz"), doc=a.fixture_snapshot(), context_fn=_ctx_fn(ctx, book, trades))
    later_ctx = ctx + [{"time": T + 1, "coin": "BTC", "mark": "1", "oi": "999999"}]
    later_book = book + [{"time": T + 1, "coin": "BTC", "side": s, "level": 0, "px": p, "sz": "1e9"} for s, p in (("B", "1"), ("A", "2"))]
    later_trades = trades + [{"time": T, "coin": "BTC", "px": "1", "sz": "1e12"}]   # [t-1h, t): a trade AT t is not known yet
    after = a.process_snapshot(a.Path("f.json.gz"), doc=a.fixture_snapshot(), context_fn=_ctx_fn(later_ctx, later_book, later_trades))
    assert after["snapshot_sha256"] == base["snapshot_sha256"]


def test_momentum_is_measured_on_one_series():
    ctx, book, trades = a.fixture_tape_rows(prev_mark="60300")
    m = a.market_context_from_tape_rows("BTC", T, Decimal("60010"), ctx, book, trades)["market"]
    assert m["prev_mark_px"] == Decimal("60010") * Decimal("60300") / Decimal("60000")


@pytest.mark.parametrize("cut,why", [("ctx", "ctx_missing_or_stale"), ("ref", "momentum_reference_missing"),
                                     ("book", "book_stale"), ("trades", "zero_volume_oi_or_depth")])
def test_missing_context_fails_closed(cut, why):
    ctx, book, trades = a.fixture_tape_rows()
    if cut == "ctx":
        ctx = [r for r in ctx if r["time"] < T - a.CTX_MAX_AGE_MS - 1]
    if cut == "ref":
        ctx = [r for r in ctx if r["time"] > T - a.MOMENTUM_LOOKBACK_MS]
    if cut == "book":
        book = [{**r, "time": T - a.BOOK_MAX_AGE_MS - 1} for r in book]
    if cut == "trades":
        trades = []
    with pytest.raises(a.O2AdapterError) as exc:
        a.market_context_from_tape_rows("BTC", T, Decimal("60000"), ctx, book, trades)
    assert why in str(exc.value)


def test_o4_alert_vetoes_and_a_stale_alert_fails_closed():
    fn = _ctx_fn(*a.fixture_tape_rows())
    fresh = {"now_ms": T - 5_000, "o4_vetoed_tokens": ["BTC"]}
    out = a.process_snapshot(a.Path("f.json.gz"), doc=a.fixture_snapshot(), context_fn=fn, o4_alert=fresh)
    assert out["coins"]["BTC"]["o2_front_run_magnet"]["action"] == "BLOCKED_O4_SELF_DEFENCE"
    stale = {"now_ms": T - 31_000, "o4_vetoed_tokens": []}
    out = a.process_snapshot(a.Path("f.json.gz"), doc=a.fixture_snapshot(), context_fn=fn, o4_alert=stale)
    assert out["coins"]["BTC"]["o4_alert"] == "INVALID_OR_STALE_FAIL_CLOSED"
    assert out["coins"]["BTC"]["o2_front_run_magnet"]["action"] == "BLOCKED_O4_SELF_DEFENCE"


def test_folder_run_is_idempotent_and_sealed(tmp_path):
    snaps = tmp_path / "snaps"
    snaps.mkdir()
    with gzip.open(snaps / "20261204T1200Z.json.gz", "wt", encoding="utf-8") as fh:
        json.dump(a.fixture_snapshot(), fh)
    (snaps / "20261204T1300Z.json.gz").write_bytes(b"torn")
    rows, latest = tmp_path / "rows.jsonl", tmp_path / "latest.json"
    fn = _ctx_fn(*a.fixture_tape_rows())
    first = a.run_folder(snaps, context_fn=fn, rows_path=rows, latest_path=latest)
    assert first["processed"] == 2 and first["status_counts"] == {"OK": 1, "SNAPSHOT_UNREADABLE": 1}
    again = a.run_folder(snaps, context_fn=fn, rows_path=rows, latest_path=latest)
    assert again["processed"] == 0
    logged = [json.loads(x) for x in rows.read_text().splitlines()]
    assert len(logged) == 2 and all(a.verify_doc(r, "row_sha256") for r in logged)
    assert logged[0]["magnet_action"] == "SHORT_INTO_LONG_CLUSTER"
    assert a.verify_doc(json.loads(latest.read_text()))


def _hl_post(t_ms, lag_ms=1_000):
    def post(body):
        if body["type"] == "metaAndAssetCtxs":
            return [{"universe": [{"name": "BTC"}]}, [{"openInterest": "1000", "markPx": "60000"}]]
        if body["type"] == "l2Book":
            lv = lambda s: [{"px": str(60000 + s * (1 + i * 30)), "sz": "1", "n": 1} for i in range(20)]
            return {"levels": [lv(-1), lv(1)], "time": t_ms}
        bars = [{"t": t_ms - (k + 1) * 60_000, "c": "60300" if k >= 15 else "60000", "v": "2"} for k in range(70)]
        bars.append({"t": t_ms, "c": "1", "v": "1e12"})          # the forming bar: never used
        return bars
    return post


def test_live_hl_context_is_causal_and_time_bounded():
    clock = iter(range(T + 1_000, T + 2_000, 100))
    ctx = a.market_context_from_hl("BTC", T, Decimal("60000"), _hl_post(T), lambda: next(clock))
    assert ctx["market"]["prev_mark_px"] == Decimal("60000") * Decimal("60300") / Decimal("60000")
    assert ctx["market"]["volume_1h_usd"] < Decimal("1e9")
    late = iter(range(T + 31_000, T + 40_000, 100))
    with pytest.raises(a.O2AdapterError, match="NO_MARKET_CONTEXT"):
        a.market_context_from_hl("BTC", T, Decimal("60000"), _hl_post(T), lambda: next(late))


def test_flags_say_paper_only():
    assert a.PAPER_SHADOW_ONLY is True and a.LIVE_ORDER_CAPABLE is False

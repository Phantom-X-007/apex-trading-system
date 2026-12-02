"""Wave 50-2 (Lane B): P13 Center Book pod netting seam, P16 execution slippage meter and the Rust hot-path bridge seam.

Rejection, reduction, conservation, idempotency, slippage sign/gap, sealed persistence + tamper detection and Rust bridge fallback tests.
Pure fixtures only: no network, no keys, no orders."""
from __future__ import annotations

import ast
import json
import random
import subprocess
import sys
from decimal import Decimal as D
from decimal import localcontext
from pathlib import Path

import pytest

from apex.live import center_book_netting_seam as cb
from apex.live import execution_slippage_meter as sm
from apex.live import seam_store as ss

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000_000


def intent(cloid, pod, symbol, qty, side, px="100", ts=NOW - 1_000, **kw):
    return {"cloid": cloid, "pod": pod, "symbol": symbol, "side": side, "qty": D(qty) if isinstance(qty, str) else qty,
            "ref_px": D(px) if isinstance(px, str) else px, "ts_ms": ts, **kw}


def net(batch, **kw):
    kw.setdefault("enabled", True)
    kw.setdefault("now_ms", NOW)
    return cb.net_pod_intents(batch, **kw)


def signed_open(items, symbol):
    return sum((i["side"] * i["qty"] for i in items if i["symbol"] == symbol and not cb.is_risk_reduction(i)), D(0))


def assert_passthrough(res, batch, reason_prefix=None):
    assert res.intents_out == tuple(batch)
    assert all(a is b for a, b in zip(res.intents_out, batch))
    assert res.netting_active is False
    assert res.crossed_notional_usd == D(0) and res.est_fees_saved_usd == D(0) and res.est_fees_saved_floor_usd == D(0)
    if reason_prefix is None:
        assert res.fail_closed_reason is None
    else:
        assert res.fail_closed_reason and res.fail_closed_reason.startswith(reason_prefix)


# ------------------------------------------------------------------------------------------------------------------ P13 switch: OFF
@pytest.mark.parametrize("value, on", [("1", True), ("0", False), ("", False), (" 1", False), ("1 ", False), ("true", False),
                                       ("TRUE", False), ("yes", False), ("on", False), ("1.0", False), ("2", False), ("-1", False)])
def test_netting_env_flag_only_exact_one_turns_it_on(value, on):
    assert cb.netting_enabled({cb.ENV_FLAG: value}) is on


def test_netting_env_flag_defaults_off(monkeypatch):
    monkeypatch.delenv(cb.ENV_FLAG, raising=False)
    assert cb.netting_enabled() is False
    assert cb.netting_enabled({}) is False
    monkeypatch.setenv(cb.ENV_FLAG, "1")
    assert cb.netting_enabled() is True


@pytest.mark.parametrize("flag", [False, None, "1", 1, "true", D(1)])
def test_disabled_or_non_bool_enabled_passes_through_unchanged(flag):
    batch = [intent("a", "p1", "BTC", "1", 1), intent("b", "p2", "BTC", "1", -1)]
    res = cb.net_pod_intents(batch, enabled=flag, now_ms=NOW)
    assert_passthrough(res, batch)
    assert res.enabled is False


def test_default_call_is_off():
    batch = [intent("a", "p1", "BTC", "1", 1), intent("b", "p2", "BTC", "1", -1)]
    assert_passthrough(cb.net_pod_intents(batch), batch)


# ------------------------------------------------------------------------------------------------------------------ P13 netting math
def test_nets_opposing_pods_with_exact_conservation_and_fee_meter():
    batch = [intent("a", "p1", "BTC", "1.5", 1), intent("c", "p3", "SOL", "3", 1), intent("b", "p2", "BTC", "1", -1)]
    res = net(batch)
    assert res.netting_active is True and res.fail_closed_reason is None
    assert [o["cloid"] for o in res.intents_out][1] == "c"
    btc = [o for o in res.intents_out if o["symbol"] == "BTC"]
    assert len(btc) == 1 and btc[0]["side"] == 1 and btc[0]["qty"] == D("0.5") and btc[0]["reduce_only"] is False
    assert btc[0]["pod"] == cb.NETTED_POD and btc[0]["netted_from"] == ["a", "b"] and btc[0]["ts_ms"] == NOW - 1_000
    assert signed_open(res.intents_out, "BTC") == signed_open(batch, "BTC") == D("0.5")
    assert signed_open(res.intents_out, "SOL") == signed_open(batch, "SOL")
    assert res.crossed_notional_usd == D("100")                         # 1 BTC crossed at 100
    assert res.est_fees_saved_usd == D("0.09")                          # 2 legs x 100 x 4.5 bp
    assert res.est_fees_saved_floor_usd == D("0.03")                    # 2 legs x 100 x 1.5 bp
    assert res.symbols["BTC"]["crossed_qty"] == D("1") and res.symbols["BTC"]["net_signed_qty"] == D("0.5")
    assert all(isinstance(v, D) for v in (res.crossed_notional_usd, res.est_fees_saved_usd, res.est_fees_saved_floor_usd))


def test_full_cross_routes_nothing_for_that_symbol():
    batch = [intent("a", "p1", "ETH", "2", 1, px="3000.5"), intent("b", "p2", "ETH", "2", -1, px="3000.5")]
    res = net(batch)
    assert res.intents_out == ()
    assert res.crossed_notional_usd == D("6001.0")
    assert res.est_fees_saved_usd == D("5.40090")


def test_custom_fee_rates_and_three_pods():
    batch = [intent("a", "p1", "BTC", "1", 1), intent("b", "p2", "BTC", "2", 1), intent("c", "p3", "BTC", "1.5", -1)]
    res = net(batch, taker_fee_bp=D("9"), maker_fee_bp=D("3"))
    (only,) = res.intents_out
    assert only["side"] == 1 and only["qty"] == D("1.5")
    assert res.crossed_notional_usd == D("150") and res.est_fees_saved_usd == D("0.27") and res.est_fees_saved_floor_usd == D("0.09")


def test_one_sided_symbols_are_not_merged():
    batch = [intent("a", "p1", "BTC", "1", 1), intent("b", "p2", "BTC", "2", 1), intent("c", "p3", "ETH", "1", -1)]
    assert_passthrough(net(batch), batch)


def test_residual_cloid_deterministic_order_free_and_idempotent():
    batch = [intent("a", "p1", "BTC", "1.50", 1), intent("b", "p2", "BTC", "1", -1)]
    first, again = net(batch), net(list(reversed(batch)))
    assert first.intents_out[0]["cloid"] == again.intents_out[0]["cloid"]
    same_value = [intent("a", "p1", "BTC", "1.5", 1), intent("b", "p2", "BTC", "1.0", -1)]
    assert net(same_value).intents_out[0]["cloid"] == first.intents_out[0]["cloid"]
    cloid = first.intents_out[0]["cloid"]
    assert cloid.startswith("0x") and len(cloid) == 34 and int(cloid, 16) >= 0
    other = [intent("a", "p1", "BTC", "1.5", 1), intent("x", "p2", "BTC", "1", -1)]
    assert net(other).intents_out[0]["cloid"] != cloid
    replay = net(first.intents_out)                                       # netting its own output changes nothing
    assert replay.intents_out == first.intents_out and replay.netting_active is False
    assert net(batch).intents_out == first.intents_out                    # pure: same input, same output


def test_randomised_batches_conserve_quantity_and_never_touch_reductions():
    rng = random.Random(5002)
    for case in range(300):
        batch = []
        for k in range(rng.randint(1, 12)):
            sym = rng.choice(["BTC", "ETH", "SOL", "HYPE"])
            px = {"BTC": "65000.5", "ETH": "3000.25", "SOL": "150.125", "HYPE": "30.01"}[sym]
            kw = {"reduce_only": True} if rng.random() < 0.15 else {}
            qty = D(rng.randint(1, 10_000)) / D(1000)
            batch.append(intent(f"c{case}-{k}", f"p{rng.randint(1, 4)}", sym, qty, rng.choice([1, -1]), px=px, **kw))
        res = net(batch)
        assert res.fail_closed_reason is None
        reds = [i for i in batch if cb.is_risk_reduction(i)]
        assert list(res.intents_out[:len(reds)]) == reds if res.netting_active else list(res.intents_out) == batch
        assert sum(1 for o in res.intents_out if cb.is_risk_reduction(o)) == len(reds)
        for sym in ("BTC", "ETH", "SOL", "HYPE"):
            assert signed_open(res.intents_out, sym) == signed_open(batch, sym)
        cloids = [o["cloid"] for o in res.intents_out]
        assert len(cloids) == len(set(cloids))
        assert res.crossed_notional_usd >= 0 and res.est_fees_saved_usd >= res.est_fees_saved_floor_usd >= 0
        assert net(res.intents_out).intents_out == res.intents_out


# ------------------------------------------------------------------------------------------------------------------ P13 reductions
@pytest.mark.parametrize("flag", [{"reduce_only": True}, {"is_risk_reduction": True}])
def test_reductions_go_first_unchanged_and_keep_their_symbol_gross(flag):
    red = intent("r", "risk", "BTC", "5", -1, **flag)
    batch = [intent("a", "p1", "BTC", "1", 1), intent("e1", "p1", "ETH", "1", 1), red, intent("b", "p2", "BTC", "1", -1),
             intent("e2", "p2", "ETH", "1", -1)]
    res = net(batch)
    assert res.intents_out[0] is red and res.risk_reductions == 1
    assert [o["cloid"] for o in res.intents_out if o["symbol"] == "BTC"] == ["r", "a", "b"]   # BTC openings stay gross
    assert all(o["symbol"] != "ETH" for o in res.intents_out)                                   # ETH fully crossed
    assert "BTC" not in res.symbols


@pytest.mark.parametrize("action", ["HALT", "FLATTEN", "halt", " Flatten "])
def test_halt_or_flatten_in_batch_suspends_netting_and_passes_everything(action):
    batch = [intent("a", "p1", "BTC", "1", 1), intent("h", "risk", "BTC", "1", -1, action=action), intent("b", "p2", "BTC", "1", -1)]
    res = net(batch)
    assert_passthrough(res, batch, "halt_or_flatten_in_batch")
    assert res.risk_reductions == 1


@pytest.mark.parametrize("bad", [
    {"qty": D("NaN")}, {"qty": D("sNaN")}, {"qty": D("Infinity")}, {"ref_px": D("-Infinity")}, {"qty": D("-1")}, {"qty": D("0")},
    {"qty": 1.0}, {"qty": 1}, {"qty": "1"}, {"ref_px": 100.0}, {"side": True}, {"side": 2}, {"side": "BUY"}, {"cloid": None},
    {"cloid": ""}, {"cloid": " a2"}, {"symbol": ""}, {"symbol": "BTC "}, {"symbol": None}, {"ts_ms": NOW - 30_001}, {"ts_ms": NOW + 2_001},
    {"ts_ms": None}, {"ts_ms": True}, {"ts_ms": float(NOW)}, {"ts_ms": 0}, {"reduce_only": "no"}, {"is_risk_reduction": 0.0},
    {"action": 5}, {"cloid": "r"}])
def test_malformed_peer_fails_closed_and_never_blocks_the_reduction(bad):
    red = intent("r", "risk", "BTC", "3", -1, reduce_only=True)
    batch = [intent("a", "p1", "BTC", "1", 1), red, {**intent("a2", "p2", "BTC", "1", -1), **bad}]
    res = net(batch)
    assert_passthrough(res, batch, "")
    assert red in res.intents_out


class Explosive:
    """A foreign flag object whose truth value raises (as a numpy array's does)."""
    def __bool__(self):
        raise ValueError("ambiguous truth value")


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("red_kw", [{"cloid": ["x"]}, {"symbol": {"a": 1}}, {"symbol": None}, {"reduce_only": Explosive()},
                                    {"reduce_only": 0}, {"reduce_only": "false"}])
def test_malformed_reduction_itself_never_raises_and_still_passes(enabled, red_kw):
    red = {**intent("r", "risk", "BTC", "3", -1, reduce_only=True), **red_kw}
    batch = [intent("a", "p1", "BTC", "1", 1), red, intent("b", "p2", "BTC", "1", -1)]
    res = net(batch, enabled=enabled)
    assert res.intents_out == tuple(batch) and res.netting_active is False and res.crossed_notional_usd == D(0)
    assert res.risk_reductions == 1 and any(o is red for o in res.intents_out)
    assert (res.fail_closed_reason is None) is (not enabled or "cloid" in red_kw)   # a list cloid: its symbol (BTC) stays gross


@pytest.mark.parametrize("kw, reason", [
    ({"taker_fee_bp": D("NaN")}, "bad_fee_rates"), ({"maker_fee_bp": D("-0.1")}, "bad_fee_rates"),
    ({"taker_fee_bp": 4.5}, "bad_fee_rates"), ({"maker_fee_bp": D("5")}, "bad_fee_rates"), ({"taker_fee_bp": D("101")}, "bad_fee_rates"),
    ({"now_ms": None}, "bad_clock"), ({"now_ms": float(NOW)}, "bad_clock"), ({"now_ms": True}, "bad_clock"),
    ({"max_age_ms": 0}, "bad_clock")])
def test_bad_rates_or_clock_fail_closed(kw, reason):
    batch = [intent("a", "p1", "BTC", "1", 1), intent("b", "p2", "BTC", "1", -1)]
    assert_passthrough(net(batch, **kw), batch, reason)


def test_non_mapping_intent_and_ref_px_mismatch_and_inexact_fail_closed():
    batch = [intent("a", "p1", "BTC", "1", 1), ("not", "a", "mapping")]
    assert_passthrough(net(batch), batch, "malformed_intent[1]")
    batch = [intent("a", "p1", "BTC", "1", 1, px="100"), intent("b", "p2", "BTC", "1", -1, px="100.01")]
    assert_passthrough(net(batch), batch, "ref_px_mismatch:BTC")
    batch = [intent("a", "p1", "BTC", D("1." + "1" * 90), 1), intent("b", "p2", "BTC", "1", -1)]
    assert_passthrough(net(batch), batch, "inexact_decimal")


@pytest.mark.parametrize("bad", ["BTC", b"x", {"a": 1}])
def test_intents_container_must_be_a_sequence(bad):
    with pytest.raises(TypeError):
        cb.net_pod_intents(bad, enabled=True, now_ms=NOW)


def test_seam_is_context_independent():
    batch = [intent("a", "p1", "BTC", "123456789.123456789", 1, px="65000.123456"), intent("b", "p2", "BTC", "1", -1, px="65000.123456")]
    want = net(batch)
    with localcontext() as ctx:
        ctx.prec = 3
        got = net(batch)
    assert got.intents_out == want.intents_out and got.est_fees_saved_usd == want.est_fees_saved_usd
    assert want.crossed_notional_usd == D("65000.123456")


# ------------------------------------------------------------------------------------------------------------------ P13 telemetry
def test_netting_telemetry_is_sealed_and_tamper_evident(tmp_path):
    path = tmp_path / "netting.json"
    res = net([intent("a", "p1", "BTC", "1.5", 1), intent("b", "p2", "BTC", "1", -1)])
    rec = cb.append_netting_telemetry(path, res, now_ms=NOW)
    assert isinstance(rec["est_fees_saved_usd"], str) and len(rec["sha256"]) == 64
    assert D(rec["crossed_notional_usd"]) == D("100") and D(rec["est_fees_saved_usd"]) == D("0.09")
    cb.append_netting_telemetry(path, net([intent("a", "p1", "BTC", "1", 1)], enabled=False), now_ms=NOW + 1)
    ok, reason, records = ss.verify_sealed(path)
    assert ok and reason == "ok" and [r["netting_active"] for r in records] == [True, False]
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["records"][0]["est_fees_saved_usd"] = "9.00"
    path.write_text(json.dumps(doc), encoding="utf-8")
    assert ss.verify_sealed(path)[:2] == (False, "tampered")
    with pytest.raises(ss.SealBroken):
        cb.append_netting_telemetry(path, res, now_ms=NOW + 2)
    with pytest.raises(ValueError):
        cb.append_netting_telemetry(tmp_path / "x.json", res, now_ms=0)


# ------------------------------------------------------------------------------------------------------------------ P16 slippage meter
def fill(side_, px, mid="100", model="2", **kw):
    args = dict(symbol="BTC", side=side_, decision_mid=D(mid), fill_px=D(px), qty=D("2"), modelled_slip_bp=D(model),
                decision_ts_ms=NOW, fill_ts_ms=NOW + 250, cloid="0x" + "ab" * 16)
    args.update(kw)
    return sm.record_fill_slippage(**args)


@pytest.mark.parametrize("side, px, realised, gap", [
    ("BUY", "100.05", "5.000000", "3.000000"),        # bought above the mid: adverse
    ("BUY", "99.95", "-5.000000", "-7.000000"),       # bought below: favourable
    ("SELL", "99.95", "5.000000", "3.000000"),        # sold below: adverse
    ("SELL", "100.05", "-5.000000", "-7.000000"),     # sold above: favourable
    ("SELL", "100", "0.000000", "-2.000000"),
    ("BUY", "100.0001", "0.010000", "-1.990000")])
def test_slippage_sign_and_gap_for_buy_and_sell(side, px, realised, gap):
    r = fill(side, px)
    assert r["ok"] is True and r["reason"] is None
    assert r["realised_slip_bp"] == D(realised) and str(r["realised_slip_bp"]) == realised
    assert r["gap_bp"] == D(gap) and r["gap_bp"] == r["realised_slip_bp"] - r["modelled_slip_bp"]
    assert r["notional_usd"] == D("2") * D(px) and r["latency_ms"] == 250 and r["backend"] == sm.PYTHON
    assert all(isinstance(r[k], D) for k in ("realised_slip_bp", "modelled_slip_bp", "gap_bp", "notional_usd", "fill_px"))


def test_slippage_rounding_is_half_even_and_context_free():
    assert fill("BUY", "3.0000001", mid="3")["realised_slip_bp"] == D("0.000333")
    with localcontext() as ctx:
        ctx.prec = 2
        r = fill("BUY", "100.05")
    assert r["realised_slip_bp"] == D("5.000000") and r["notional_usd"] == D("200.10")
    as_strings = fill("BUY", "100.05", decision_mid="100", fill_px="100.05", qty="2", modelled_slip_bp="2")   # exact decimal strings
    assert as_strings["ok"] is True and as_strings["realised_slip_bp"] == D("5") and as_strings["gap_bp"] == D("3")


@pytest.mark.parametrize("kw, reason", [
    ({"side": "buy"}, "bad_side"), ({"side": 1}, "bad_side"), ({"side": None}, "bad_side"),
    ({"decision_mid": D("0")}, "bad_price"), ({"decision_mid": D("-100")}, "bad_price"), ({"decision_mid": D("NaN")}, "bad_price"),
    ({"fill_px": D("Infinity")}, "bad_price"), ({"fill_px": "inf"}, "bad_price"), ({"fill_px": 100.05}, "bad_price"),
    ({"fill_px": "abc"}, "bad_price"), ({"fill_px": None}, "bad_price"), ({"decision_mid": 100}, "bad_price"),
    ({"qty": D("0")}, "bad_qty"), ({"qty": D("-2")}, "bad_qty"), ({"qty": 2.0}, "bad_qty"),
    ({"modelled_slip_bp": D("NaN")}, "bad_model"), ({"modelled_slip_bp": 2.0}, "bad_model"),
    ({"decision_ts_ms": None}, "missing_timestamp"), ({"fill_ts_ms": 0}, "missing_timestamp"),
    ({"fill_ts_ms": True}, "missing_timestamp"), ({"decision_ts_ms": float(NOW)}, "missing_timestamp"),
    ({"fill_ts_ms": NOW - 1}, "fill_before_decision"), ({"symbol": ""}, "bad_symbol"), ({"symbol": " BTC"}, "bad_symbol"),
    ({"cloid": 5}, "bad_id"), ({"venue": None}, "bad_id")])
def test_unsound_fills_fail_closed_with_no_numbers(kw, reason):
    r = fill("BUY", "100.05", **kw)
    assert r["ok"] is False and r["reason"] == reason
    assert not {"realised_slip_bp", "gap_bp", "notional_usd"} & set(r)


def test_summary_means_weights_and_rejections():
    recs = [fill("BUY", "100.05"), fill("SELL", "100.05"), fill("BUY", "100.1", qty=D("6")), fill("BUY", "nan")]
    s = sm.summarize_slippage_gap(recs)
    assert s["status"] == "ok" and s["fills"] == 3 and s["rejected"] == 1
    assert s["mean_realised_slip_bp"] == D("3.333333")                 # (5 - 5 + 10) / 3
    assert s["mean_gap_bp"] == D("1.333333") and s["mean_modelled_slip_bp"] == D("2.000000")
    assert s["notional_usd"] == D("200.10") + D("200.10") + D("600.6")
    want = (D(3) * D("200.10") + D(-7) * D("200.10") + D(8) * D("600.6")) / s["notional_usd"]
    assert s["notional_weighted_gap_bp"] == want.quantize(D("0.000001"))
    assert s["worst_gap_bp"] == D("8.000000")
    assert sm.summarize_slippage_gap([])["status"] == "no_data"
    assert sm.summarize_slippage_gap([fill("BUY", "nan")]) == {"status": "no_data", "reason": None, "fills": 0, "rejected": 1}


@pytest.mark.parametrize("mutate", [
    lambda r: r.update(gap_bp=r["gap_bp"] + D("0.000001")), lambda r: r.update(realised_slip_bp=5.0),
    lambda r: r.update(notional_usd=D("0")), lambda r: r.update(modelled_slip_bp="NaN"), lambda r: r.pop("gap_bp"),
    lambda r: r.update(ok="yes")])
def test_summary_fails_closed_on_inconsistent_record(mutate):
    bad = fill("BUY", "100.05")
    mutate(bad)
    s = sm.summarize_slippage_gap([fill("SELL", "99.9"), bad])
    assert s["status"] == "fail_closed" and s["fills"] == 0 and "mean_gap_bp" not in s
    assert sm.summarize_slippage_gap([fill("BUY", "100.05"), "junk"])["status"] == "fail_closed"


def test_slippage_persists_sealed_and_detects_tampering(tmp_path):
    path = tmp_path / "slip" / "slippage.json"
    for r in (fill("BUY", "100.05"), fill("SELL", "99.9"), fill("BUY", "0")):
        sm.persist_slippage_record(path, r)
    assert path.with_name(path.name + ".bak").exists()
    s = sm.summarize_slippage_file(path)
    assert s["status"] == "ok" and s["fills"] == 2 and s["rejected"] == 1 and s["mean_gap_bp"] == D("5.500000")
    good = path.read_text(encoding="utf-8")
    for tamper in (lambda d: d["records"][1].update(gap_bp="0.000000"), lambda d: d["records"].pop(0),
                   lambda d: d["records"].reverse(), lambda d: d.update(head="f" * 64), lambda d: d["records"][0].update(extra=1)):
        doc = json.loads(good)
        tamper(doc)
        path.write_text(json.dumps(doc), encoding="utf-8")
        assert sm.summarize_slippage_file(path) == {"status": "fail_closed", "reason": "tampered", "fills": 0, "rejected": 0}
        with pytest.raises(ss.SealBroken):
            sm.persist_slippage_record(path, fill("BUY", "100.05"))
    for junk in (b"\x00" * 64, b'{"version": 1, "records": [NaN]}', b"[]", b"{"):
        path.write_bytes(junk)
        assert sm.summarize_slippage_file(path)["reason"] == "malformed"
    assert sm.summarize_slippage_file(tmp_path / "none.json")["status"] == "no_data"


def test_sealed_store_rejects_float_and_keeps_a_verifiable_window(tmp_path):
    path = tmp_path / "s.json"
    with pytest.raises(ValueError):
        ss.append_sealed(path, {"px": 100.05})
    with pytest.raises(ValueError):
        ss.append_sealed(path, {"px": D("NaN")})
    assert not path.exists()
    for k in range(5):
        ss.append_sealed(path, {"k": k, "px": D("1.5")}, keep=2)
    ok, reason, records = ss.verify_sealed(path)
    assert ok and [r["k"] for r in records] == [3, 4] and records[0]["px"] == "1.5"
    with pytest.raises(ValueError):
        ss.append_sealed(path, {"k": 9}, keep=0)


# ------------------------------------------------------------------------------------------------------------------ Rust bridge seam
def exact_native(calls=None):
    def native(side, ref_px, fill_px):
        assert isinstance(ref_px, str) and isinstance(fill_px, str)    # no float crosses the boundary
        if calls is not None:
            calls.append((side, ref_px, fill_px))
        return str(sm.slip_bp_python(side, D(ref_px), D(fill_px)))
    return native


@pytest.mark.parametrize("value, on", [("1", True), ("0", False), ("", False), ("true", False), (" 1", False), ("yes", False)])
def test_rust_switch_only_exact_one(value, on):
    assert sm.RustHotpathBridgeConfig.from_env({sm.ENV_FLAG: value}).enabled is on


def test_rust_bridge_off_by_default_never_calls_native(monkeypatch):
    monkeypatch.delenv(sm.ENV_FLAG, raising=False)
    calls = []
    for cfg in (None, sm.RustHotpathBridgeConfig(), sm.RustHotpathBridgeConfig(native=exact_native(calls)),
                sm.RustHotpathBridgeConfig.from_env(native=exact_native(calls)), sm.RustHotpathBridgeConfig(enabled="1", native=exact_native(calls))):
        r = sm.evaluate_hotpath_math(cfg, 1, D("100"), D("100.05"))
        assert (r.value, r.backend, r.parity_verified, r.reason) == (D("5.000000"), sm.PYTHON, False, "off")
    assert calls == []


def test_rust_bridge_on_with_exact_parity_uses_native():
    calls = []
    cfg = sm.RustHotpathBridgeConfig(enabled=True, native=exact_native(calls))
    r = sm.evaluate_hotpath_math(cfg, -1, D("65432.1"), D("65431.7"))
    assert r.backend == sm.NATIVE and r.parity_verified is True and r.reason is None
    assert r.value == sm.slip_bp_python(-1, D("65432.1"), D("65431.7"))
    assert len(calls) == len(sm.PARITY_CASES) + 1
    sm.evaluate_hotpath_math(cfg, 1, D("100"), D("100.05"))
    assert len(calls) == len(sm.PARITY_CASES) + 2                      # parity runs once per config
    rec = fill("BUY", "100.05", bridge=cfg)
    assert rec["backend"] == sm.NATIVE and rec["parity_verified"] is True and rec["realised_slip_bp"] == D("5.000000")


def off_by_one_ulp(side, ref_px, fill_px):
    v = sm.slip_bp_python(side, D(ref_px), D(fill_px))
    return str(v + D("0.000001")) if fill_px == "97.1300049" else str(v)


@pytest.mark.parametrize("native, reason", [
    (off_by_one_ulp, "parity_failed"),
    (lambda s, a, b: float(sm.slip_bp_python(s, D(a), D(b))), "parity_failed"),               # float answer
    (lambda s, a, b: str(s * (D(b) - D(a)) * 10000 / D(a)), "parity_failed"),                  # unquantised digits
    (lambda s, a, b: (_ for _ in ()).throw(RuntimeError("segv")), "parity_failed"),
    (lambda s, a, b: "NaN", "parity_failed"),
    (None, "no_native"), ("not callable", "no_native")])
def test_rust_bridge_mismatch_or_missing_falls_back_to_python(native, reason):
    cfg = sm.RustHotpathBridgeConfig(enabled=True, native=native)
    r = sm.evaluate_hotpath_math(cfg, 1, D("100"), D("100.05"))
    assert (r.value, r.backend, r.parity_verified, r.reason) == (D("5.000000"), sm.PYTHON, False, reason)


def test_rust_bridge_runtime_native_failure_falls_back_per_call():
    state = {"n": 0}

    def flaky(side, ref_px, fill_px):
        state["n"] += 1
        if state["n"] > len(sm.PARITY_CASES):
            raise OSError("native crashed after parity")
        return str(sm.slip_bp_python(side, D(ref_px), D(fill_px)))
    r = sm.evaluate_hotpath_math(sm.RustHotpathBridgeConfig(enabled=True, native=flaky), 1, D("100"), D("99.9"))
    assert (r.value, r.backend, r.parity_verified, r.reason) == (D("-10.000000"), sm.PYTHON, True, "native_error")


@pytest.mark.parametrize("args", [(2, D("100"), D("100")), (True, D("100"), D("100")), (1, D("0"), D("100")), (1, D("100"), D("NaN")),
                                  (1, 100.0, D("100")), (1, "100", D("100"))])
def test_hotpath_rejects_unsound_inputs(args):
    with pytest.raises(ValueError):
        sm.evaluate_hotpath_math(None, *args)


# ------------------------------------------------------------------------------------------------------------------ boundaries
SEAMS = ("apex/live/center_book_netting_seam.py", "apex/live/execution_slippage_meter.py", "apex/live/seam_store.py")
ALLOWED_IMPORTS = {"__future__", "hashlib", "json", "os", "dataclasses", "decimal", "pathlib", "typing", "fsutil", "seam_store"}


@pytest.mark.parametrize("rel", SEAMS)
def test_seams_import_no_exchange_network_or_native_code(rel):
    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert {a.name.split(".")[0] for a in node.names} <= ALLOWED_IMPORTS, rel
        elif isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] in ALLOWED_IMPORTS, (rel, node.module)
        elif isinstance(node, ast.Name):
            assert node.id not in {"__import__", "eval", "exec"}, rel
    assert "LIVE_ORDER_CAPABLE" not in (ROOT / rel).read_text(encoding="utf-8")


def test_package_exports_are_lazy_and_submodules_still_import():
    code = ("import sys, apex.live, apex.live.order_gate; "
            "assert 'apex.live.center_book_netting_seam' not in sys.modules; "
            "assert 'apex.live.execution_slippage_meter' not in sys.modules; "
            "from apex.live import net_pod_intents, RustHotpathBridgeConfig, order_gate; "
            "assert RustHotpathBridgeConfig().enabled is False; print('ok')")
    out = subprocess.run([sys.executable, "-X", "specialize=0", "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0 and out.stdout.strip() == "ok", out.stderr
    import apex.live as live
    with pytest.raises(AttributeError):
        live.no_such_name

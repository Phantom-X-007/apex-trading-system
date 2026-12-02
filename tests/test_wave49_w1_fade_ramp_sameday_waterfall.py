"""Wave 49 S1-1 (Lane B): the weekend fade's ramp in exact decimals with the owner's fade_ramp_step ceiling, the carry_sameday seal and
Phase-A coverage seam on mainnet, and the profit-waterfall chain beside the forward ledger. No network, no key, no order: every venue,
clock and file is a fixture in tmp_path.

  fade ramp      steps 0-3 are 7 / 25 / 50 / 100 % exactly; up 1->2 at 6 good weekends, 2->3 at 12 (Sharpe > 0.5, total > 0, DD < 10 %);
                 down one rung on two weekends in a row under -2 % or DD past 10 %; anything unreadable is step 0; the owner's ceiling only
                 lowers it; a resize of an uncommitted entry only shrinks it and a held or exiting fade is never touched.
  carry_sameday  a content_sha256 that is there must match; stale, future, NaN/Inf and failed coverage gates fall back to the day-late file.
  waterfall      exact decimal strings only, balances recomputed and conserved, idempotent ids, and any flipped bit found.
"""
from __future__ import annotations

import copy
import inspect
import json
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from apex.fund import ledger as L
from apex.fund import ledger_verify as lv
from apex.live import hl_core_exec as hx
from apex.live import mainnet as M
from apex.live import stack_exec as s

H = pd.Timedelta(hours=1)
START = pd.Timestamp(s.FADE_RAMP_START_SUNDAY)
ENTRY = START + 20 * H + pd.Timedelta(minutes=6)
NOW = pd.Timestamp("2026-11-18 13:30")


@pytest.fixture(autouse=True)
def here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(s, "LOCK", tmp_path / ".lock")
    yield tmp_path


def recs(vals, start=START):
    return [{"sunday": str((start + pd.Timedelta(weeks=i)).date()), "pnl": v} for i, v in enumerate(vals)]


def write_ramp(state: Path, d) -> None:
    state.mkdir(parents=True, exist_ok=True)
    (state / s.FADE_RAMP).write_text(d if isinstance(d, str) else json.dumps(d), encoding="utf-8")


# ================================================================================================ 1. the ramp, in exact decimals
def test_the_ramp_shares_are_exact_decimals_equal_to_the_float_table():
    assert s.FADE_RAMP_STEPS_DEC == (Decimal("0.07"), Decimal("0.25"), Decimal("0.5"), Decimal("1.0"))
    for i, v in enumerate(s.FADE_RAMP_STEPS):
        assert s.fade_ramp_multiplier(i) == s.FADE_RAMP_STEPS_DEC[i] and float(s.fade_ramp_multiplier(i)) == v
    assert s.fade_ramp_multiplier(s.FADE_RAMP_DEFAULT_STEP) == Decimal("0.25")                    # the owner's active step
    assert all(isinstance(d, Decimal) and d.is_finite() for d in s.FADE_RAMP_STEPS_DEC)


@pytest.mark.parametrize("bad", [True, False, 1.0, 2.5, -1, 4, 99, "1", None, float("nan"), float("inf"), Decimal("1"), [1]])
def test_a_bad_step_is_step_0s_share(bad):
    assert s.fade_ramp_multiplier(bad) == Decimal("0.07")


@pytest.mark.parametrize("value, want", [(None, 3), (0, 0), (1, 1), (2, 2), (3, 3), (4, 0), (-1, 0), (True, 0), (False, 0), (1.0, 0),
                                         ("1", 0), (float("nan"), 0), (float("inf"), 0), (Decimal("2"), 0), ({}, 0)])
def test_the_owner_ceiling_reads_only_an_int_step_and_holds_anything_else_at_0(value, want):
    assert s.fade_ramp_cap(value) == want


@pytest.mark.parametrize("step, vals, want", [
    (1, [0.01] * 6, 2),                                         # 1 -> 2: 6 traded weekends, net > 0, none under -2 %
    (1, [0.01] * 5, 1),                                         # 5 is not enough
    (1, [0.03, -0.0201] + [0.01] * 4, 1),                       # one weekend under -2 %: the 1 -> 2 gate stays shut
    (2, [0.01] * 12, 3),                                        # 2 -> 3: 12 traded weekends, Sharpe > 0.5, total > 0, DD < 10 %
    (2, [0.01] * 11, 2),                                        # 11 is not enough
    (3, [0.01] * 12, 3),                                        # 3 holds while the latest 12 still pass
    (3, [0.01] * 10 + [-0.021, -0.021], 2),                     # two in a row under -2 %: 3 -> 2
    (2, [0.01] * 4 + [-0.021, -0.021], 1),                      # 2 -> 1
    (1, [0.01] * 2 + [-0.021, -0.021], 0),                      # 1 -> 0
    (0, [0.01] * 20, 0),                                        # step 0 never climbs by itself: going back up is the owner's
    (3, [0.01] * 11 + [-0.11], 2),                              # a drawdown past 10 % in one weekend: down one rung
    (1, [-0.019, -0.019, -0.019, -0.019, -0.019, -0.019], 0),   # DD past 10 % without two weekends under -2 %
])
def test_every_ramp_transition(step, vals, want):
    assert s.evaluate_fade_ramp_step(step, recs(vals))[0] == want


@pytest.mark.parametrize("record", [
    [{"sunday": "2026-11-29", "pnl": float("nan")}], [{"sunday": "2026-11-29", "pnl": float("inf")}], [{"sunday": "2026-11-29", "pnl": "NaN"}],
    [{"sunday": "2026-11-29", "pnl": True}], [{"sunday": "2026-11-29"}], [{"sunday": "2026-11-30", "pnl": 0.01}], "corrupt", None,
])
def test_nan_or_corrupt_telemetry_is_step_0(record):
    step, why = s.evaluate_fade_ramp_step(3, record)
    assert step == 0 and "step 0" in why


@pytest.mark.parametrize("cap, want", [(None, 3), (3, 3), (2, 2), (1, 1), (0, 0), ("3", 0), (True, 0), (2.0, 0), (float("nan"), 0), (7, 0)])
def test_the_owner_ceiling_only_ever_lowers_the_earned_step(here, cap, want):
    write_ramp(here, {"weekends": recs([0.01] * 12)})
    step, k, why = s.fade_ramp_scale(here, ENTRY + pd.Timedelta(weeks=12), owner_cap=cap)
    assert (step, k) == (want, s.FADE_RAMP_STEPS[want]) and (want == 3 or "max_step" in why or "step 0" in why)


def test_the_owner_ceiling_never_raises_a_step_the_record_has_not_earned(here):
    assert s.fade_ramp_scale(here, ENTRY, owner_cap=3)[:2] == (1, 0.25)                         # no forward weekend yet: the owner's start
    write_ramp(here, {"weekends": recs([-0.021, -0.021])})
    assert s.fade_ramp_scale(here, ENTRY + pd.Timedelta(weeks=2), owner_cap=3)[:2] == (0, 0.07)
    write_ramp(here, "{ torn")
    assert s.fade_ramp_scale(here, ENTRY + pd.Timedelta(weeks=2), owner_cap=3)[:2] == (0, 0.07)
    assert s.fade_ramp_scale(here, ENTRY - pd.Timedelta(weeks=1), owner_cap=3)[:2] == (0, 0.07)   # before the ramp's first Sunday


def test_max_step_in_the_record_and_the_owner_ceiling_both_hold(here):
    write_ramp(here, {"weekends": recs([0.01] * 12), "max_step": 2})
    assert s.fade_ramp_scale(here, ENTRY + pd.Timedelta(weeks=12), owner_cap=3)[0] == 2
    assert s.fade_ramp_scale(here, ENTRY + pd.Timedelta(weeks=12), owner_cap=1)[0] == 1


# ------------------------------------------------------------------------------------------------ the ceiling on the money path
def test_mainnet_passes_the_owner_ceiling_to_the_runner_only_when_it_is_set():
    cfg = M.config()
    assert "fade_ramp_step" not in cfg and "fade_ramp_step" not in M.SWITCHES                     # set by hand, never by set_config
    for runner in M.MAINNET_RUNNERS:
        assert "fade_ramp_step" not in M.run_kwargs({**cfg, "runner": runner})                     # unset: nothing changes
        assert M.run_kwargs({**cfg, "runner": runner, "fade_ramp_step": 1})["fade_ramp_step"] == 1
        assert M.run_kwargs({**cfg, "runner": runner, "fade_ramp_step": None})["fade_ramp_step"] == 0            # explicit null fails closed to step 0
        assert M.run_kwargs({**cfg, "runner": runner, "fade_ramp_step": "junk"})["fade_ramp_step"] == "junk"   # read as step 0 below
    with pytest.raises(ValueError):
        M.set_config({"fade_ramp_step": 3})
    assert inspect.signature(s.run).parameters["fade_ramp_step"].default is None
    assert inspect.signature(s.fade_targets).parameters["ramp_cap"].default is None


def _saved_entry(state: Path, committed: bool, legs=None) -> dict:
    legs = legs or {"xyz:AAA": -0.05, "xyz:BBB": 0.04}
    d = {"sunday": str(START.date()), "targets": dict(legs), "entry_targets": dict(legs), "stress_scale": 1.0, "entry_scale": 0.25,
         "ramp_step": 1, "ramp_scale": 0.25, "ramp_reason": "test", "committed": committed, "sized": True}
    hx._save(state / "fade_legs.json", d)
    return legs


def _no_loader(now):
    raise AssertionError("the bar store must not be read for a weekend already chosen")


@pytest.mark.parametrize("cap", [0, "junk", float("nan"), True])
def test_a_lower_or_bad_ceiling_only_shrinks_an_uncommitted_entry(here, cap):
    write_ramp(here, {"weekends": []})
    legs = _saved_entry(here, committed=False)
    got, why = s.fade_targets(here, ENTRY, {}, loader=_no_loader, ramp_cap=cap)
    f = 0.07 / 0.25
    assert got == {c: round(w * f, 5) for c, w in legs.items()} and "ramp step 0" in why
    assert all(abs(got[c]) < abs(w) and got[c] * w > 0 for c, w in legs.items())                 # smaller, same side: a reduction


def test_a_higher_ceiling_never_grows_an_uncommitted_entry(here):
    write_ramp(here, {"weekends": recs([0.01] * 12, start=START - pd.Timedelta(weeks=12))})       # history before the start does not count
    legs = _saved_entry(here, committed=False)
    got, _ = s.fade_targets(here, ENTRY, {}, loader=_no_loader, ramp_cap=3)
    assert got == legs


@pytest.mark.parametrize("cap", [0, "junk", None, 3])
def test_a_committed_fade_is_held_and_exits_on_time_whatever_the_ceiling(here, cap):
    legs = _saved_entry(here, committed=True)
    write_ramp(here, "{ torn")                                   # even a torn ramp record never resizes a held weekend
    assert s.fade_targets(here, ENTRY + pd.Timedelta(minutes=30), {}, loader=_no_loader, ramp_cap=cap)[0] == legs
    assert s.fade_targets(here, START + 27 * H, {}, loader=_no_loader, ramp_cap=cap)[0] == legs
    assert s.fade_targets(here, START + 28 * H, {}, loader=_no_loader, ramp_cap=cap) == ({}, "")   # the exit: no weekend leg is wanted


# ================================================================================================ 2. carry_sameday seal and coverage
def sameday_doc(**over) -> dict:
    d = {"schema": "apex.hl_core_sameday_targets.v1", "as_of": "2026-11-17", "as_of_utc": "2026-11-18T12:00:00Z", "capital": 0,
         "binance_sleeve_perps": {"BTC": 0.01, "ETH": -0.01}, "binance_sleeve_gross": 0.02,
         "hype_sleeve": {"spot_HYPE": 0.05, "perp_HYPE": -0.05}, "provenance": {"signal_family": "carry_sameday"}}
    d.update(over)
    return d


def seal(d: dict) -> dict:
    return {**d, "content_sha256": hx.targets_seal(d)}


def put(d, raw: str = None) -> None:
    M.CARRY_SAMEDAY_TARGETS.parent.mkdir(parents=True, exist_ok=True)
    M.CARRY_SAMEDAY_TARGETS.write_text(raw if raw is not None else json.dumps(d, indent=1), encoding="utf-8")


def cfg_on(**over) -> dict:
    return {**M.config(), "runner": "stack_core", "carry_sameday": True, **over}


def test_a_valid_sealed_file_is_promoted_and_an_unsealed_one_still_reads_as_before():
    put(seal(sameday_doc()))
    assert M.carry_targets(cfg_on(), NOW) == (M.CARRY_SAMEDAY_TARGETS, "same-day carry signal (hl_core_sameday_targets.json, as of 2026-11-17)")
    put(sameday_doc())                                           # no content_sha256: the other checks decide, as before Wave 49
    assert M.carry_targets(cfg_on(), NOW)[0] == M.CARRY_SAMEDAY_TARGETS
    assert hx.check_targets_seal(sameday_doc()) is False and hx.check_targets_seal(seal(sameday_doc())) is True


def test_the_seal_is_the_writers_own():
    from apex.fund import hl_sameday_writer as W
    fx = W.build_offline_fixture_inputs(as_of_utc="2026-11-18T13:30:00Z", n_days=60, seed=20261202)
    doc = W.build_sameday_targets(P=fx["P"], V=fx["V"], predictions=fx["predictions"], as_of_utc="2026-11-18T13:30:00Z",
                                  membership=fx["membership"], hype_hourly_funding=fx["hype_hourly_funding"], data_source="offline_fixture")
    assert hx.targets_seal(doc) == W.canonical_content_sha256(doc) == doc["content_sha256"]
    W.write_sameday_targets_atomic(doc, M.CARRY_SAMEDAY_TARGETS)
    assert hx.check_targets_seal(hx.read_targets(M.CARRY_SAMEDAY_TARGETS)) is True
    assert M.carry_targets(cfg_on(), NOW)[0] == M.CARRY_SAMEDAY_TARGETS
    raw = M.CARRY_SAMEDAY_TARGETS.read_text(encoding="utf-8")
    coin, w = next(iter(doc["binance_sleeve_perps"].items()))
    put(None, raw.replace(f'"{coin}": {json.dumps(w)}', f'"{coin}": {json.dumps(round(w * 2, 5))}', 1))   # one weight edited by hand
    path, why = M.carry_targets(cfg_on(), NOW)
    assert path == hx.TARGETS and "does not match" in why and "day-late carry in use" in why


@pytest.mark.parametrize("digest, why", [
    ("0" * 64, "does not match"), ("xyz", "not a sha256"), ("A" * 64, "not a sha256"), (None, "not a sha256"), (123, "not a sha256"),
    ("", "not a sha256"), ("f" * 63, "not a sha256"),
])
def test_a_bad_seal_falls_back_to_the_day_late_file(digest, why):
    put({**sameday_doc(), "content_sha256": digest})
    path, detail = M.carry_targets(cfg_on(), NOW)
    assert path == hx.TARGETS and why in detail


@pytest.mark.parametrize("over, why", [
    ({"binance_sleeve_perps": {"BTC": 0.02, "ETH": -0.01}}, "does not match"),     # tampered after sealing
    ({"as_of_utc": "2026-11-16T00:00:00Z"}, "h old"),                             # stale: past the 48 h limit
    ({"as_of_utc": "2026-11-18T15:00:00Z"}, "h old"),                             # from the future: a wrong clock
    ({"provenance": {"signal_family": "carry_sameday", "extra": 1}}, "does not match"),
])
def test_a_tampered_stale_or_future_sealed_file_falls_back(over, why):
    put({**seal(sameday_doc()), **over})
    path, detail = M.carry_targets(cfg_on(), NOW)
    assert path == hx.TARGETS and why in detail


@pytest.mark.parametrize("raw_sub, why", [
    (('"BTC": 0.01', '"BTC": NaN'), "non-finite"), (('"BTC": 0.01', '"BTC": Infinity'), "non-finite"),
    (('"perp_HYPE": -0.05', '"perp_HYPE": NaN'), "non-finite"), (('"spot_HYPE": 0.05', '"spot_HYPE": -Infinity'), "non-finite"),
    (('"BTC": 0.01', '"BTC": true'), "boolean"), (('"binance_sleeve_gross": 0.02', '"binance_sleeve_gross": NaN'), "ValueError"),
])
def test_nan_inf_or_bool_values_fall_back_even_in_a_sealed_file(raw_sub, why):
    raw = json.dumps(seal(sameday_doc()), indent=1).replace(*raw_sub)
    put(None, raw)
    path, detail = M.carry_targets(cfg_on(), NOW)
    assert path == hx.TARGETS and why in detail


@pytest.mark.parametrize("over, require, ok", [
    ({}, False, True),                                                             # no gate stated and none required: as before
    ({}, True, False),                                                             # required, not stated: refused
    ({"coverage_ok": True}, True, True),
    ({"coverage_ok": True}, False, True),
    ({"coverage_ok": False}, False, False),                                        # a stated false is refused even when not required
    ({"coverage_ok": "true"}, False, False), ({"coverage_ok": 1}, True, False), ({"coverage_ok": None}, False, False),
    ({"provenance": {"coverage_ok": True}}, True, True),
    ({"provenance": {"coverage_ok": False}}, False, False),
    ({"coverage_ok": True, "provenance": {"coverage_ok": False}}, True, False),    # both must say true
])
def test_the_phase_a_coverage_gate(over, require, ok):
    put(seal(sameday_doc(**over)))
    path, detail = M.carry_targets(cfg_on(carry_sameday_require_coverage=require), NOW)
    assert (path == M.CARRY_SAMEDAY_TARGETS) is ok, detail
    if not ok:
        assert "coverage" in detail and "day-late carry in use" in detail


def test_malformed_require_coverage_config_fails_closed():
    put(seal(sameday_doc()))
    assert M.carry_targets(cfg_on(carry_sameday_require_coverage=False), NOW)[0] == M.CARRY_SAMEDAY_TARGETS
    for typed in ("true", 1, "yes", None):
        path, detail = M.carry_targets(cfg_on(carry_sameday_require_coverage=typed), NOW)
        assert path == hx.TARGETS and "coverage" in detail and "day-late carry in use" in detail


@pytest.mark.parametrize("raw", ["", "{", "[]", "null", "\x00" * 20, '{"as_of": "2026-11-17"}'])
def test_a_torn_file_never_leaves_the_runner_without_targets(raw):
    put(None, raw)
    path, detail = M.carry_targets(cfg_on(), NOW)
    assert path == hx.TARGETS and "day-late carry in use" in detail
    assert M.run_kwargs(cfg_on())["targets_path"] == hx.TARGETS                    # never no file: reductions always have a target to trade to


def test_carry_sameday_off_ignores_a_bad_seal_entirely():
    put({**sameday_doc(), "content_sha256": "0" * 64})
    assert M.carry_targets({**M.config(), "runner": "stack_core"}, NOW) == (hx.TARGETS, "day-late carry signal (carry_sameday off)")


# ================================================================================================ 3. the profit waterfall
T0 = pd.Timestamp("2026-12-02 10:00", tz="UTC")


def add(folder, kind, eid, fields, i=0):
    return L.append_waterfall(folder, kind, eid, fields, now=T0 + pd.Timedelta(minutes=i))


def three(folder) -> None:
    assert add(folder, "bot_mev_realized", "mev-1", {"bot": "hyperevm_arb", "realized_usd": Decimal("125.50"), "gas_usd": Decimal("3.25")})["status"] == "appended"
    assert add(folder, "gas_refill_alert", "gas-1", {"bot": "hyperevm_arb", "asset": "HYPE", "balance": "0.4", "threshold": "1.0"}, 1)["status"] == "appended"
    assert add(folder, "treasury_sweep", "sweep-1", {"amount_usd": Decimal("100"), "to": "treasury"}, 2)["status"] == "appended"


def test_events_append_and_reconcile_exactly(here):
    three(here)
    r = lv.verify_waterfall_reconciliation(here)
    assert r["problems"] == [] and len(r["entries"]) == 3
    assert r["balances"] == {"realized": Decimal("125.50"), "gas": Decimal("3.25"), "pool": Decimal("22.25"), "treasury": Decimal("100")}
    assert r["entries"][0]["net_usd"] == "122.25" and r["entries"][1]["balances"] == r["entries"][0]["balances"]   # an alert moves nothing
    assert r["entries"][2]["balances"] == {"realized": "125.50", "gas": "3.25", "pool": "22.25", "treasury": "100"}
    b = r["balances"]
    assert b["pool"] + b["treasury"] == b["realized"] - b["gas"]
    assert not (here / "ledger.jsonl").exists() and (here / ".waterfall.lock").exists()           # the hour chain is not touched


def test_every_amount_is_a_decimal_string_and_no_float_is_ever_written(here):
    three(here)
    for raw in (here / lv.WATERFALL).read_bytes().splitlines():
        e = json.loads(raw)
        assert lv.dumps(e) == raw
        for k, v in e.items():
            assert isinstance(v, int) if k == "seq" else not isinstance(v, (int, float))
        assert all(isinstance(v, str) for v in e["balances"].values())


def test_exact_arithmetic_past_the_default_28_digit_context(here):
    r = add(here, "bot_mev_realized", "big", {"bot": "b", "realized_usd": "999999999999.123456789012345678", "gas_usd": "0.000000000000000001"})
    assert r["status"] == "appended" and r["balances"]["pool"] == "999999999999.123456789012345677"
    assert lv.verify_waterfall_reconciliation(here)["problems"] == []


def test_a_resent_event_id_is_idempotent(here):
    three(here)
    before = (here / lv.WATERFALL).read_bytes()
    again = add(here, "treasury_sweep", "sweep-1", {"amount_usd": "5", "to": "treasury"}, 9)
    assert again == {"status": "duplicate", "seq": 2} and (here / lv.WATERFALL).read_bytes() == before


@pytest.mark.parametrize("kind, fields, why", [
    ("bot_mev_realized", {"bot": "b", "realized_usd": 1.5, "gas_usd": "0"}, "float"),
    ("bot_mev_realized", {"bot": "b", "realized_usd": Decimal("NaN"), "gas_usd": "0"}, "decimal string"),
    ("bot_mev_realized", {"bot": "b", "realized_usd": Decimal("Infinity"), "gas_usd": "0"}, "decimal string"),
    ("bot_mev_realized", {"bot": "b", "realized_usd": "1e5", "gas_usd": "0"}, "decimal string"),
    ("bot_mev_realized", {"bot": "b", "realized_usd": 5, "gas_usd": "0"}, "decimal string"),
    ("bot_mev_realized", {"bot": "b", "realized_usd": True, "gas_usd": "0"}, "bool"),
    ("bot_mev_realized", {"bot": "b", "realized_usd": "5", "gas_usd": "-1"}, "at least 0"),
    ("bot_mev_realized", {"bot": "b", "realized_usd": "5", "gas_usd": "1", "net_usd": "5"}, "not realized_usd - gas_usd"),
    ("bot_mev_realized", {"bot": " b", "realized_usd": "5", "gas_usd": "1"}, "not a name"),
    ("bot_mev_realized", {"realized_usd": "5", "gas_usd": "1"}, "holds exactly"),
    ("bot_mev_realized", {"bot": "b", "realized_usd": "5", "gas_usd": "1", "note": "x"}, "holds exactly"),
    ("bot_mev_realized", {"bot": "b", "realized_usd": "1000000000000000", "gas_usd": "0"}, "decimal string"),
    ("gas_refill_alert", {"bot": "b", "asset": "HYPE", "balance": "2", "threshold": "1"}, "not under its threshold"),
    ("gas_refill_alert", {"bot": "b", "asset": "HYPE", "balance": "0", "threshold": "0"}, "above 0"),
    ("treasury_sweep", {"amount_usd": "22.26", "to": "treasury"}, "more than the pool"),
    ("treasury_sweep", {"amount_usd": "0", "to": "treasury"}, "above 0"),
    ("treasury_sweep", {"amount_usd": "-1", "to": "treasury"}, "above 0"),
    ("withdraw", {"amount_usd": "1"}, "not a waterfall event"),
])
def test_a_bad_event_is_refused_and_nothing_is_written(here, kind, fields, why):
    three(here)
    before = (here / lv.WATERFALL).read_bytes()
    r = add(here, kind, "bad-1", fields, 9)
    assert r["status"] == "refused" and why in r["problems"][0], r
    assert (here / lv.WATERFALL).read_bytes() == before and lv.verify_waterfall_reconciliation(here)["problems"] == []


@pytest.mark.parametrize("eid", ["", "  ", None, 7, ["x"], "x" * 129])
def test_an_event_needs_an_id(here, eid):
    assert L.append_waterfall(here, "treasury_sweep", eid, {"amount_usd": "1", "to": "t"}, now=T0)["status"] == "refused"
    assert not (here / lv.WATERFALL).exists()


def test_a_time_before_the_newest_line_is_refused(here):
    three(here)
    assert add(here, "treasury_sweep", "late", {"amount_usd": "1", "to": "treasury"}, -60)["status"] == "refused"


def test_a_waterfall_that_does_not_verify_takes_no_more_lines(here):
    three(here)
    p = here / lv.WATERFALL
    p.write_bytes(p.read_bytes().replace(b'"amount_usd":"100"', b'"amount_usd":"10"'))
    r = add(here, "treasury_sweep", "next", {"amount_usd": "1", "to": "treasury"}, 9)
    assert r["status"] == "refused" and r["problems"]


def _chain(folder: Path, entries) -> None:
    prev, out = lv.FIRST_PREV, b""
    for e in entries:
        raw = lv.dumps({**e, "prev": prev})
        out += raw + b"\n"
        prev = lv.line_hash(raw)
    (folder / lv.WATERFALL).write_bytes(out)


def test_a_rechained_line_with_wrong_balances_or_a_json_number_is_found(here):
    e = {"seq": 0, "t": "2026-12-02T10:00:00Z", "kind": "treasury_sweep", "id": "s", "amount_usd": "1", "to": "t"}
    _chain(here, [{**e, "balances": {"realized": "0", "gas": "0", "pool": "-1", "treasury": "1"}}])
    assert any("more than the pool" in p for p in lv.verify_waterfall_reconciliation(here)["problems"])
    m = {"seq": 0, "t": "2026-12-02T10:00:00Z", "kind": "bot_mev_realized", "id": "m", "bot": "b", "realized_usd": "5", "gas_usd": "1", "net_usd": "4"}
    _chain(here, [{**m, "balances": {"realized": "5", "gas": "1", "pool": "5", "treasury": "0"}}])
    assert any("do not recompute" in p for p in lv.verify_waterfall_reconciliation(here)["problems"])
    (here / lv.WATERFALL).write_bytes(lv.dumps({**m, "prev": lv.FIRST_PREV, "realized_usd": 5.0,
                                                "balances": {"realized": "5", "gas": "1", "pool": "4", "treasury": "0"}}) + b"\n")
    assert any("JSON number" in p for p in lv.verify_waterfall_reconciliation(here)["problems"])
    (here / lv.WATERFALL).write_bytes(b'{"seq":0,"realized_usd":NaN}\n')
    assert any("JSON number" in p for p in lv.verify_waterfall_reconciliation(here)["problems"])


def test_duplicate_ids_and_disorder_in_the_chain_are_found(here):
    m = {"t": "2026-12-02T10:00:00Z", "kind": "bot_mev_realized", "id": "m", "bot": "b", "realized_usd": "5", "gas_usd": "1", "net_usd": "4"}
    _chain(here, [{**m, "seq": 0, "balances": {"realized": "5", "gas": "1", "pool": "4", "treasury": "0"}},
                  {**m, "seq": 1, "t": "2026-12-02T09:00:00Z", "balances": {"realized": "10", "gas": "2", "pool": "8", "treasury": "0"}}])
    probs = lv.verify_waterfall_reconciliation(here)["problems"]
    assert any("is line 0's" in p for p in probs) and any("not a UTC time at or after" in p for p in probs)


def test_every_flipped_bit_is_found(here):
    three(here)
    p = here / lv.WATERFALL
    good = p.read_bytes()
    clean = lv.verify_waterfall_reconciliation(here)
    head = clean["hashes"][-1]
    last_start = good.rstrip(b"\n").rfind(b"\n") + 1
    missed_without_head = 0
    for i in range(len(good)):
        for bit in (0, 5):
            bad = bytearray(good)
            bad[i] ^= 1 << bit
            p.write_bytes(bytes(bad))
            assert lv.verify_waterfall_reconciliation(here, head=head)["problems"], (i, bit)    # a kept head finds every flip
            if not lv.verify_waterfall_reconciliation(here)["problems"]:
                missed_without_head += 1
                assert i >= last_start, (i, bit)                     # without it, any flip before the newest line is still found
    assert missed_without_head < len(good) - last_start              # and most in the newest line too
    p.write_bytes(good)
    assert lv.verify_waterfall_reconciliation(here, head=head)["problems"] == []


def test_a_cut_back_waterfall_fails_against_a_kept_head(here):
    three(here)
    head = lv.verify_waterfall_reconciliation(here)["hashes"][-1]
    p = here / lv.WATERFALL
    p.write_bytes(b"".join(x + b"\n" for x in p.read_bytes().splitlines()[:2]))
    assert lv.verify_waterfall_reconciliation(here)["problems"] == []
    assert any("held head" in x for x in lv.verify_waterfall_reconciliation(here, head=head)["problems"])
    p.write_bytes(p.read_bytes()[:-5])
    assert any("part-written" in x for x in lv.verify_waterfall_reconciliation(here)["problems"])


def test_no_waterfall_is_an_empty_one_and_the_hour_ledger_is_unchanged(here):
    r = lv.verify_waterfall_reconciliation(here)
    assert r["problems"] == [] and r["entries"] == [] and all(v == 0 for v in r["balances"].values())
    assert inspect.signature(L._locked).parameters["lock"].default == ".writer.lock"                 # the hour writer's lock is as it was


@pytest.mark.parametrize("bad_key, bad_val", [
    ("seq", 99), ("t", "2020-01-01T00:00:00Z"), ("prev", "0" * 64), ("kind", "treasury_sweep"), ("id", "spoof"), ("balances", {}),
])
def test_reserved_envelope_keys_in_fields_are_refused_without_corrupting_waterfall(here, bad_key, bad_val):
    assert add(here, "bot_mev_realized", "ok-1", {"bot": "mev_v3", "realized_usd": "10", "gas_usd": "1"}, 0)["status"] == "appended"
    res = add(here, "bot_mev_realized", "bad-1", {"bot": "mev_v3", "realized_usd": "5", "gas_usd": "1", bad_key: bad_val}, 1)
    assert res["status"] == "refused" and "reserved" in res["problems"][0]
    assert lv.verify_waterfall_reconciliation(here)["problems"] == []
    assert add(here, "bot_mev_realized", "ok-2", {"bot": "mev_v3", "realized_usd": "5", "gas_usd": "1"}, 2)["status"] == "appended"


def test_blank_line_tampering_is_detected_in_waterfall(here):
    three(here)
    p = here / lv.WATERFALL
    good = p.read_bytes()
    p.write_bytes(good + b"\n")
    assert lv.verify_waterfall_reconciliation(here)["problems"]
    p.write_bytes(b"\n")
    assert lv.verify_waterfall_reconciliation(here)["problems"]
    p.write_bytes(good)
    assert lv.verify_waterfall_reconciliation(here)["problems"] == []

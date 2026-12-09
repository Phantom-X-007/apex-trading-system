"""Wave 45-A (Pure Lane A): Rust speed-stack wiring in meme_shield, the wallet shadow runners, live-origin ingestion in the cross-desk
bridge, and the V2 offline precache in sw.js.

Four deliverables, one file: every claim a deliverable makes is pinned here with a positive control and the refusal next to it.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import random
import re
import shutil
import socket
import subprocess
from decimal import Decimal as D
from fractions import Fraction
from pathlib import Path

import pytest

from apex import core_bridge, meme_shield as ms
from apex import cross_desk_alpha_bridge as b
from apex import shadow_wallet_runners as sw

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "apex" / "app" / "static"
RUST_BUILT = core_bridge._core is not None and os.environ.get("APEX_RUST_CORE", "1") != "0"
needs_rust = pytest.mark.skipif(not RUST_BUILT, reason="the compiled apex_core is not built here")


# ===========================================================================================================================
# 1. Meme Shield on the compiled speed-stack kernel
# ===========================================================================================================================
def S(ms_=0, slot=100, index=0):
    return ms.Stamp(slot, 1_800_000_000_000 + ms_, index)


def random_view(seed: int) -> ms.ShieldSnapshot:
    rng = random.Random(seed)
    supply = D(rng.choice([100, 10**9, 10**15, 10**18]))
    frac = lambda: supply * D(rng.choice(["0.05", "0.0999", "0.10", "0.1001", "0.19", "0.20", "0.2001", "0.29", "0.30", "0.3001", "0.5"]))
    events, n = [], 0

    def ref():
        nonlocal n
        n += 1
        return f"e{n}"
    if rng.random() < .7:
        events.append(ms.Buy(S(rng.choice([250, 750, 1500]), rng.choice([100, 101, 102, 104])), ref(), rng.choice(["other", "dev", "peer"]), frac(),
                             bundle=rng.choice(["", "bndl", "x"]), sniper=rng.random() < .5))
    if rng.random() < .5:
        events.append(ms.Buy(S(500, 101), ref(), "dev", frac()))
    if rng.random() < .6:
        events.append(ms.Authority(S(250), ref(), rng.random() < .3, rng.random() < .3, rng.random() < .8))
    if rng.random() < .6:
        balances = tuple((f"w{i}", supply * D(rng.randint(0, 6)) / D(100) / (1 if i < 10 else 3)) for i in range(30))
        if sum((v for _, v in balances), D(0)) <= supply:
            events.append(ms.Holders(S(750, 102), ref(), balances))
    if rng.random() < .5:
        events.append(ms.Liquidity(S(750, 102), ref(), D(rng.choice([1, 15, 16])), D(1)))
    events += [ms.FundingLink(S(100), ref(), "dev", "w1"), ms.FundingLink(S(100), ref(), "dev", "w2")]
    launch = ms.Launch(S(0), "create", "mint", "dev", supply, bundle="bndl")
    return ms.ShieldSnapshot(launch, S(2_000, 105), tuple(events), (), rng.random() < .5)


def outcome(fn, view):
    try:
        return fn(view)
    except ValueError as exc:
        return ("ERR", str(exc))


class FakeCore:
    """A stand-in apex_core that carries the build's real contract, so core_bridge routes to it."""

    def __init__(self, kernel):
        self.eval_meme_shield_bitmask = kernel

    def speed_stack_contract(self):
        return core_bridge.speed_stack_contract()


def true_kernel(*args):
    mint, freeze, lp, top10, dev, bundler = args[:6]
    mask = ms._py_gate_mask(mint, freeze, lp, top10, dev, bundler)
    return mask == 0, mask


def test_flags_and_report_schema_are_unchanged():
    assert ms.PAPER_SHADOW_ONLY is True and ms.LIVE_ORDER_CAPABLE is False
    assert [f.name for f in ms.fields(ms.ShieldReport)] == ["decision", "flags", "evidence", "metrics", "snapshot_sha256", "score", "allowed", "exit_required"]


def test_local_kernel_constants_are_core_bridges_own():
    cb = core_bridge
    assert {slot: cap for slot, (_, cap) in ms._SLOTS.items()} == {"top10": cb.MAX_TOP10_BPS, "dev": cb.MAX_DEV_HOLD_BPS, "bundler": cb.MAX_BUNDLER_BPS}
    assert {slot: bit for slot, (bit, _) in ms._SLOTS.items()} == {"top10": cb.FAIL_TOP10_CONCENTRATION, "dev": cb.FAIL_DEV_HOLD,
                                                                  "bundler": cb.FAIL_BUNDLER_SHARE}
    assert (ms._FAIL_MINT, ms._FAIL_FREEZE, ms._FAIL_LP, ms._FAIL_INVALID, ms._BPS) == (
        cb.FAIL_MINT_AUTHORITY_LIVE, cb.FAIL_FREEZE_AUTHORITY_LIVE, cb.FAIL_LP_UNSECURED, cb.FAIL_INVALID_INPUT, cb.BPS_DENOM)
    assert ms._NEUTRAL_LIQUIDITY_CENTS == cb.MIN_LIQUIDITY_USD_CENTS            # exactly the floor: the liquidity bit never fires here


def test_the_local_twin_is_core_bridges_twin_on_every_boundary():
    for vector in ms._canary_vectors():
        mint, freeze, lp, top10, dev, bundler = vector
        expected = core_bridge._meme_shield_py(mint, freeze, lp, top10, dev, bundler, ms._NEUTRAL_LIQUIDITY_CENTS, 0, False, False)
        assert (expected[0], expected[1]) == (ms._py_gate_mask(*vector) == 0, ms._py_gate_mask(*vector))


def test_share_bps_is_the_exact_ceiling_so_the_decision_never_moves():
    rng = random.Random(45)
    for _ in range(4_000):
        supply = D(rng.choice([1, 7, 100, 10**9, 10**15 + 3, 10**18 + 11]))
        qty = supply * D(rng.randint(0, 130)) / D(rng.choice([100, 1000, 10000, 7, 3])) if rng.random() < .8 else D(rng.randint(0, 10**6))
        bps = ms._share_bps(qty, supply)
        assert bps is not None
        exact = Fraction(qty) * 10_000 / Fraction(supply)
        assert bps == min(-(-exact.numerator // exact.denominator), 10_000)
        for cap in ("0.10", "0.20", "0.30"):
            assert (bps > D(cap) * 10_000) == (qty > supply * D(cap)) or bps == 10_000          # a share past 100 % is clamped, still over every cap
    boundary = D(10**15)
    assert ms._share_bps(boundary * D("0.3"), boundary) == 3_000 and ms._share_bps(boundary * D("0.3") + 1, boundary) == 3_001
    assert ms._share_bps(D(0), boundary) == 0 and ms._share_bps(boundary * 5, boundary) == 10_000
    assert ms._share_bps(D("1E+400"), boundary) is None and ms._share_bps(D(1), D("1E-400")) is None and ms._share_bps(D(1), D(0)) is None


def test_every_engine_gives_the_same_report_on_random_snapshots(monkeypatch):
    for seed in range(300):
        view = random_view(seed)
        for fn in (ms.evaluate_fast_gate, ms.evaluate_exit_triggers):
            monkeypatch.delenv(ms.RUST_SWITCH, raising=False)
            native = outcome(fn, view)
            monkeypatch.setenv(ms.RUST_SWITCH, "0")
            python = outcome(fn, view)
            assert native == python, (seed, fn.__name__)
            assert outcome(fn, view) == python                                      # and it is deterministic


@needs_rust
def test_the_compiled_kernel_answers_and_says_so(monkeypatch):
    monkeypatch.delenv(ms.RUST_SWITCH, raising=False)
    view = random_view(7)
    score = ms.score_token_fast(view, continuous=True)
    assert score.rust_kernel_used is True and score.rust_kernel_name == ms.RUST_KERNEL == "eval_meme_shield_bitmask"
    assert score.engine == "rust" and score.engine_reason == "rust" and score.kernel_calls >= 1 and score.rust_kernel_calls == score.kernel_calls
    assert score.report == ms.evaluate_exit_triggers(view) and score.snapshot_sha256 == score.report.snapshot_sha256
    assert ms.gate_engine_status() == {"engine": "rust", "rust_kernel_used": True, "rust_kernel_name": ms.RUST_KERNEL, "reason": "rust"}


def test_switching_the_core_off_runs_the_original_comparisons_and_says_so(monkeypatch):
    monkeypatch.setenv(ms.RUST_SWITCH, "0")
    score = ms.score_token_fast(random_view(7), continuous=True)
    assert score.rust_kernel_used is False and score.rust_kernel_name == "" and score.engine == "python"
    assert score.kernel_calls == 0 and score.rust_kernel_calls == 0 and "switched off" in score.engine_reason
    assert score.report == ms.evaluate_exit_triggers(random_view(7))


def test_a_missing_core_runs_python(monkeypatch):
    monkeypatch.delenv(ms.RUST_SWITCH, raising=False)
    monkeypatch.setattr(core_bridge, "_core", None)
    score = ms.score_token_fast(random_view(3))
    assert score.rust_kernel_used is False and score.engine == "python" and score.kernel_calls == 0 and "not built" in score.engine_reason


def test_a_kernel_that_disagrees_with_its_twin_is_never_trusted(monkeypatch):
    monkeypatch.delenv(ms.RUST_SWITCH, raising=False)
    monkeypatch.setattr(core_bridge, "_core", FakeCore(lambda *a: (True, 0)))         # says "pass" to everything
    status = ms.gate_engine_status()
    assert status["engine"] == "python" and status["rust_kernel_used"] is False and "canary" in status["reason"]
    view = random_view(11)
    assert ms.score_token_fast(view, continuous=True).report == ms.evaluate_exit_triggers(view)
    monkeypatch.setenv(ms.RUST_SWITCH, "0")
    assert outcome(ms.evaluate_exit_triggers, view) == ms.score_token_fast(view, continuous=True).report


def test_a_faithful_stand_in_kernel_is_used_and_counted(monkeypatch):
    monkeypatch.delenv(ms.RUST_SWITCH, raising=False)
    calls = []
    monkeypatch.setattr(core_bridge, "_core", FakeCore(lambda *a: calls.append(a) or true_kernel(*a)))
    assert ms.gate_engine_status()["engine"] == "rust"                            # the parity canary runs here, once, and is not a decision
    assert len(calls) == len(list(ms._canary_vectors()))
    del calls[:]
    view = random_view(5)
    score = ms.score_token_fast(view, continuous=True)
    assert score.rust_kernel_used is True and score.rust_kernel_calls == score.kernel_calls == len(calls) >= 1
    monkeypatch.setenv(ms.RUST_SWITCH, "0")
    assert score.report == ms.evaluate_exit_triggers(view)


def test_a_kernel_that_raises_falls_to_the_twin_and_is_not_credited(monkeypatch):
    monkeypatch.delenv(ms.RUST_SWITCH, raising=False)
    state = {"armed": False}

    def flaky(*a):
        if state["armed"]:
            raise RuntimeError("boom")
        return true_kernel(*a)
    monkeypatch.setattr(core_bridge, "_core", FakeCore(flaky))
    assert ms.gate_engine_status()["engine"] == "rust"                            # the canary ran clean
    state["armed"] = True
    view = random_view(5)
    score = ms.score_token_fast(view, continuous=True)
    assert score.rust_kernel_used is False and score.rust_kernel_calls == 0 and score.kernel_calls >= 1 and score.engine == "python"
    monkeypatch.setenv(ms.RUST_SWITCH, "0")
    assert score.report == ms.evaluate_exit_triggers(view)


def test_a_refused_kernel_answer_fails_closed(monkeypatch):
    monkeypatch.delenv(ms.RUST_SWITCH, raising=False)
    state = {"armed": False}

    def refusing(*a):
        return (False, ms._FAIL_INVALID) if state["armed"] else true_kernel(*a)
    monkeypatch.setattr(core_bridge, "_core", FakeCore(refusing))
    assert ms.gate_engine_status()["engine"] == "rust"
    state["armed"] = True
    with pytest.raises(ValueError, match="refused"):
        ms.evaluate_exit_triggers(random_view(5))


def test_authority_flags_and_shares_are_decided_at_their_exact_boundaries(monkeypatch):
    for env in (None, "0"):
        if env is None:
            monkeypatch.delenv(ms.RUST_SWITCH, raising=False)
        else:
            monkeypatch.setenv(ms.RUST_SWITCH, env)
        supply = D(10**15)
        for qty, flagged in ((supply * D("0.30"), False), (supply * D("0.30") + 1, True)):
            view = ms.ShieldSnapshot(ms.Launch(S(0), "create", "mint", "dev", supply), S(2_000, 105),
                                     (ms.Holders(S(750, 102), "h", (("top", qty),)),), (), True)
            assert ("concentration" in ms.evaluate_exit_triggers(view).flags) is flagged
        for auth, flagged in ((ms.Authority(S(250), "a", False, False, True), False), (ms.Authority(S(250), "a", True, False, True), True),
                              (ms.Authority(S(250), "a", False, True, True), True), (ms.Authority(S(250), "a", False, False, False), True)):
            view = ms.ShieldSnapshot(ms.Launch(S(0), "create", "mint", "dev", supply), S(2_000, 105), (auth,), (), True)
            assert ("authorities" in ms.evaluate_fast_gate(view).flags) is flagged


def test_token_score_wire_form_is_plain_json(monkeypatch):
    monkeypatch.delenv(ms.RUST_SWITCH, raising=False)
    wire = ms.score_token_fast(random_view(9), continuous=True).to_dict()
    assert json.loads(json.dumps(wire)) == wire and wire["schema"] == ms.TOKEN_SCORE_SCHEMA
    assert wire["paper_shadow_only"] is True and wire["live_order_capable"] is False
    assert all(isinstance(v, str) for v in wire["metrics"].values())             # Decimals as strings, no float anywhere
    assert {"rust_kernel_used", "rust_kernel_name", "engine", "engine_reason", "kernel_calls", "snapshot_sha256"} <= set(wire)


def test_meme_shield_has_no_live_import():
    tree = ast.parse((ROOT / "apex" / "meme_shield.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("apex.live"), node.module
        if isinstance(node, ast.Import):
            assert all(not a.name.startswith("apex.live") for a in node.names)


# ===========================================================================================================================
# 2. The wallet shadow runners
# ===========================================================================================================================
ADDR = [f"0x{i:02x}" + "ab" * 19 + "c" + str(i % 10) for i in range(1, 9)]       # 8 fake 42-char addresses
NOW_MS = 1_796_100_000_000                                                         # 2026-12-01
HOUR_BASE = "2026-11-25"


def write_snap(book: Path, day: str, hour: int, rows):
    import pandas as pd
    path = book / "snaps" / day / f"{hour:02d}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows, columns=["wallet", "cohort", "av", "coin", "szi", "value", "entry", "liq"]).to_parquet(path, index=False)


def tape(state: Path, *, cut: bool = True, hours=(0, 1, 2)):
    """Six ranked wallets long AAA at half their account value, then cutting it by more than half: one whale_exit event."""
    book = state / "wallet_book"
    for hour in hours:
        value = 5_000.0 if hour == 0 or not cut else 500.0
        write_snap(book, HOUR_BASE, hour, [(a, "ranked", 10_000.0, "AAA", 1.0, value, 100.0, float("nan")) for a in ADDR[:6]])


def test_waiting_for_the_wallet_tape_is_honest_and_fabricates_nothing(tmp_path):
    doc = sw.run_wallet_shadow_runners(tmp_path / "state", tmp_path / "data", now_ms=NOW_MS)
    assert doc["status"] == "WAITING_FOR_WALLET_TAPE" and doc["copy_book"]["status"] == doc["whale_exit"]["status"] == "WAITING_FOR_WALLET_TAPE"
    for book in (doc["copy_book"], doc["whale_exit"]):
        assert book["order_count"] == 0 and book["fabricated_trades"] == 0 and book["paper_only"] is True
        assert not {"verdict", "total_copy_return", "events_recorded", "mean_diff_bp"} & set(book)
    assert doc["paper_shadow_only"] is True and doc["live_order_capable"] is False and doc["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert sw.verify_shadow_wallet_snapshot(doc) is True
    written = tmp_path / "state" / sw.OUTPUT_NAME
    assert json.loads(written.read_text(encoding="utf-8")) == doc and sw.verify_shadow_wallet_snapshot(written) is True


def test_a_recorded_tape_is_read_without_writing_either_books_state(tmp_path):
    state = tmp_path / "state"
    tape(state)
    before = sorted(p.relative_to(state).as_posix() for p in state.rglob("*") if p.is_file())
    doc = sw.run_wallet_shadow_runners(state, tmp_path / "data", now_ms=NOW_MS)
    assert doc["status"] == "PARTIAL"
    assert doc["copy_book"]["status"] == "WAITING_FOR_FIRST_VET" and doc["copy_book"]["vet_due"] is True and doc["copy_book"]["vets_recorded"] == 0
    we = doc["whale_exit"]
    assert we["status"] == "OK" and we["events_recorded"] == 0 and we["unscanned_pairs"] == 2 and we["recorded_by_this_module"] is False
    assert we["preview_events"] == 1 and we["preview_event_rows"] == [{"hour": "2026-11-25 01:00:00", "coin": "AAA", "side": 1, "holders": 6}]
    assert doc["wallet_tape"]["wallet_book"] == {"present": True, "hours": 3, "first_hour": "2026-11-25 00:00:00", "last_hour": "2026-11-25 02:00:00",
                                                 "wallets_last_hour": 6, "positions_last_hour": 6}
    assert doc["wallet_tape"]["vault_book"]["present"] is False
    after = sorted(p.relative_to(state).as_posix() for p in state.rglob("*") if p.is_file())
    assert after == sorted(before + [sw.OUTPUT_NAME])                            # the only file written is the sealed snapshot


def test_no_wallet_address_is_ever_emitted(tmp_path):
    state = tmp_path / "state"
    tape(state)
    vets = state / "copy_book" / "vets"
    vets.mkdir(parents=True)
    (vets / "2026-11-25_00.json").write_text(json.dumps({
        "stamp": "2026-11-25 00:00:00", "universe": ADDR[:6], "followed": ADDR[:3], "record": {a: 0.001 for a in ADDR[:3]},
        "random": [ADDR[3:6]] * 20, "reasons": {}, "kind": {a: "wallet" for a in ADDR[:6]}}), encoding="utf-8")
    doc = sw.run_wallet_shadow_runners(state, tmp_path / "data", now_ms=NOW_MS)
    text = (state / sw.OUTPUT_NAME).read_text(encoding="utf-8")
    for address in ADDR:
        assert address not in text and address[:10] not in text
    assert re.search(r"0x[0-9a-fA-F]{8}", text) is None
    cb = doc["copy_book"]
    assert cb["status"] == "OK" and cb["followed"] == 3 and cb["universe"] == 6
    assert [row["id"] for row in cb["followed_accounts"]] == [sw.mask_wallet(a) for a in ADDR[:3]]
    assert all(re.fullmatch(r"wid_[0-9a-f]{12}", row["id"]) and row["kind"] == "wallet" for row in cb["followed_accounts"])
    assert cb["verdict"] == "COLLECTING" and cb["weeks"] == 0 and isinstance(cb["days_scored"], int)
    assert sw.mask_wallet(ADDR[0]) == sw.mask_wallet(ADDR[0]) != sw.mask_wallet(ADDR[1])


def test_numbers_are_exact_decimal_strings_and_never_floats(tmp_path):
    state = tmp_path / "state"
    tape(state)
    doc = sw.run_wallet_shadow_runners(state, tmp_path / "data", now_ms=NOW_MS)
    assert sw._has_float(doc) is False
    assert sw._dec(0.1 + 0.2) == "0.300000" and sw._dec(D("1.005"), 2) == "1.00" and sw._dec(7) == "7.000000"
    for bad in (float("nan"), float("inf"), None, True, "x", object()):
        assert sw._dec(bad) is None
    assert sw._has_float({"a": [1, {"b": 1.5}]}) is True
    assert doc["whale_exit"]["registered_bar"]["t_bar"] == "2.00"


def test_offline_only_makes_no_network_call(tmp_path, monkeypatch):
    state = tmp_path / "state"
    tape(state)

    def refuse(*a, **k):
        raise AssertionError("network call under offline_only")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    import apex.copy_book as cbook
    import apex.whale_exit as wexit
    monkeypatch.setattr(wexit, "_default_post", refuse)
    monkeypatch.setattr(cbook, "_default_post", refuse)
    monkeypatch.setattr(cbook, "_default_fills", refuse)
    doc = sw.run_wallet_shadow_runners(state, tmp_path / "data", offline_only=True, now_ms=NOW_MS)
    assert doc["offline_only"] is True and doc["network_allowed"] is False and doc["status"] == "PARTIAL" and doc["errors"] == []


def test_the_forward_pass_runs_each_books_own_recorder_and_nothing_else(tmp_path):
    state = tmp_path / "state"
    tape(state)

    def no_candles(body):
        return []
    doc = sw.run_wallet_shadow_runners(state, tmp_path / "data", offline_only=False, now_ms=NOW_MS, post=no_candles)
    assert doc["offline_only"] is False and doc["network_allowed"] is True
    assert doc["whale_exit"]["forward_run"]["events"] == 1 and doc["whale_exit"]["events_recorded"] == 1 and doc["whale_exit"]["unscanned_pairs"] == 0
    assert doc["whale_exit"]["latest_events"] == [{"hour": "2026-11-25 01:00:00", "coin": "AAA", "side": 1, "holders": 6}]
    assert (state / "whale_exit" / "events.jsonl").is_file()
    assert doc["copy_book"]["forward_run"] == "waiting for the first vet"            # copy_book.run() with no vet: nothing invented
    assert not (state / "fund").exists() and not (state / "copy_book" / "vets").exists()
    assert sw.verify_shadow_wallet_snapshot(doc) is True


def test_an_unreadable_record_degrades_one_book_and_not_the_other(tmp_path):
    state = tmp_path / "state"
    tape(state)
    (state / "wallet_book" / "snaps" / HOUR_BASE / "01.parquet").write_bytes(b"not parquet")
    doc = sw.run_wallet_shadow_runners(state, tmp_path / "data", now_ms=NOW_MS)
    assert doc["status"] == "DEGRADED" and doc["errors"] and doc["whale_exit"]["status"] == "ERROR_READING_RECORD"
    assert doc["copy_book"]["status"] == "WAITING_FOR_FIRST_VET"
    assert "error_type" in doc["whale_exit"] and sw.verify_shadow_wallet_snapshot(doc) is True
    assert not re.search(r"[A-Za-z]:[\\/]", json.dumps(doc))                       # an exception message (a path) is never copied in


def test_the_snapshot_is_deterministic_for_a_pinned_clock(tmp_path):
    state = tmp_path / "state"
    tape(state)
    one = sw.build_wallet_shadow_snapshot(state, tmp_path / "data", now_ms=NOW_MS)
    assert one == sw.build_wallet_shadow_snapshot(state, tmp_path / "data", now_ms=NOW_MS)
    assert one["snapshot_sha256"] != sw.build_wallet_shadow_snapshot(state, tmp_path / "data", now_ms=NOW_MS + 1)["snapshot_sha256"]


def test_tamper_and_forgery_are_rejected(tmp_path):
    doc = sw.build_wallet_shadow_snapshot(tmp_path / "state", tmp_path / "data", now_ms=NOW_MS)
    assert sw.verify_shadow_wallet_snapshot(doc) is True

    def forged(mutate, reseal=True):
        t = json.loads(json.dumps(doc))
        mutate(t)
        return sw._seal(t) if reseal else t
    for mutate in (lambda t: t.update(live_order_capable=True), lambda t: t.update(paper_shadow_only=False), lambda t: t.update(viewer_safe=False),
                   lambda t: t.update(status="PROFIT"), lambda t: t.update(schema="apex.other.v1"), lambda t: t["copy_book"].update(order_count=1),
                   lambda t: t["whale_exit"].update(status="MAGIC"), lambda t: t.update(execution_mode="LIVE"),
                   lambda t: t["copy_book"].update(leak="0x" + "ab" * 20), lambda t: t["whale_exit"].update(x="https://example.com/a"),
                   lambda t: t["whale_exit"].update(x="C:\\Users\\me\\key"), lambda t: t["whale_exit"].update(total=1.5)):
        assert sw.verify_shadow_wallet_snapshot(forged(mutate)) is False             # even when the attacker recomputes the hash
    assert sw.verify_shadow_wallet_snapshot(forged(lambda t: t["copy_book"].update(status="OK"), reseal=False)) is False
    for junk in (None, "x", [], {}, 3, {"schema": sw.SCHEMA}):
        assert sw.verify_shadow_wallet_snapshot(junk) is False
    t = json.loads(json.dumps(doc))
    t.pop("snapshot_sha256")
    assert sw.verify_shadow_wallet_snapshot(t) is False


def test_the_write_is_atomic_verified_and_refuses_protected_folders(tmp_path):
    doc = sw.build_wallet_shadow_snapshot(tmp_path / "state", tmp_path / "data", now_ms=NOW_MS)
    target = sw.write_wallet_shadow_snapshot(doc, tmp_path / "state")
    assert target.name == sw.OUTPUT_NAME and not list((tmp_path / "state").glob("*.tmp"))
    bad = dict(doc, live_order_capable=True)
    with pytest.raises(ValueError):
        sw.write_wallet_shadow_snapshot(bad, tmp_path / "state")
    assert json.loads(target.read_text(encoding="utf-8")) == doc                   # a refused write leaves the old file whole
    for forbidden in ("mainnet", "testnet", ".git"):
        with pytest.raises(ValueError):
            sw.write_wallet_shadow_snapshot(doc, tmp_path / forbidden)
        with pytest.raises(ValueError):
            sw.build_wallet_shadow_snapshot(tmp_path / forbidden, now_ms=NOW_MS)
    for bad_clock in (True, -1, 1.5, "1", 10**16):
        with pytest.raises(ValueError):
            sw.build_wallet_shadow_snapshot(tmp_path / "state", now_ms=bad_clock)
    with pytest.raises(ValueError):
        sw.build_wallet_shadow_snapshot(tmp_path / "state", offline_only="yes", now_ms=NOW_MS)


def test_the_cli_prints_the_sealed_snapshot_and_refuses_contradictory_flags(tmp_path, capsys):
    state = tmp_path / "state"
    tape(state)
    assert sw.main(["--offline-only", "--json", "--state-dir", str(state), "--data-dir", str(tmp_path / "data"), "--now-ms", str(NOW_MS)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert sw.verify_shadow_wallet_snapshot(printed) is True and printed == json.loads((state / sw.OUTPUT_NAME).read_text(encoding="utf-8"))
    assert sw.main(["--offline-only", "--no-write", "--state-dir", str(tmp_path / "other"), "--now-ms", str(NOW_MS)]) == 0
    assert "WAITING_FOR_WALLET_TAPE" in capsys.readouterr().out and not (tmp_path / "other").exists()
    with pytest.raises(SystemExit):
        sw.main(["--forward", "--offline-only"])


def test_the_runner_module_has_no_live_or_network_imports_and_no_order_path():
    tree = ast.parse((ROOT / "apex" / "shadow_wallet_runners.py").read_text(encoding="utf-8"))
    banned = {"requests", "urllib", "http", "socket", "websocket", "websockets", "asyncio", "subprocess", "ccxt"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("apex.live") and (node.module or "").split(".")[0] not in banned, node.module
            assert not (node.module == "apex" and any(a.name == "live" for a in node.names))
        if isinstance(node, ast.Import):
            assert all(not a.name.startswith("apex.live") and a.name.split(".")[0] not in banned for a in node.names)
    assert sw.PAPER_SHADOW_ONLY is True and sw.LIVE_ORDER_CAPABLE is False and sw.SCHEMA == "apex.shadow_wallet_runners.v1"
    src = (ROOT / "apex" / "shadow_wallet_runners.py").read_text(encoding="utf-8")
    for needle in ("oms_switches", "state/mainnet", "private_key", "api_secret", "place_order", "ARMED"):
        assert needle not in src, needle


# ===========================================================================================================================
# 3. Live-origin ingestion in the cross-desk bridge
# ===========================================================================================================================
NOW = 1_796_045_585_473
TS = NOW - 2_000


def seal(body):
    body = {k: v for k, v in body.items() if k != "snapshot_sha256"}
    return {**body, "snapshot_sha256": hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()}


def put(d: Path, name, body, sealed=True):
    (d / name).write_text(json.dumps(seal(body) if sealed else body), encoding="utf-8")


def base(schema, **kw):
    return {"schema": schema, "paper_shadow_only": True, "live_order_capable": False, **kw}


def intel(blocked=False, fixtures=(), upstreams=None, ts=NOW):
    return base("apex.intel_summary.v1", now_ms=ts, defcon="DEFCON_5_NORMAL", metrics={"new_risk_entries_blocked": blocked},
                live_provenance={"simulated_fixture_feeds": list(fixtures)}, upstreams=upstreams or {})


def venue(provenance, ts=NOW):
    return base("apex.venue_measurements_live.v1", now_ms=ts, recorders_provenance=provenance)


LONG = "-11.21934061477226639502749403431330937627"   # a producer's 40-digit exact string, as telemetry_spine writes it


def spine(basis=(), fallback=(), funding=(), ts=TS):
    return {"schema": "apex.telemetry_spine.v1", "generated_ms": ts, "errors": [], "basis_adjusted_spreads": list(basis),
            "fallback_basis_adjusted_spreads": list(fallback), "funding_spreads": list(funding), "usdc_usdt_basis_bp": "9.05",
            "hip3_dislocations": {"dead_dexes": [], "markets": [{"coin": "xyz:BOT", "dislocation_bp": "78.2", "oi_usd": "1623820.7"}]}}


def basis_row(coin, adjusted, cex="binance"):
    return {"coin": coin, "adjusted_bp": adjusted, "cex_venue": cex, "cex_mark_usdt": "1.0", "hl_mark_usdc": "1.0", "raw_bp": adjusted}


def fund_row(coin, spread, pin=False, venue_="bybit"):
    return {"coin": coin, "hl_cap_pin": pin, "hl_rate_annualized": "0.1095", venue_: {"spread_annualized": spread, "spread_bp_h": "0.2"}}


LIVE = {"hl_public_feeds": "live_public", "r1_usd_rate_map": "live_public"}


def state_with(tmp_path, *, blocked=False, provenance=LIVE, **spine_kw):
    put(tmp_path, "intel_summary.json", intel(blocked=blocked))
    put(tmp_path, "venue_measurements.json", venue(provenance))
    put(tmp_path, "telemetry_spine.json", spine(**spine_kw))
    return tmp_path


def load(d, **kw):
    return b.load_state_sources(d, now_ms=NOW, **kw)


def live_rows(loaded):
    return {r["name"]: r for r in loaded["live_sources"]}


def test_the_pinned_sources_are_untouched_and_the_new_table_is_separate():
    assert len(b.SOURCES) == 14 and [n for n, _, _ in b.SOURCES][:3] == ["intel_summary.json", "venue_measurements.json", "usd_rate_map.json"]
    assert [row[0] for row in b.LIVE_SOURCES] == [
        "telemetry_spine.json", "oev_oracle.json", "funding_basis.json", "deribit_options_live.json", "defi_yields_pendle_live.json",
        "prediction_weather_calibration.json", "stable_depeg_kimchi_live.json", "g1_g3_ground_truth_live.json", "ground_truth_desk.json",
        "weather_markets.json", "hl_kalman_statarb.json", "meme_m7_m10_expansion.json"]
    assert not {row[0] for row in b.LIVE_SOURCES} & {n for n, _, _ in b.SOURCES}
    assert all(row[3] in ("candidates", "notes", "gate") for row in b.LIVE_SOURCES) and [r[0] for r in b.LIVE_SOURCES if r[3] == "candidates"] == ["telemetry_spine.json"]


def test_nothing_is_invented_when_the_files_are_absent(tmp_path):
    loaded = load(tmp_path)
    assert {r["status"] for r in loaded["live_sources"]} == {"ABSENT"} and len(loaded["live_sources"]) == len(b.LIVE_SOURCES)
    assert loaded["candidates"] == [] and loaded["context"] == b.empty_context()


@pytest.mark.parametrize(("doc", "recorder", "self_declares", "fixtures", "origins", "expected"), [
    ({}, None, False, {"funding_basis"}, {}, "offline_sample"),                                    # the intel summary lists it as a fixture
    ({"data_origin": "offline_only"}, None, True, set(), {}, "offline_sample"),                    # the snapshot says it is offline
    ({"data_origin": "offline_sample", "x": 1}, "hl_public_feeds", False, set(), {"hl_public_feeds": "live_public"}, "offline_sample"),
    ({}, "hl_public_feeds", False, set(), {"hl_public_feeds": "live_public"}, "live_public"),      # the recorder provenance vouches for it
    ({}, "g2_ground_truth", False, set(), {"g2_ground_truth": "offline_sample"}, "offline_sample"),
    ({"data_origin": "live_public", "live_order_capable": False}, None, True, set(), {}, "live_public"),   # a recorder snapshot's own sealed claim
    ({"data_origin": "live_public", "live_order_capable": False}, None, False, set(), {}, "local_verified"),   # a desk may not vouch for itself
    ({"data_origin": "live_public", "live_order_capable": True}, None, True, set(), {}, "local_verified"),
    ({}, None, False, set(), {}, "local_verified"),                                                # sealed and local, nothing says live
])
def test_origin_classification_rules(doc, recorder, self_declares, fixtures, origins, expected):
    origin, why = b._classify_origin("funding_basis.json" if fixtures else "x.json", doc, recorder, self_declares, fixtures, origins)
    assert origin == expected and isinstance(why, str) and why


def test_a_fixture_listing_beats_every_live_claim():
    origin, _ = b._classify_origin("telemetry_spine.json", {"data_origin": "live_public"}, "hl_public_feeds", True, {"telemetry_spine"},
                                   {"hl_public_feeds": "live_public"})
    assert origin == "offline_sample"


def test_telemetry_spine_becomes_live_measurement_candidates_from_measured_fields(tmp_path):
    state_with(tmp_path, basis=[basis_row("AAA", LONG), basis_row("BBB", "40.123456789012345678901234567890123456", "binance"), basis_row("CCC", "3.2")],
               fallback=[basis_row("DDD", "-55.5", "bybit"), basis_row("DDD", "-60.5", "okx")],
               funding=[fund_row("EEE", "0.30"), fund_row("FFF", "0.30", pin=True), fund_row("GGG", "0.01")])
    loaded = load(tmp_path)
    row = live_rows(loaded)["telemetry_spine.json"]
    assert row["status"] == "LOADED" and row["data_origin"] == "live_public" and row["evidence_class"] == "LIVE_MEASUREMENT"
    assert "hl_public_feeds" in row["origin_basis"]
    by_id = {(c["symbol"], c["desk_id"]): c for c in loaded["candidates"]}
    assert set(by_id) == {("BBB", "telemetry_basis_binance"), ("DDD", "telemetry_basis_bybit"), ("DDD", "telemetry_basis_okx"),
                          ("EEE", "telemetry_funding_bybit")}
    assert "AAA" not in {c["symbol"] for c in loaded["candidates"]}                                # 11.2 bp does not clear the 26 bp round trip
    assert row["candidate_rows_seen"] == 8 and row["rows_below_round_trip_cost"] == 3 and row["rows_skipped_invalid"] == 1
    assert row["candidates_ingested"] == 4 and row["rows_over_cap"] == 0
    c = by_id[("BBB", "telemetry_basis_binance")]
    assert c["raw_edge_bp"] == D("40.123457") and c["est_cost_bp"] == D(26) and c["direction"] == "NEUTRAL_ARB" and c["financed"] is False
    assert c["data_origin"] == "live_public" and c["provenance_verified"] is True and c["ts_ms"] == TS and c["notional_basis"] == "REFERENCE"
    assert c["route"] == ["hyperliquid", "binance"] and c["confidence_source"] == "DEFAULT_PRIOR"
    f = by_id[("EEE", "telemetry_funding_bybit")]
    assert f["raw_edge_bp"] == (D("0.30") * 10_000 * 30 / 365).quantize(D("0.000001")) and f["horizon_days"] == D(30)
    assert all(b.normalize_candidate(x) for x in loaded["candidates"])


def test_live_origin_candidates_reach_the_live_queue_and_nothing_is_order_capable(tmp_path):
    state_with(tmp_path, basis=[basis_row("BBB", "40")], funding=[fund_row("EEE", "0.30")])
    doc = b.build_cross_desk_bridge_snapshot(state_dir=tmp_path, now_ms=NOW)
    assert b.verify_cross_desk_bridge_snapshot(doc) is True
    live = doc["live_actionable_queue"]
    assert {e["symbol"] for e in live} == {"BBB", "EEE"} and doc["summary"]["live_actionable_count"] == 2
    assert all(e["evidence_class"] == "LIVE_MEASUREMENT" and e["order_capable"] is False and e["requires_owner_approval"] is True
               and e["tier"] == 2 and e["execution_state"] == "PAPER_SHADOW_ONLY" for e in live)
    assert doc["summary"]["evidence_class_counts"] == {"LIVE_MEASUREMENT": 2} and doc["summary"]["live_order_count"] == 0
    li = doc["live_ingestion"]
    assert li["visible_candidates_by_evidence_class"] == {"LIVE_MEASUREMENT": 2} and li["fixtures_in_live_queue"] is False
    assert li["live_origin_rejections"] == {} and li["live_queue_empty_because"] == []
    assert doc["honesty"]["fixtures_in_live_queue"] is False
    assert json.loads(json.dumps(doc)) == doc


def test_global_posture_still_blocks_every_live_origin_candidate_and_the_report_says_so(tmp_path):
    state_with(tmp_path, blocked=True, basis=[basis_row("BBB", "40")], funding=[fund_row("EEE", "0.30")])
    doc = b.build_cross_desk_bridge_snapshot(state_dir=tmp_path, now_ms=NOW)
    assert b.verify_cross_desk_bridge_snapshot(doc) is True
    assert doc["live_actionable_queue"] == [] and doc["summary"]["live_actionable_count"] == 0
    assert doc["summary"]["reason_counts"][b.R_POSTURE] == 2
    li = doc["live_ingestion"]
    assert li["live_origin_rejections"] == {b.R_POSTURE: 2} and li["visible_candidates_by_evidence_class"] == {"LIVE_MEASUREMENT": 2}
    assert li["live_queue_empty_because"] and "veto" in li["live_queue_empty_because"][0]


def test_r1_stress_still_blocks_the_financed_carry_candidate_alongside_the_posture(tmp_path):
    state_with(tmp_path, blocked=True, basis=[basis_row("BBB", "40")])
    put(tmp_path, "usd_rate_map.json", base("apex.usd_rate_map.v1", as_of_ms=TS, summary={
        "cheapest_borrow": {"effective_borrow_apr_pct": "0.5", "ts_ms": TS, "venue": "deribit"},
        "highest_carry_or_lend": {"effective_lend_carry_apr_pct": "10", "instrument": "BTC-PERP", "ts_ms": TS, "venue": "hyperliquid"},
        "headline_net_spread_pct": "9.5"}, stress_gate={"allow_new_borrowing": False, "regime": "CRISIS"}))
    doc = b.build_cross_desk_bridge_snapshot(state_dir=tmp_path, now_ms=NOW)
    assert doc["live_actionable_queue"] == []
    assert doc["live_ingestion"]["live_origin_rejections"] == {b.R_POSTURE: 1, f"{b.R_POSTURE}+{b.R_R1_STRESS}": 1}
    assert doc["live_ingestion"]["sources"][0]["name"] == "usd_rate_map.json" and doc["live_ingestion"]["sources"][0]["evidence_class"] == "LIVE_MEASUREMENT"


def test_the_origin_follows_the_recorder_provenance_not_the_file_name(tmp_path):
    state_with(tmp_path, provenance={"hl_public_feeds": "offline_sample"}, basis=[basis_row("BBB", "40")])
    loaded = load(tmp_path)
    assert live_rows(loaded)["telemetry_spine.json"]["data_origin"] == "offline_sample"
    assert [c["data_origin"] for c in loaded["candidates"]] == ["offline_sample"]
    doc = b.build_cross_desk_bridge_snapshot(state_dir=tmp_path, now_ms=NOW)
    assert doc["live_actionable_queue"] == [] and [e["evidence_class"] for e in doc["shadow_model_queue"]] == ["SIMULATED_FIXTURE"]
    assert doc["live_ingestion"]["fixtures_in_live_queue"] is False
    (tmp_path / "venue_measurements.json").unlink()                                   # no provenance at all: local, not live
    assert live_rows(load(tmp_path))["telemetry_spine.json"]["data_origin"] == "local_verified"


def test_a_fixture_listed_by_the_intel_summary_stays_quarantined(tmp_path):
    state_with(tmp_path, basis=[basis_row("BBB", "40")])
    put(tmp_path, "intel_summary.json", intel(fixtures=["telemetry_spine"]))
    doc = b.build_cross_desk_bridge_snapshot(state_dir=tmp_path, now_ms=NOW)
    assert doc["live_actionable_queue"] == [] and doc["shadow_model_queue"][0]["shadow_reasons"] == [b.S_FIXTURE]
    assert doc["live_ingestion"]["sources"][0]["evidence_class"] == "SIMULATED_FIXTURE" and doc["live_ingestion"]["fixtures_in_live_queue"] is False


def test_stale_tampered_and_hostile_snapshots_create_no_candidates(tmp_path):
    state_with(tmp_path, basis=[basis_row("BBB", "40")])
    put(tmp_path, "telemetry_spine.json", spine(basis=[basis_row("BBB", "40")], ts=NOW - 10 * 3_600_000))
    row = live_rows(load(tmp_path))["telemetry_spine.json"]
    assert row["status"] == "STALE" and row["candidates_ingested"] == 0 and load(tmp_path)["candidates"] == []
    sealed = seal(spine(basis=[basis_row("BBB", "40")]))
    sealed["basis_adjusted_spreads"][0]["adjusted_bp"] = "4000"                          # edited after sealing
    (tmp_path / "telemetry_spine.json").write_text(json.dumps(sealed), encoding="utf-8")
    assert live_rows(load(tmp_path))["telemetry_spine.json"]["status"] == "UNVERIFIED" and load(tmp_path)["candidates"] == []
    put(tmp_path, "telemetry_spine.json", {**spine(basis=[basis_row("BBB", "40")]), "live_order_capable": True})
    assert live_rows(load(tmp_path))["telemetry_spine.json"]["status"] == "INVALID"
    put(tmp_path, "telemetry_spine.json", spine(basis=[basis_row("BBB", "40")]), sealed=False)
    assert live_rows(load(tmp_path))["telemetry_spine.json"]["status"] == "UNVERIFIED"
    (tmp_path / "telemetry_spine.json").write_text('{"schema": NaN}', encoding="utf-8")
    assert live_rows(load(tmp_path))["telemetry_spine.json"]["status"] == "INVALID"
    put(tmp_path, "telemetry_spine.json", {**spine(), "schema": "apex.other.v1"})
    assert live_rows(load(tmp_path))["telemetry_spine.json"]["status"] == "INVALID" and load(tmp_path)["candidates"] == []


def test_malformed_rows_are_skipped_not_fatal_and_the_cap_is_reported(tmp_path):
    junk = [None, 7, "x", {"coin": "BAD COIN$$", "adjusted_bp": "50"}, {"coin": "OK", "adjusted_bp": "NaN"}, {"coin": "OK", "adjusted_bp": 50.5},
            {"coin": "OK", "adjusted_bp": True}, {"coin": "OK", "adjusted_bp": "1e999999"}]
    rows = [basis_row(f"C{i:02d}", str(30 + i)) for i in range(60)]
    state_with(tmp_path, basis=junk + rows)
    row = live_rows(load(tmp_path))["telemetry_spine.json"]
    assert row["rows_skipped_invalid"] == len(junk) and row["candidates_ingested"] == b._MAX_LIVE_ROWS == 40 and row["rows_over_cap"] == 20
    kept = {c["symbol"] for c in load(tmp_path)["candidates"]}
    assert "C59" in kept and "C00" not in kept                                       # the strongest rows survive the cap


def test_drift_named_markets_are_hard_blocked_even_from_a_live_snapshot(tmp_path):
    state_with(tmp_path, basis=[basis_row("DRIFT", "90"), basis_row("BBB", "40")])
    doc = b.build_cross_desk_bridge_snapshot(state_dir=tmp_path, now_ms=NOW)
    assert [e["symbol"] for e in doc["live_actionable_queue"]] == ["BBB"]
    assert any(r["symbol"] == "DRIFT" and b.R_DRIFT in r["reason_codes"] for r in doc["rejected"])


def o2_desk():
    return base("apex.liq_desk.cascade_and_radar.v1", now_ms=TS, o2_front_run_magnet={
        "active": True, "coin": "SOL", "direction": "SHORT", "entry_px": "100", "cover_target_px": "98.5", "gross_move_pct": "0.015",
        "round_trip_cost_pct": "0.0017"})


def long_sol(**kw):
    c = dict(symbol="SOL", venue="hyperliquid", desk_id="momentum", source_engine="V10", direction="LONG", raw_edge_bp="60", est_cost_bp="10",
             confidence_0_1="0.8", capital_required_usd="50000", data_origin="live_public", provenance_verified=True, ts_ms=TS)
    c.update(kw)
    return c


def test_the_center_book_activates_on_state_loaded_live_origin_theses(tmp_path):
    put(tmp_path, "intel_summary.json", intel(upstreams={"liq_oracle_desk": {"status": "OK", "origin": "live_public", "integrity": "VERIFIED"}}))
    put(tmp_path, "liq_oracle_desk.json", o2_desk())
    loaded = load(tmp_path)
    assert [c["source_engine"] for c in loaded["candidates"]] == ["O2"] and loaded["candidates"][0]["data_origin"] == "local_verified"
    doc = b.build_cross_desk_bridge_snapshot(state_dir=tmp_path, now_ms=NOW, candidates=[long_sol()])
    assert b.verify_cross_desk_bridge_snapshot(doc) is True
    assert {e["evidence_class"] for e in doc["live_actionable_queue"]} == {"LOCAL_VERIFIED", "LIVE_MEASUREMENT"}
    assert doc["summary"]["center_book_groups"] == 1 and D(doc["summary"]["center_book_crossed_notional_usd"]) > 0
    (group,) = doc["center_book"]["live_actionable"]
    assert group["underlying"] == "SOL" and sorted(group["desks"]) == ["liq_oracle", "momentum"] and group["conflicting_theses"] is True
    assert doc["live_ingestion"]["fixtures_in_live_queue"] is False


def test_the_center_book_never_crosses_a_fixture_with_a_live_thesis(tmp_path):
    put(tmp_path, "intel_summary.json", intel(fixtures=["liq_oracle_desk"]))
    put(tmp_path, "liq_oracle_desk.json", o2_desk())
    doc = b.build_cross_desk_bridge_snapshot(state_dir=tmp_path, now_ms=NOW, candidates=[long_sol()])
    assert [e["symbol"] for e in doc["live_actionable_queue"]] == ["SOL"] and doc["live_actionable_queue"][0]["direction"] == "LONG"
    assert [e["source_engine"] for e in doc["shadow_model_queue"]] == ["O2"] and doc["shadow_model_queue"][0]["evidence_class"] == "SIMULATED_FIXTURE"
    assert doc["summary"]["center_book_groups"] == 0 and doc["center_book"]["live_actionable"] == []


def test_delta_neutral_live_candidates_are_never_netted(tmp_path):
    state_with(tmp_path, basis=[basis_row("SOL", "40")], funding=[fund_row("SOL", "0.30")])
    doc = b.build_cross_desk_bridge_snapshot(state_dir=tmp_path, now_ms=NOW, candidates=[long_sol()])
    assert len(doc["live_actionable_queue"]) == 3 and doc["summary"]["center_book_groups"] == 0


def test_the_other_recorded_snapshots_are_classified_and_never_become_candidates(tmp_path):
    put(tmp_path, "intel_summary.json", intel())
    put(tmp_path, "venue_measurements.json", venue({"g2_ground_truth": "offline_sample", "i2_weather_markets": "live_public"}))
    put(tmp_path, "ground_truth_desk.json", base("apex.ground_truth.thermal_and_onchain.v1", decision_ts_ms=TS))
    put(tmp_path, "weather_markets.json", base("apex.weather_markets.i2.v1", decision_ts_ms=TS, markets=[{}], actionable_trades=[{"stake_usd": "250"}] * 5))
    put(tmp_path, "hl_kalman_statarb.json", base("apex.hl_tradable_kalman_statarb.v1", generated_at_ms=TS, offline_only=True,
                                                 verdict={"edge_status": "FAILS_PRE_REGISTERED_BAR"}))
    put(tmp_path, "meme_m7_m10_expansion.json", base("apex.meme_m7_m10_expansion.v1", now_ms=TS, summary={"modules_built": 4, "pending_live_feeds_count": 6}))
    put(tmp_path, "oev_oracle.json", {"schema": "apex.oev_oracle.v1", "paper_shadow_only": True, "live_order_capable": False, "generated_ms": TS,
                                      "oev_opportunities": [], "summary": {"status": "CRIT", "assets_monitored": 3, "crit_assets": ["a"], "viable_opportunities": 0}})
    put(tmp_path, "deribit_options_live.json", base("apex.deribit_options_live.v1", data_origin="live_public", recorded_at_ms=TS,
                                                     read_only_public_data=True, sources={"x": {"status": "OK"}, "y": {"status": "ERR"}}))
    put(tmp_path, "g1_g3_ground_truth_live.json", base("apex.g1_g3_ground_truth_live.v1", data_origin="offline_only", recorded_at_ms=TS, status="OFFLINE_CATALOG_ONLY"))
    loaded = load(tmp_path)
    rows = live_rows(loaded)
    expect = {"ground_truth_desk.json": "SIMULATED_FIXTURE", "weather_markets.json": "LIVE_MEASUREMENT",
              "hl_kalman_statarb.json": "LOCAL_VERIFIED", "meme_m7_m10_expansion.json": "LOCAL_VERIFIED", "oev_oracle.json": "LOCAL_VERIFIED",
              "deribit_options_live.json": "LIVE_MEASUREMENT", "g1_g3_ground_truth_live.json": "SIMULATED_FIXTURE"}
    for name, cls in expect.items():
        assert rows[name]["status"] == "LOADED" and rows[name]["evidence_class"] == cls and rows[name]["candidates_ingested"] == 0, name
        assert rows[name]["integrity_verified"] is True and rows[name]["origin_basis"], name
    assert loaded["candidates"] == []
    notes = loaded["notes"]
    assert notes["weather_markets"]["model_flagged_trades"] == 5 and "never a candidate" in notes["weather_markets"]["candidate_policy"]
    assert notes["hl_kalman_statarb"] == {"edge_status": "FAILS_PRE_REGISTERED_BAR", "passes": False,
                                          "candidate_policy": "a research verdict gates its own engine and creates no candidate"}
    assert notes["deribit_options_live"]["sources_ok"] == 1 and notes["deribit_options_live"]["sources_total"] == 2
    assert notes["oev_oracle"]["crit_assets"] == 1 and notes["oev_oracle"]["candidate_rows"] == 0
    doc = b.build_cross_desk_bridge_snapshot(state_dir=tmp_path, now_ms=NOW)
    assert b.verify_cross_desk_bridge_snapshot(doc) is True and doc["live_actionable_queue"] == [] and doc["shadow_model_queue"] == []


def test_a_recorder_snapshot_cannot_make_a_desk_live_by_declaring_it(tmp_path):
    put(tmp_path, "intel_summary.json", intel())
    put(tmp_path, "weather_markets.json", base("apex.weather_markets.i2.v1", decision_ts_ms=TS, data_origin="live_public", markets=[]))
    assert live_rows(load(tmp_path))["weather_markets.json"]["evidence_class"] == "LOCAL_VERIFIED"


def test_the_snapshot_stays_viewer_safe_float_free_and_deterministic(tmp_path):
    state_with(tmp_path, basis=[basis_row("BBB", "40")], funding=[fund_row("EEE", "0.30")])
    doc = b.build_cross_desk_bridge_snapshot(state_dir=tmp_path, now_ms=NOW)
    raw = json.dumps(doc)
    json.loads(raw, parse_float=lambda v: (_ for _ in ()).throw(AssertionError(f"float on the wire: {v}")))
    assert str(tmp_path) not in raw and doc == b.build_cross_desk_bridge_snapshot(state_dir=tmp_path, now_ms=NOW)
    b._assert_viewer_safe(doc)
    t = json.loads(raw)
    t["live_ingestion"]["fixtures_in_live_queue"] = True
    assert b.verify_cross_desk_bridge_snapshot(t) is False                           # the seal covers the new block too


def test_the_snapshot_without_state_has_an_empty_honest_ingestion_block():
    doc = b.build_cross_desk_bridge_snapshot(now_ms=NOW, load_state=False)
    assert doc["live_ingestion"]["sources"] == [] and doc["live_ingestion"]["visible_candidates_by_evidence_class"] == {}
    assert doc["live_ingestion"]["live_queue_empty_because"] and b.verify_cross_desk_bridge_snapshot(doc) is True


# ===========================================================================================================================
# 4. The V2 offline precache in sw.js
# ===========================================================================================================================
SW = STATIC / "sw.js"
REQUIRED_V2 = ["admin_console.js", "alert_triage.js", "arsenal_viz.js", "atelier_gallery.js", "atelier_os.css", "chart.js", "cockpit_viz.js", "depth.js", "desk_feeds_viz.js",
               "edition_studio.js", "frontier_os.css", "frontier_viz.js", "intel_workbench.js", "liquidation.css", "liquidation.js", "live.css", "live.js", "predictions_viz.js", "pro_widgets.js",
               "sim_studio.js", "terminal.css", "ticker_tape.js", "venue_hub.js", "war_room_viz.js", "wow_skin.css"]
REQUIRED_ART = [                                                    # Wave 56: all 30 self-hosted artworks (7 heroes + 11 cards + 6 environments + 6 glass plates)
    "/static/art/hero-home-horizon.png",
    "/static/art/hero-strategies-constellation.png",
    "/static/art/hero-trading-execution.png",
    "/static/art/hero-risk-aegis.png",
    "/static/art/hero-capital-vault.png",
    "/static/art/hero-golive-launch.png",
    "/static/art/hero-command-obsidian.png",
    "/static/art/card-basis-carry.png",
    "/static/art/card-top-profit-vault.png",
    "/static/art/card-options-vol.png",
    "/static/art/card-gold-mt5-monolith.png",
    "/static/art/card-mev-flashloan-reactor.png",
    "/static/art/card-defi-clmm.png",
    "/static/art/card-prediction-weather.png",
    "/static/art/card-global-venues-orbit.png",
    "/static/art/card-war-room-radar.png",
    "/static/art/card-neural-radar-terrain.png",
    "/static/art/card-intafaced-mm.png",
    "/static/art/bg-env-command.png",
    "/static/art/bg-env-alpha.png",
    "/static/art/bg-env-execution.png",
    "/static/art/bg-env-aegis.png",
    "/static/art/bg-env-treasury.png",
    "/static/art/bg-env-orbital.png",
    "/static/art/art-glass-caustics-card.png",
    "/static/art/art-venue-liquidity-mesh.png",
    "/static/art/art-capital-custody-monolith.png",
    "/static/art/art-alpha-basis-prism.png",
    "/static/art/art-mev-quantum-core.png",
    "/static/art/art-risk-aegis-chamber.png",
]


def sw_precache_list() -> list:
    text = SW.read_text(encoding="utf-8")
    block = re.search(r"const V2_PRECACHE = \[(.*?)\];", text, re.S).group(1)
    return re.findall(r'"(/(?:v2|static/art)/[^"]+)"', block)


def test_the_shell_name_is_untouched_and_the_precache_is_exactly_the_twenty_v2_assets():
    text = SW.read_text(encoding="utf-8")
    assert 'const SHELL = "apex-shell-v26-10-1";' in text
    listed = sw_precache_list()
    expected_all = sorted([f"/v2/{n}" for n in REQUIRED_V2] + REQUIRED_ART)
    assert sorted(listed) == expected_all and len(listed) == len(set(listed)) == len(REQUIRED_V2) + len(REQUIRED_ART)
    on_disk = {p.name for p in (STATIC / "v2").iterdir() if p.suffix in (".js", ".css")}
    assert on_disk - set(REQUIRED_V2) == {"app.js", "app.css"} and set(REQUIRED_V2) <= on_disk       # every other V2 script and style, and only those
    art_on_disk = {f"/static/art/{p.name}" for p in (STATIC / "art").iterdir() if p.suffix == ".png"}
    assert set(REQUIRED_ART) <= art_on_disk
    assert all("?" not in p and "/api/" not in p and not p.endswith("/") for p in listed)
    for stem in {Path(n).stem for n in REQUIRED_V2}:
        assert stem in text


def run_sw_harness(body: str) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    script = r"""
const fs = require("fs"), vm = require("vm");
const code = fs.readFileSync(process.argv[1], "utf8");
const ORIGIN = "https://apex.example.ts.net";
const norm = (k) => new URL(typeof k === "string" ? k : k.url, ORIGIN).href;
const store = new Map();
const puts = [];
const cache = { async match(r) { return store.get(norm(r)); }, async put(r, res) { puts.push(norm(r)); store.set(norm(r), res); },
                async delete(r) { return store.delete(norm(r)); }, async keys() { return [...store.keys()].map((u) => ({ url: u })); } };
class R { constructor(body, status = 200, extra = {}) { this.body = body; this.status = status; this.ok = status >= 200 && status < 300; this.redirected = !!extra.redirected; this.type = extra.type || "basic"; }
          clone() { return new R(this.body, this.status, { redirected: this.redirected, type: this.type }); } async text() { return this.body; } }
let net = async () => new R("net");
const fetched = [];
const listeners = {};
const ctx = { URL, Response: R, location: { origin: ORIGIN },
  caches: { async open() { return cache; }, async keys() { return ["apex-shell-v26-10-1"]; }, async delete() { return true; } },
  fetch: async (req) => { fetched.push(typeof req === "string" ? req : req.url); return net(req); },
  self: { addEventListener(n, f) { listeners[n] = f; }, skipWaiting() { ctx.skipped = true; }, clients: { async claim() {}, async matchAll() { return []; } } },
  setTimeout, clearTimeout, Date, Promise };
vm.runInNewContext(code, ctx);
async function install() { let p = null; listeners.install({ waitUntil(x) { p = x; } }); if (p) await p; }
async function dispatch(url, mode = "cors") { let out = null; listeners.fetch({ request: { method: "GET", url, mode }, respondWith(p) { out = p; }, waitUntil() {} }); return out ? await out : null; }
""" + body
    r = subprocess.run([node, "-e", script, str(SW)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_install_keeps_the_twenty_assets_under_plain_paths_only():
    out = run_sw_harness(r"""
(async () => {
  await install();
  console.log(JSON.stringify({ puts, fetched, skipped: ctx.skipped === true }));
})();
""")
    all_paths = sorted([f"/v2/{n}" for n in REQUIRED_V2] + REQUIRED_ART)
    expected = sorted(f"https://apex.example.ts.net{p}" for p in all_paths)
    assert sorted(out["puts"]) == expected and sorted(out["fetched"]) == all_paths and out["skipped"] is True
    assert not any("?" in u or "/api/" in u or "/export/" in u for u in out["puts"] + out["fetched"])


def test_install_is_best_effort_and_keeps_nothing_it_should_not():
    out = run_sw_harness(r"""
(async () => {
  net = async (url) => {
    if (url.endsWith("/chart.js")) throw new Error("PC unreachable");
    if (url.endsWith("/depth.js")) return new R("denied", 401);
    if (url.endsWith("/live.js")) return new R("moved", 200, { redirected: true });
    if (url.endsWith("/live.css")) return new R("opaque", 200, { type: "opaque" });
    if (url.endsWith("/terminal.css")) return new R("gone", 404);
    return new R("ok:" + url);
  };
  await install();
  console.log(JSON.stringify({ kept: puts.map((u) => u.replace("https://apex.example.ts.net", "")).sort() }));
})();
""")
    skipped = {"/v2/chart.js", "/v2/depth.js", "/v2/live.js", "/v2/live.css", "/v2/terminal.css"}
    all_paths = {f"/v2/{n}" for n in REQUIRED_V2} | set(REQUIRED_ART)
    assert set(out["kept"]) == all_paths - skipped and len(out["kept"]) == len(all_paths) - len(skipped)       # one failure never blocks the rest


def test_an_install_that_cannot_open_the_cache_still_activates():
    out = run_sw_harness(r"""
(async () => {
  ctx.caches.open = async () => { throw new Error("quota"); };
  await install();
  console.log(JSON.stringify({ skipped: ctx.skipped === true }));
})();
""")
    assert out["skipped"] is True


def test_offline_versioned_requests_fall_back_to_the_install_time_copy():
    out = run_sw_harness(r"""
(async () => {
  await install();
  net = async () => { throw new Error("offline"); };
  const hit = await dispatch(ORIGIN + "/v2/chart.js?v=1796000000", "cors");
  const css = await dispatch(ORIGIN + "/v2/wow_skin.css?v=1796000000", "cors");
  let missed = null;
  try { await dispatch(ORIGIN + "/v2/not_listed.js?v=1", "cors"); } catch (e) { missed = String(e.message); }
  let appJs = null;
  try { await dispatch(ORIGIN + "/v2/app.js?v=1", "cors"); } catch (e) { appJs = String(e.message); }
  console.log(JSON.stringify({ hit: hit && hit.body, css: css && css.body, missed, appJs }));
})();
""")
    assert out["hit"] == "net" and out["css"] == "net"                         # the body kept at install, served with the PC off
    assert out["missed"] == "offline" and out["appJs"] == "offline"            # a file that was never listed is not invented


def test_online_requests_still_come_from_the_pc_and_versioned_copies_are_still_kept():
    out = run_sw_harness(r"""
(async () => {
  await install();
  puts.length = 0; fetched.length = 0;
  net = async (req) => new R("fresh:" + req.url);
  const unversioned = await dispatch(ORIGIN + "/v2/chart.js", "cors");
  const versioned = await dispatch(ORIGIN + "/v2/depth.js?v=7", "cors");
  console.log(JSON.stringify({ unversioned: unversioned.body, versioned: versioned.body, puts: puts.map((u) => u.replace(ORIGIN, "")) }));
})();
""")
    assert out["unversioned"] == "fresh:" + "https://apex.example.ts.net/v2/chart.js"       # the app's own code at a changing address: the PC first
    assert out["versioned"].startswith("fresh:") and "/v2/depth.js?v=7" in out["puts"] and "/v2/chart.js" in out["puts"]


def test_api_tokens_auth_and_tokenized_links_are_still_never_cached():
    out = run_sw_harness(r"""
(async () => {
  await install();
  puts.length = 0;
  net = async () => new R('<!doctype html><meta name="apex-token" content="s"><body>x</body>');
  await dispatch(ORIGIN + "/api/overview", "cors");
  await dispatch(ORIGIN + "/export/pack.zip", "cors");
  await dispatch(ORIGIN + "/reports/a.html", "cors");
  await dispatch(ORIGIN + "/?t=owner_secret", "navigate");
  await dispatch(ORIGIN + "/v2/?t=owner_secret", "navigate");
  await dispatch(ORIGIN + "/v2/", "navigate");                                  // cookie-authed page carrying the token meta
  net = async () => new R("denied", 401);
  await dispatch(ORIGIN + "/v2/admin_console.js?v=5", "cors");
  console.log(JSON.stringify({ puts: puts.map((u) => u.replace(ORIGIN, "")), stillHasPrecache: store.has(ORIGIN + "/v2/admin_console.js") }));
})();
""")
    assert out["puts"] == []                                                      # nothing at all was stored by those requests
    assert out["stillHasPrecache"] is True                                        # and the install-time copies were left alone


def test_sw_parses_and_keeps_the_existing_guards():
    node = shutil.which("node")
    if node:
        assert subprocess.run([node, "--check", str(SW)], capture_output=True, text=True, timeout=30).returncode == 0
    text = SW.read_text(encoding="utf-8")
    for needle in ("hasTokenParam", "hasAuthTokenMeta", 'url.pathname.startsWith("/api/")', 'url.pathname.startsWith("/export/")',
                   "ignoreSearch: true", "res.status === 401 || res.status === 403"):
        assert needle in text, needle

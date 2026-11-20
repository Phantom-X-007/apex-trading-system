"""stack_max_1k (docs/HL_EDGE.md section 69): stack_max with each sleeve concentrated onto the legs a $1,000 account can hold. The pure rule,
the paper twin at a fixed $1,000, the testnet copy at its own equity, the runner switch's handover, and stack_max left exactly as it was."""
import json
import math
from pathlib import Path

import pandas as pd
import pytest

from apex import hl_status as hs
from apex.live import hl_core_exec as hx
from apex.live import stack_exec as s
from apex.live import stack_testnet as tn
from apex.live import testnet_gap as tg

from tests.test_stack_exec import BASE, HOUR, MIDS, SAT, SUN, FakeEx, Setup, fake_info, world


@pytest.fixture(autouse=True)
def _no_venue_meta(monkeypatch, tmp_path):
    for k in ("APEX_STACK_TESTNET", "HL_TESTNET_ADDRESS", "HL_TESTNET_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(s, "margin_modes", lambda *a, **k: {})
    monkeypatch.setattr(s, "usdc_rates", lambda *a, **k: {"supply": 0.03, "borrow": 0.05})
    monkeypatch.setattr(s, "LOCK", tmp_path / ".lock")


def gross(legs):
    return sum(abs(w) for c, w in legs.items() if c != hx.HEDGE_COIN)


# ---- the rule --------------------------------------------------------------------------------------------------------------------------

SLEEVE = {"A": 0.10, "B": -0.05, "C": 0.02, "D": -0.008, "E": 0.004, "F": 0.001}


def test_concentrate_keeps_gross_signs_and_relative_sizes_and_every_kept_leg_clears_keep_usd():
    out = s.concentrate({"trend": SLEEVE}, 1_000.0)["trend"]
    assert set(out) == {"A", "B", "C"}                                                   # D would be 0.008 * 0.183/0.178 = $8.22
    assert gross(out) == pytest.approx(gross(SLEEVE), rel=1e-12)
    assert all(math.copysign(1, out[c]) == math.copysign(1, SLEEVE[c]) for c in out)
    assert out["A"] / out["B"] == pytest.approx(SLEEVE["A"] / SLEEVE["B"]) and out["A"] / out["C"] == pytest.approx(SLEEVE["A"] / SLEEVE["C"])
    assert min(abs(w) for w in out.values()) * 1_000 >= s.KEEP_USD
    assert s.KEEP_USD == 20.0 and s.KEEP_MIN_USD == 10.0 and s.RULE_EQUITY_1K == 1_000.0


def test_concentrate_is_per_sleeve_and_keeps_more_at_more_equity():
    two = s.concentrate({"a": SLEEVE, "b": {"A": 0.001, "Z": 0.03}}, 1_000.0)
    assert set(two["a"]) == {"A", "B", "C"} and two["b"] == pytest.approx({"Z": 0.031})      # A is dropped in b only; b's gross moves onto Z
    assert set(s.concentrate({"a": SLEEVE}, 10_000.0)["a"]) == {"A", "B", "C", "D", "E"}     # F is $10 even after the rescale


def test_a_sleeve_that_cannot_keep_one_leg_is_dropped_and_no_equity_drops_all():
    out = s.concentrate({"bayes_band": {"BTC": 0.004, "ETH": -0.005, "SOL": 0.006}, "ml": {"BTC": 0.05}}, 1_000.0)
    assert out["bayes_band"] == {} and out["ml"] == {"BTC": 0.05}                         # $15 of gross in all: not one $20 leg
    assert s.concentrate({"ml": {"BTC": 0.05}}, 0.0) == {"ml": {}}
    assert s.concentrate({"ml": {"BTC": 0.05}}, float("nan")) == {"ml": {}}


def test_ties_break_by_coin_name_and_the_result_does_not_depend_on_order():
    legs = {"ZZZ": 0.01, "AAA": -0.01, "MMM": 0.01}                                       # $30 in all: one leg of $30, or none at $15
    out = s.concentrate({"x": legs}, 1_000.0)["x"]
    assert out == pytest.approx({"AAA": -0.03})
    assert s.concentrate({"x": dict(reversed(list(legs.items())))}, 1_000.0)["x"] == out


def test_empty_input_zeros_and_the_hedge_coin():
    assert s.concentrate({}, 1_000.0) == {}
    assert s.concentrate({"trend": {}}, 1_000.0) == {"trend": {}}
    assert s.concentrate({"trend": {"BTC": 0.0, "ETH": 0.05}}, 1_000.0) == {"trend": {"ETH": 0.05}}
    out = s.concentrate({"ml": {"HYPE": 0.002, "BTC": 0.05, "ETH": 0.002}}, 1_000.0)["ml"]
    assert out["HYPE"] == 0.002 and out["BTC"] == pytest.approx(0.052) and "ETH" not in out   # the hedge coin passes through, uncounted
    with pytest.raises(ValueError):
        s.concentrate({"x": {"A": 1.0}}, 1_000.0, min_usd=10.0, keep_usd=5.0)


def test_the_carry_is_judged_at_twice_the_files_weight():
    base = {**BASE, "binance_sleeve_perps": {"BTC": 0.1, "ETH": -0.1, "SOL": 0.009, "DOGE": 0.011}}
    out = s.concentrate_carry(base, 1_000.0)
    # in the book SOL is 0.018 ($18, dropped) and DOGE 0.022 ($22, kept); the file's gross 0.22 moves onto BTC, ETH and DOGE
    assert set(out["binance_sleeve_perps"]) == {"BTC", "ETH", "DOGE"} and gross(out["binance_sleeve_perps"]) == pytest.approx(0.22)
    assert out["hype_sleeve"] == base["hype_sleeve"] and out["as_of"] == base["as_of"]
    assert s.concentrate_carry(BASE, 1e12) == BASE                                         # nothing to drop: exactly the same weights


# ---- the paper twin --------------------------------------------------------------------------------------------------------------------

def test_the_twin_is_stack_max_concentrated_at_a_fixed_1000_and_wired_like_the_others(tmp_path, monkeypatch):
    a, m = s.runner_args("stack_max_1k"), s.runner_args("stack_max")
    assert a["state"] == s.STATE_MAX_1K and a["extras"] is s._max_1k_extras and a["concentrate_equity"] == 1_000.0
    assert {k: v for k, v in a.items() if k not in ("state", "extras", "concentrate_equity")} == {k: v for k, v in m.items() if k not in ("state", "extras", "carry_scale")}   # stack_max alone has the carry lever (HL_EDGE 96)
    assert "concentrate_equity" not in m                                                    # stack_max itself is not concentrated
    (tmp_path / "last_run.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(s, "STATE_MAX_1K", tmp_path)
    seen = []
    monkeypatch.setattr(s, "run", lambda **k: seen.append(k) or {})
    s.hourly(max1k=True)
    s.hourly(max1k=True, limits_only=True)
    assert seen[0]["state"] == tmp_path and seen[0]["concentrate_equity"] == 1_000.0 and seen[1]["limits_only"]
    for f in ("scripts/hl_tick.py", "scripts/fund_tick.py"):
        t = Path(f).read_text(encoding="utf-8")
        assert t.index("limits_only=True, max1k=True") < t.index("stack_exec.hourly(max1k=True)")
    assert "stack_max_1k" in tn.RUNNERS and "stack_max_1k" in tg.STACK_RUNNERS
    from apex import hl_scoreboard as sb
    assert ("stack_max_1k", "") in sb.RUNNERS and ("stack_max_1k/testnet", "") in sb.RUNNERS
    from apex import runner_names
    assert "_runner_names.STACK_RUNNERS" in Path("apex/hl_status.py").read_text(encoding="utf-8") and "stack_max_1k" in runner_names.STACK_RUNNERS


def test_the_twin_waits_for_the_trend_and_ml_targets_like_stack_max(tmp_path, monkeypatch):
    monkeypatch.setattr(s, "STATE_MAX_1K", tmp_path / "fresh")
    monkeypatch.setattr(s, "SLEEVES_MAX", (("trend", tmp_path / "none.json"),))
    monkeypatch.setattr(s, "run", lambda **k: pytest.fail("must wait"))
    assert s.hourly(max1k=True)["status"] == "waiting"


def test_the_twin_trades_the_concentrated_book_at_its_own_paper_equity(tmp_path):
    u = Setup(tmp_path)
    u.targets.write_text(json.dumps({**BASE, "binance_sleeve_perps": {"BTC": 0.1, "ETH": -0.1, "SOL": 0.005}}), encoding="utf-8")
    u.mids["SOL"] = 20.0
    seen = []

    def extras(now, equity=None):
        seen.append(equity)
        legs = s.concentrate({"trend": {"BTC": 0.1, "ETH": 0.004}}, equity)["trend"]
        return legs, []
    r, _ = u.go(SAT, extras=extras, limits=s.LIMITS_MAX, concentrate_equity=1_000.0)
    q = u.qty()
    assert seen == [1_000.0] and r["status"] == "traded"                                    # judged at $1,000, on a $10,000 paper book
    assert "SOL" not in q                                                                   # 2 x 0.005 = $10 at $1,000: dropped
    assert q["BTC"] * 100 / 10_000 == pytest.approx(0.205 + 0.104, rel=0.02)                # carry's 0.41 onto BTC/ETH, trend's 0.104 onto BTC
    assert q["ETH"] * 10 / 10_000 == pytest.approx(-0.205, rel=0.02)
    last = json.loads((tmp_path / "last_run.json").read_text(encoding="utf-8"))
    assert last["concentrated"] == {"equity": 1_000.0, "carry_legs": [2, 3]}
    assert any(n.startswith("concentrated at $1,000: carry keeps 2 of 3") for n in r["notes"])


def test_a_limit_pass_keeps_the_concentrated_carry(tmp_path):
    u = Setup(tmp_path)
    u.targets.write_text(json.dumps({**BASE, "binance_sleeve_perps": {"BTC": 0.1, "ETH": -0.1, "SOL": 0.005}}), encoding="utf-8")
    u.mids["SOL"] = 20.0
    u.go(SAT, concentrate_equity=1_000.0)
    held = dict(u.qty())
    u.mids["HYPE"] = 50.0 * 1.3                                                             # a 30 % move: the limit pass resizes the hedge
    r, _ = u.go(SAT + HOUR, limits_only=True, concentrate_equity=1_000.0)
    assert r["status"] in ("traded", "resized") and "SOL" not in u.qty()
    assert u.qty()["BTC"] == pytest.approx(held["BTC"], rel=0.05)                           # not re-traded back to the unconcentrated carry


def test_the_fade_is_concentrated_once_at_entry_and_held(tmp_path):
    entry = SUN + 20 * HOUR + pd.Timedelta(minutes=6)
    for k in ("a", "b"):
        (tmp_path / k).mkdir()
    plain, _ = s.fade_targets(tmp_path / "a", entry, dict(MIDS), lambda n: world(), None)
    shape = lambda legs: s.concentrate({"fade": legs}, 100.0)["fade"]                     # at $100 only one of the two $13 legs can stay
    shaped, _ = s.fade_targets(tmp_path / "b", entry, dict(MIDS), lambda n: world(), None, shape=shape)
    assert len(plain) == 2 and len(shaped) == 1 and set(shaped) <= set(plain)
    assert gross(shaped) == pytest.approx(gross(plain), abs=1e-4)
    saved = json.loads((tmp_path / "b" / "fade_legs.json").read_text(encoding="utf-8"))["targets"]
    assert saved == shaped
    again, _ = s.fade_targets(tmp_path / "b", entry + HOUR, dict(MIDS), lambda n: world(), set(shaped), shape=lambda legs: pytest.fail("entry only"))
    assert again == saved


def test_the_1k_extras_concentrate_each_sleeve_then_sum(monkeypatch):
    per = {"trend": {"BTC": 0.02, "ETH": 0.001}, "ml": {"BTC": 0.03, "SOL": -0.05}, "bayes_band": {"BTC": 0.004, "ETH": 0.004}}
    monkeypatch.setattr(s, "max_sleeves", lambda now: ({k: dict(v) for k, v in per.items()}, ["n"]))
    w, notes = s._max_1k_extras(pd.Timestamp("2026-11-13"), equity=1_000.0)
    assert w == pytest.approx({"BTC": 0.021 + 0.03, "SOL": -0.05})
    assert notes[0] == "n" and notes[1] == "concentrated at $1,000: sleeves keep trend 1/2, ml 2/2, bayes_band 0/2; dropped bayes_band"


def test_max_sleeves_split_stack_maxs_sum(tmp_path, monkeypatch):
    import apex.fund.estate_shadow as es
    now = pd.Timestamp("2026-11-08 12:00")
    (tmp_path / "trend.json").write_text(json.dumps({"as_of": "2026-11-07", "perps": {"BTC": 0.1, "ETH": -0.05}}), encoding="utf-8")
    (tmp_path / "ml.json").write_text(json.dumps({"as_of": "2026-11-07", "perps": {"BTC": 0.5, "BAD": 50.0}}), encoding="utf-8")
    (tmp_path / "macro.json").write_text(json.dumps({"last_signal_day": "2026-11-06", "targets": {"SPY": 0.1, "FXY": 0.2}}), encoding="utf-8")
    sl = (("trend", tmp_path / "trend.json"), ("ml", tmp_path / "ml.json"))
    monkeypatch.setattr(s.max_extras, "__defaults__", (sl, tmp_path / "macro.json", None))
    monkeypatch.setattr(es, "bayes_band_extras", lambda now, weight: ({"BTC": 0.01}, []))
    per, _ = s.max_sleeves(now)
    assert per == {"trend": {"BTC": 0.1, "ETH": -0.05}, "ml": {"BTC": 0.5}, "macro": {"xyz:SP500": 0.1, "xyz:JPY": -0.2}, "bayes_band": {"BTC": 0.01}}
    summed, _ = s._max_all_extras(now)
    total = {}
    for legs in per.values():
        for c, w in legs.items():
            total[c] = total.get(c, 0.0) + w
    assert summed == pytest.approx(total)


def test_stack_max_is_unchanged_when_concentration_cannot_drop_a_leg(tmp_path):
    """At an equity where every leg clears $20 the rule is the identity, so the runner's files must match stack_max's byte for byte, apart from
    the twin's own record of the concentration. (HEAD against the working tree on recorded and synthetic cycles: see the handoff.)"""
    files = {}
    for k, kw in (("plain", {}), ("huge", {"concentrate_equity": 1e12})):
        d = tmp_path / k
        d.mkdir()
        u = Setup(d)
        ex = (lambda now: ({"BTC": 0.2, "xyz:AAA": 0.001}, [])) if not kw else (lambda now, equity: ({"BTC": 0.2, "xyz:AAA": 0.001}, []))
        for t in (SAT, SUN + 20 * HOUR + pd.Timedelta(minutes=6), SUN + 21 * HOUR):
            u.go(t, extras=ex, limits=s.LIMITS_MAX, net_cap=(s.NET_CRYPTO_CAP, s.NET_XYZ_CAP), **kw)
        u.go(SUN + 21 * HOUR + pd.Timedelta(minutes=30), extras=ex, limits=s.LIMITS_MAX, limits_only=True, force=True, **kw)
        out = {}
        for p in sorted(x for x in d.iterdir() if not x.name.endswith((".bak", ".corrupt"))):      # fsutil's copies of earlier versions
            b = p.read_text(encoding="utf-8").replace(str(d), "<STATE>").replace(json.dumps(str(d))[1:-1], "<STATE>")
            if p.name in ("last_run.json", "journal.jsonl"):
                rows = [json.loads(b)] if p.name == "last_run.json" else [json.loads(x) for x in b.splitlines() if x.strip()]
                for r in rows:
                    r.pop("concentrated", None)
                    r["notes"] = [n for n in r.get("notes", []) if not n.startswith("concentrated at")]
                    if p.name == "last_run.json":
                        r.pop("notes")                                                  # its last three: the twin's own note shifts the window
                b = json.dumps(rows, sort_keys=True)
            out[p.name] = b
        files[k] = out
    assert files["plain"] == files["huge"]


# ---- the testnet copy ------------------------------------------------------------------------------------------------------------------

def test_the_testnet_switch_accepts_stack_max_1k_and_keepalive_validates_it():
    assert tn.runner({"APEX_STACK_TESTNET": "stack_max_1k"}) == "stack_max_1k"
    assert tn.runner({"APEX_STACK_TESTNET": "stack_max_2k"}) is None
    ps = Path("scripts/keepalive.ps1").read_text(encoding="utf-8")
    line = next(x for x in ps.splitlines() if '$values["APEX_STACK_TESTNET"] -in' in x)
    assert '"stack_max_1k"' in line and '"stack_max"' in line


def test_the_testnet_copy_concentrates_at_its_own_equity_and_lives_under_the_twin(tmp_path, monkeypatch):
    seen, calls = [], []
    monkeypatch.setattr(s, "run", lambda **k: seen.append(k) or {"status": "traded"})
    monkeypatch.setattr(tn, "run_testnet", lambda name, kw, run_fn, **k: calls.append((name, kw)) or {"status": "traded", "testnet": {"status": "ok"}})
    monkeypatch.setattr(s, "STATE_MAX_1K", tmp_path)
    (tmp_path / "last_run.json").write_text("{}", encoding="utf-8")
    out = s.hourly(max1k=True, env={"APEX_STACK_TESTNET": "stack_max_1k"})
    assert out["testnet"]["status"] == "ok" and calls[0][0] == "stack_max_1k" and calls[0][1]["state"] == tmp_path
    assert calls[0][1]["concentrate_equity"] == 1_000.0                                     # run_testnet swaps it for the account's equity
    monkeypatch.setattr(s, "STATE_MAX", tmp_path)
    assert "testnet" not in s.hourly(maxed=True, env={"APEX_STACK_TESTNET": "stack_max_1k"})
    assert len(calls) == 1                                                                    # stack_max's own pass runs no copy then


def test_run_testnet_passes_account_equity_to_the_concentration(tmp_path):
    got = []
    ex = FakeEx()
    state = tmp_path / "stack_max_1k"
    tn.run_testnet("stack_max_1k", {"state": state, "concentrate_equity": 1_000.0}, lambda **k: got.append(k) or {"status": "watched"},
                   now=SAT, env={"HL_TESTNET_ADDRESS": "0xabc", "HL_TESTNET_KEY": "0x" + "1" * 64}, post=fake_info(ex), exchange=ex,
                   mids_fn=lambda: MIDS, rates_fn=lambda: {c: 0.0 for c in MIDS})
    assert got and got[0]["concentrate_equity"] == s.ACCOUNT and got[0]["state"] == state / tn.SUB
    got.clear()
    tn.run_testnet("stack_max", {"state": tmp_path / "stack_max"}, lambda **k: got.append(k) or {"status": "watched"},
                   now=SAT, env={"HL_TESTNET_ADDRESS": "0xabc", "HL_TESTNET_KEY": "0x" + "1" * 64}, post=fake_info(ex), exchange=ex,
                   mids_fn=lambda: MIDS, rates_fn=lambda: {c: 0.0 for c in MIDS})
    assert got and "concentrate_equity" not in got[0]


def test_account_equity_concentration_uses_the_books_equity_each_cycle(tmp_path):
    u = Setup(tmp_path)
    seen = []
    u.go(SAT, extras=lambda now, equity: seen.append(equity) or ({}, []), concentrate_equity=s.ACCOUNT)
    assert seen and seen[0] == pytest.approx(10_000.0, rel=1e-6)


def _owned(d: Path, perp: dict, extra=()):
    d.mkdir(parents=True, exist_ok=True)
    (d / tn.OWNED).write_text(json.dumps({"perp": perp, "spot": 0.0, "cloids": [], "at_ms": 0}), encoding="utf-8")
    for f in extra:
        (d / f).write_text(json.dumps({"from": "old"}), encoding="utf-8")


def test_a_runner_switch_takes_the_last_runners_snapshot_over_once(tmp_path):
    root = tmp_path / "hl_core_exec"
    old, new = root / "stack_max" / tn.SUB, root / "stack_max_1k" / tn.SUB
    _owned(old, {"BTC": 0.5}, ("risk.json", "funding_stop.json", tn.NO_BOOK))
    (old / "shadow").mkdir()
    (old / "shadow" / "paper_venue.json").write_text(json.dumps({"equity": 3.0, "qty": {"xyz:AAA": 1.0}, "px": {"xyz:AAA": 100.0}}), encoding="utf-8")
    (old / "journal.jsonl").write_text("{}\n", encoding="utf-8")
    now = pd.Timestamp("2026-11-13 02:20")
    assert tn.handover(new, "stack_max_1k", now) == "stack_max"
    assert json.loads((new / tn.OWNED).read_text(encoding="utf-8"))["perp"] == {"BTC": 0.5}
    assert (new / "risk.json").exists() and (new / tn.NO_BOOK).exists() and (new / "shadow" / "paper_venue.json").exists()
    assert not (new / "journal.jsonl").exists()                                               # a fresh record for the new runner
    assert not (old / tn.OWNED).exists() and (old / tn.HANDED_OVER).exists()
    st = json.loads((old / tn.STATUS).read_text(encoding="utf-8"))
    assert st["status"] == "handed_over" and st["to"] == "stack_max_1k"
    assert json.loads((new / tn.HANDOVER).read_text(encoding="utf-8"))["from"] == "stack_max"
    assert tn.handover(new, "stack_max_1k", now) is None                                       # once only
    assert tn.handover(root / "stack_c" / tn.SUB, "stack_c", now) == "stack_max_1k"            # and back again the same way
    lines, bad = hs.testnet_lines("stack_max", root / "stack_max", now)
    assert bad == [] and "handed over to stack_max_1k" in lines[0]


def test_a_switch_with_two_claimants_refuses_and_a_fresh_account_needs_none(tmp_path):
    root = tmp_path / "hl_core_exec"
    assert tn.handover(root / "stack_max_1k" / tn.SUB, "stack_max_1k", SAT) is None
    _owned(root / "stack_max" / tn.SUB, {})
    _owned(root / "stack_c" / tn.SUB, {})
    with pytest.raises(tn.Refused, match="both claim"):
        tn.handover(root / "stack_max_1k" / tn.SUB, "stack_max_1k", SAT)


def test_the_switched_copy_starts_on_the_taken_over_book_and_still_refuses_a_foreign_one(tmp_path):
    root = tmp_path / "hl_core_exec"
    ex = FakeEx()
    ex.pos = {"BTC": 0.5}
    _owned(root / "stack_max" / tn.SUB, {"BTC": 0.5})
    keys = {"HL_TESTNET_ADDRESS": "0xabc", "HL_TESTNET_KEY": "0x" + "1" * 64}
    venue, _ = tn.open_venue("stack_max_1k", root / "stack_max_1k" / tn.SUB, SAT, keys, fake_info(ex), ex, lambda: MIDS, lambda: {})
    assert venue.runner == "stack_max_1k"
    ex2 = FakeEx()
    ex2.pos = {"BTC": 0.9}
    _owned(root / "x" / "stack_max" / tn.SUB, {"BTC": 0.5})
    with pytest.raises(tn.Refused, match="BTC held 0.9"):
        tn.open_venue("stack_max_1k", root / "x" / "stack_max_1k" / tn.SUB, SAT, keys, fake_info(ex2), ex2, lambda: MIDS, lambda: {})


def test_the_gap_follows_the_copy_to_the_runner_it_runs_now(tmp_path):
    assert tg.live_runner(tmp_path) == "stack_max"
    for n, t, st in (("stack_max", "2026-11-13T02:20:00", "handed_over"), ("stack_max_1k", "2026-11-13T02:20:05", "ok")):
        (tmp_path / n / "testnet").mkdir(parents=True)
        (tmp_path / n / "testnet" / tn.STATUS).write_text(json.dumps({"ran": t, "status": st}), encoding="utf-8")
    assert tg.live_runner(tmp_path) == "stack_max_1k"
    (tmp_path / "stack_max" / "testnet" / tn.STATUS).write_text(json.dumps({"ran": "2026-11-14T00:00:00", "status": "ok"}), encoding="utf-8")
    assert tg.live_runner(tmp_path) == "stack_max"                                            # switched back
    assert tg.gap("stack_max_1k", tmp_path)["status"] == "not enough cycles yet"


def test_concentration_cannot_reach_the_gates_one_order_cap_on_a_normal_book():
    """The largest leg concentration can make is its sleeve's whole gross. stack_max's sleeves on 2026-11-13: carry 1.35 over 66 legs, ML 0.74
    over 32, macro 0.66 over 13, trend 0.27 over 48, bayes_band 0.07 over 20; the largest kept leg was 0.13 (macro). A sleeve concentrated onto
    one or two legs could pass 0.40, and the gate then blocks that order as designed."""
    from apex.live import order_gate as og
    assert og.MAX_ORDER_EQUITY == 0.40
    many = {f"C{i:02d}": 0.66 * (i + 1) / sum(range(1, 14)) for i in range(13)}            # macro-like: 13 legs, gross 0.66
    out = s.concentrate({"macro": many}, 1_000.0)["macro"]
    assert max(abs(w) for w in out.values()) < og.MAX_ORDER_EQUITY
    lone = s.concentrate({"macro": {"A": 0.6, "B": 0.0001}}, 1_000.0)["macro"]
    assert lone["A"] > og.MAX_ORDER_EQUITY                                                   # possible in a degenerate sleeve: left to the gate

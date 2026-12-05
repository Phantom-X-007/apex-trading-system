"""R-007 (phantom-review 2026-12-05): pins what the live loop trades from Lane A signal code.

Each function below runs on fixed synthetic inputs (seeded, offline, dated 2025 so no sealed holdout window is near), called the way the
live runners call it, and every market's side and weight must match `apex/live/signal_pins.json`, a Lane B file:
  - `apex.hl_xyz.fade_from_prices`: the weekend fade, via stack_exec.fade_targets on every mainnet runner.
  - `apex.live.stack_exec._core_extras` (stack_core's sleeve: estate_shadow.bayes_band_extras at stack_exec.CORE_BAND_WEIGHT).
  - `apex.fund.estate_shadow.bayes_band_extras(now, weight=1.0)` and `chassis_extras(now, weight=1.0, families=(fam,))` for each chassis
    family, exactly as dynamic.sleeve_legs calls them (stack_combo, mainnet's default runner).
  - `apex.fund.hl_shadow._run`, the writer of the carry target files the order runners read: hl_core_targets.json (hl_core_exec.TARGETS:
    runners stack and stack_core, and mainnet.carry_targets' day-late route), stack_n_targets.json (stack_exec.TARGETS_N: stack_combo and
    the other netted runners), stack_c_targets.json (TARGETS_C: the lab runner) and trend_targets.json (stack_exec.max_extras). `_run`
    itself runs, so its glue lines are pinned too; only its network and disk calls are replaced (refresh_pairs, refresh_carry,
    record_borrow, hl_size.load_unlocks, save_daily, save_targets), plus fixed_with_margin and rotation_book (the HYPE-sleeve and rotation
    records, which only decide whether hl_core is scored and feed no target file) and score_ml (below).
  - `apex.fund.hl_shadow.sleeve_scale`'s volatility branch on a 2025 series (the 2025 fixture's books all predate START, so `_run` itself
    only reaches the fallback scale; live reaches the volatility branch after 30 live days).
FLAGGED FOR OWNER, not pinned here: ml_targets.json (apex/fund/hl_shadow.py:1083-1093, score_ml), which stack_exec.max_extras trades, comes
from a joblib model frozen on disk (hl_quant.frozen_model trains it from the research universe when the file is missing), so there is no
synthetic call that matches live; and hl_core_sameday_targets.json (apex/fund/hl_sameday_writer.py, flagged in test_live_reachability).
Tolerance (tests/test_live_reachability.SIGNAL_PIN_TOL, Lane B): a side must match exactly; a weight within 1e-6 x max(1, |pinned|), so
absolute 1e-6 for weights below 1. This file is pinned by SHA-256 in tests/test_live_reachability.py, so editing it needs the lane-b PR
that re-pins. Research code still changes freely; a change to what live trades fails here and needs a lane-b PR that re-pins:
  python tests/test_live_signal_pins.py --write
"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
from pathlib import Path
from typing import Dict

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex import hl_size                          # noqa: E402
from apex import hl_xyz as x                      # noqa: E402
from apex.fund import estate_shadow as es         # noqa: E402
from apex.fund import hl_shadow as hs             # noqa: E402
from apex.live import stack_exec as se            # noqa: E402
from tests.test_live_reachability import SIGNAL_PIN_TOL, SIGNAL_PINS   # noqa: E402  (Lane B: the pins path and the tolerance)

SUNDAY = pd.Timestamp("2025-03-16")              # the fade's weekend (s), synthetic
FADE = {"xyz:NVDA": -0.045, "xyz:TSLA": 0.06, "xyz:AAPL": -0.03, "xyz:MSFT": 0.025, "xyz:GOLD": -0.02, "xyz:XYZ100": 0.035,
        "xyz:SP500": -0.015, "xyz:AMZN": 0.018, "xyz:META": -0.052, "xyz:GOOGL": 0.011, "xyz:COIN": -0.07, "xyz:FLAT": 0.004,
        "xyz:BADMID": 0.5, "xyz:NOMID": None}   # log move of the live mid from Friday's reference; FLAT is under 1 %, BADMID a bad print
END = pd.Timestamp("2025-03-20 12:00")           # estate sleeves: the newest `now`; bars run 90 days to it
NOWS = (END, END - pd.Timedelta(hours=28))      # two 4-hour closes on different days
CARRY_COINS = tuple(f"K{i:02d}" for i in range(36))
CARRY_DAYS = pd.date_range("2025-01-01", "2025-06-30", freq="D")     # the trend rule looks back 120 days
CARRY_NOW = pd.Timestamp("2025-07-01 01:00")
CARRY_FILES = ("hl_core_targets.json", "stack_n_targets.json", "stack_c_targets.json", "trend_targets.json")


def fade_inputs():
    rng = np.random.default_rng(20250316)
    h4 = pd.date_range(end=SUNDAY - pd.Timedelta(hours=4), periods=6 * 60, freq="4h")
    days = pd.date_range(end=SUNDAY - pd.Timedelta(days=1), periods=60, freq="D")
    H4 = pd.DataFrame({m: np.round(40.0 * (i + 1) * np.exp(np.cumsum(rng.normal(0, 0.003 * (1 + i % 5), len(h4)))), 4)
                       for i, m in enumerate(FADE)}, index=h4)
    P = H4.resample("D").last().reindex(days).ffill()
    Q = pd.DataFrame({m: np.round(rng.uniform(2e6, 9e7, len(days)), 0) for m in FADE}, index=days)
    ref = SUNDAY - 28 * x.HOUR
    mids = pd.Series({m: float(np.round(H4.loc[ref, m] * np.exp(mv), 4)) for m, mv in FADE.items() if mv is not None})
    return {"H4": H4, "Q": Q, "P": P}, mids


def hours(i: int) -> pd.DataFrame:
    """One lab coin's hourly bars: a seeded walk with regime drifts, so trend and breakout rules hold both sides."""
    n = 24 * 90
    rng = np.random.default_rng(7000 + i)
    regime = np.repeat(rng.choice([-1.0, 0.0, 1.0], size=n // 240 + 1), 240)[:n] * 0.0009
    c = np.round(20.0 * (1 + i) * np.exp(np.cumsum(regime + rng.normal(0, 0.005, n))), 6)
    o = np.r_[c[0], c[:-1]]
    wick = np.abs(rng.normal(0, 0.002, (2, n)))
    return pd.DataFrame({"open": o, "high": np.round(np.maximum(o, c) * (1 + wick[0]), 6), "low": np.round(np.minimum(o, c) * (1 - wick[1]), 6),
                         "close": c, "volume": np.round(rng.uniform(1e3, 2e3, n) * np.where(rng.random(n) < 0.05, 12.0, 1.0), 2)},
                        index=pd.date_range(end=END - x.HOUR, periods=n, freq="h"))


def carry_inputs():
    """What refresh_carry, refresh_pairs and hl_size.load_unlocks would return: daily closes, volumes, funding and its 7-day signal for 36
    coins (one listing late), the HYPE spot/perp frame with hourly funding, and unlock schedules for two coins in three (24, over
    hl_edge.MIN_NAMES, so the unlock book holds positions and stack_n differs from stack_c)."""
    rng = np.random.default_rng(20250701)
    n, k = len(CARRY_DAYS), len(CARRY_COINS)
    drift = rng.choice([-1.0, 0.0, 1.0], size=k) * 0.004
    P = pd.DataFrame(np.round(10.0 * (1 + np.arange(k)) * np.exp(np.cumsum(drift + rng.normal(0, 0.03, (n, k)), axis=0)), 6),
                     index=CARRY_DAYS, columns=list(CARRY_COINS))
    P.iloc[:40, -1] = np.nan
    V = pd.DataFrame(np.round(rng.uniform(2e6, 9e7, (n, k)), 0), index=CARRY_DAYS, columns=P.columns).where(P.notna())
    F = pd.DataFrame(np.round(rng.normal(0, 2e-4, k) + rng.normal(0, 3e-4, (n, k)), 8), index=CARRY_DAYS, columns=P.columns).where(P.notna())
    P.attrs["listed"] = list(CARRY_COINS)
    d = {"P": P, "V": V, "F": F, "signal": -F.rolling(7, min_periods=5).sum(), "listed": list(CARRY_COINS), "carry_provenance": {}}
    hp = 20.0 * np.exp(np.cumsum(rng.normal(0, 0.04, n)))
    hype = pd.DataFrame({"spot": np.round(hp * (1 + rng.normal(0, 1e-3, n)), 6), "perp": np.round(hp, 6), "h": np.round(hp * 1.03, 6),
                         "l": np.round(hp * 0.97, 6)}, index=CARRY_DAYS)
    hourly = pd.date_range(CARRY_DAYS[0], CARRY_DAYS[-1] + pd.Timedelta(hours=23), freq="h")
    hype.attrs["funding"] = pd.Series(np.round(1.2e-5 + 1.5e-5 * np.sin(np.arange(len(hourly)) / 500.0) + rng.normal(0, 4e-6, len(hourly)), 9),
                                      index=hourly)
    ahead = pd.date_range(CARRY_DAYS[0], CARRY_DAYS[-1] + pd.Timedelta(days=120), freq="D")
    U = pd.DataFrame({c: np.round(1e6 * (1 + np.cumsum(np.where(rng.random(len(ahead)) < 0.03, rng.uniform(0.01, 0.2, len(ahead)), 0.0))), 0)
                      for i, c in enumerate(CARRY_COINS) if i % 3}, index=ahead)
    return d, hype, U


def _legs(d: Dict[str, float]) -> Dict[str, float]:
    return {k: round(float(v), 10) for k, v in sorted(d.items())}


def _target_legs(t: dict) -> Dict[str, float]:
    legs = {f"perp:{c}": w for c, w in (t.get("binance_sleeve_perps") or t.get("perps") or {}).items()}
    legs.update({f"hype:{k}": v for k, v in (t.get("hype_sleeve") or {}).items()})
    return _legs(legs)


def carry_pins(monkeypatch, shadow=hs) -> Dict[str, dict]:
    """The target files `shadow._run` writes, by name and as_of; `shadow` is apex.fund.hl_shadow or a mutated copy of it."""
    d, hype, U = carry_inputs()
    sleeve = pd.Series(5e-4, index=hype.index)
    written: Dict[str, dict] = {}

    def offline(*_a, **_k):
        raise AssertionError("the pinned carry run made a network call")
    for name, stub in {"refresh_pairs": lambda now_ms, fetch, *a, **k: {"HYPE": hype},
                       "refresh_carry": lambda now, fetch, *a, **k: d,
                       "record_borrow": lambda state, fetch, now: pd.Series([0.05], index=[now.floor("D")], name="rate"),
                       "fixed_with_margin": lambda data, coins, *a, **k: (sleeve,),
                       "rotation_book": lambda data, *a, **k: (sleeve,),
                       "save_daily": lambda path, new: new,
                       "save_targets": lambda path, t: written.__setitem__(Path(path).name, json.loads(json.dumps(t))),
                       "score_ml": lambda *a, **k: {}}.items():
        monkeypatch.setattr(shadow, name, stub)
    monkeypatch.setattr(hl_size, "load_unlocks", lambda index, columns, root=None: U)
    with tempfile.TemporaryDirectory() as state:          # only _run's own summary.json lands here
        out = shadow._run(Path(state), CARRY_NOW, offline, offline)
    errors = {k: v for k, v in out.items() if k.endswith("_error")}
    assert not errors and "hl_core" not in out["not_scored"], (errors, out["not_scored"])
    pins = {f"hl_shadow._run[{f}]@{written[f]['as_of']}": _target_legs(written[f]) for f in CARRY_FILES if f in written}
    rng = np.random.default_rng(20250102)
    raw = pd.Series(np.round(rng.normal(3e-4, 4e-3, 150) * np.r_[np.ones(75), np.full(75, 2.5)], 8), index=pd.date_range("2025-01-01", periods=150))
    s = shadow.sleeve_scale(raw, raw.index[0], shadow.SLEEVE_SCALE)
    pins["hl_shadow.sleeve_scale@2025-01-01"] = _legs({str(t.date()): s[t] for t in s.index[::10]})
    return pins


def compute(monkeypatch, fade: bool = True, nows=NOWS, carry: bool = True, shadow=hs) -> Dict[str, dict]:
    """Every pinned output, called exactly as the live runners call it (stack_exec.fade_targets, _core_extras, dynamic.sleeve_legs,
    hl_shadow._run)."""
    out: Dict[str, dict] = {}
    if fade:
        d, mids = fade_inputs()
        f = x.fade_from_prices(d, SUNDAY, mids)
        out["hl_xyz.fade_from_prices"] = {
            "legs": {c: {"side": int(r["side"]), "w": round(float(r["w"]), 10), "slip": float(r["slip"])} for c, r in f.sort_index().iterrows()},
            "bad_mids": dict(sorted(f.attrs.get("bad_mids", {}).items()))}
    frames = {f"{c}_1h.parquet": hours(i) for i, c in enumerate(es.LAB_COINS)} if nows else {}
    for now in nows:                                     # what the live file holds at `now`: only bars closed by then
        monkeypatch.setattr(es, "read_parquet_safe", lambda p, notes=None, now=now: (lambda b: b[b.index + x.HOUR <= now])(frames[Path(p).name]))
        at = now.isoformat()
        out[f"stack_exec._core_extras@{at}"] = _legs(se._core_extras(now)[0])
        out[f"estate_shadow.bayes_band_extras@{at}"] = _legs(es.bayes_band_extras(now, weight=1.0)[0])
        for fam in sorted(es.CHASSIS):
            out[f"estate_shadow.chassis_extras[{fam}]@{at}"] = _legs(es.chassis_extras(now, weight=1.0, families=(fam,))[0])
    if carry:
        out.update(carry_pins(monkeypatch, shadow))
    return out


def differences(got: Dict[str, dict], pinned: Dict[str, dict], tol: float) -> list:
    def same(a, b) -> bool:
        return abs(a - b) <= tol * max(1.0, abs(b))
    diffs = [f"{k}: not pinned" for k in got if k not in pinned] + [f"{k}: pinned but no longer produced" for k in pinned if k not in got]
    for k in sorted(set(got) & set(pinned)):
        g, p = got[k], pinned[k]
        if k == "hl_xyz.fade_from_prices":
            if g["bad_mids"] != p["bad_mids"]:
                diffs.append(f"{k}: bad_mids {g['bad_mids']} != {p['bad_mids']}")
            g, p = g["legs"], p["legs"]
            for m in sorted(set(g) | set(p)):
                a, b = g.get(m), p.get(m)
                if a is None or b is None or a["side"] != b["side"] or not same(a["w"], b["w"]) or a["slip"] != b["slip"]:
                    diffs.append(f"{k} {m}: {a} != pinned {b}")
            continue
        for m in sorted(set(g) | set(p)):
            a, b = g.get(m, 0.0), p.get(m, 0.0)
            if np.sign(a) != np.sign(b) or not same(a, b):
                diffs.append(f"{k} {m}: {a} != pinned {b}")
    return diffs


def _pinned() -> Dict[str, dict]:
    return json.loads(SIGNAL_PINS.read_text(encoding="utf-8"))["pins"]


def test_live_signal_outputs_match_the_lane_b_pins(monkeypatch):
    diffs = differences(compute(monkeypatch), _pinned(), SIGNAL_PIN_TOL)
    assert diffs == [], ("A live-traded signal changed (R-007). If intended, re-pin in a lane-b PR: python tests/test_live_signal_pins.py --write\n"
                         + "\n".join(diffs[:40]))


def test_the_fixture_exercises_both_sides_and_every_exit():
    pinned = _pinned()
    legs = pinned["hl_xyz.fade_from_prices"]["legs"]
    assert {1, -1} <= {v["side"] for v in legs.values()} and {"xyz:XYZ100", "xyz:SP500"} <= set(legs)   # the audit's flipped index leg
    assert "xyz:FLAT" not in legs and "xyz:NOMID" not in legs and set(pinned["hl_xyz.fade_from_prices"]["bad_mids"]) == {"xyz:BADMID"}
    for k, v in pinned.items():
        if k.startswith(("estate_shadow.", "stack_exec.", "hl_shadow._run")):
            perps = [w for m, w in v.items() if not m.startswith("hype:")]
            assert any(w > 0 for w in perps) and any(w < 0 for w in perps), k
    carry = {k.split("[")[1].split("]")[0]: v for k, v in pinned.items() if k.startswith("hl_shadow._run[")}
    assert set(carry) == set(CARRY_FILES)
    assert carry["hl_core_targets.json"]["hype:spot_HYPE"] > 0 > carry["hl_core_targets.json"]["hype:perp_HYPE"]   # the hedge leg is on
    assert len(set(pinned["hl_shadow.sleeve_scale@2025-01-01"].values())) > 2                                 # the volatility branch, not the fallback
    for now in NOWS:
        at = now.isoformat()
        core, band = pinned[f"stack_exec._core_extras@{at}"], pinned[f"estate_shadow.bayes_band_extras@{at}"]
        assert core.keys() == band.keys() and all(abs(core[m] - se.CORE_BAND_WEIGHT * band[m]) < 1e-9 for m in core), at


def test_the_check_catches_the_audit_mutations(monkeypatch):
    """refute/RUNS-1.md m4 (follow momentum on INDICES: XYZ100 short -> long) and m5 (equal weight) both fail the pin check."""
    pinned = _pinned()
    real = x.fade_from_prices

    def m4(d, s, prices):
        o = real(d, s, prices)
        o["side"] = np.where(o.index.isin(x.INDICES), -o["side"], o["side"])
        return o

    def m5(d, s, prices):
        o = real(d, s, prices)
        o["w"] = 1.0 / len(o)
        return o

    def check(**kw) -> list:
        got = compute(monkeypatch, carry=False, **kw)
        return differences(got, {k: pinned[k] for k in got}, SIGNAL_PIN_TOL)
    assert check(nows=()) == []                                            # the unmutated fade passes
    for mutant, market in ((m4, "xyz:XYZ100"), (m5, "xyz:NVDA")):
        monkeypatch.setattr(x, "fade_from_prices", mutant)
        assert any(market in s for s in check(nows=())), mutant.__name__
    monkeypatch.setattr(x, "fade_from_prices", real)
    monkeypatch.setattr(es, "BAYES_BAND_LENGTHS", (30, 60))                # a one-constant research edit to the live trend sleeve
    hits = check(fade=False, nows=NOWS[:1])
    assert any("bayes_band" in s for s in hits) and any("_core_extras" in s for s in hits)


def _shadow_copy(tmp: Path, edits) -> object:
    """apex/fund/hl_shadow.py with one-line edits, loaded from a temp copy as a sibling module of apex.fund (its relative imports resolve)."""
    src = (ROOT / "apex/fund/hl_shadow.py").read_text(encoding="utf-8")
    for old, new in edits:
        assert src.count(old) == 1, old
        src = src.replace(old, new)
    path = tmp / "hl_shadow_mutant.py"
    path.write_text(src, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("apex.fund._hl_shadow_mutant", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_a_one_line_edit_to_the_carry_writer_is_caught(monkeypatch, tmp_path):
    """P1-2: a sign flip on one line of hl_shadow._run (hl_core_targets.json) and one of score_net (stack_n_targets.json, what mainnet's
    default stack_combo trades) in a temp copy of the file both fail the pin check; the unedited copy passes."""
    pinned = _pinned()

    def carry_diffs(mod) -> list:
        got = carry_pins(monkeypatch, mod)
        return differences(got, {k: pinned[k] for k in got if k in pinned}, SIGNAL_PIN_TOL) + [k for k in got if k not in pinned]
    assert carry_diffs(_shadow_copy(tmp_path, ())) == []
    mutant = _shadow_copy(tmp_path, (
        ('    latest = w.iloc[-1]\n    out["binance_carry"]', '    latest = -w.iloc[-1]\n    out["binance_carry"]'),
        ('core_targets(net_w.iloc[-1], 1.0, on,', 'core_targets(-net_w.iloc[-1], 1.0, on,')))
    diffs = carry_diffs(mutant)
    for name in ("hl_core_targets.json", "stack_n_targets.json"):
        assert any(f"[{name}]" in s for s in diffs), (name, diffs[:5])
    assert not any("trend_targets.json" in s or "stack_c_targets.json" in s for s in diffs)


def test_the_pinned_functions_are_the_ones_live_calls():
    se_src = (ROOT / "apex/live/stack_exec.py").read_text(encoding="utf-8")
    dyn = (ROOT / "apex/live/dynamic.py").read_text(encoding="utf-8")
    hx = (ROOT / "apex/live/hl_core_exec.py").read_text(encoding="utf-8")
    main = (ROOT / "apex/live/mainnet.py").read_text(encoding="utf-8")
    assert "x.fade_from_prices(d, s, pd.Series(mids))" in se_src and "return bayes_band_extras(now, weight=CORE_BAND_WEIGHT)" in se_src
    assert "extras=_core_extras" in se_src
    for call in ("es.bayes_band_extras(now, weight=1.0)", 'es.chassis_extras(now, weight=1.0, families=("robot_breakout",))',
                 'es.chassis_extras(now, weight=1.0, families=("refined_gold",))'):
        assert call in dyn, call
    assert hs.STATE == Path("state/fund/hl_shadow")                       # the directory _run writes into, which the runners read
    assert 'TARGETS = Path("state/fund/hl_shadow/hl_core_targets.json")' in hx
    for decl in ('TARGETS_N = Path("state/fund/hl_shadow/stack_n_targets.json")', 'TARGETS_C = Path("state/fund/hl_shadow/stack_c_targets.json")',
                 '("trend", Path("state/fund/hl_shadow/trend_targets.json"))'):
        assert decl in se_src, decl
    assert 'late = se.TARGETS_N if runner == "stack_combo" else hx.TARGETS' in main


if __name__ == "__main__" and "--write" in sys.argv:
    from _pytest.monkeypatch import MonkeyPatch
    mp = MonkeyPatch()
    try:
        pins = compute(mp)
    finally:
        mp.undo()

    def block(m: dict, pad: str) -> str:                 # one line per market, so a re-pin diff names the legs that moved
        return "{\n" + ",\n".join(f"{pad} {json.dumps(k)}: {json.dumps(v)}" for k, v in m.items()) + f"\n{pad}}}"
    fade = pins["hl_xyz.fade_from_prices"]
    rows = [f'  "hl_xyz.fade_from_prices": {{"bad_mids": {json.dumps(fade["bad_mids"])}, "legs": {block(fade["legs"], "  ")}}}']
    rows += [f"  {json.dumps(k)}: {block(v, '  ')}" for k, v in pins.items() if k != "hl_xyz.fade_from_prices"]
    about = json.dumps("R-007 live signal pins; regenerate only in a lane-b PR: python tests/test_live_signal_pins.py --write")
    SIGNAL_PINS.write_text(f'{{\n "about": {about},\n "pins": {{\n' + ",\n".join(rows) + "\n }\n}\n", encoding="utf-8", newline="\n")
    print(f"wrote {SIGNAL_PINS.relative_to(ROOT)}: {len(pins)} pinned outputs")

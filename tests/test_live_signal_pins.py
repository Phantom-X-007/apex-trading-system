"""R-007 (phantom-review 2026-12-05): pins what the live loop trades from Lane A signal code.

The live runners call signal functions that live outside Lane B: `apex.hl_xyz.fade_from_prices` (the weekend fade, via
stack_exec.fade_targets on every mainnet runner), `apex.fund.estate_shadow.bayes_band_extras` (stack_core's sleeve and a stack_combo
sleeve, via stack_exec._core_extras and dynamic.sleeve_legs) and `estate_shadow.chassis_extras` (stack_combo's two chassis sleeves,
dynamic.sleeve_legs). A one-line edit in one of those files flipped a live leg's sign and passed every required test (refute/RUNS-1.md).
Here each runs on fixed synthetic inputs (seeded, offline, dated 2025 so no sealed holdout window is near) and every market's side and
weight must match `apex/live/signal_pins.json`, a Lane B file. Research code still changes freely; a change to what live trades fails
this test and needs a lane-b PR that re-pins:  python tests/test_live_signal_pins.py --write
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Dict

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex import hl_xyz as x                     # noqa: E402
from apex.fund import estate_shadow as es        # noqa: E402

PINS = ROOT / "apex" / "live" / "signal_pins.json"
TOL = 1e-6                                       # relative; a side must match exactly
SUNDAY = pd.Timestamp("2025-03-16")              # the fade's weekend (s), synthetic
FADE = {"xyz:NVDA": -0.045, "xyz:TSLA": 0.06, "xyz:AAPL": -0.03, "xyz:MSFT": 0.025, "xyz:GOLD": -0.02, "xyz:XYZ100": 0.035,
        "xyz:SP500": -0.015, "xyz:AMZN": 0.018, "xyz:META": -0.052, "xyz:GOOGL": 0.011, "xyz:COIN": -0.07, "xyz:FLAT": 0.004,
        "xyz:BADMID": 0.5, "xyz:NOMID": None}   # log move of the live mid from Friday's reference; FLAT is under 1 %, BADMID a bad print
END = pd.Timestamp("2025-03-20 12:00")           # estate sleeves: the newest `now`; bars run 90 days to it
NOWS = (END, END - pd.Timedelta(hours=28))      # two 4-hour closes on different days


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


def _legs(d: Dict[str, float]) -> Dict[str, float]:
    return {k: round(float(v), 10) for k, v in sorted(d.items())}


def compute(monkeypatch, fade: bool = True, nows=NOWS) -> Dict[str, dict]:
    """Every pinned output, called exactly as the live runners call it (stack_exec.fade_targets, dynamic.sleeve_legs, _core_extras)."""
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
        out[f"estate_shadow.bayes_band_extras@{at}"] = _legs(es.bayes_band_extras(now, weight=1.0)[0])
        for fam in sorted(es.CHASSIS):
            out[f"estate_shadow.chassis_extras[{fam}]@{at}"] = _legs(es.chassis_extras(now, weight=1.0, families=(fam,))[0])
    return out


def differences(got: Dict[str, dict], pinned: Dict[str, dict]) -> list:
    def same(a, b) -> bool:
        return abs(a - b) <= TOL * max(1.0, abs(b))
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


def test_live_signal_outputs_match_the_lane_b_pins(monkeypatch):
    pinned = json.loads(PINS.read_text(encoding="utf-8"))["pins"]
    diffs = differences(compute(monkeypatch), pinned)
    assert diffs == [], ("A live-traded signal changed (R-007). If intended, re-pin in a lane-b PR: python tests/test_live_signal_pins.py --write\n"
                         + "\n".join(diffs[:40]))


def test_the_fixture_exercises_both_sides_and_every_exit(monkeypatch):
    pinned = json.loads(PINS.read_text(encoding="utf-8"))["pins"]
    legs = pinned["hl_xyz.fade_from_prices"]["legs"]
    assert {1, -1} <= {v["side"] for v in legs.values()} and {"xyz:XYZ100", "xyz:SP500"} <= set(legs)   # the audit's flipped index leg
    assert "xyz:FLAT" not in legs and "xyz:NOMID" not in legs and set(pinned["hl_xyz.fade_from_prices"]["bad_mids"]) == {"xyz:BADMID"}
    for k, v in pinned.items():
        if k.startswith("estate_shadow."):
            assert any(w > 0 for w in v.values()) and any(w < 0 for w in v.values()), k


def test_the_check_catches_the_audit_mutations(monkeypatch):
    """refute/RUNS-1.md m4 (follow momentum on INDICES: XYZ100 short -> long) and m5 (equal weight) both fail the pin check."""
    pinned = json.loads(PINS.read_text(encoding="utf-8"))["pins"]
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
        got = compute(monkeypatch, **kw)
        return differences(got, {k: pinned[k] for k in got})
    assert check(nows=()) == []                                            # the unmutated fade passes
    for mutant, market in ((m4, "xyz:XYZ100"), (m5, "xyz:NVDA")):
        monkeypatch.setattr(x, "fade_from_prices", mutant)
        assert any(market in s for s in check(nows=())), mutant.__name__
    monkeypatch.setattr(x, "fade_from_prices", real)
    monkeypatch.setattr(es, "BAYES_BAND_LENGTHS", (30, 60))                # a one-constant research edit to the live trend sleeve
    assert any("bayes_band" in s for s in check(fade=False, nows=NOWS[:1]))


def test_the_pinned_functions_are_the_ones_live_calls():
    se = (ROOT / "apex/live/stack_exec.py").read_text(encoding="utf-8")
    dyn = (ROOT / "apex/live/dynamic.py").read_text(encoding="utf-8")
    assert "x.fade_from_prices(d, s, pd.Series(mids))" in se and "return bayes_band_extras(now, weight=CORE_BAND_WEIGHT)" in se
    for call in ("es.bayes_band_extras(now, weight=1.0)", 'es.chassis_extras(now, weight=1.0, families=("robot_breakout",))',
                 'es.chassis_extras(now, weight=1.0, families=("refined_gold",))'):
        assert call in dyn, call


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
    PINS.write_text(f'{{\n "about": {about},\n "pins": {{\n' + ",\n".join(rows) + "\n }\n}\n", encoding="utf-8", newline="\n")
    print(f"wrote {PINS.relative_to(ROOT)}: {len(pins)} pinned outputs")

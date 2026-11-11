"""The minute timing model: bars from one hour of tape, inputs that never read ahead, fits on finished minutes only, and the waiting rule. No network, no real tape."""
import gzip
import json

import numpy as np
import pandas as pd
import pytest

from apex import tape_lab as tl
from apex import tape_timing as tt

D0 = pd.Timestamp("2026-11-05")


def _tape_hour(tape, hour, rng, coins=("AAA", "BBB", "CCC"), px0=None, drift=None):
    """Each minute's taker flow sets the next minute's return, so there is something to learn."""
    ms = int(hour.timestamp() * 1000)
    bbo, trades = [], []
    px0 = px0 or {c: 100.0 for c in coins}
    drift = drift or {c: 0.0 for c in coins}
    for c in coins:
        px = px0[c]
        for m in range(60):
            px *= 1 + drift[c] + rng.normal(0, 0.0002)
            buy = rng.random() < 0.5
            drift[c] = 0.0006 if buy else -0.0006
            bbo.append([ms + m * 60_000 + 59_000, c, px * 0.9999, 2.0, px * 1.0001, 1.0])
            trades.append([ms + m * 60_000 + 30_000, c, "B" if buy else "A", px, 10.0, f"{c}{hour.value}{m}", "0xb", "0xs"])
        px0[c] = px
    for kind, rows, cols in (("bbo", bbo, ["time", "coin", "bid", "bid_sz", "ask", "ask_sz"]), ("trades", trades, ["time", "coin", "side", "px", "sz", "tid", "buyer", "seller"])):
        p = tape / kind / f"{hour:%Y-%m-%d}" / f"{hour:%H}.csv.gz"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(gzip.compress(pd.DataFrame(rows, columns=cols).to_csv(index=False).encode("utf-8")))
    (tape / "ctx" / f"{hour:%Y-%m-%d}").mkdir(parents=True, exist_ok=True)
    (tape / "ctx" / f"{hour:%Y-%m-%d}" / f"{hour:%H}.csv.gz").write_bytes(gzip.compress(b"time\n"))
    return px0, drift


def _build(tmp_path, hours):
    tape, state, rng, px, dr = tmp_path / "tape", tmp_path / "state", np.random.default_rng(0), None, None
    for k in range(hours):
        px, dr = _tape_hour(tape, D0 + pd.Timedelta(hours=k), rng, px0=px, drift=dr)
    now = D0 + pd.Timedelta(hours=hours, minutes=5)
    assert tt.update(tape, state, now) == hours and tt.update(tape, state, now) == 0
    return tape, state, now


def test_minute_bars_carry_the_last_mid_and_the_signed_taking(tmp_path):
    tape, state, _ = _build(tmp_path, 1)
    b = tt.hour_bars(D0, tape)
    a = b[b["coin"] == "AAA"].set_index("minute")
    assert len(a) == 60 and (a["ntl"] > 0).all() and set(np.sign(a["net"])) == {-1.0, 1.0}
    assert a["timb"].iloc[0] == pytest.approx(1 / 3) and a["spread"].iloc[0] == pytest.approx(2.0, rel=1e-3)
    assert not len(tt.hour_bars(D0 + pd.Timedelta(hours=9), tape))


def test_inputs_use_only_the_past_and_targets_only_the_future(tmp_path, monkeypatch):
    monkeypatch.setattr(tl, "MIN_NTL", 1.0)
    _, state, _ = _build(tmp_path, 3)
    m = tt.load(state, D0, D0 + pd.Timedelta(hours=3))
    f = tt.features(m, ["AAA", "BBB", "CCC"])
    cut = m["mid"].index[120]
    m2 = {k: v.copy() for k, v in m.items()}
    for k in m2:
        m2[k].loc[m2[k].index > cut] = np.nan                  # wipe everything after the cut
    f2 = tt.features(m2, ["AAA", "BBB", "CCC"])
    for k in tt.INPUTS:
        pd.testing.assert_series_equal(f[k].loc[cut], f2[k].loc[cut])
    assert f2["y_5"].loc[cut].isna().all() and f["y_5"].loc[cut].notna().all()
    assert set(f) == set(tt.INPUTS) | {"y_5", "y_15"} and f["gap_5"].loc[cut].abs().max() <= 2 * tt.CLIP


def test_models_fit_once_on_finished_minutes_and_predict_each_minute_once(tmp_path, monkeypatch):
    monkeypatch.setattr(tl, "MIN_NTL", 1.0)
    monkeypatch.setattr(tt, "MIN_FIT_MINUTES", 600)
    monkeypatch.setattr(tt, "TARGETS", (5,))
    monkeypatch.setattr(tl, "UNIVERSES", ("crypto",))
    _, state, now = _build(tmp_path, 30)
    out = tt.run(state, now)
    assert out["fitted"] == 2                                  # one model file a day; the first day's holds no model
    assert tt.run(state, now) == {"fitted": 0, "minutes": 0}
    assert not (tt._pred_path(state, D0, "crypto")).exists()
    p = pd.read_parquet(tt._pred_path(state, D0 + pd.Timedelta(days=1), "crypto"))
    assert p["t"].min() >= D0 + pd.Timedelta(days=1) and not p.duplicated(["t", "coin"]).any() and len(p) == out["minutes"]
    monkeypatch.setattr(tt, "MIN_SCORE_ROWS", 100)
    s = tt.score(state)
    cell = {c["signal"]: c for c in s["cells"]}
    assert s["cells"] and all(c["days"] == 1 and not c["timing"] for c in s["cells"]) and cell["ridge_5m"]["ic"] > 0.1      # it learned that flow leads


def test_the_waiting_rule_saves_only_on_orders_it_delays(tmp_path):
    state, ex, tape = tmp_path / "state", tmp_path / "exec", tmp_path / "tape"
    t0 = pd.Timestamp("2026-11-06 10:00:30")
    pp = tt._pred_path(state, t0.floor("D"), "crypto")
    pp.parent.mkdir(parents=True)
    last = t0.floor("min") - pd.Timedelta(minutes=1)
    pd.DataFrame({"t": [last, last], "coin": ["AAA", "BBB"], "ridge_15": [-0.5, -0.5]}).to_parquet(pp, index=False)       # both predicted to fall
    j = {"ran": t0.isoformat(), "equity": 1000.0, "orders": [{"coin": "AAA", "side": 1, "qty": 1.0, "mid": 100.0}, {"coin": "BBB", "side": -1, "qty": 1.0, "mid": 100.0}],
         "fills": [{"coin": "AAA", "ok": True, "filled_qty": 1.0, "avg_px": 100.0}, {"coin": "BBB", "ok": True, "filled_qty": 1.0, "avg_px": 100.0}]}
    (ex / "stack_max").mkdir(parents=True)
    (ex / "stack_max" / "journal.jsonl").write_text(json.dumps(j) + "\n", encoding="utf-8")
    ms = lambda t: int(t.timestamp() * 1000)
    rows = [[ms(t0) - 1000, c, 99.99, 1, 100.01, 1] for c in ("AAA", "BBB")] + [[ms(t0) + 899_000, c, 98.99, 1, 99.01, 1] for c in ("AAA", "BBB")]      # both fell 1 %
    p = tape / "bbo" / f"{t0:%Y-%m-%d}" / f"{t0:%H}.csv.gz"
    p.parent.mkdir(parents=True)
    p.write_bytes(gzip.compress(pd.DataFrame(rows, columns=["time", "coin", "bid", "bid_sz", "ask", "ask_sz"]).to_csv(index=False).encode("utf-8")))
    r = tt.order_shadow("stack_max", state, ex, tape)
    assert r["cycles"] == 1 and r["orders"] == 2 and r["waited_share"] == 0.5
    assert r["saving_bp"] == pytest.approx(50.0, abs=0.1)      # the buy waited and got 1 % cheaper; the sell went at once; half the dollars saved 100 bp
    assert tt.order_shadow("nobody", state, ex, tape)["cycles"] == 0

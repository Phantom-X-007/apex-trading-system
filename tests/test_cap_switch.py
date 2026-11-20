import io
import zipfile

import numpy as np
import pandas as pd

from apex import cap_switch as cs


def raw(times, rates):
    return pd.DataFrame({"t": pd.to_datetime(times), "rate": rates})


def test_an_interval_cut_is_an_event_with_the_crowded_side_and_one_per_week():
    t = ["2025-01-01 00:00", "2025-01-01 08:00", "2025-01-01 16:00", "2025-01-01 17:00", "2025-01-01 18:00",
         "2025-01-03 00:00", "2025-01-03 08:00", "2025-01-03 09:00"]
    ev = cs.events(raw(t, [0.0001, 0.0002, 0.0075, 0.003, 0.002, -0.001, -0.002, -0.004]))
    assert len(ev) == 1                                      # the second cut on 01-03 is inside the 7-day cooldown
    e = ev.iloc[0]
    assert e["t"] == pd.Timestamp("2025-01-01 17:00") and e["side"] == 1.0 and (e["from_h"], e["to_h"]) == (8, 1)


def test_the_trade_shorts_the_crowded_side_collects_its_funding_and_pays_cost():
    idx = pd.date_range("2025-01-01", periods=6, freq="D")
    d = pd.DataFrame({"close": [100, 100, 90, 90, 90, 90], "funding": [0.0, 0.001, 0.001, 0.001, 0.0, 0.0]}, index=idx)
    v = cs.trade(d, idx[0], 1.0, 3)                          # longs crowded: short from 100 to 90, collect 0.3 %
    assert abs(v - (0.10 + 0.003 - cs.COST)) < 1e-12
    assert cs.trade(d, idx[4], 1.0, 3) is None               # past the data


def test_measure_splits_development_and_holdout_and_compares_with_a_control():
    idx = pd.date_range("2025-01-01", "2025-12-31", freq="D")
    rng = np.random.default_rng(0)
    close = 100 * np.cumprod(1 + rng.normal(0, 0.01, len(idx)))
    bars = {"XUSDT": pd.DataFrame({"close": close, "funding": 0.0001}, index=idx)}
    f = raw(["2025-03-01 00:00", "2025-03-01 08:00", "2025-03-01 09:00", "2025-09-01 00:00", "2025-09-01 08:00", "2025-09-01 09:00"],
            [0.001, 0.003, 0.004, 0.001, 0.003, 0.004])
    dev = cs.measure({"XUSDT": f}, bars)
    hold = cs.measure({"XUSDT": f}, bars, holdout=True)
    assert dev["events"] == 1 and hold["events"] == 1 and dev["control_days"] > 100
    assert dev["verdict"] == "FAIL"                         # one event can never pass


def test_both_csv_shapes_parse():
    with_header = b"calc_time,funding_interval_hours,last_funding_rate\n1735689600000,8,0.0001\n1735718400000,8,0.0002\n"
    without = b"1735689600000,8,0.0001\n1735718400000,8,0.0002\n"
    for b in (with_header, without):
        p = cs.parse_csv(b)
        assert list(p["rate"]) == [0.0001, 0.0002] and p["t"].iat[0] == pd.Timestamp("2025-01-01")


def test_download_skips_missing_months_and_writes_one_file(tmp_path, monkeypatch):
    monkeypatch.setattr(cs, "_months", lambda *a, **k: ["2025-01", "2025-02"])
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("X-fundingRate-2025-02.csv", "calc_time,funding_interval_hours,last_funding_rate\n1738368000000,8,0.0001\n")

    class R:
        def __init__(self, code, content=b""):
            self.status_code, self.content = code, content
    get = lambda u: R(200, buf.getvalue()) if "2025-02" in u else R(404)      # noqa: E731
    out = cs.download(["XUSDT"], get=get, out=tmp_path, workers=1)
    assert out == {"symbols": 1, "with_data": 1, "rows": 1} and (tmp_path / "XUSDT.parquet").exists()


def test_a_connection_reset_is_retried_and_a_month_that_keeps_failing_is_skipped_and_named(tmp_path, monkeypatch):
    import time as _t
    monkeypatch.setattr(_t, "sleep", lambda s: None)
    monkeypatch.setattr(cs, "_months", lambda *a, **k: ["2025-01", "2025-02"])
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("X-fundingRate-2025-02.csv", "1738368000000,8,0.0001\n")

    class R:
        status_code, content = 200, buf.getvalue()
    calls = {"n": 0}

    def get(u):
        calls["n"] += 1
        if "2025-01" in u:
            raise ConnectionResetError("forcibly closed")
        if calls["n"] == 4:                                  # the first try of 2025-02 fails once, then succeeds
            raise ConnectionResetError("once")
        return R()
    out = cs.download(["XUSDT"], get=get, out=tmp_path, workers=1)
    assert out["rows"] == 1 and out["failed_months"] == 1 and "2025-01" in list(out["first_failures"])[0]


def test_a_missing_month_is_not_read_as_an_interval_cut():
    t = list(pd.date_range("2025-01-01", periods=10, freq="8h")) + list(pd.date_range("2025-03-01", periods=10, freq="8h"))
    f = pd.DataFrame({"t": t, "rate": [0.0003] * 20})
    assert len(cs.events(f)) == 0
    t2 = list(pd.date_range("2025-01-01", periods=10, freq="8h"))
    t2 += list(pd.date_range(t2[-1] + pd.Timedelta(hours=4), periods=10, freq="4h"))
    e = cs.events(pd.DataFrame({"t": t2, "rate": [0.0003] * 20}))
    assert len(e) == 1 and e["from_h"].iat[0] == 8 and e["to_h"].iat[0] == 4

"""Fresh flow and wallet leverage: the two cohorts the recorders collect and no signal read (HL_EDGE section 56). No network, no real state."""
import numpy as np
import pandas as pd
import pytest

from apex import fresh_flow as ff
from apex import tape_lab as tl
from apex import wallet_book as wb

H0 = pd.Timestamp("2026-12-01 00:00")


def _lab(tmp_path, rows):
    """rows: hour -> list of (coin, wallet, net). Writes the tape lab's wallet and feature files."""
    lab = tmp_path / "lab"
    for h, r in rows.items():
        for kind, frame in (("wallets", pd.DataFrame(r, columns=["coin", "wallet", "net"])), ("hours", pd.DataFrame({"x": [1.0]}))):
            p = tl._hour_path(lab, kind, h)
            p.parent.mkdir(parents=True, exist_ok=True)
            frame.to_parquet(p)
    return lab


def test_a_wallet_is_fresh_for_seven_days_from_its_first_hour_and_the_first_hour_never_moves(tmp_path):
    old = H0 - pd.Timedelta(days=8)
    lab = _lab(tmp_path, {old: [("BTC", "a", 5_000.0)], H0: [("BTC", "a", 1_000.0), ("BTC", "b", -3_000.0), ("ETH", "b", 2_000.0)]})
    st = tmp_path / "ff"
    assert ff.update(lab, st)["built"] == 2
    net = pd.read_parquet(ff._net_path(st, H0))["net"]
    assert net["BTC"] == pytest.approx(-3_000.0) and net["ETH"] == pytest.approx(2_000.0)        # "a" is eight days old: not fresh
    first = pd.read_parquet(st / "first_seen.parquet")["first"]
    assert first["a"] == old and first["b"] == H0
    assert ff.update(lab, st)["built"] == 0                                                       # nothing is redone


def test_the_signal_is_undefined_before_its_start_and_scaled_by_all_taking(tmp_path):
    lab = _lab(tmp_path, {H0: [("BTC", "b", -3_000.0)], H0 + pd.Timedelta(hours=1): [("BTC", "b", 1_000.0)]})
    st = tmp_path / "ff"
    ff.update(lab, st)
    idx = pd.date_range(H0, periods=2, freq="h")
    p = {"mid_close": pd.DataFrame(100.0, index=idx, columns=["BTC", "ETH"]), "ntl": pd.DataFrame(10_000.0, index=idx, columns=["BTC", "ETH"])}
    assert ff.signal(p, st).isna().all().all()                                                    # before 2026-12-04 nothing is shown
    s = ff.signal(p, st, defined_from=H0)
    assert s.loc[H0, "BTC"] == pytest.approx(-0.3) and s.loc[H0, "ETH"] == pytest.approx(0.0)


def test_lever_tilt_fades_where_the_levered_money_is_long():
    d = pd.DataFrame({"wallet": ["hi", "hi", "lo", "x1", "x2", "x3"], "cohort": "ranked", "av": [1e5, 1e5, 1e6, 1e5, 1e5, 1e5],
                      "coin": ["BTC", "ETH", "BTC", "BTC", "BTC", "BTC"], "szi": 1.0,
                      "value": [5e5, 1e5, -5e5, 1.0, 1.0, 1.0]})
    t = wb.lever_tilt(d)
    # "hi" holds 6x its account, long BTC 5e5; "lo" holds 0.5x, short 5e5: the levered side is long, so the coin is faded
    assert t["BTC"] < 0 and "ETH" not in t                                                         # one holder of ETH is too few
    assert t["BTC"] == pytest.approx(-(5e5 * 6 - 5e5 * 0.5 + 3 * 1e-5) / (1e6 + 3), rel=1e-6)

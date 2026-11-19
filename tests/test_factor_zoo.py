"""apex/factor_zoo.py and the vendored formulas: only numpy, pandas and the vendored operators may be imported, the book finds a signal
planted in synthetic prices and nothing in noise, and a short run end to end writes what the bar reads."""
import numpy as np
import pandas as pd

from apex import factor_zoo as Z


def test_every_vendored_formula_imports_only_numpy_pandas_and_the_operators():
    files = [p for lib in Z.LIBRARIES for p in (Z.ZOO / lib).glob("*.py") if not p.name.startswith("_")]
    assert len(files) > 400
    bad = {p.name: Z.imports_of(p) - Z.ALLOWED_IMPORTS for p in files if Z.imports_of(p) - Z.ALLOWED_IMPORTS}
    assert not bad
    base = Z.imports_of(Z.ZOO.parent / "base.py") | Z.imports_of(Z.ZOO.parent / "_backend.py")
    assert base <= Z.ALLOWED_IMPORTS | {"dataclasses", "enum", "typing", "numpy.lib.stride_tricks", "bottleneck"}


def test_the_catalogue_skips_what_this_data_cannot_feed():
    ok, skipped = Z.catalogue()
    assert len(ok) > 400 and all(set(v["meta"].get("columns_required") or []) <= Z.HAVE for v in ok.values())
    assert any("sector" in why for why in skipped.values())
    assert all(1 <= Z.horizon(v["meta"]) <= Z.MAX_HORIZON for v in ok.values())


def _prices(n_coins=45, days=1300, seed=3, planted=True):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2022-01-01", periods=days, freq="D")
    cols = [f"C{i:02d}USDT" for i in range(n_coins - 1)] + ["BTCUSDT"]
    sig = pd.DataFrame(rng.standard_normal((days, n_coins)), index=idx, columns=cols)
    ret = rng.normal(0, 0.03, (days, n_coins)) + (0.004 * sig.shift(1).fillna(0).to_numpy() if planted else 0.0)
    P = pd.DataFrame(100 * np.exp(np.cumsum(ret, axis=0)), index=idx, columns=cols)
    Q = pd.DataFrame(rng.uniform(1e7, 5e8, (days, n_coins)), index=idx, columns=cols)
    F = pd.DataFrame(0.0001, index=idx, columns=cols)
    return sig, P, Q, F


def test_the_book_finds_a_planted_signal_and_a_random_one_earns_nothing():
    sig, P, Q, F = _prices()
    r, n = Z.sized(sig, P, Q, F, 1, Z.DEV_START, Z.DEV_END)
    assert n > 0 and r.mean() > 0 and Z.sharpe(r, 365) > 2
    late = Z.sharpe(Z.sized(sig, P, Q, F, 1, Z.DEV_START, Z.DEV_END, delay=1)[0], 365)
    assert late < 1                                          # a one-day signal acted on a day late has nothing left
    _, P0, Q0, F0 = _prices(planted=False)
    assert Z.placebo(P0, Q0, F0, 5, n=5) < 0.5


def test_a_short_run_end_to_end(tmp_path, monkeypatch):
    _, P, Q, F = _prices(n_coins=30, planted=False)
    (tmp_path / "o").mkdir(), (tmp_path / "f").mkdir()
    rng = np.random.default_rng(1)
    for c in P.columns:
        close = P[c]
        o = close.shift(1).fillna(close.iloc[0])
        hi, lo = np.maximum(o, close) * (1 + rng.uniform(0, 0.01, len(close))), np.minimum(o, close) * (1 - rng.uniform(0, 0.01, len(close)))
        vol = Q[c] / close
        pd.DataFrame({"open": o, "high": hi, "low": lo, "close": close, "volume": vol, "qvol": Q[c], "trades": 1000}).to_parquet(tmp_path / "o" / f"{c}.parquet")
        pd.DataFrame({"close": close, "qvol": Q[c], "funding": F[c]}).to_parquet(tmp_path / "f" / f"{c}.parquet")
    monkeypatch.setattr(Z, "OHLCV", tmp_path / "o")
    monkeypatch.setattr(Z, "FUNDING", tmp_path / "f")
    monkeypatch.setattr(Z, "PLACEBO_N", 3)
    orig = Z.load_panel
    monkeypatch.setattr(Z, "load_panel", lambda: orig(tmp_path / "o", tmp_path / "f"))
    out = Z.run(limit=6)
    assert out["formulas"] == 6 and out["trials_counted"] == Z.FIRM_TRIALS + 6
    assert len(out["rows"]) + len(out["errors"]) == 6
    assert out["passed"] == []                               # noise passes nothing
    for r in out["rows"]:
        assert {"sharpe", "dsr", "late", "double", "control", "passes"} <= set(r)

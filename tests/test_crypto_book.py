import numpy as np
import pandas as pd

from apex.live.crypto_book import PaperBook, target_weights


def test_paper_book_marks_funding_and_fees(tmp_path):
    b = PaperBook(str(tmp_path), equity=10_000.0, cost_bp=10.0, band=0.0)
    b.mark({"BTC": 100.0})
    b.charge_funding({"BTC": pd.Series([1e-4], index=[pd.Timestamp("2026-01-01 00:00")])})   # first run: nothing charged
    b.rebalance(pd.Series({"BTC": 0.5}), 1.0, {"BTC": 100.0})
    assert np.isclose(b.state.qty["BTC"], 50.0) and np.isclose(b.state.equity, 10_000 - 5.0)
    b.mark({"BTC": 110.0})                                         # +500 on 50 units
    assert np.isclose(b.state.equity, 10_495.0)
    b.charge_funding({"BTC": pd.Series([1e-4, 2e-4], index=pd.to_datetime(["2026-01-01 00:00", "2026-01-01 01:00"]))})
    assert np.isclose(b.state.equity, 10_495.0 - 50 * 110 * 2e-4)   # only the new settlement, long pays
    b.rebalance(pd.Series(dtype=float), 0.0, {"BTC": 110.0})
    assert b.state.qty == {}


def test_target_weights_respect_gross_cap():
    n = 24 * 200
    idx = pd.date_range("2025-01-01", periods=n, freq="h")
    rng = np.random.default_rng(1)
    cols = ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB"]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.006, (n, 6)), axis=0)), index=idx, columns=cols)
    V = pd.DataFrame(1e6, index=idx, columns=cols)
    F = pd.DataFrame(1e-5, index=idx, columns=cols)
    w, d = target_weights(P, V, F, target_vol=5.0, max_gross=0.5)
    assert w.abs().sum() <= 0.5 + 1e-9 and d["sleeve_days"] > 100


def test_sanitize_mids_drops_bad_prices():
    from apex.live.crypto_book import sanitize_mids
    ok, bad = sanitize_mids({"BTC": 100.0, "ETH": 0.0, "SOL": 150.0, "XRP": float("nan")},
                            pd.Series({"BTC": 99.0, "ETH": 10.0, "SOL": 100.0, "XRP": 1.0}))
    assert ok == {"BTC": 100.0} and set(bad) == {"ETH", "SOL", "XRP"}


def test_save_refuses_corrupt_equity_and_keeps_backup(tmp_path):
    import pytest
    b = PaperBook(str(tmp_path), equity=1000.0)
    b.save()
    b.save()                                                      # second save creates today's backup
    assert len(list((tmp_path / "backups").glob("paper_*.json"))) == 1
    b.state.equity = float("nan")
    with pytest.raises(RuntimeError):
        b.save()
    assert PaperBook(str(tmp_path)).state.equity == 1000.0        # disk state untouched


def test_stale_data_blocks_trading(tmp_path):
    from apex.live.crypto_book import CryptoBookRunner
    n = 24 * 200
    idx = pd.date_range("2025-01-01", periods=n, freq="h")
    rng = np.random.default_rng(2)
    cols = ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB"]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.006, (n, 6)), axis=0)), index=idx, columns=cols)

    class Feed:
        coins, dir = cols, tmp_path
        def panel(self, now=None):
            return P, pd.DataFrame(1e6, index=idx, columns=cols), pd.DataFrame(1e-5, index=idx, columns=cols)
        def mids(self):
            return P.iloc[-1].to_dict()

    r = CryptoBookRunner(Feed(), PaperBook(str(tmp_path / "s"), 10_000.0))
    rec = r.cycle(now=idx[-1] + pd.Timedelta(hours=10))           # data 9 h old
    assert rec["trades"] == {} and any("no trades" in w for w in rec["warnings"])
    rec = r.cycle(now=idx[-1] + pd.Timedelta(hours=1, minutes=2))  # fresh
    assert rec["trades"]

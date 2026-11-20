"""The forward desk's sources: the wallet book, the price model's store, the micro readings, the learner and the shared scoring. No network, no model, no real state."""
import gzip

import numpy as np
import pandas as pd
import pytest

from apex import fwd_desk as fd
from apex import kronos_fwd as kf
from apex import tape_lab as tl
from apex import tape_learner as lr
from apex import tape_micro as tm
from apex import wallet_book as wb

H0 = pd.Timestamp("2026-11-11 06:00")


# ------------------------------------------------------------------------------------------------ wallet book
def _lb(addr, av, month_pnl, life_pnl, vlm):
    return {"ethAddress": addr, "accountValue": str(av), "windowPerformances": [["month", {"pnl": str(month_pnl), "vlm": str(vlm)}], ["allTime", {"pnl": str(life_pnl), "vlm": "0"}]]}


def test_the_cohort_leaves_out_small_accounts_market_makers_and_lifetime_losers(monkeypatch):
    monkeypatch.setattr(wb, "COHORT", 2)
    rows = [_lb("0xA", 500_000, 90_000, 10, 1e6), _lb("0xB", 500_000, 80_000, -5, 1e6),        # B made money this month and has lost over its life
            _lb("0xC", 50_000, 99_000, 10, 1e6), _lb("0xD", 9e6, 99_000, 10, 9e9),             # too small; a market maker
            _lb("0xE", 300_000, 10_000, 10, 1e6), _lb("0xF", 800_000, -1, 10, 1e6), _lb("0xG", 200_000, 5, 10, 0)]
    c = wb.pick_cohort(rows)
    assert c[c["cohort"] == "ranked"]["wallet"].tolist() == ["0xa", "0xe"]
    assert c[c["cohort"] == "big"]["wallet"].tolist() == ["0xf", "0xb"]                        # the largest of the rest, whatever they earned


def _wstate(av, positions):
    return {"marginSummary": {"accountValue": str(av)}, "assetPositions": [{"position": {"coin": c, "szi": str(s), "positionValue": str(abs(s) * px), "entryPx": str(px), "liquidationPx": None}}
                                                                              for c, s, px in positions]}


def test_a_snapshot_is_stored_once_under_its_hour_and_the_cohort_is_kept_a_week(tmp_path, monkeypatch):
    monkeypatch.setattr(wb, "COHORT", 6)
    monkeypatch.setattr(wb, "MIN_HOLDERS", 2)
    calls = []
    lb = lambda: calls.append(1) or [_lb(f"0x{i}", 200_000, 1000 - i, 10, 1e6) for i in range(8)]
    read = lambda w: _wstate(100_000, [("BTC", 1.0, 50_000.0), ("ETH", -10.0, 2_000.0)]) if w in ("0x0", "0x1") else _wstate(100_000, [])
    now = H0 + pd.Timedelta(minutes=7)
    r = wb.snap(tmp_path, now, read, lb)
    assert r["status"] == "ok" and r["wallets"] == 8 and r["positions"] == 4
    assert wb.snap(tmp_path, now + pd.Timedelta(minutes=20), read, lb)["status"] == "already taken"
    wb.snap(tmp_path, now + pd.Timedelta(days=6), read, lb)
    assert len(calls) == 1 and len(wb.cohort_files(tmp_path)) == 1
    wb.snap(tmp_path, now + pd.Timedelta(days=7, hours=1), read, lb)
    assert len(calls) == 2 and len(wb.cohort_files(tmp_path)) == 2
    s = wb.signals(pd.DatetimeIndex([H0 - pd.Timedelta(hours=1), H0]), tmp_path)
    assert np.isnan(s["ranked_pos"].loc[H0 - pd.Timedelta(hours=1), "BTC"])                    # known at the close of 06:00, not of 05:00
    assert s["ranked_pos"].loc[H0, "BTC"] == pytest.approx(2 * 0.5 / 6) and s["ranked_pos"].loc[H0, "ETH"] == pytest.approx(-2 * 0.2 / 6)
    assert s["edge_pos"].loc[H0, "BTC"] == pytest.approx(2 * 0.5 / 6)                          # the big wallets hold none, which counts as 0
    assert "Wallet book: 3 hourly snapshots" in wb.status_line(tmp_path)


def test_a_snapshot_that_reached_few_wallets_is_not_stored_and_a_position_is_clipped(tmp_path, monkeypatch):
    monkeypatch.setattr(wb, "COHORT", 2)
    lb = lambda: [_lb(f"0x{i}", 200_000, 1000 - i, 10, 1e6) for i in range(4)]
    assert "nothing stored" in wb.snap(tmp_path, H0, lambda w: None, lb)["status"] and not wb.snap_hours(tmp_path)
    rows = wb.rows_of("0xw", "ranked", _wstate(1_000, [("BTC", 1.0, 50_000.0)]))
    d = pd.DataFrame(rows + wb.rows_of("0xv", "ranked", _wstate(1_000, [])))
    monkeypatch.setattr(wb, "MIN_HOLDERS", 1)
    assert wb.hour_signals(d).loc["BTC", "ranked_pos"] == pytest.approx(3.0 / 2)                # 50x its account, counted as 3x, over two wallets


# ------------------------------------------------------------------------------------------------ price model
class _Fake:
    def predict_batch(self, frames, xs, ys, pred_len, **kw):
        return [pd.DataFrame({"close": f["close"].iloc[-1] * (1 + 0.001 * (i + 1) * np.arange(1, pred_len + 1))}) for i, f in enumerate(frames)]


def _candles(now, n=kf.LOOKBACK, stale=0):
    idx = pd.date_range(end=now.floor("h") - pd.Timedelta(hours=1 + stale), periods=n, freq="h")
    return pd.DataFrame({k: 100.0 for k in "ohlcv"}, index=idx)


def test_a_forecast_is_filed_under_the_hour_it_was_written_and_carried_three_hours(tmp_path):
    now = pd.Timestamp("2026-11-11 08:05")
    fetch = lambda c, t: _candles(t, stale=1) if c == "OLD" else (_candles(t, n=50) if c == "NEW" else _candles(t))
    r = kf.run(["AAA", "BBB", "OLD", "NEW"], tmp_path, now, fetch, _Fake, clock=lambda: now + pd.Timedelta(minutes=5))
    assert r["status"] == "ok" and r["coins"] == 2                                             # a stale coin and a new listing are skipped
    assert kf.run(["AAA"], tmp_path, now, fetch, _Fake, clock=lambda: now)["status"] == "already forecast"
    idx = pd.date_range("2026-11-11 07:00", periods=7, freq="h")
    s = kf.signals(idx, tmp_path)
    assert s["k4"]["AAA"].notna().tolist() == [False, True, True, True, True, False, False]
    assert s["k4"].loc[idx[1], "AAA"] == pytest.approx(1.005 / 1.001 - 1) and s["k24"].loc[idx[1], "AAA"] == pytest.approx(1.024 / 1.001 - 1)
    late = kf.run(["AAA"], tmp_path, now + pd.Timedelta(hours=4, minutes=50), fetch, _Fake, clock=lambda: now + pd.Timedelta(hours=5, minutes=2))
    assert "nothing stored" in late["status"]


def test_the_cached_decode_draws_the_same_paths_as_the_published_loop():
    if not (kf.SRC / "model").exists():
        pytest.skip("the Kronos repository is not cloned")
    import sys
    import torch
    sys.path.insert(0, str(kf.SRC.resolve()))
    from model import Kronos, KronosPredictor, KronosTokenizer
    torch.manual_seed(0)
    tok = KronosTokenizer(d_in=6, d_model=32, n_heads=4, ff_dim=64, n_enc_layers=1, n_dec_layers=1, ffn_dropout_p=0, attn_dropout_p=0, resid_dropout_p=0,
                          s1_bits=4, s2_bits=4, beta=0.05, gamma0=1.0, gamma=1.1, zeta=0.05, group_size=4)
    mod = Kronos(s1_bits=4, s2_bits=4, n_layers=2, d_model=32, n_heads=4, ff_dim=64, ffn_dropout_p=0.2, attn_dropout_p=0.1, resid_dropout_p=0.2, token_dropout_p=0.1, learn_te=True)
    p = KronosPredictor(mod.eval(), tok.eval(), device="cpu", max_context=64)
    rng = np.random.default_rng(1)
    x, xs, ys = rng.normal(size=(3, 40, 6)), rng.integers(0, 7, size=(3, 40, 5)), rng.integers(0, 7, size=(3, 8, 5))
    torch.manual_seed(5)
    want = p.generate(x, xs, ys, 8, 1.0, 0, 0.9, 5, False)
    torch.manual_seed(5)
    got = kf._cached_generate(p, x, xs, ys, 8, 1.0, 0, 0.9, 5)
    np.testing.assert_allclose(got, want, rtol=1e-4, atol=1e-5)
    assert kf._cacheable(p, 40, 8) and not kf._cacheable(p, 60, 8) and not kf._cacheable(KronosPredictor(mod.train(), tok, device="cpu", max_context=64), 40, 8)


def test_the_price_model_is_off_until_switched_on(tmp_path, monkeypatch):
    monkeypatch.setattr(kf, "SRC", tmp_path)
    assert not kf.enabled(tmp_path / "s") and not kf.due(tmp_path / "s", pd.Timestamp("2026-11-11 08:05"))
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "enabled").write_text("x", encoding="utf-8")
    assert kf.due(tmp_path / "s", pd.Timestamp("2026-11-11 08:05")) and not kf.due(tmp_path / "s", pd.Timestamp("2026-11-11 09:05"))


# ------------------------------------------------------------------------------------------------ micro readings
def _tape_hour(tape, hour):
    ms = int(hour.timestamp() * 1000)
    bbo, trades, book = [], [], []
    for m in range(60):
        px = 100.0 + m * 0.1                                                                   # one steady hour up
        bbo.append([ms + m * 60_000, "AAA", px - 0.05, 4.0, px + 0.05, 1.0])
        trades.append([ms + m * 60_000 + 500, "AAA", "B", px, 1.0, m, "0xb", "0xs"])
    trades.append([ms + 59 * 60_000 + 900, "AAA", "A", 105.9, 50.0, 999, "0xb", "0xs"])        # one large sell in the last minute
    book += [[ms, "AAA", "B", 0, 99.95, 4.0, 1], [ms, "AAA", "A", 0, 100.05, 1.0, 1]]
    for kind, rows, cols in (("bbo", bbo, ["time", "coin", "bid", "bid_sz", "ask", "ask_sz"]), ("trades", trades, ["time", "coin", "side", "px", "sz", "tid", "buyer", "seller"]),
                             ("book", book, ["time", "coin", "side", "level", "px", "sz", "n"])):
        p = tape / kind / f"{hour:%Y-%m-%d}" / f"{hour:%H}.csv.gz"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(gzip.compress(pd.DataFrame(rows, columns=cols).to_csv(index=False).encode("utf-8")))


def test_micro_readings_of_one_hour(tmp_path):
    _tape_hour(tmp_path, H0)
    f = tm.hour_features(H0, tmp_path).loc["AAA"]
    assert f["ofi"] == pytest.approx(1.0)                      # the bid stepped up and the offer was lifted all hour
    assert f["micro_dev"] > 0 and f["rv_skew"] == pytest.approx(1.0) and f["rv"] > 0
    assert f["ret_last15"] == pytest.approx(105.9 / 104.4 - 1)
    assert f["flow_last15"] < 0 and f["big_share"] < 0         # the large sell dominates the last minutes
    assert f["depth"] == pytest.approx(np.log(99.95 * 4 + 100.05))
    assert not len(tm.hour_features(H0 + pd.Timedelta(hours=3), tmp_path))


# ------------------------------------------------------------------------------------------------ learner and scoring
def _panel(n_hours=24 * 6, n_coins=30, seed=0):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-11-05", periods=n_hours, freq="h")
    cols = [f"C{i}" for i in range(n_coins)]
    sig = pd.DataFrame(rng.normal(size=(n_hours, n_coins)), index=idx, columns=cols)
    r_next = 0.004 * sig + rng.normal(0, 0.004, sig.shape)                                     # this hour's signal moves the next hour
    close = (1 + r_next.shift(1).fillna(0.0)).cumprod()
    p = {k: pd.DataFrame(rng.normal(size=sig.shape), index=idx, columns=cols) for k in tl.FEATURES}
    p.update({"flow": sig, "mid_close": close, "ntl": pd.DataFrame(1e6, index=idx, columns=cols), "spread_bp": pd.DataFrame(1.0, index=idx, columns=cols)})
    return p


def test_ranks_run_from_minus_half_to_half_and_keep_gaps():
    f = pd.DataFrame([[3.0, 1.0, np.nan, 2.0], [5.0, np.nan, np.nan, np.nan]])
    r = lr.cs_rank(f)
    assert r.iloc[0].tolist()[:2] == [0.5, -0.5] and np.isnan(r.iloc[0, 2]) and r.iloc[0, 3] == 0.0 and np.isnan(r.iloc[1, 0])


def test_the_learner_fits_only_on_finished_hours_and_writes_each_hour_once(tmp_path, monkeypatch):
    monkeypatch.setattr(lr, "HORIZONS", (1,))
    monkeypatch.setattr(lr, "MIN_ROWS", 500)
    p = _panel()
    now = p["mid_close"].index[-1] + pd.Timedelta(hours=1)
    out = lr.run(p, {}, tmp_path, now)
    assert out["fitted"] == 3 and out["predicted"] == 24 * 3   # day three has 47 finished hours behind it, under the 48 needed
    assert lr.run(p, {}, tmp_path, now) == {"fitted": 0, "predicted": 0}
    s = lr.signals(p["mid_close"].index, tmp_path)
    assert set(s) == {"ridge_1", "gbm_1"}
    day3, day4 = pd.Timestamp("2026-11-07"), pd.Timestamp("2026-11-08")
    assert s["ridge_1"].loc[:day4 - pd.Timedelta(hours=1)].isna().all().all() and s["ridge_1"].loc[day4].notna().all()
    ic = tl.rank_ic(s["ridge_1"], p["mid_close"].shift(-1) / p["mid_close"] - 1).dropna()
    assert ic.mean() > 0.3                                     # it found the planted signal out of sample
    assert next(iter(lr.weights(tmp_path))) == "flow"

    cols = list(p["mid_close"].columns)
    D, y = lr.design(lr.inputs(p, {}), p["mid_close"], p["ntl"] > 0, cols), lr.target(p["mid_close"], p["ntl"] > 0, cols, 1)
    assert lr.fit_day(day3, D, y, 1) is None
    assert lr.fit_day(day4, D, y, 1)["hours"] == 71            # 72 hours before the day, less the last, whose next close was not in by then


def test_a_fitted_model_is_not_refitted_when_history_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(lr, "HORIZONS", (1,))
    monkeypatch.setattr(lr, "MIN_ROWS", 500)
    p = _panel(n_hours=24 * 4)
    lr.run(p, {}, tmp_path, pd.Timestamp("2026-11-08 12:00"))
    before = lr.weights(tmp_path)
    p2 = _panel(n_hours=24 * 4, seed=5)
    lr.run(p2, {}, tmp_path, p2["mid_close"].index[-1] + pd.Timedelta(hours=1))
    assert lr.weights(tmp_path) == before


def test_the_desk_scores_each_source_on_its_own_holds_and_has_no_verdict_early(tmp_path, monkeypatch):
    p = _panel()
    idx, cols = p["mid_close"].index, p["mid_close"].columns
    items = [("wallet", "ranked_pos", p["flow"], ("crypto",), tl.HORIZONS, True), ("model", "k24", p["flow"], tl.UNIVERSES, (24,), False)]
    s = fd.score(tmp_path, p, items)
    assert [(c["source"], c["universe"], c["hold_h"]) for c in s["cells"]] == [("wallet", "crypto", 1), ("wallet", "crypto", 4), ("wallet", "crypto", 24), ("model", "crypto", 24), ("model", "xyz", 24)]
    first = s["cells"][0]
    assert first["side"] == 1 and first["ic"] > 0.3 and "ic" not in s["cells"][1] and "ic" not in s["cells"][3]
    assert s["candidates"] == [] and s["look_days"] == 0
    assert "Running figures below decide nothing" in fd.table(s) and not fd.score_due(tmp_path)
    assert fd.score_due(tmp_path, pd.Timestamp.now(tz="UTC") + pd.Timedelta(hours=21))
    monkeypatch.setattr(fd.wallet_book, "status_line", lambda: "")
    monkeypatch.setattr(fd.kronos_fwd, "status_line", lambda: "")
    monkeypatch.setattr(fd.tape_timing, "status_line", lambda: "")
    monkeypatch.setattr(fd.desk_books, "status_line", lambda: "")
    monkeypatch.setattr(fd.declared_flow, "status_line", lambda: "")
    monkeypatch.setattr(fd.gate_recorder, "status_line", lambda: "")
    monkeypatch.setattr(fd.twap_lifecycle, "status_line", lambda: "")
    monkeypatch.setattr(fd.vault_book, "status_line", lambda: "")
    assert "No verdict yet" in fd.status_lines(tmp_path)[-1]


def test_one_source_failing_does_not_stop_the_other(monkeypatch):
    monkeypatch.setattr(fd.wallet_book, "snap", lambda: (_ for _ in ()).throw(ConnectionError("venue down")))
    monkeypatch.setattr(fd, "kronos_start", lambda: {"status": "off"})
    monkeypatch.setattr(fd.declared_flow, "record", lambda: {"status": "ok", "new": 2})
    monkeypatch.setattr(fd.gate_recorder, "record", lambda: {"upbit_flags": 5})
    monkeypatch.setattr(fd.twap_lifecycle, "record", lambda: {"status": "ok"})
    monkeypatch.setattr(fd.vault_book, "record", lambda: {"status": "ok"})
    assert fd.record() == {"wallets": "failed: ConnectionError: venue down", "twaps": "ok", "twap_lifecycle": "ok", "gates": {"upbit_flags": 5}, "vaults": "ok",
                           "model": "off"}


def test_the_price_model_starts_in_the_background_once_and_a_dead_run_is_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(fd.kronos_fwd, "SRC", tmp_path)                         # the model's source checkout exists on the PC, not on every machine
    st = tmp_path / "k"
    st.mkdir()
    (st / "enabled").write_text("on", encoding="utf-8")
    now = pd.Timestamp("2026-11-11 12:06")
    started = []
    spawn = lambda: started.append(1) or 4242
    assert fd.kronos_start(st, now, spawn) == {"status": "started", "pid": 4242}
    assert fd.kronos_start(st, now + pd.Timedelta(minutes=30), spawn)["status"] == "running" and len(started) == 1
    assert fd.kronos_start(st, now + pd.Timedelta(hours=1), spawn)["status"] == "not due"           # 13:00 is not a forecast hour
    assert fd.kronos_start(st, pd.Timestamp("2026-11-11 16:06"), spawn)["status"] == "started"      # the 12:00 lock is 4 hours old: dead
    assert fd.kronos_start(tmp_path / "off", now, spawn) == {"status": "off"}


def test_the_table_leaves_a_t_blank_on_too_few_days_or_a_degenerate_spread_and_the_verdict_is_untouched():
    cell = {"source": "learner", "signal": "gbm_1", "universe": "xyz", "hold_h": 1, "side": -1, "net_bp_day": -218.1, "look_days": 0, "book": False}
    few = {**cell, "days": 2, "t_net": -0.84, "ic": -0.023, "t_ic": -107.44, "ic_days": 2}                  # as shown on 2026-11-12
    row = fd.table({"cells": [few]}).splitlines()[-1]
    assert "-107.44" not in row and "-0.84" not in row and "-0.023" in row and "-218.1" in row
    ic = pd.Series([0.02, 0.0200000000001, 0.02, 0.0200000000001, 0.02])                                   # five days, all but equal
    flat = {**cell, "days": 5, "t_net": 1.5, "ic": float(ic.mean()), "t_ic": tl._t(ic), "ic_days": 5}
    assert abs(flat["t_ic"]) > 1e6 and f"{flat['t_ic']:+6.2f}" not in fd.table({"cells": [flat]}) and "+1.50" in fd.table({"cells": [flat]})
    real = {**cell, "days": 6, "t_net": -2.25, "ic": 0.016, "t_ic": 1.22, "ic_days": 6}
    assert "-2.25" in fd.table({"cells": [real]}) and "+1.22" in fd.table({"cells": [real]})
    assert fd.shown_t(0.0, 9, 0.01).strip() == "" and fd.shown_t(0.0, 9, 0.0) == " +0.00" and fd.shown_t(float("nan"), 9).strip() == ""
    assert few["t_ic"] == -107.44 and few["t_net"] == -0.84                                                 # display only: the stored figures are as scored


def test_the_model_weights_load_from_the_cache_and_from_the_hub_only_when_it_lacks_them():
    class Fake:
        calls = []
        cached = True

        @classmethod
        def from_pretrained(cls, repo, **kw):
            cls.calls.append((repo, kw))
            if kw.get("local_files_only") and not cls.cached:
                raise FileNotFoundError(repo)                    # what huggingface_hub's LocalEntryNotFoundError is
            return cls()

    assert isinstance(kf.from_pretrained(Fake, kf.MODEL), Fake) and Fake.calls == [(kf.MODEL, {"local_files_only": True})]
    Fake.calls.clear()
    Fake.cached = False
    assert isinstance(kf.from_pretrained(Fake, kf.TOKENIZER), Fake) and Fake.calls == [(kf.TOKENIZER, {"local_files_only": True}), (kf.TOKENIZER, {})]
    LocalEntryNotFoundError = pytest.importorskip("huggingface_hub.errors").LocalEntryNotFoundError
    assert issubclass(LocalEntryNotFoundError, (OSError, ValueError))


def test_the_background_run_clears_its_mark_even_when_it_fails(tmp_path, monkeypatch):
    (tmp_path / fd.KRONOS_LOCK).write_text("{}", encoding="utf-8")
    monkeypatch.setattr(fd.kronos_fwd, "tick", lambda: (_ for _ in ()).throw(RuntimeError("out of memory")))
    with pytest.raises(RuntimeError):
        fd.kronos_child(tmp_path)
    assert not (tmp_path / fd.KRONOS_LOCK).exists()


"""Track F #7-#10 (Wave 23-C): S20 statarb_band controls, S10 spot identity, the lead_lag maker study, and the Bybit/OKX archive fetcher.

Synthetic data only; no network, no PC data. The fetcher is loaded from scripts/ by path and driven through an injected transport.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import urllib.parse
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import hl_pool as hp
from apex import hl_quant as q
from apex import lead_lag as ll
from apex import lead_lag_maker_study as lms
from apex import statarb_band as sb
from apex.broad import eligible
from apex.fund import hl_shadow as hs
from apex.hl_multi import TOP
from apex.live import oms_switches as sw

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("fetch_bybit_okx_archives", ROOT / "scripts" / "fetch_bybit_okx_archives.py")
fm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fm)


# ======================================================================================================== S20: statarb_band
def sb_panel(n=320, coins=30, seed=4, revert=0.0):
    idx = pd.date_range("2022-01-01", periods=n)
    rng = np.random.default_rng(seed)
    cols = ["BTCUSDT", "ETHUSDT"] + [f"C{i}USDT" for i in range(coins - 2)]
    mkt = np.cumsum(rng.normal(0, 0.02, (n, 1)), axis=0)
    own = np.zeros((n, coins))
    e = rng.normal(0, 0.02, (n, coins))
    for t in range(1, n):
        own[t] = (1 - revert) * own[t - 1] + e[t] if revert else own[t - 1] + e[t]
    P = pd.DataFrame(100 * np.exp(mkt + own), index=idx, columns=cols)
    Q = pd.DataFrame(1e6, index=idx, columns=cols) * np.arange(coins, 0, -1)
    F = pd.DataFrame(rng.normal(0.0002, 0.0002, (n, coins)), index=idx, columns=cols)
    return P, Q, F


def s_of(P, Q):
    return q.s_scores(P, eligible(P, Q, TOP)[0])


def test_s20_trades_in_counts_only_the_window():
    idx = pd.date_range("2024-01-01", periods=10)
    w = pd.DataFrame({"A": [0, 1, 1, 0, 0, 2, 2, 2, 0, 0], "B": 0.0}, index=idx, dtype=float)
    assert sb.trades_in(w, "2024-01-01", "2024-01-10") == 4        # changes on day 2, 4, 6 and 9
    assert sb.trades_in(w, "2024-01-01", "2024-01-03") == 1
    assert sb.trades_in(w, "2024-01-05", "2024-01-08") == 1
    assert sb.trades_in(w, "2024-01-07", "2024-01-08") == 0


def test_s20_trades_in_counts_the_way_net_counts_them():
    P, Q, F = sb_panel(revert=0.3)
    s = s_of(P, Q)
    _, n_all, w = sb.book(s, P, Q, F)
    assert sb.trades_in(w, str(P.index[0].date()), str(P.index[-1].date())) == n_all


def test_s20_judge_reports_the_window_count_and_the_whole_sample_one():
    P, Q, F = sb_panel(n=420, revert=0.3)
    s = s_of(P, Q)
    m = sb.judge(s, P, Q, F, "2022-03-01", "2022-05-31", 2)
    full = sb.judge(s, P, Q, F, "2022-01-01", "2023-02-24", 2)
    assert m["trades"] < m["trades_whole_sample"] == full["trades_whole_sample"]
    assert m["trades"] > 0 and full["trades"] <= full["trades_whole_sample"]


def test_s20_two_windows_no_longer_report_the_same_trade_count():
    P, Q, F = sb_panel(n=600, revert=0.3)
    s = s_of(P, Q)
    a = sb.judge(s, P, Q, F, "2022-03-01", "2022-06-30", 1)
    b = sb.judge(s, P, Q, F, "2022-09-01", "2023-05-31", 1)
    assert a["trades"] != b["trades"]                             # S20: both used to read the whole panel's count


def test_s20_judge_records_how_many_controls_ran():
    P, Q, F = sb_panel(n=420, revert=0.3)
    s = s_of(P, Q)
    assert sb.judge(s, P, Q, F, "2022-03-01", "2022-12-31", 3)["controls_run"] == 3
    assert sb.judge(s, P, Q, F, "2022-03-01", "2022-12-31", 0)["controls_run"] == 0
    assert sb.judge(s, P, Q, F, "2022-03-01", "2022-12-31", 2)["control_seed"] == sb.CONTROL_SEED


def test_s20_judge_controls_are_real_random_side_runs_not_zeros():
    P, Q, F = sb_panel(n=420, revert=0.3)
    s = s_of(P, Q)
    m = sb.judge(s, P, Q, F, "2022-03-01", "2022-12-31", 4)
    assert m["controls_run"] == 4 and m["control_sd"] > 0 and m["control_best"] != 0.0 and m["control_mean"] != 0.0


def test_s20_negative_controls_refused():
    P, Q, F = sb_panel(n=320)
    with pytest.raises(ValueError):
        sb.judge(s_of(P, Q), P, Q, F, "2022-03-01", "2022-06-30", -1)


def test_s20_holdout_judge_runs_the_same_number_of_controls_as_development(tmp_path, monkeypatch):
    P, Q, F = sb_panel(n=1200, coins=24)
    real = sb.judge
    seen = []

    def spy(s, P_, Q_, F_, a, b, controls=sb.CONTROL_RUNS):
        m = real(s, P_, Q_, F_, a, b, controls)
        seen.append((a, b, controls, m["controls_run"]))
        return {**m, "sharpe": 2.0, "late": 1.0, "double_cost": 1.0, "control_mean": -1.0, "glide_no_band_sharpe": 0.0, "recorded_87_sharpe": 0.0}
    monkeypatch.setattr(sb, "judge", spy)
    out = sb.run(open_holdout=True, loader=lambda: (P, Q, F), scores_fn=s_of, controls=3, opened=tmp_path / "opened.txt")
    assert seen == [(sb.DEV_START, sb.DEV_END, 3, 3), (sb.HOLD_START, sb.HOLD_END, 3, 3)]
    assert out["controls_run"] == {"development": 3, "holdout": 3}
    assert out["holdout"]["controls_run"] == 3 and out["holdout"]["passes"]


def test_s20_holdout_with_zero_controls_is_refused_before_it_is_burned(tmp_path, monkeypatch):
    P, Q, F = sb_panel(n=1200, coins=24)
    real = sb.judge

    def fake(s, P_, Q_, F_, a, b, controls=sb.CONTROL_RUNS):
        m = real(s, P_, Q_, F_, a, b, 0)
        return {**m, "sharpe": 2.0, "late": 1.0, "double_cost": 1.0, "control_mean": -1.0, "glide_no_band_sharpe": 0.0, "recorded_87_sharpe": 0.0}
    monkeypatch.setattr(sb, "judge", fake)
    opened = tmp_path / "opened.txt"
    with pytest.raises(ValueError, match="controls"):
        sb.run(open_holdout=True, loader=lambda: (P, Q, F), scores_fn=s_of, controls=0, opened=opened)
    assert not opened.exists()                                    # the once-only opening was not used up


def test_s20_report_without_holdout_has_no_holdout_controls():
    P, Q, F = sb_panel(n=320, coins=24)
    out = sb.run(open_holdout=False, loader=lambda: (P, Q, F), scores_fn=s_of, controls=2)
    assert out["controls_run"] == {"development": 2, "holdout": None}


# ======================================================================================================== S10: spot identity
def meta(tokens, universe):
    return {"tokens": tokens, "universe": universe}


def tok(index, name, canonical=True, full=None, token_id=None):
    t = {"index": index, "name": name, "isCanonical": canonical, "fullName": full or name}
    if token_id:
        t["tokenId"] = token_id
    return t


def base_meta():
    return meta([tok(0, "USDC"), tok(1, "HYPE", token_id="0xaa"), tok(2, "XMR1", False, "Wagyu.xyz XMR", "0xbb"), tok(3, "PURR", token_id="0xcc")],
                [{"name": "@1", "tokens": [1, 0]}, {"name": "@2", "tokens": [2, 0]}, {"name": "@3", "tokens": [3, 0]}])


def base_ctx(**vol):
    v = {"@1": "5000000", "@2": "500000", "@3": "500000", **vol}
    return [{"coin": k, "dayNtlVlm": x, "midPx": "10"} for k, x in v.items()]


PAIRS3 = {"HYPE": "HYPE", "XMR": "XMR1", "PURR": "PURR"}


def test_s10_snapshot_resolves_token_market_and_canonical_flag():
    snap = hs.spot_identity_snapshot(PAIRS3, base_meta(), base_ctx())
    assert snap["HYPE"] == {"token": "HYPE", "token_index": 1, "token_id": "0xaa", "full_name": "HYPE", "is_canonical": True, "market": "@1",
                            "usdc_markets": ["@1"], "same_name_tokens": 1}
    assert snap["XMR"]["is_canonical"] is False and snap["XMR"]["market"] == "@2"


def test_s10_snapshot_picks_the_most_traded_usdc_market():
    m = base_meta()
    m["universe"].append({"name": "@9", "tokens": [1, 0]})
    snap = hs.spot_identity_snapshot({"HYPE": "HYPE"}, m, base_ctx(**{"@9": "9000000"}))
    assert snap["HYPE"]["market"] == "@9" and snap["HYPE"]["usdc_markets"] == ["@1", "@9"]


def test_s10_snapshot_marks_absent_and_ambiguous_names():
    m = base_meta()
    m["tokens"].append(tok(7, "HYPE", token_id="0xdd"))
    snap = hs.spot_identity_snapshot({"HYPE": "HYPE", "ZZZ": "ZZZ"}, m, base_ctx())
    assert snap["HYPE"]["same_name_tokens"] == 2 and snap["HYPE"]["market"] is None
    assert snap["ZZZ"]["same_name_tokens"] == 0 and snap["ZZZ"]["token_index"] is None


def test_s10_snapshot_survives_bad_prices_and_missing_fields():
    ctx = [{"coin": "@1", "dayNtlVlm": "1", "midPx": None, "markPx": "nan"}, {"coin": "@2", "midPx": "x"}]
    snap = hs.spot_identity_snapshot(PAIRS3, base_meta(), ctx)
    assert snap["HYPE"]["market"] == "@1"


def test_s10_first_sight_pins_nothing_to_differ_from_and_flags_non_canonical_only_as_advisory():
    snap = hs.spot_identity_snapshot(PAIRS3, base_meta(), base_ctx())
    blocking, advisory = hs.check_spot_identity(snap, {})
    assert blocking == {} and "non-canonical" in advisory["XMR"][0] and "HYPE" not in advisory


def test_s10_market_switch_against_the_pin_blocks_the_pair():
    pinned = {"HYPE": {"token_index": 1, "token_id": "0xaa", "market": "@1", "full_name": "HYPE"}}
    m = base_meta()
    m["universe"].append({"name": "@9", "tokens": [1, 0]})
    snap = hs.spot_identity_snapshot({"HYPE": "HYPE"}, m, base_ctx(**{"@9": "9000000"}))
    blocking, _ = hs.check_spot_identity(snap, pinned)
    assert "priced market changed @1 -> @9" in blocking["HYPE"][0]


def test_s10_token_index_and_token_id_changes_block():
    snap = hs.spot_identity_snapshot({"HYPE": "HYPE"}, base_meta(), base_ctx())
    b1, _ = hs.check_spot_identity(snap, {"HYPE": {"token_index": 5, "market": "@1"}})
    b2, _ = hs.check_spot_identity(snap, {"HYPE": {"token_index": 1, "token_id": "0xff", "market": "@1"}})
    assert "token index changed" in b1["HYPE"][0] and "tokenId changed" in b2["HYPE"][0]


def test_s10_full_name_change_is_advisory_not_blocking():
    snap = hs.spot_identity_snapshot({"HYPE": "HYPE"}, base_meta(), base_ctx())
    blocking, advisory = hs.check_spot_identity(snap, {"HYPE": {"token_index": 1, "market": "@1", "full_name": "Hyperliquid"}})
    assert blocking == {} and "fullName changed" in advisory["HYPE"][0]


def test_s10_no_usdc_market_absent_and_ambiguous_block():
    m = base_meta()
    m["tokens"] += [tok(8, "LONELY"), tok(9, "TWIN"), tok(10, "TWIN")]
    snap = hs.spot_identity_snapshot({"A": "LONELY", "B": "TWIN", "C": "NOPE"}, m, base_ctx())
    blocking, _ = hs.check_spot_identity(snap, {})
    assert "no USDC market" in blocking["A"][0] and "share this name" in blocking["B"][0] and "absent" in blocking["C"][0]


def test_s10_identity_checks_do_not_mutate_their_inputs():
    snap = hs.spot_identity_snapshot(PAIRS3, base_meta(), base_ctx())
    pinned = {"HYPE": {"token_index": 1, "market": "@1"}}
    before = json.dumps([snap, pinned], sort_keys=True)
    hs.check_spot_identity(snap, pinned)
    assert json.dumps([snap, pinned], sort_keys=True) == before


def test_s10_verify_pins_first_sight_and_records_diagnostics(tmp_path):
    blocking, advisory = hs.verify_spot_pairs(PAIRS3, base_meta(), base_ctx(), tmp_path, 123)
    rec = json.loads((tmp_path / hs.SPOT_IDENTITY_FILE).read_text(encoding="utf-8"))
    assert blocking == {} and set(rec["pinned"]) == set(PAIRS3) and rec["pinned"]["HYPE"]["market"] == "@1"
    assert rec["last"]["as_of_ms"] == 123 and "XMR" in rec["last"]["advisory"] and rec["version"] == hs.SPOT_IDENTITY_VERSION


def test_s10_a_pin_is_never_moved_by_a_refresh_and_repin_is_explicit(tmp_path):
    hs.verify_spot_pairs({"HYPE": "HYPE"}, base_meta(), base_ctx(), tmp_path, 1)
    m = base_meta()
    m["universe"].append({"name": "@9", "tokens": [1, 0]})
    ctx = base_ctx(**{"@9": "9000000"})
    for _ in range(2):                                            # blocked on every run, the pin stays at @1
        blocking, _ = hs.verify_spot_pairs({"HYPE": "HYPE"}, m, ctx, tmp_path, 2)
        assert "HYPE" in blocking
    rec = json.loads((tmp_path / hs.SPOT_IDENTITY_FILE).read_text(encoding="utf-8"))
    assert rec["pinned"]["HYPE"]["market"] == "@1"
    assert hs.repin_spot_identity(tmp_path, ["HYPE"]) == ["HYPE"] and hs.repin_spot_identity(tmp_path, ["HYPE"]) == []
    blocking, _ = hs.verify_spot_pairs({"HYPE": "HYPE"}, m, ctx, tmp_path, 3)
    assert blocking == {} and json.loads((tmp_path / hs.SPOT_IDENTITY_FILE).read_text(encoding="utf-8"))["pinned"]["HYPE"]["market"] == "@9"


def test_s10_a_blocked_first_sight_is_not_pinned(tmp_path):
    blocking, _ = hs.verify_spot_pairs({"ZZZ": "ZZZ"}, base_meta(), base_ctx(), tmp_path, 1)
    assert "ZZZ" in blocking and json.loads((tmp_path / hs.SPOT_IDENTITY_FILE).read_text(encoding="utf-8"))["pinned"] == {}


def test_s10_a_corrupt_pin_file_does_not_crash_and_is_rebuilt(tmp_path):
    (tmp_path / hs.SPOT_IDENTITY_FILE).write_bytes(b"\x00\x00\x00")
    blocking, _ = hs.verify_spot_pairs(PAIRS3, base_meta(), base_ctx(), tmp_path, 1)
    assert blocking == {} and "HYPE" in json.loads((tmp_path / hs.SPOT_IDENTITY_FILE).read_text(encoding="utf-8"))["pinned"]


def _refresh(tmp_path, monkeypatch, enabled, spot_meta, sctx, calls):
    monkeypatch.setattr(sw, "CANONICAL_SPOT_ONLY", enabled)
    idx = pd.date_range("2026-11-18", periods=2, freq="D")

    def frame(sp, pp):
        df = pd.DataFrame({"spot": [sp, sp], "usd": [5e5, 5e5], "perp": [pp, pp], "h": [pp, pp], "l": [pp, pp]}, index=idx)
        df.attrs["funding"] = pd.Series([0.0001, 0.0001], index=idx)
        return df
    base = {"HYPE": frame(20.0, 20.0), "XMR": frame(0.5, 350.0), "PURR": frame(0.2, 0.2)}
    monkeypatch.setattr(hs, "load_pairs", lambda quiet=True: base)
    t = int(pd.Timestamp("2026-11-19").timestamp() * 1000)

    def fetch(body):
        calls.append(body["type"])
        if body["type"] == "spotMetaAndAssetCtxs":
            return [spot_meta, sctx]
        if body["type"] == "allMids":
            return {"HYPE": "20.0", "XMR": "350.0", "PURR": "0.20"}
        if body["type"] == "candleSnapshot":
            return [{"t": t, "c": "20.0", "v": "10000", "h": "21.0", "l": "19.0"}]
        if body["type"] == "fundingHistory":
            return [{"time": t, "fundingRate": "0.0001"}]
        raise AssertionError(body["type"])
    now = int(pd.Timestamp("2026-11-20 12:00").timestamp() * 1000)
    # W53: canonical spot is the default; the switch-off parity path is the explicit legacy opt-out only
    return hs.refresh_pairs(now, fetch, root=tmp_path / "pairs", require_canonical_spot=enabled)


def _ctx_mid(**mid):
    v = {"@1": "20.0", "@2": "350.0", "@3": "0.2", **mid}
    return [{"coin": k, "dayNtlVlm": "1000000" if k != "@1" else "5000000", "midPx": x} for k, x in v.items()]


def test_s10_refresh_switch_off_keeps_parity_and_reads_spot_meta_once(tmp_path, monkeypatch):
    calls = []
    out = _refresh(tmp_path, monkeypatch, False, base_meta(), _ctx_mid(), calls)
    assert set(out) == {"HYPE", "XMR", "PURR"}                    # non-canonical XMR1 still allowed with the switch off
    assert calls.count("spotMetaAndAssetCtxs") == 1
    rec = json.loads((tmp_path / "pairs" / hs.SPOT_IDENTITY_FILE).read_text(encoding="utf-8"))
    assert "non-canonical" in rec["last"]["advisory"]["XMR"][0]  # ...but it is now on record, with the reason


def test_s10_refresh_switch_on_still_filters_non_canonical_and_reads_once(tmp_path, monkeypatch):
    calls = []
    out = _refresh(tmp_path, monkeypatch, True, base_meta(), _ctx_mid(), calls)
    assert "XMR" not in out and "HYPE" in out
    assert calls.count("spotMetaAndAssetCtxs") == 1


@pytest.mark.parametrize("enabled", [False, True])
def test_s10_refresh_drops_a_pair_whose_priced_market_switched_between_runs(tmp_path, monkeypatch, enabled):
    _refresh(tmp_path, monkeypatch, enabled, base_meta(), _ctx_mid(), [])
    m = base_meta()
    m["universe"].append({"name": "@9", "tokens": [1, 0]})        # a deeper HYPE/USDC market appears: the 'most traded' pick flips
    ctx = _ctx_mid(**{"@9": "20.0"})
    ctx[-1]["dayNtlVlm"] = "99000000"
    out = _refresh(tmp_path, monkeypatch, enabled, m, ctx, [])
    assert "HYPE" not in out and "PURR" in out                    # S10: the series is never spliced across two markets


def test_s10_refresh_unresolvable_token_is_skipped_not_a_crash(tmp_path, monkeypatch):
    m = base_meta()
    m["universe"] = [u for u in m["universe"] if u["name"] != "@3"]       # PURR loses its USDC market: used to be KeyError in market[tok]
    out = _refresh(tmp_path, monkeypatch, False, m, _ctx_mid(), [])
    assert "PURR" not in out and "HYPE" in out


# ======================================================================================================== lead_lag maker study
def ll_data(n=2400, alts=5, seed=3):
    idx = pd.date_range("2024-01-01", periods=n, freq="h")
    rng = np.random.default_rng(seed)
    rb = rng.normal(0, 0.004, n)
    rb[rng.random(n) < 0.03] *= 7
    def bars(r, p0):
        close = p0 * np.exp(np.cumsum(r))
        opn = np.r_[p0, close[:-1]]
        return pd.DataFrame({"open": opn, "high": np.maximum(opn, close) * 1.001, "low": np.minimum(opn, close) * 0.999, "close": close, "volume": 1000.0}, index=idx)
    data = {"BTC": bars(rb, 30000.0)}
    for i in range(alts):
        ra = 0.4 * rb + 0.4 * np.r_[0, rb[:-1]] + rng.normal(0, 0.006, n)
        data[f"A{i}"] = bars(ra, 10.0 + i)
    return data


def ll_rates(data):
    idx = data["BTC"].index
    return {c: pd.Series(0.0001, index=pd.date_range(idx[0], idx[-1], freq="8h")) for c in data if c != "BTC"}


@pytest.fixture(scope="module")
def prep():
    d = ll_data()
    return lms.prepare(d, None, ll_rates(d)), d


def test_lms_is_research_only():
    assert lms.PAPER_SHADOW_ONLY is True and lms.LIVE_ORDER_CAPABLE is False


def test_lms_scenarios_are_the_hyperliquid_base_tier_fees():
    assert (lms.GROSS_BP, lms.TAKER_BP, lms.MAKER_BP, lms.VIP_MAKER_BP) == (0.0, 4.5, 1.5, 0.0)
    assert lms.SCENARIOS["gross"] == (0.0, False) and lms.SCENARIOS["maker"] == (1.5, True) and lms.SCENARIOS["taker"] == (4.5, True)
    assert lms.SCENARIOS["vip_maker"] == (0.0, True)


def test_lms_variant_is_cluster_243s_chosen_one_and_matches_its_report_when_present():
    assert (lms.K, lms.HOLD) == (3.0, 6)
    ref = Path("reports/lead_lag_243.json")
    if ref.exists():
        assert json.loads(ref.read_text(encoding="utf-8"))["chosen"]["k"] == lms.K


def test_lms_weights_are_cluster_243s_own_functions(prep):
    P, _ = prep
    W = lms.weights(P)
    pd.testing.assert_frame_equal(W, ll.book_weights(ll.trigger_hours(P.b, P.sd_prev, 3.0), P.w, 6))
    assert W.abs().to_numpy().sum() > 0


def test_lms_cost_is_linear_in_turnover(prep):
    P, _ = prep
    W = lms.weights(P)
    g = lms.daily(P, W, 0.0, False)
    m = lms.daily(P, W, 1.5, False)
    turn_day = lms.turnover_hours(P, W).groupby(lambda t: t.floor("D")).sum().reindex(g.index, fill_value=0.0)
    assert np.allclose((g - m).to_numpy(), (turn_day * 1.5e-4).to_numpy())


def test_lms_pnl_falls_as_the_fee_rises(prep):
    P, _ = prep
    W = lms.weights(P)
    tot = {bp: float(lms.daily(P, W, bp, True).sum()) for bp in (0.0, 1.5, 4.5)}
    assert tot[0.0] > tot[1.5] > tot[4.5]


def test_lms_vip_maker_equals_zero_fee_with_funding(prep):
    P, _ = prep
    W = lms.weights(P)
    pd.testing.assert_series_equal(lms.daily(P, W, lms.VIP_MAKER_BP, True), lms.daily(P, W, 0.0, True))


def test_lms_funding_is_charged_except_in_gross(prep):
    P, _ = prep
    W = lms.weights(P)
    assert not np.allclose(lms.daily(P, W, 0.0, True).to_numpy(), lms.daily(P, W, 0.0, False).to_numpy())
    P0 = lms.prepare(prep[1], None, {})
    assert np.allclose(lms.daily(P0, W, 0.0, True).to_numpy(), lms.daily(P0, W, 0.0, False).to_numpy())


def test_lms_late_is_the_same_weights_one_bar_on(prep):
    P, _ = prep
    W = lms.weights(P)
    L = lms.late(W)
    assert np.allclose(L.iloc[1:].to_numpy(), W.iloc[:-1].to_numpy()) and (L.iloc[0] == 0).all()


def test_lms_turnover_matches_a_hand_count(prep):
    P, _ = prep
    W = lms.weights(P)
    held = W.shift(1).fillna(0.0)
    by_hand = held.diff().abs().sum(axis=1)
    by_hand.iloc[0] = held.iloc[0].abs().sum()
    t = lms.turnover_hours(P, W)
    assert np.allclose(t.to_numpy(), by_hand[by_hand.index >= P.first.floor("D")].to_numpy()) and (t >= 0).all()


def test_lms_breakeven_fee_zeroes_net_pnl(prep):
    P, _ = prep
    W = lms.weights(P)
    be = lms.breakeven_side_bp(P, W)
    assert be is not None
    assert abs(float(lms.daily(P, W, be, True).sum())) < 1e-4       # rounded to 3 places of a bp


def test_lms_breakeven_is_none_when_nothing_trades(prep):
    P, _ = prep
    assert lms.breakeven_side_bp(P, P.w * 0.0) is None


def test_lms_stats_shape():
    s = lms.stats(pd.Series([0.001, -0.002, 0.003, 0.0005] * 30))
    assert set(s) == {"sharpe", "annual_pct", "max_dd_pct"} and s["max_dd_pct"] <= 0


def test_lms_control_draws_are_reproducible_and_match_the_trigger_count(prep):
    P, _ = prep
    a = lms.control_sharpes(P, 3.0, 6, 1.5, 4, 77)
    b = lms.control_sharpes(P, 3.0, 6, 1.5, 4, 77)
    c = lms.control_sharpes(P, 3.0, 6, 1.5, 4, 78)
    assert len(a) == 4 and a == b and a != c


def test_lms_control_is_empty_when_the_rule_never_triggers(prep):
    P, _ = prep
    assert lms.control_sharpes(P, 1e6, 6, 1.5, 3, 1) == []


def test_lms_evaluate_period_has_every_registered_number(prep):
    P, _ = prep
    r = lms.evaluate_period(P, 3, 1)
    assert set(r["scenarios"]) == set(lms.SCENARIOS) and {"maker_double_cost", "maker_late", "taker_late", "breakeven_side_bp", "control"} <= set(r)
    assert r["control"]["draws"] == 3 and r["turnover_x_capital_a_year"] > 0


def test_lms_causality_proof_holds_and_the_shuffle_is_not_vacuous(prep):
    _, d = prep
    proof = lms.causality_proof(d, d["BTC"].index[1200])
    assert proof["prefix_equal"] and proof["future_changed_something"] and len(proof["prefix_sha256"]) == 64


def test_lms_causality_proof_catches_a_leaky_signal(prep, monkeypatch):
    _, d = prep
    real = ll.features

    def leaky(close):
        b, sd, w = real(close)
        return b, sd, w.shift(-1000).fillna(0.0)                  # the weight decided at t uses bars 1000 hours on
    monkeypatch.setattr(ll, "features", leaky)
    assert not lms.causality_proof(d, d["BTC"].index[1200])["prefix_equal"]


def _passing():
    s = {"maker": {"sharpe": 1.0}}
    mk = lambda sh: {"scenarios": {"maker": {"sharpe": sh}}, "maker_double_cost": {"sharpe": 0.1}, "maker_late": {"sharpe": 0.1}, "control": {"p95": 0.2}}
    return {"test": mk(0.9), "y2026": mk(0.6)}


def test_lms_verdict_passes_only_when_every_check_holds():
    assert lms.verdict(_passing())["pass"] is True


@pytest.mark.parametrize("period,key,val", [("test", "maker_late", {"sharpe": -0.1}), ("y2026", "maker_double_cost", {"sharpe": 0.0}),
                                            ("test", "control", {"p95": 0.95}), ("y2026", "control", {"p95": None}), ("test", "control", None)])
def test_lms_verdict_fails_closed(period, key, val):
    r = _passing()
    r[period] = {**r[period], key: val}
    v = lms.verdict(r)
    assert v["pass"] is False and not all(v["checks"].values())


def test_lms_verdict_fails_on_the_sharpe_bars_and_missing_periods():
    r = _passing()
    r["test"]["scenarios"]["maker"]["sharpe"] = 0.74
    assert lms.verdict(r)["pass"] is False
    assert lms.verdict({"test": _passing()["test"]})["pass"] is False
    assert lms.verdict({})["pass"] is False


def test_lms_reproduction_check():
    res = {"test": {"scenarios": {"taker": {"sharpe": -0.007}}}, "y2026": {"scenarios": {"taker": {"sharpe": -0.843}}}}
    ref = {"held": {"test": {"sharpe": -0.007}, "y2026": {"sharpe": -0.843}}}
    assert lms.reproduction_check(res, ref)["ok"] is True
    ref["held"]["y2026"]["sharpe"] = -0.5
    assert lms.reproduction_check(res, ref)["ok"] is False
    assert lms.reproduction_check(res, None)["checked"] is False


def test_lms_load_period_warms_y2026_on_builds_tail_and_scores_from_january(tmp_path):
    lab = tmp_path / "lab"
    def put(per, a, b):
        (lab / per).mkdir(parents=True)
        idx = pd.date_range(a, b, freq="h")
        for c in ("BTC", "ETH"):
            pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}, index=idx).to_parquet(lab / per / f"{c}.parquet")
    put("build", "2025-06-01", "2025-12-31 23:00")
    put("y2026", "2026-01-01", "2026-02-01")
    d, start = lms.load_period(tmp_path, "y2026")
    assert start == pd.Timestamp("2026-01-01") and d["BTC"].index.min() == pd.Timestamp("2025-10-01") and d["BTC"].index.is_monotonic_increasing
    d2, s2 = lms.load_period(tmp_path, "build")
    assert s2 is None and d2["BTC"].index.min() == pd.Timestamp("2025-06-01")
    with pytest.raises(ValueError):
        lms.load_period(tmp_path, "nope")


def test_lms_load_funding_reads_both_archives(tmp_path):
    (tmp_path / "funding_early").mkdir()
    (tmp_path / "funding").mkdir()
    pd.DataFrame({"rate": [0.1, 0.2]}, index=pd.to_datetime(["2020-01-01 00:00:00", "2020-01-01 08:00:00"])).to_parquet(tmp_path / "funding_early" / "ETH.parquet")
    pd.DataFrame({"rate": [0.3]}, index=pd.to_datetime(["2024-01-01 00:00:00"])).to_parquet(tmp_path / "funding" / "binance_ETHUSDT_2024.parquet")
    assert list(lms.load_funding(tmp_path, "ETH")) == [0.1, 0.2, 0.3] and lms.load_funding(tmp_path, "NOPE").empty


def test_lms_run_end_to_end_writes_json_and_markdown(tmp_path):
    data = {"build": ll_data(seed=1), "test": ll_data(seed=2), "y2026": ll_data(seed=3)}
    out = lms.run(tmp_path, controls=3, ref_report=None, loader=lambda per: (data[per], pd.Timestamp("2024-02-01") if per == "y2026" else None),
                  funding_fn=lambda c: pd.Series(dtype=float))
    assert out["paper_shadow_only"] is True and out["live_order_capable"] is False and out["causality"]["prefix_equal"]
    assert set(out["data"]) == {"build", "test", "y2026"} and "control" not in out["build"] and out["test"]["control"]["draws"] == 3
    assert out["verdict"]["pass"] in (True, False) and out["reproduces_243"]["checked"] is False
    p = lms.write_report(out, tmp_path / "rep")
    assert json.loads(p.read_text(encoding="utf-8"))["study"] == lms.NAME and "Verdict" in (tmp_path / "rep" / f"{lms.NAME}.md").read_text(encoding="utf-8")


def test_lms_fingerprint_is_deterministic(prep):
    _, d = prep
    assert lms.fingerprint(d) == lms.fingerprint(d) and lms.fingerprint(d)["btc_bars"] == len(d["BTC"])


# ======================================================================================================== fetcher
T0 = 1_735_689_600_000          # 2025-01-01 00:00 UTC
H = 3_600_000


class FakeVenue:
    """Both venues' four endpoints over fixed series, newest first, honouring each venue's cursor semantics."""

    def __init__(self, n=40, sym="BTCUSDT", bad_code=False):
        self.fund = [T0 + i * 8 * H for i in range(n)]
        self.bars = [T0 + i * H for i in range(n * 8)]
        self.sym, self.urls, self.bad_code = sym, [], bad_code

    def __call__(self, url, timeout):
        self.urls.append(url)
        u = urllib.parse.urlsplit(url)
        qs = dict(urllib.parse.parse_qsl(u.query))
        lim = int(qs["limit"])
        if u.path == "/v5/market/funding/history":
            rows = sorted((t for t in self.fund if int(qs["startTime"]) <= t <= int(qs["endTime"])), reverse=True)[:lim]
            body = {"retCode": 10001 if self.bad_code else 0, "retMsg": "OK", "result": {"category": "linear", "list": [
                {"symbol": qs["symbol"], "fundingRate": "0.0001", "fundingRateTimestamp": str(t)} for t in rows]}}
        elif u.path == "/v5/market/kline":
            rows = sorted((t for t in self.bars if int(qs["start"]) <= t <= int(qs["end"])), reverse=True)[:lim]
            body = {"retCode": 0, "retMsg": "OK", "result": {"category": "linear", "list": [[str(t), "1", "2", "0.5", "1.5", "10", "15"] for t in rows]}}
        elif u.path == "/api/v5/public/funding-rate-history":
            rows = sorted((t for t in self.fund if t < int(qs["after"])), reverse=True)[:lim]
            body = {"code": "0", "msg": "", "data": [{"instId": qs["instId"], "instType": "SWAP", "fundingRate": "0.0001", "realizedRate": "0.00009",
                                                       "fundingTime": str(t), "method": "next_period"} for t in rows]}
        elif u.path == "/api/v5/market/history-candles":
            rows = sorted((t for t in self.bars if t < int(qs["after"])), reverse=True)[:lim]
            body = {"code": "0", "msg": "", "data": [[str(t), "1", "2", "0.5", "1.5", "10", "7", "15", "1"] for t in rows]}
        else:
            return 404, b""
        return 200, json.dumps(body).encode()


NOSLEEP = lambda s: None


@pytest.fixture
def small_pages(monkeypatch):
    monkeypatch.setattr(fm, "BYBIT_FUNDING_LIMIT", 7)
    monkeypatch.setattr(fm, "BYBIT_KLINE_LIMIT", 11)
    monkeypatch.setattr(fm, "OKX_FUNDING_LIMIT", 5)
    monkeypatch.setattr(fm, "OKX_KLINE_LIMIT", 13)


def test_fetch_okx_inst_mapping():
    assert fm.okx_inst("btcusdt") == "BTC-USDT-SWAP" and fm.okx_inst("1000PEPEUSDT") == "1000PEPE-USDT-SWAP"
    for bad in ("BTCUSD", "USDT", "BTC"):
        with pytest.raises(ValueError):
            fm.okx_inst(bad)


@pytest.mark.parametrize("url", ["https://api.bybit.com/v5/market/kline?category=linear", "https://www.okx.com/api/v5/market/history-candles?instId=X",
                                 "https://api.bybit.com/v5/market/funding/history", "https://www.okx.com/api/v5/public/funding-rate-history?limit=1"])
def test_fetch_guard_allows_the_four_public_market_data_paths(url):
    assert fm.guard(url)[0] in ("bybit", "okx")


@pytest.mark.parametrize("url", ["http://api.bybit.com/v5/market/kline", "https://api.bybit.com:8443/v5/market/kline", "https://evil.example/v5/market/kline",
                                 "https://api.bybit.com/v5/account/wallet-balance", "https://api.bybit.com/v5/order/create", "https://www.okx.com/api/v5/account/balance",
                                 "https://www.okx.com/api/v5/trade/order", "https://user:pw@api.bybit.com/v5/market/kline", "https://api.bybit.com.evil.io/v5/market/kline",
                                 "https://www.okx.com/api/v5/market/history-candles#frag", "https://api.okx.com/api/v5/market/history-candles"])
def test_fetch_guard_refuses_everything_else(url):
    with pytest.raises(fm.FetchError):
        fm.guard(url)


def test_fetch_get_json_never_calls_the_transport_for_a_refused_url():
    called = []
    with pytest.raises(fm.FetchError):
        fm.get_json("https://api.bybit.com/v5/order/create", lambda u, t: called.append(u) or (200, b"{}"), NOSLEEP)
    assert called == []


def test_fetch_get_json_retries_429_and_5xx_with_backoff_then_succeeds():
    seq = [(429, b""), (503, b""), (200, b'{"ok": 1}')]
    waits = []
    out = fm.get_json("https://api.bybit.com/v5/market/kline", lambda u, t: seq.pop(0), waits.append)
    assert out == {"ok": 1} and waits == [fm.BACKOFF_S, 2 * fm.BACKOFF_S]


def test_fetch_get_json_gives_up_after_the_retries():
    n = []
    with pytest.raises(fm.FetchError, match="gave up"):
        fm.get_json("https://api.bybit.com/v5/market/kline", lambda u, t: n.append(1) or (500, b""), NOSLEEP)
    assert len(n) == fm.RETRIES


def test_fetch_get_json_retries_network_errors():
    seq = [OSError("reset"), (200, b"{}")]

    def t(u, to):
        x = seq.pop(0)
        if isinstance(x, Exception):
            raise x
        return x
    assert fm.get_json("https://api.bybit.com/v5/market/kline", t, NOSLEEP) == {}


def test_fetch_get_json_does_not_retry_a_client_error():
    n = []
    with pytest.raises(fm.FetchError, match="HTTP 403"):
        fm.get_json("https://api.bybit.com/v5/market/kline", lambda u, t: n.append(1) or (403, b"forbidden"), NOSLEEP)
    assert len(n) == 1


@pytest.mark.parametrize("body", [b"<html>blocked</html>", b"", b"\xff\xfe"])
def test_fetch_a_block_page_is_reported_as_blocked(body):
    with pytest.raises(fm.BlockedError, match="blocked here, stopping"):
        fm.get_json("https://www.okx.com/api/v5/market/history-candles", lambda u, t: (200, body), NOSLEEP)


def test_fetch_a_json_list_is_refused():
    with pytest.raises(fm.FetchError, match="object"):
        fm.get_json("https://api.bybit.com/v5/market/kline", lambda u, t: (200, b"[1]"), NOSLEEP)


def test_fetch_the_real_transport_refuses_a_sinkhole_answer_before_connecting():
    t = fm.urllib_transport(resolve=lambda host: "202.3.218.137")
    with pytest.raises(fm.BlockedError, match="block page"):
        t("https://www.okx.com/api/v5/market/history-candles?instId=X", 1.0)
    with pytest.raises(fm.FetchError):                              # the guard also runs inside the real transport
        t("https://example.com/", 1.0)


def test_fetch_parsers_accept_good_pages_and_refuse_bad_ones():
    good = {"retCode": 0, "result": {"list": [{"symbol": "BTCUSDT", "fundingRate": "0.0001", "fundingRateTimestamp": str(T0)}]}}
    assert fm.parse_bybit_funding(good, "BTCUSDT") == [[T0, "BTCUSDT", "0.0001", ""]]
    with pytest.raises(fm.FetchError):
        fm.parse_bybit_funding({**good, "retCode": 10006}, "BTCUSDT")
    with pytest.raises(fm.FetchError):
        fm.parse_bybit_funding(good, "ETHUSDT")
    for bad_rate in ("nan", "inf", "abc"):
        with pytest.raises(fm.FetchError):
            fm.parse_bybit_funding({"retCode": 0, "result": {"list": [{"symbol": "BTCUSDT", "fundingRate": bad_rate, "fundingRateTimestamp": str(T0)}]}}, "BTCUSDT")
    with pytest.raises(fm.FetchError, match="seconds"):
        fm.parse_bybit_funding({"retCode": 0, "result": {"list": [{"symbol": "BTCUSDT", "fundingRate": "0.1", "fundingRateTimestamp": str(T0 // 1000)}]}}, "BTCUSDT")


def test_fetch_kline_parsers_check_row_shape_and_drop_unconfirmed_okx_bars():
    with pytest.raises(fm.FetchError):
        fm.parse_bybit_kline({"retCode": 0, "result": {"list": [["1", "2"]]}})
    page = {"code": "0", "data": [[str(T0), "1", "2", "0.5", "1.5", "10", "7", "15", "1"], [str(T0 + H), "1", "2", "0.5", "1.5", "10", "7", "15", "0"]]}
    assert fm.parse_okx_kline(page) == [[T0, "1", "2", "0.5", "1.5", "7", "15"]]          # volume = volCcy (base), quote_volume = volCcyQuote
    with pytest.raises(fm.FetchError):
        fm.parse_okx_kline({"code": "51001", "msg": "bad"})
    with pytest.raises(fm.FetchError):
        fm.parse_okx_funding({"code": "0", "data": [{"instId": "ETH-USDT-SWAP", "fundingRate": "0.1", "fundingTime": str(T0)}]}, "BTC-USDT-SWAP", "BTCUSDT")


@pytest.mark.parametrize("venue,kind", [("bybit", "funding"), ("bybit", "kline"), ("okx", "funding"), ("okx", "kline")])
def test_fetch_pagination_collects_every_row_once_in_order(small_pages, venue, kind):
    v = FakeVenue()
    series = v.fund if kind == "funding" else v.bars
    lo, hi = series[3], series[-4]
    rows, req = fm.fetch_series(venue, kind, "BTCUSDT", lo, hi, v, "1h", NOSLEEP, 0)
    got = [r[0] for r in rows]
    assert got == [t for t in series if lo <= t <= hi] and got == sorted(set(got)) and req["pages"] > 2


@pytest.mark.parametrize("venue,kind", [("bybit", "funding"), ("bybit", "kline"), ("okx", "funding"), ("okx", "kline")])
def test_fetch_pagination_at_the_series_edges(small_pages, venue, kind):
    v = FakeVenue()
    series = v.fund if kind == "funding" else v.bars
    rows, _ = fm.fetch_series(venue, kind, "BTCUSDT", series[0], series[-1], v, "1h", NOSLEEP, 0)
    assert [r[0] for r in rows] == series


def test_fetch_a_window_wider_than_the_data_returns_what_exists(small_pages):
    v = FakeVenue(n=6)
    rows, _ = fm.fetch_series("bybit", "funding", "BTCUSDT", T0 - 100 * H, T0 + 1000 * H, v, "1h", NOSLEEP, 0)
    assert [r[0] for r in rows] == v.fund


def test_fetch_a_page_that_does_not_move_the_cursor_is_an_error():
    page = json.dumps({"retCode": 0, "result": {"list": [[str(T0 + 5 * H), "1", "2", "0.5", "1.5", "10", "15"]]}}).encode()
    with pytest.raises(fm.FetchError, match="did not move"):
        fm.fetch_series("bybit", "kline", "BTCUSDT", T0, T0 + 100 * H, lambda u, t: (200, page), "1h", NOSLEEP, 0)


def test_fetch_exceeding_max_pages_is_an_error_not_a_truncation(small_pages):
    v = FakeVenue()
    with pytest.raises(fm.FetchError, match="more than 2 pages"):
        fm.fetch_series("bybit", "kline", "BTCUSDT", v.bars[0], v.bars[-1], v, "1h", NOSLEEP, 0, max_pages=2)


def test_fetch_a_venue_error_code_stops_the_series():
    with pytest.raises(fm.FetchError, match="retCode 10001"):
        fm.fetch_series("bybit", "funding", "BTCUSDT", T0, T0 + 8 * H * 3, FakeVenue(bad_code=True), "1h", NOSLEEP, 0)


def test_fetch_bad_requests_are_refused():
    for args in (("kraken", "funding", "BTCUSDT", 1, 2), ("bybit", "oi", "BTCUSDT", 1, 2), ("bybit", "kline", "BTCUSDT", 5, 5)):
        with pytest.raises(ValueError):
            fm.fetch_series(*args, FakeVenue(), "1h", NOSLEEP)


def test_fetch_requests_carry_no_key_signature_or_account_parameter(small_pages):
    v = FakeVenue()
    for venue in ("bybit", "okx"):
        for kind in ("funding", "kline"):
            fm.fetch_series(venue, kind, "BTCUSDT", T0, T0 + 5 * H, v, "1h", NOSLEEP, 0)
    assert v.urls and all(u.startswith("https://") for u in v.urls)
    assert not any(w in u.lower() for u in v.urls for w in ("key", "sign", "secret", "timestamp=", "passphrase", "account"))


def _written(tmp_path, small=True, fmt="csv", kind="kline", venue="bybit"):
    v = FakeVenue(n=10)
    series = v.fund if kind == "funding" else v.bars
    rows, req = fm.fetch_series(venue, kind, "BTCUSDT", series[0], series[-1], v, "1h", NOSLEEP, 0)
    return fm.write_series(tmp_path, rows, req, fmt, now_ms=1), rows, req


def test_fetch_write_series_manifest_is_the_data_contract(tmp_path):
    info, rows, req = _written(tmp_path)
    mf = json.loads(Path(info["manifest"]).read_text(encoding="utf-8"))
    data = Path(info["path"]).read_bytes()
    assert mf["sha256"] == hashlib.sha256(data).hexdigest() and mf["row_count"] == len(rows) == 80
    assert (mf["min_ts"], mf["max_ts"]) == (rows[0][0], rows[-1][0]) and mf["covers_request"] is True and mf["fetched_at_ms"] == 1
    assert [c["name"] for c in mf["schema"]["columns"]] == fm.KLINE_COLS and mf["schema"]["ts_clock"].startswith("venue")
    assert mf["source"]["venue"] == "bybit" and mf["source"]["host"] == "api.bybit.com" and mf["source"]["request"]["start_ms"] == req["start_ms"]


def test_fetch_csv_is_lossless_and_deterministic(tmp_path):
    a, rows, _ = _written(tmp_path / "a")
    b, _, _ = _written(tmp_path / "b")
    assert Path(a["path"]).read_bytes() == Path(b["path"]).read_bytes()
    text = Path(a["path"]).read_text(encoding="utf-8").splitlines()
    assert text[0] == ",".join(fm.KLINE_COLS) and text[1].split(",")[1:] == ["1", "2", "0.5", "1.5", "10", "15"]


def test_fetch_funding_files_carry_symbol_and_realized_rate(tmp_path):
    info, _, _ = _written(tmp_path, kind="funding", venue="okx")
    lines = Path(info["path"]).read_text(encoding="utf-8").splitlines()
    assert lines[0] == ",".join(fm.FUNDING_COLS) and lines[1].endswith("BTCUSDT,0.0001,0.00009")


def test_fetch_atomic_write_leaves_no_temp_files_and_replaces_whole(tmp_path):
    _written(tmp_path)
    _written(tmp_path)                                              # a second write replaces the first
    assert not list(tmp_path.rglob("*.tmp")) and len(list(tmp_path.rglob("*.csv"))) == 1


def test_fetch_a_failed_write_keeps_the_old_file(tmp_path, monkeypatch):
    info, rows, req = _written(tmp_path)
    before = Path(info["path"]).read_bytes()
    monkeypatch.setattr(fm.os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        fm.write_series(tmp_path, rows[:5], req, "csv", now_ms=2)
    assert Path(info["path"]).read_bytes() == before and not list(tmp_path.rglob("*.tmp"))


def test_fetch_no_rows_writes_nothing(tmp_path):
    with pytest.raises(fm.FetchError, match="nothing written"):
        fm.write_series(tmp_path, [], {"venue": "bybit", "kind": "kline", "symbol": "BTCUSDT", "interval": "1h", "start_ms": 1, "end_ms": 2, "inst": "BTCUSDT", "pages": 1})
    assert not list(tmp_path.rglob("*"))


def test_fetch_parquet_round_trips_to_float64(tmp_path):
    info, rows, _ = _written(tmp_path, fmt="parquet")
    df = pd.read_parquet(info["path"])
    assert list(df.columns) == fm.KLINE_COLS and df["ts_ms"].dtype == np.int64 and df["close"].dtype == np.float64 and len(df) == len(rows)
    assert fm.verify(tmp_path) == []


def test_fetch_parquet_funding_turns_a_blank_realized_rate_into_nan(tmp_path):
    info, rows, _ = _written(tmp_path, fmt="parquet", kind="funding", venue="bybit")
    df = pd.read_parquet(info["path"])
    assert list(df.columns) == fm.FUNDING_COLS and df["realized_rate"].isna().all() and (df["funding_rate"] == 0.0001).all() and (df["symbol"] == "BTCUSDT").all()
    okx, _, _ = _written(tmp_path / "okx", fmt="parquet", kind="funding", venue="okx")
    assert (pd.read_parquet(okx["path"])["realized_rate"] == 0.00009).all()


def test_fetch_a_final_one_row_page_is_not_mistaken_for_a_stall(small_pages):
    v = FakeVenue(n=3)
    v.fund = [T0, T0 + 8 * H, T0 + 16 * H, T0 + 24 * H, T0 + 32 * H, T0 + 40 * H, T0 + 48 * H, T0 + 56 * H]          # 8 rows, pages of 7: a last page of 1
    rows, req = fm.fetch_series("bybit", "funding", "BTCUSDT", T0, T0 + 56 * H, v, "1h", NOSLEEP, 0)
    assert [r[0] for r in rows] == v.fund and req["pages"] == 2


def test_fetch_covers_request_is_false_when_the_venue_history_is_shorter(tmp_path):
    v = FakeVenue(n=4)
    rows, req = fm.fetch_series("okx", "funding", "BTCUSDT", T0 - 90 * 24 * H, v.fund[-1], v, "1h", NOSLEEP, 0)
    info = fm.write_series(tmp_path, rows, req, "csv", now_ms=1)
    assert info["covers_request"] is False and info["row_count"] == 4


def test_fetch_verify_passes_a_clean_tree_and_catches_every_kind_of_damage(tmp_path):
    info, rows, _ = _written(tmp_path)
    assert fm.verify(tmp_path) == []
    p, mp = Path(info["path"]), Path(info["manifest"])
    good = p.read_bytes()
    p.write_bytes(good.replace(b"1.5", b"9.9", 1))
    assert any("sha256" in x for x in fm.verify(tmp_path))
    p.write_bytes(good)
    mf = json.loads(mp.read_text(encoding="utf-8"))
    mp.write_text(json.dumps({**mf, "row_count": mf["row_count"] + 1}), encoding="utf-8")
    assert any("row_count" in x for x in fm.verify(tmp_path))
    unsorted = good.decode().splitlines()
    unsorted[2], unsorted[3] = unsorted[3], unsorted[2]
    bad = ("\n".join(unsorted) + "\n").encode()
    p.write_bytes(bad)
    mp.write_text(json.dumps({**mf, "sha256": hashlib.sha256(bad).hexdigest()}), encoding="utf-8")
    assert any("strictly increasing" in x for x in fm.verify(tmp_path))
    mp.write_text("{not json", encoding="utf-8")
    assert any("unreadable" in x for x in fm.verify(tmp_path))
    p.write_bytes(good)
    mp.write_text(json.dumps(mf), encoding="utf-8")
    p.unlink()
    assert any("unreadable" in x for x in fm.verify(tmp_path))


def test_fetch_run_fetches_every_series_then_skips_what_verifies(tmp_path, small_pages):
    v = FakeVenue(n=6)
    kw = dict(venues=["bybit", "okx"], symbols=["BTCUSDT"], kinds=["funding", "kline"], start_ms=T0, end_ms=T0 + 20 * H, out=tmp_path, fmt="csv", interval="1h",
              sleep=NOSLEEP, now_ms=5)
    first = fm.run(transport=v, **kw)
    assert len(first) == 4 and all("sha256" in r for r in first) and fm.verify(tmp_path) == []
    n = len(v.urls)
    second = fm.run(transport=v, **kw)
    assert len(v.urls) == n and all(r.get("skipped") for r in second)
    third = fm.run(transport=v, force=True, **kw)
    assert len(v.urls) > n and all("sha256" in r for r in third)


def test_fetch_run_refetches_when_the_request_window_changes(tmp_path, small_pages):
    v = FakeVenue(n=6)
    fm.run(["bybit"], ["BTCUSDT"], ["kline"], T0, T0 + 10 * H, tmp_path, v, sleep=NOSLEEP, now_ms=1)
    n = len(v.urls)
    r = fm.run(["bybit"], ["BTCUSDT"], ["kline"], T0, T0 + 20 * H, tmp_path, v, sleep=NOSLEEP, now_ms=1)
    assert len(v.urls) > n and "sha256" in r[0]


def test_fetch_a_failing_series_writes_nothing_for_it(tmp_path):
    with pytest.raises(fm.FetchError):
        fm.run(["bybit"], ["BTCUSDT"], ["funding"], T0, T0 + 8 * H * 3, tmp_path, FakeVenue(bad_code=True), sleep=NOSLEEP)
    assert not list(tmp_path.rglob("*.csv")) and not list(tmp_path.rglob("*.manifest.json"))


def test_fetch_cli_fetches_verifies_and_reports_failures(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(fm, "PAUSE_S", 0.0)
    monkeypatch.setattr(fm, "BACKOFF_S", 0.0)
    v = FakeVenue(n=6)
    argv = ["--venue", "bybit", "--symbols", "BTCUSDT", "--kinds", "funding", "--start", "2025-01-01", "--end", "2025-01-03", "--out", str(tmp_path)]
    assert fm.main(argv, transport=v) == 0
    assert "sha256" in capsys.readouterr().out
    assert fm.main(["--verify", "--out", str(tmp_path)]) == 0
    next(tmp_path.rglob("*.csv")).write_bytes(b"ts_ms\n1\n")
    assert fm.main(["--verify", "--out", str(tmp_path)]) == 1
    forbidden = lambda url, t: (403, b"no")
    assert fm.main(argv + ["--force"], transport=forbidden) == 2
    assert "FETCH FAILED" in capsys.readouterr().err


def test_fetch_module_is_get_only_reads_no_environment_and_imports_no_trading_client():
    import ast
    tree = ast.parse((ROOT / "scripts" / "fetch_bybit_okx_archives.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                assert kw.arg != "data" and (kw.arg != "method" or kw.value.value == "GET")
        if isinstance(node, ast.Attribute):
            assert node.attr not in ("environ", "getenv", "post", "put", "delete")
    mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    mods |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert not mods & {"requests", "ccxt", "apex", "websockets", "hmac"}
    assert set(fm.ALLOWED) == {"bybit", "okx"} and all(len(p) == 2 for _, p in fm.ALLOWED.values())

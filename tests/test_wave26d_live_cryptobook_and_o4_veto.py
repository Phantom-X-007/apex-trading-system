import json
import math
from datetime import datetime, timezone
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from apex.desk.execution import Order, PaperVenue
from apex.desk.risk import RiskDecision
from apex.live import hl_core_exec
from apex.live.crypto_book import CryptoBookRunner, PaperBook, target_weights
from apex.live.order_gate import OrderGate


NOW = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
NOW_MS = int(NOW.timestamp()) * 1000
VETO = "APEX_SELF_DEFENCE_NO_HOLD"
INVALID = "APEX_MANIPULATION_ALERT_INVALID"
COINS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB"]


@pytest.fixture
def panel():
    index = pd.date_range(end="2026-11-23 01:00", periods=24 * 75, freq="h")
    rng = np.random.default_rng(42)
    prices = pd.DataFrame(100 * np.exp(rng.normal(0, 0.005, (len(index), len(COINS))).cumsum(axis=0)),
                          index=index, columns=COINS)
    volumes = pd.DataFrame(1e6, index=index, columns=COINS)
    hl = pd.DataFrame({coin: (len(COINS) - i) * 1e-6 for i, coin in enumerate(COINS)}, index=index)
    settlements = pd.date_range(index[0].floor("D"), index[-1], freq="8h", tz="UTC")
    binance = {coin: pd.Series(Decimal("0.0001") + i * Decimal("1e-21"), index=settlements)
               for i, coin in enumerate(COINS)}
    return prices, volumes, hl, binance


def test_binance_reranks_high_funding_short_and_low_funding_long(panel):
    prices, volumes, hl, binance = panel
    native, native_diag = target_weights(prices, volumes, hl, sleeves=("xs_carry",))
    ranked, diag = target_weights(prices, volumes, hl, sleeves=("xs_carry",),
                                  carry_rank_source="binance", binance_funding=binance)
    assert native["BTC"] < 0 < native["BNB"]
    assert ranked["BNB"] < 0 < ranked["BTC"]
    assert native_diag["carry_rank_source"] == "hl"
    assert diag["carry_rank_source"] == "binance"
    assert diag["carry_rank_status"] == "ready"


@pytest.mark.parametrize(
    "fault",
    ["missing", "stale", "NaN", "Infinity", "duplicate", "gap",
     "implausible_pos", "implausible_neg", "implausible_pos_29d", "implausible_neg_29d"],
)
def test_binance_unavailable_flattens_carry_during_the_week(panel, fault):
    prices, volumes, hl, binance = panel
    coin = "BTC"
    history = binance[coin]
    if fault == "missing":
        del binance[coin]
    elif fault == "stale":
        binance[coin] = history.iloc[:-1]
    elif fault == "duplicate":
        binance[coin] = pd.concat([history, history.iloc[-1:]])
    elif fault == "gap":
        binance[coin] = history.drop(history.index[-4])
    elif fault == "implausible_pos":
        history.iloc[-1] = Decimal("0.21")
    elif fault == "implausible_neg":
        history.iloc[-1] = Decimal("-0.21")
    elif fault == "implausible_pos_29d":
        history.iloc[-1] = Decimal("0.20000000000000000000000000001")
    elif fault == "implausible_neg_29d":
        history.iloc[-1] = Decimal("-0.20000000000000000000000000001")
    else:
        history.iloc[-1] = Decimal(fault)
    weights, diag = target_weights(prices, volumes, hl, sleeves=("xs_carry",),
                                   carry_rank_source="binance", binance_funding=binance)
    assert weights.eq(0).all()
    assert diag["carry_rank_source"] == "binance"
    assert diag["carry_rank_status"] == "unavailable"


def test_binance_all_tied_funding_matches_hl_with_all_zero_weights(panel):
    prices, volumes, hl, binance = panel
    settlements = binance["BTC"].index
    tied_hl = pd.DataFrame(0.0001, index=hl.index, columns=COINS)
    tied_binance = {coin: pd.Series(Decimal("0.0001"), index=settlements) for coin in COINS}
    native, _ = target_weights(prices, volumes, tied_hl, sleeves=("xs_carry",))
    ranked, diag = target_weights(prices, volumes, tied_hl, sleeves=("xs_carry",),
                                  carry_rank_source="binance", binance_funding=tied_binance)
    assert native.eq(0).all()
    assert ranked.eq(0).all()
    assert diag["carry_rank_source"] == "binance"
    assert diag["carry_rank_status"] == "ready"


def test_binance_boundary_ties_never_break_alphabetically(panel):
    prices, volumes, hl, binance = panel
    settlements = binance["BTC"].index
    short_tie = {"BTC": "0.0001", "ETH": "0.0002", "SOL": "0.0003", "XRP": "0.0005", "DOGE": "0.0005", "BNB": "0.0006"}
    hl_short = pd.DataFrame({c: float(v) for c, v in short_tie.items()}, index=hl.index)
    bn_short = {c: pd.Series(Decimal(v), index=settlements) for c, v in short_tie.items()}
    native_short, _ = target_weights(prices, volumes, hl_short, sleeves=("xs_carry",))
    ranked_short, diag_short = target_weights(prices, volumes, hl_short, sleeves=("xs_carry",),
                                              carry_rank_source="binance", binance_funding=bn_short)
    assert diag_short["carry_rank_status"] == "ready"
    assert ranked_short["BNB"] < 0
    assert ranked_short["DOGE"] == 0.0 and ranked_short["XRP"] == 0.0 and ranked_short["SOL"] == 0.0
    assert ranked_short["ETH"] > 0 and ranked_short["BTC"] > 0
    pd.testing.assert_series_equal(np.sign(ranked_short), np.sign(native_short))

    long_tie = {"BTC": "0.0001", "ETH": "0.0002", "SOL": "0.0002", "XRP": "0.0004", "DOGE": "0.0005", "BNB": "0.0006"}
    hl_long = pd.DataFrame({c: float(v) for c, v in long_tie.items()}, index=hl.index)
    bn_long = {c: pd.Series(Decimal(v), index=settlements) for c, v in long_tie.items()}
    native_long, _ = target_weights(prices, volumes, hl_long, sleeves=("xs_carry",))
    ranked_long, diag_long = target_weights(prices, volumes, hl_long, sleeves=("xs_carry",),
                                            carry_rank_source="binance", binance_funding=bn_long)
    assert diag_long["carry_rank_status"] == "ready"
    assert ranked_long["BNB"] < 0 and ranked_long["DOGE"] < 0 and ranked_long["XRP"] == 0.0
    assert ranked_long["ETH"] > 0 and ranked_long["SOL"] > 0 and ranked_long["BTC"] > 0
    pd.testing.assert_series_equal(np.sign(ranked_long), np.sign(native_long))


def test_binance_plausibility_bound_and_source_case_normalization(tmp_path, monkeypatch, panel):
    prices, volumes, hl, binance = panel
    at_bound = {c: s.copy() for c, s in binance.items()}
    at_bound["BNB"].iloc[-1] = Decimal("0.20")
    ok_w, ok_diag = target_weights(prices, volumes, hl, sleeves=("xs_carry",),
                                   carry_rank_source="  BiNaNcE  ", binance_funding=at_bound)
    assert ok_diag["carry_rank_source"] == "binance"
    assert ok_diag["carry_rank_status"] == "ready"
    assert ok_w["BNB"] < 0 < ok_w["BTC"]

    over_bound = {c: s.copy() for c, s in binance.items()}
    over_bound["BNB"].iloc[-1] = Decimal("0.200001")
    bad_w, bad_diag = target_weights(prices, volumes, hl, sleeves=("xs_carry",),
                                     carry_rank_source="BINANCE", binance_funding=over_bound)
    assert bad_w.eq(0).all() and bad_diag["carry_rank_status"] == "unavailable"

    class Feed:
        coins, dir = COINS, tmp_path

        def panel(self, now=None):
            return prices, volumes, hl

        def mids(self):
            return prices.iloc[-1].to_dict()

    for coin, rates in binance.items():
        rates.to_frame("fundingRate").to_parquet(tmp_path / f"{coin}USDT.parquet")
    now = prices.index[-1] + pd.Timedelta(hours=1, seconds=90)
    monkeypatch.setenv("APEX_CRYPTO_BOOK_BINANCE_FUNDING_DIR", str(tmp_path))

    monkeypatch.setenv("APEX_CRYPTO_BOOK_CARRY_RANK_SOURCE", "  BiNaNcE ")
    runner_bn = CryptoBookRunner(Feed(), PaperBook(str(tmp_path / "bn"), band=0))
    runner_bn.control.state.disabled_strategies.update({"xs_mom", "ts_trend"})
    rec_bn = runner_bn.cycle(now)
    assert rec_bn["carry_rank_source"] == "binance" and rec_bn["carry_rank_status"] == "ready"
    assert runner_bn.book.state.qty["BTC"] > 0 > runner_bn.book.state.qty["BNB"]

    monkeypatch.setenv("APEX_CRYPTO_BOOK_CARRY_RANK_SOURCE", "  HL ")
    runner_hl = CryptoBookRunner(Feed(), PaperBook(str(tmp_path / "hl"), band=0))
    runner_hl.control.state.disabled_strategies.update({"xs_mom", "ts_trend"})
    rec_hl = runner_hl.cycle(now)
    assert rec_hl["carry_rank_source"] == "hl" and rec_hl["carry_rank_status"] == "ready"
    assert runner_hl.book.state.qty["BNB"] > 0 > runner_hl.book.state.qty["BTC"]

    monkeypatch.setenv("APEX_CRYPTO_BOOK_CARRY_RANK_SOURCE", "  KRAKEN ")
    runner_bad = CryptoBookRunner(Feed(), PaperBook(str(tmp_path / "bad"), band=0))
    runner_bad.control.state.disabled_strategies.update({"xs_mom", "ts_trend"})
    rec_bad = runner_bad.cycle(now)
    assert rec_bad["carry_rank_source"] == "kraken" and rec_bad["carry_rank_status"] == "unavailable"
    assert runner_bad.book.state.qty == {}


def test_future_binance_data_cannot_change_prior_weights(panel):
    prices, volumes, hl, binance = panel
    kwargs = {"sleeves": ("xs_carry",), "carry_rank_source": "binance", "binance_funding": binance}
    expected, _ = target_weights(prices, volumes, hl, **kwargs)
    assert expected.abs().sum() > 0
    cutoff = (prices.index[-1] + pd.Timedelta(hours=3)).tz_localize("UTC")
    for coin in COINS:
        binance[coin].loc[cutoff] = Decimal("NaN")
    actual, _ = target_weights(prices, volumes, hl, **kwargs)
    pd.testing.assert_series_equal(actual, expected, check_exact=True)


def test_unavailable_binance_leaves_other_sleeves_active(panel):
    prices, volumes, hl, _ = panel
    expected, _ = target_weights(prices, volumes, hl, sleeves=("xs_mom",))
    actual, diag = target_weights(prices, volumes, hl, sleeves=("xs_carry", "xs_mom"), carry_rank_source="binance")
    assert expected.abs().sum() > 0
    pd.testing.assert_series_equal(actual, expected, check_exact=True)
    assert diag["sleeve_w"] == {"xs_mom": 1.0}


def test_binance_ranking_keeps_hyperliquid_funding_for_sleeve_pnl(panel):
    prices, volumes, hl, binance = panel
    kwargs = {"sleeves": ("xs_carry",), "carry_rank_source": "binance", "binance_funding": binance}
    _, diag = target_weights(prices, volumes, hl, **kwargs)
    shifted_hl = hl.copy()
    shifted_hl.loc[shifted_hl.index[::24], "BTC"] += 0.1
    _, shifted_diag = target_weights(prices, volumes, shifted_hl, **kwargs)
    assert shifted_diag["book_vol_unlevered"] > diag["book_vol_unlevered"]


def test_runner_reads_binance_cache_and_closes_paper_carry_on_outage(tmp_path, monkeypatch, panel):
    prices, volumes, hl, binance = panel

    class Feed:
        coins, dir = COINS, tmp_path

        def panel(self, now=None):
            return prices, volumes, hl

        def mids(self):
            return prices.iloc[-1].to_dict()

    for coin, rates in binance.items():
        rates.to_frame("fundingRate").to_parquet(tmp_path / f"{coin}USDT.parquet")
    monkeypatch.setenv("APEX_CRYPTO_BOOK_CARRY_RANK_SOURCE", "binance")
    monkeypatch.setenv("APEX_CRYPTO_BOOK_BINANCE_FUNDING_DIR", str(tmp_path))
    runner = CryptoBookRunner(Feed(), PaperBook(str(tmp_path / "paper"), band=0))
    runner.control.state.disabled_strategies.update({"xs_mom", "ts_trend"})
    now = prices.index[-1] + pd.Timedelta(hours=1, seconds=90)
    assert runner.cycle(now)["carry_rank_status"] == "ready"
    assert runner.book.state.qty["BTC"] > 0 > runner.book.state.qty["BNB"]
    (tmp_path / "BTCUSDT.parquet").write_text("damaged", encoding="utf-8")
    assert runner.cycle(now)["carry_rank_status"] == "unavailable"
    assert runner.book.state.qty == {}


def gate(tmp_path, **kwargs):
    return OrderGate(tmp_path, NOW, 1.0, 1000, 0.08, **kwargs)


def alert(*tokens):
    return {"now_ms": NOW_MS, "o4_vetoed_tokens": list(tokens)}


def test_o4_path_blocks_only_flagged_opening_leg_and_reserves_only_passes(tmp_path, monkeypatch):
    path = tmp_path / "radar.json"
    path.write_text(json.dumps(alert("jelly")), encoding="utf-8")
    monkeypatch.setenv("APEX_MANIPULATION_ALERT_PATH", str(path))
    close = Order("JELLY", -1, 2, True, 10, "close")
    flip = Order("JELLY", -1, 1, False, 10, "flip")
    other = Order("BTC", 1, 1, False, 10, "other")
    orders = [close, flip, other]
    dec = RiskDecision(True, {"JELLY": -0.01, "BTC": 0.01})
    passed, blocked, summary = gate(tmp_path).check(orders, dec, 1000, {"JELLY": 2})
    assert passed == [close, other]
    assert VETO in blocked["JELLY"]
    assert summary["blocked_codes"] == {"JELLY": VETO}
    assert summary["submissions_reserved"] == 2


@pytest.mark.parametrize("raw", ["{", "[]", "{}", "missing", "unreadable", "stale", "future", "NaN", "Infinity", "duplicate"])
def test_o4_invalid_configured_snapshot_is_reductions_only(tmp_path, raw):
    path = tmp_path / "radar.json"
    if raw == "unreadable":
        path.mkdir()
    elif raw != "missing":
        contents = {
            "stale": json.dumps({**alert(), "now_ms": NOW_MS - 30_001}),
            "future": json.dumps({**alert(), "now_ms": NOW_MS + 60_001}),
            "NaN": json.dumps({**alert(), "telemetry": [float("nan")]}),
            "Infinity": json.dumps({**alert(), "telemetry": {"rate": float("inf")}}),
            "duplicate": '{"now_ms":%d,"o4_vetoed_tokens":[],"data":{"x":1,"x":2}}' % NOW_MS,
        }.get(raw, raw)
        path.write_text(contents, encoding="utf-8")
    close = Order("JELLY", -1, 2, True, 10, "close")
    opening = Order("BTC", 1, 1, False, 10, "new")
    dec = RiskDecision(True, {"BTC": 0.01})
    passed, _, summary = gate(tmp_path, manipulation_alert_path=path).check([close, opening], dec, 1000, {"JELLY": 2})
    assert passed == [close]
    assert summary["blocked_codes"] == {"BTC": INVALID}


def test_o4_fresh_clear_snapshot_allows_opens(tmp_path):
    opening = Order("BTC", 1, 1, False, 10, "new")
    passed, blocked, _ = gate(tmp_path, manipulation_alert=alert()).check([opening], RiskDecision(True, {"BTC": 0.01}), 1000, {})
    assert passed == [opening] and blocked == {}


def test_o4_cannot_clear_damaged_file_with_backup_or_context(tmp_path):
    path = tmp_path / "radar.json"
    path.write_text("{", encoding="utf-8")
    path.with_suffix(".json.bak").write_text(json.dumps(alert()), encoding="utf-8")
    opening = Order("BTC", 1, 1, False, 10, "new")
    g = gate(tmp_path, manipulation_alert_path=path, manipulation_alert=alert())
    passed, _, summary = g.check([opening], RiskDecision(True, {"BTC": 0.01}), 1000, {})
    assert passed == []
    assert summary["blocked_codes"] == {"BTC": INVALID}


def test_o4_direct_report_preserves_spot_hedge_reduction_without_allowing_a_flip(tmp_path):
    report = {"now_ms": NOW_MS, "token": "HYPE", "self_defence": {"verdict": VETO}}
    orders = [Order("HYPE", -1, 2, False, 10, "hedge"), Order("HYPE", -1, 2, False, 10, "overhedge")]
    passed, _, summary = gate(tmp_path, manipulation_alert=report, spot_qty=3).check(
        orders, RiskDecision(True, {"HYPE": -0.02}), 1000, {})
    assert passed == orders[:1]
    assert summary["blocked_codes"] == {"HYPE": VETO}


def test_o4_spot_hedge_allows_one_ulp_and_blocks_over_tolerance(tmp_path):
    spot = 17.3
    report = {"now_ms": NOW_MS, "token": "HYPE", "self_defence": {"verdict": VETO}}
    hedge_1ulp = Order("HYPE", -1, math.nextafter(spot, math.inf), False, 10.0, "hedge_1ulp")
    passed, blocked, summary = gate(tmp_path, manipulation_alert=report, spot_qty=spot).check(
        [hedge_1ulp], RiskDecision(True, {"HYPE": -spot * 10.0 / 1000.0}), 1000.0, {})
    assert passed == [hedge_1ulp]
    assert blocked == {}
    assert "blocked_codes" not in summary

    over = Order("HYPE", -1, spot + 2e-6 * spot, False, 10.0, "over")
    passed, blocked, summary = gate(tmp_path / "over", manipulation_alert=report, spot_qty=spot).check(
        [over], RiskDecision(True, {"HYPE": -0.2}), 1000.0, {})
    assert passed == []
    assert VETO in blocked["HYPE"]
    assert summary["blocked_codes"] == {"HYPE": VETO}

    dust = Order("HYPE", -1, 1e-7, False, 10.0, "dust")
    passed, _, summary = gate(tmp_path / "flat", manipulation_alert=report, spot_qty=0.0).check(
        [dust], RiskDecision(True, {"HYPE": -0.01}), 1000.0, {})
    assert passed == []
    assert summary["blocked_codes"] == {"HYPE": VETO}


def test_o4_forward_skew_allows_5s_and_rejects_120s_fail_closed(tmp_path):
    opening = Order("BTC", 1, 1, False, 10, "new")
    close = Order("JELLY", -1, 2, True, 10, "close")
    dec = RiskDecision(True, {"BTC": 0.01, "JELLY": 0.01})

    skew_5s_clear = {**alert(), "now_ms": NOW_MS + 5_000}
    passed, blocked, summary = gate(tmp_path / "5s_clear", manipulation_alert=skew_5s_clear).check(
        [opening], dec, 1000, {})
    assert passed == [opening] and blocked == {} and "blocked_codes" not in summary

    skew_5s_veto = {**alert("JELLY"), "now_ms": NOW_MS + 5_000}
    jelly_open = Order("JELLY", 1, 1, False, 10, "jelly_new")
    passed, _, summary = gate(tmp_path / "5s_veto", manipulation_alert=skew_5s_veto).check(
        [jelly_open, opening], dec, 1000, {})
    assert passed == [opening] and summary["blocked_codes"] == {"JELLY": VETO}

    skew_60s = {**alert(), "now_ms": NOW_MS + 60_000}
    passed, blocked, _ = gate(tmp_path / "60s", manipulation_alert=skew_60s).check([opening], dec, 1000, {})
    assert passed == [opening] and blocked == {}

    skew_120s = {**alert(), "now_ms": NOW_MS + 120_000}
    passed, _, summary = gate(tmp_path / "120s", manipulation_alert=skew_120s).check(
        [close, opening], dec, 1000, {"JELLY": 2})
    assert passed == [close]
    assert summary["blocked_codes"] == {"BTC": INVALID}


def test_o4_corrupt_file_does_not_interfere_with_halt_or_flatten(tmp_path, monkeypatch):
    path = tmp_path / "radar.json"
    path.write_text("not json", encoding="utf-8")
    monkeypatch.setenv("APEX_MANIPULATION_ALERT_PATH", str(path))
    venue = PaperVenue(tmp_path, lambda: {"JELLY": 10.0, "HYPE": 10.0}, equity=1000, cost_bp=0)
    spot = hl_core_exec.PaperSpot(tmp_path, cost_bp=0.0)
    venue.s["qty"] = {"JELLY": 2.0}
    targets = {"as_of": "2026-11-28", "binance_sleeve_perps": {"JELLY": 0.03},
               "hype_sleeve": {"spot_HYPE": 0, "perp_HYPE": 0}}
    (tmp_path / "HALT").touch()
    now = pd.Timestamp(NOW).tz_localize(None).replace(hour=1)
    halted = hl_core_exec.cycle(venue, spot, targets, tmp_path, now)
    assert halted["reason"] == "operator_paused" and venue.account()[1] == {"JELLY": 2.0}
    (tmp_path / "FLATTEN").touch()
    result = hl_core_exec.cycle(venue, spot, targets, tmp_path, now + pd.Timedelta(minutes=1))
    assert result["status"] == "flattened"
    assert len(result["orders"]) == 1 and result["orders"][0]["reduce_only"]
    assert venue.account()[1] == {}

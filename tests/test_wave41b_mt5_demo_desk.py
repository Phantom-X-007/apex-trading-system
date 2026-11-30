"""Wave 41-B: the IC Markets MT5 DEMO desk (V1 ROC-reset, S1-S3 session desk, cfd_triple_swap). Demo only, paper only.

The demo gate is attacked with every live, real, missing and ambiguous descriptor we can build; the scorers are checked against exact Decimal
arithmetic worked by hand; the causality proof is shown to catch a scorer that reads the future; the snapshot is shown to reject tampering.
Fixture contract and swap values are test fixtures, not broker facts.
"""
from __future__ import annotations

import ast
import codecs
import json
import random
import types
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from decimal import localcontext
from pathlib import Path

import pytest

from apex import mt5_demo_desk as m

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "apex" / "mt5_demo_desk.py"
PRESET = ROOT / "mt5" / "sets" / "APEX_Demo_ROC_Session_TripleSwap.set"
DEMO = {"trade_mode": "DEMO", "is_demo": True, "server": "ICMarketsSC-Demo"}
DATA = m.resolve_data_dir()
needs_data = pytest.mark.skipif(DATA is None, reason="no local ETF daily bars (data/etf_live) on this machine")


# --------------------------------------------------------------------------------------------- module posture
def test_flags_are_demo_only_and_paper_only():
    assert m.MT5_LIVE_EXECUTION_BLOCKED is True and m.MT5_DEMO_ONLY is True
    assert m.PAPER_SHADOW_ONLY is True and m.LIVE_ORDER_CAPABLE is False and m.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert m.SCHEMA == "apex.mt5_demo_desk.v1"


def _tree():
    return ast.parse(MODULE.read_text(encoding="utf-8"))


def test_module_has_no_transport_and_no_order_send():
    banned = {"MetaTrader5", "ccxt", "requests", "socket", "subprocess", "urllib", "http", "websocket", "websockets", "aiohttp", "httpx", "ssl"}
    for node in ast.walk(_tree()):
        if isinstance(node, ast.Import):
            assert not {a.name.split(".")[0] for a in node.names} & banned
        if isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] not in banned
            assert not (node.module or "").startswith("apex.live") and "brokers" not in (node.module or "")
        if isinstance(node, ast.Attribute):
            assert node.attr not in {"order_send", "order_check", "market_order", "create_order"}
        if isinstance(node, ast.Name):
            assert node.id not in {"order_send", "MetaTrader5"}


def test_the_live_override_env_var_is_never_read():
    for node in ast.walk(_tree()):
        if isinstance(node, ast.Call):
            for arg in node.args:
                assert not (isinstance(arg, ast.Constant) and arg.value == "APEX_MT5_ALLOW_LIVE")


def test_module_source_holds_no_float_literal():
    floats = [n.lineno for n in ast.walk(_tree()) if isinstance(n, ast.Constant) and isinstance(n.value, float)]
    assert floats == []
    assert not any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "float" for n in ast.walk(_tree()))
    assert not any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("sqrt", "log", "exp") and
                   isinstance(n.func.value, ast.Name) and n.func.value.id == "math" for n in ast.walk(_tree()))


def test_preset_file_mirrors_the_module_constants():
    raw = PRESET.read_bytes()
    assert raw.startswith(codecs.BOM_UTF16_LE)
    text = raw.decode("utf-16")
    assert "\r\n" in text and "token" not in text.lower() and "password" not in text.lower()
    vals = {}
    for line in text.splitlines():
        if line and not line.startswith(";"):
            name, rest = line.split("=", 1)
            vals[name] = rest.split("||")[0]
    assert vals["DemoOnlyGuard"] == "true" and vals["LiveAccountHardBlock"] == "true"
    assert D(vals["MaxRiskPerTradePct"]) == m.MAX_RISK_PER_TRADE_PCT == D("0.50")
    assert D(vals["MaxDailyLossPct"]) == m.MAX_DAILY_LOSS_PCT == D("2.00")
    assert D(vals["MaxDrawdownPct"]) == m.MAX_DRAWDOWN_PCT == D("8.00")
    assert int(vals["MagicNumber"]) == m.MAGIC_NUMBER == 22041
    assert D(vals["LotStep"]) == m.LOT_STEP == D("0.01")
    assert int(vals["V1RocPeriod"]) == m.ROC_N and int(vals["V1PeakWindow"]) == m.PEAK_N and int(vals["V1MaPeriod"]) == m.MA_N
    assert int(vals["V1MaSlopeBars"]) == m.SLOPE_N and int(vals["V1AtrPeriod"]) == m.ATR_N and int(vals["V1MaxHoldSessions"]) == m.MAX_HOLD
    assert D(vals["V1AtrStopMult"]) == m.ATR_STOP_MULT and D(vals["V1RocStopPct"]) / 100 == m.STOP_ROC
    assert vals["V1Symbols"].split(",") == list(m.V1_SYMBOLS) and vals["SessionSymbols"].split(",") == list(m.SESSION_SYMBOLS)
    assert int(vals["SessionRankLookback"]) == m.S2_LOOKBACK and int(vals["SessionWindowLookback"]) == m.S3_LOOKBACK
    assert D(vals["SessionWindowTMin"]) == m.S3_T_MIN
    assert int(vals["TripleSwapEntryWindowMin"]) * 60 == int(m.TRIPLE_ENTRY_WINDOW.total_seconds())
    assert int(vals["TripleSwapQuoteMaxAgeSec"]) == int(m.TRIPLE_QUOTE_MAX_AGE.total_seconds())
    assert D(vals["TripleSwapAdverseFloorBp"]) == m.TRIPLE_ADVERSE_FLOOR_BP and D(vals["TripleSwapSlippageBp"]) == m.TRIPLE_SLIPPAGE_BP
    assert D(vals["TripleSwapMaxLotPerLeg"]) == m.TRIPLE_MAX_LOT_PER_LEG and D(vals["TripleSwapStopBp"]) == m.TRIPLE_STOP_BP
    assert D(vals["TripleSwapHedgeResidualPct"]) / 100 == m.TRIPLE_HEDGE_RESIDUAL
    assert [(D(p) / 100, D(b) / 100) for p in vals["V1PeakMinPctList"].split(",") for b in vals["V1ResetBandPctList"].split(",")] == \
        sorted({(c[0], c[1]) for c in m.V1_GRID})


def test_runbook_states_the_live_block_and_holds_no_secret():
    text = (ROOT / "docs" / "MT5_DEMO_GOLIVE_RUNBOOK.md").read_text(encoding="utf-8")
    for needle in ("live MT5 stays read-only", "hard-blocked", "22041", "21:00 UTC", "22:00 UTC", "validate_mt5_demo_account"):
        assert needle in text, needle
    lowered = text.lower()
    assert "password:" not in lowered and "api_key" not in lowered and "secret:" not in lowered


# --------------------------------------------------------------------------------------------- the demo gate
OBJ = types.SimpleNamespace


def _acct(**over):
    d = dict(DEMO)
    d.update(over)
    return {k: v for k, v in d.items() if v is not m._MISSING}


REJECTED = [
    ("none", None), ("empty", {}), ("list", []), ("string", "DEMO"), ("bytes", b"DEMO"), ("int", 0), ("float", 0.0), ("tuple", ("DEMO",)),
    ("set", {"DEMO"}), ("mode_real", _acct(trade_mode="REAL")), ("mode_contest", _acct(trade_mode="CONTEST")),
    ("mode_lower", _acct(trade_mode="demo")), ("mode_pad_l", _acct(trade_mode=" DEMO")), ("mode_pad_r", _acct(trade_mode="DEMO ")),
    ("mode_nul", _acct(trade_mode="DEMO\x00")), ("mode_fullwidth", _acct(trade_mode="ＤＥＭＯ")), ("mode_bytes", _acct(trade_mode=b"DEMO")),
    ("mode_none", _acct(trade_mode=None)), ("mode_missing", _acct(trade_mode=m._MISSING)), ("mode_1", _acct(trade_mode=1)),
    ("mode_2", _acct(trade_mode=2)), ("mode_neg", _acct(trade_mode=-1)), ("mode_false", _acct(trade_mode=False)),
    ("mode_true", _acct(trade_mode=True)), ("mode_float0", _acct(trade_mode=0.0)), ("mode_str0", _acct(trade_mode="0")),
    ("mode_decimal0", _acct(trade_mode=D(0))), ("mode_list", _acct(trade_mode=["DEMO"])), ("mode_live_word", _acct(trade_mode="LIVE")),
    ("flag_false", _acct(is_demo=False)), ("flag_none", _acct(is_demo=None)), ("flag_missing", _acct(is_demo=m._MISSING)),
    ("flag_1", _acct(is_demo=1)), ("flag_str_true", _acct(is_demo="true")), ("flag_str_True", _acct(is_demo="True")),
    ("flag_list", _acct(is_demo=[True])), ("server_none", _acct(server=None)), ("server_missing", _acct(server=m._MISSING)),
    ("server_empty", _acct(server="")), ("server_int", _acct(server=1)), ("server_bytes", _acct(server=b"ICMarketsSC-Demo")),
    ("server_live05", _acct(server="ICMarketsSC-Live05")), ("server_live_eu", _acct(server="ICMarketsEU-Live")),
    ("server_demo_live", _acct(server="ICMarketsSC-Demo-Live")), ("server_live_demo", _acct(server="Live-ICMarketsSC-Demo")),
    ("server_real", _acct(server="ICMarketsSC-Real")), ("server_demo_real", _acct(server="RealMarkets-Demo")),
    ("server_contest", _acct(server="ICMarkets-Contest-Demo")), ("server_prod", _acct(server="ICMarkets-Prod-Demo")),
    ("server_no_demo", _acct(server="ICMarketsSC-Trading")), ("server_pad_l", _acct(server=" ICMarketsSC-Demo")),
    ("server_pad_r", _acct(server="ICMarketsSC-Demo ")), ("server_newline", _acct(server="ICMarketsSC-Demo\n")),
    ("server_tab", _acct(server="ICMarketsSC-Demo\t")), ("server_nul", _acct(server="ICMarketsSC-Demo\x00")),
    ("server_cyrillic_e", _acct(server="ICMarketsSC-Dеmo")), ("server_zero_for_o", _acct(server="ICMarketsSC-Dem0")),
    ("server_long", _acct(server="A" * 70 + "-Demo")), ("server_single_char", _acct(server="D")),
    ("server_semicolon", _acct(server="ICMarketsSC-Demo;Live")), ("server_slash", _acct(server="ICMarketsSC/Demo")),
    ("server_url", _acct(server="https://live.example/Demo")), ("server_emoji", _acct(server="ICMarkets-Demo🙂")),
    ("conflict_is_live", _acct(is_live=True)), ("conflict_is_real", _acct(is_real=True)), ("conflict_live", _acct(live=True)),
    ("conflict_real", _acct(real=True)), ("conflict_contest", _acct(is_contest=True)), ("conflict_str", _acct(is_live="false")),
    ("conflict_none", _acct(is_real=None)), ("conflict_zero", _acct(is_live=0)),
    ("obj_real", OBJ(trade_mode="REAL", is_demo=True, server="ICMarketsSC-Demo")),
    ("obj_nodemo", OBJ(trade_mode="DEMO", server="ICMarketsSC-Demo")), ("obj_empty", OBJ()),
    ("obj_live_flag", OBJ(trade_mode="DEMO", is_demo=True, server="ICMarketsSC-Demo", is_live=True)),
]


def test_the_good_descriptors_pass():
    for info in (DEMO, OBJ(**DEMO), _acct(trade_mode=0), _acct(server="ICMarketsEU-Demo02"), _acct(server="IC Markets-Demo"),
                 _acct(server="MetaQuotes-Demo"), _acct(is_live=False), _acct(real=False)):
        acct = m.validate_mt5_demo_account(info)
        assert acct.trade_mode == "DEMO" and m.is_mt5_demo_account(info)
    ic = m.validate_mt5_demo_account(DEMO, require_ic_markets=True)
    assert ic.ic_markets is True and ic.server == "ICMarketsSC-Demo"


@pytest.mark.parametrize("name,info", REJECTED, ids=[n for n, _ in REJECTED])
def test_every_live_real_missing_or_ambiguous_descriptor_is_refused(name, info):
    with pytest.raises(m.Mt5LiveAccountBlockedError) as err:
        m.validate_mt5_demo_account(info)
    assert err.value.code.startswith("MT5_")
    assert m.is_mt5_demo_account(info) is False


@pytest.mark.parametrize("name,info", REJECTED, ids=[n for n, _ in REJECTED])
def test_no_order_instruction_is_ever_built_for_a_refused_account(name, info):
    c = m.Mt5Contract("EURUSD", D(100000), D("0.00001"), D("0.0001"), D(1))
    with pytest.raises(m.Mt5LiveAccountBlockedError):
        m.build_demo_order_instruction(info, strategy="V1_ROC_RESET", decision_day=date(2026, 12, 1), symbol="EURUSD", side="BUY", lots=D("0.01"),
                                       entry_reference=D("1.10000"), stop_price=D("1.09000"), contract=c, risk_state={"allowed_new_entries": True})


def test_the_owner_override_env_var_does_not_unlock_the_desk(monkeypatch):
    for value in ("1", "true", "yes", "TRUE"):
        monkeypatch.setenv("APEX_MT5_ALLOW_LIVE", value)
        assert m.is_mt5_demo_account(_acct(trade_mode="REAL")) is False
        assert m.is_mt5_demo_account(_acct(server="ICMarketsSC-Live05")) is False
        with pytest.raises(m.Mt5LiveAccountBlockedError):
            m.validate_mt5_demo_account(_acct(is_demo=False))
    assert m.is_mt5_demo_account(DEMO) is True


def test_dropping_or_corrupting_any_one_field_refuses():
    junk = [None, "", 0, 1, 2, False, True, "REAL", "LIVE", "demo", b"DEMO", [], {}, 1.5, D(0), "ICMarketsSC-Live05", "x"]
    for field in ("trade_mode", "is_demo", "server"):
        missing = {k: v for k, v in DEMO.items() if k != field}
        assert m.is_mt5_demo_account(missing) is False
        for bad in junk:
            info = dict(DEMO, **{field: bad})
            if info == DEMO or (field == "trade_mode" and bad == 0 and type(bad) is int) or (field == "server" and bad == "demo"):
                continue
            assert m.is_mt5_demo_account(info) is False, (field, bad)


def test_any_live_real_token_in_a_server_name_refuses_whatever_the_case():
    rng = random.Random(41)
    for _ in range(300):
        token = "".join(c.upper() if rng.random() < 0.5 else c.lower() for c in rng.choice(["live", "real", "contest", "prod"]))
        base = list("ICMarketsSC-Demo")
        base.insert(rng.randrange(0, len(base) + 1), token)
        assert m.is_mt5_demo_account(dict(DEMO, server="".join(base))) is False


def test_the_ic_markets_requirement_is_enforced_for_orders_only_when_asked():
    other = _acct(server="MetaQuotes-Demo")
    assert m.is_mt5_demo_account(other) is True
    with pytest.raises(m.Mt5LiveAccountBlockedError) as err:
        m.validate_mt5_demo_account(other, require_ic_markets=True)
    assert err.value.code == "MT5_SERVER_NOT_IC_MARKETS"


# --------------------------------------------------------------------------------------------- risk gate and order record
def _gate(**kw):
    base = dict(equity_usd=D(10000), day_start_equity_usd=D(10000), peak_equity_usd=D(10000), halted=False)
    base.update(kw)
    return m.evaluate_desk_risk_gate(**base)


def test_risk_gate_caps_and_never_blocks_reductions():
    assert _gate()["allowed_new_entries"] is True
    assert _gate(equity_usd=D("9800.01"))["allowed_new_entries"] is True
    r = _gate(equity_usd=D(9800), peak_equity_usd=D(10000))
    assert r["allowed_new_entries"] is False and r["reasons"] == ["DAILY_LOSS_CAP"] and r["daily_loss_pct"] == D(2)
    r = _gate(equity_usd=D(9200), day_start_equity_usd=D(9200), peak_equity_usd=D(10000))
    assert r["reasons"] == ["DRAWDOWN_CAP"] and r["drawdown_pct"] == D(8)
    assert _gate(equity_usd=D("9200.01"), day_start_equity_usd=D("9200.01"))["allowed_new_entries"] is True
    r = _gate(halted=True)
    assert r["reasons"] == ["HALT"] and all(_gate(halted=h)["risk_reductions_allowed"] is True for h in (True, False))
    for bad in (1, 0, None, "no"):
        with pytest.raises(m.Mt5DemoDeskError):
            _gate(halted=bad)
    for bad in (0, -1, 10000.0, None, D("NaN"), D("Infinity")):
        with pytest.raises(m.Mt5DemoDeskError):
            _gate(equity_usd=bad)


def _eur():
    return m.Mt5Contract("EURUSD", D(100000), D("0.00001"), D("0.0001"), D(1), commission_usd_per_side=D("3.50"))


def _order(**over):
    kw = dict(strategy="V1_ROC_RESET", decision_day=date(2026, 12, 1), symbol="EURUSD", side="BUY", lots=D("0.05"), entry_reference=D("1.10000"),
              stop_price=D("1.09000"), contract=_eur(), risk_state={"allowed_new_entries": True})
    kw.update(over)
    return m.build_demo_order_instruction(DEMO, **kw)


def test_a_demo_order_record_is_deterministic_stop_protected_and_never_sent():
    a, b = _order(), _order()
    assert a == b and a["transport"] == "NONE" and a["live_order_capable"] is False and a["demo_account_verified"] is True
    assert a["magic"] == 22041 and len(a["client_id"]) == 24 and a["protective_stop"] == D("1.09000") and a["ic_markets_demo"] is True
    assert _order(side="SELL", stop_price=D("1.11000"))["client_id"] != a["client_id"]
    assert _order(symbol="EURUSD", decision_day=date(2026, 12, 2))["client_id"] != a["client_id"]


@pytest.mark.parametrize("over", [
    dict(lots=D("0.055")), dict(lots=D("0.00")), dict(lots=D("-0.01")), dict(lots=0.05), dict(lots=D("101")),
    dict(stop_price=D("1.10000")), dict(stop_price=D("1.11000")), dict(stop_price=D("1.090005")), dict(stop_price=None),
    dict(side="HOLD"), dict(side="buy"), dict(strategy="MANUAL"), dict(symbol="BTCUSDT"), dict(decision_day="2026-12-01"),
    dict(risk_state={"allowed_new_entries": False}), dict(risk_state={}), dict(risk_state=None), dict(risk_state={"allowed_new_entries": 1}),
    dict(contract=m.Mt5Contract("GBPUSD", D(100000), D("0.00001"), D("0.0001"), D(1))),
])
def test_an_order_record_needs_a_closed_stop_a_lot_step_and_an_open_risk_gate(over):
    with pytest.raises(m.Mt5DemoDeskError):
        _order(**over)


def test_a_sell_record_needs_the_stop_above_entry():
    assert _order(side="SELL", stop_price=D("1.10500"))["side"] == "SELL"
    with pytest.raises(m.Mt5DemoDeskError):
        _order(side="SELL", stop_price=D("1.09000"))


def test_order_record_refuses_a_non_ic_markets_demo_server():
    with pytest.raises(m.Mt5LiveAccountBlockedError):
        m.build_demo_order_instruction(_acct(server="MetaQuotes-Demo"), strategy="V1_ROC_RESET", decision_day=date(2026, 12, 1), symbol="EURUSD",
                                       side="BUY", lots=D("0.05"), entry_reference=D("1.1"), stop_price=D("1.09"), contract=_eur(),
                                       risk_state={"allowed_new_entries": True})


# --------------------------------------------------------------------------------------------- exact pip, tick and lot arithmetic
def test_tick_rounding_is_exact_and_directional():
    assert m.round_to_tick(D("1.234567"), D("0.00001"), m.ROUND_FLOOR) == D("1.23456")
    assert m.round_to_tick(D("1.234561"), D("0.00001"), m.ROUND_CEILING) == D("1.23457")
    assert m.round_to_tick(D("4999.87"), D("0.25"), m.ROUND_FLOOR) == D("4999.75")
    assert m.round_to_tick(D("4999.87"), D("0.25"), m.ROUND_CEILING) == D("5000.00")
    assert m.round_to_tick(D("2000.00"), D("0.01"), m.ROUND_FLOOR) == D("2000.00")


def test_floor_to_step_never_rounds_up():
    assert m.floor_to_step(D("0.0857"), D("0.01")) == D("0.08")
    assert m.floor_to_step(D("0.0099999999"), D("0.01")) == D("0")
    assert m.floor_to_step(D("0.30"), D("0.01")) == D("0.30")
    rng = random.Random(3)
    for _ in range(500):
        x = D(rng.randint(0, 10**7)) / D(10**6)
        y = m.floor_to_step(x, D("0.01"))
        assert y <= x < y + D("0.01")


def test_pip_and_swap_point_conversions():
    assert m.price_to_pips(D("0.00250"), D("0.0001")) == D("25")
    assert m.price_to_pips(D("1.50"), D("0.10")) == D("15")
    # 12.5 swap points on EURUSD: 12.5 x 0.00001 x 100000 x 1.0 = 12.5 USD per lot per day
    assert m.swap_points_to_usd_per_lot(D("12.5"), point=D("0.00001"), contract_size=D(100000), usd_per_quote=D(1)) == D("12.5")
    # -3 points on a JPY pair: -3 x 0.001 x 100000 x (1/150)
    got = m.swap_points_to_usd_per_lot(D("-3"), point=D("0.001"), contract_size=D(100000), usd_per_quote=D(1) / D(150))
    assert abs(got - D("-2")) < D("1e-40")


def test_size_mt5_lots_matches_a_hand_calculation():
    c = _eur()
    # risk 50 USD (10,000 x 0.50%); distance 0.0050 x 100,000 = 500 USD + commission 7 = 507 per lot -> 0.0986 -> 0.09 lots
    lots = m.size_mt5_lots(c, equity_usd=D(10000), risk_pct=D("0.50"), entry_price=D("1.10000"), stop_price=D("1.09500"))
    assert lots == D("0.09")
    # a spread of 0.00020 adds 20 USD per lot: 527 per lot -> 0.0948 -> 0.09
    assert m.size_mt5_lots(c, equity_usd=D(10000), risk_pct=D("0.50"), entry_price=D("1.10000"), stop_price=D("1.09500"),
                           spread_price=D("0.00020")) == D("0.09")
    # a 5% stop costs 5,507 per lot: even 0.01 lot breaks the 50 USD budget -> 0, never rounded up to the minimum
    assert m.size_mt5_lots(c, equity_usd=D(10000), risk_pct=D("0.50"), entry_price=D("1.10000"), stop_price=D("1.04500")) == D("0")


def test_size_mt5_lots_never_exceeds_the_risk_budget():
    c = m.Mt5Contract("XAUUSD", D(100), D("0.01"), D("0.10"), D(1), commission_usd_per_side=D("3.50"))
    rng = random.Random(8)
    for _ in range(400):
        equity = D(rng.randint(1000, 200000))
        entry = D(rng.randint(15000, 40000)) / 10
        stop = entry - D(rng.randint(5, 400)) / 10
        pct = D(rng.randint(1, 100)) / 100
        lots = m.size_mt5_lots(c, equity_usd=equity, risk_pct=pct, entry_price=entry, stop_price=stop)
        assert lots % c.lot_step == 0 and lots <= c.lot_max
        if lots:
            assert lots * ((entry - stop) * 100 + 2 * D("3.50")) <= equity * pct / 100
            assert (lots + c.lot_step) * ((entry - stop) * 100 + 2 * D("3.50")) > equity * pct / 100 or lots == c.lot_max


# --------------------------------------------------------------------------------------------- V1 ROC-reset
def _bars(n=420, seed=7):
    return m._synthetic_bars(n, seed)


def _fired_index(bars):
    dec = m.roc_reset_decisions(bars)
    hits = [i for i, row in enumerate(dec) if row.get("cells_firing")]
    assert hits, "the synthetic path must fire at least once"
    return hits[-1]


def test_bar_validation_refuses_bad_input():
    good = _bars(5)
    m.validate_bars(good)
    b0 = good[0]
    for bad in ([good[1], good[0]], [good[0], good[0]], [m.Mt5Bar(b0.day, b0.open, b0.high, b0.low, D(0))],
                [m.Mt5Bar(b0.day, b0.open, b0.open - D(1), b0.low, b0.close)], [m.Mt5Bar(b0.day, 1.0, 2.0, 0.5, 1.5)],
                [m.Mt5Bar(datetime(2020, 1, 1), b0.open, b0.high, b0.low, b0.close)], ["not a bar"]):
        with pytest.raises(m.Mt5DemoDeskError):
            m.validate_bars(bad)


def test_roc_features_warm_up_then_match_a_naive_reference():
    bars = _bars(420)
    feats = m.roc_reset_features(bars)
    assert all(f is None for f in feats[:m.READY_BAR]) and all(f is not None for f in feats[m.READY_BAR:])
    C = [b.close for b in bars]
    with localcontext(m._CTX):
        _check_features_against_a_naive_reference(bars, feats, C)


def _check_features_against_a_naive_reference(bars, feats, C):
    ref_sigma = D("0.16") * (D(50) / D(252)).sqrt()
    for i in (219, 260, 333, 419):
        f = feats[i]
        roc = [C[j] / C[j - 50] - 1 for j in range(50, i + 1)]
        win = roc[-252:]
        mean = sum(win) / len(win)
        sigma = (sum((x - mean) ** 2 for x in win) / (len(win) - 1)).sqrt()
        ma = sum(C[i - 199:i + 1]) / 200
        ma_prev = sum(C[i - 219:i - 19]) / 200
        tr = [max(bars[j].high - bars[j].low, abs(bars[j].high - C[j - 1]), abs(bars[j].low - C[j - 1])) for j in range(i - 19, i + 1)]
        rets = [C[j] / C[j - 1] - 1 for j in range(i - 89, i + 1)]
        rm = sum(rets) / 90
        vol = ((sum((x - rm) ** 2 for x in rets) / 89).sqrt()) * D(252).sqrt()
        tol = D("1e-30")
        assert abs(f["roc"] - roc[-1]) < tol and abs(f["peak"] - max(roc[-60:])) < tol and abs(f["ma"] - ma) < tol
        assert f["rising"] is (ma > ma_prev) and abs(f["atr"] - sum(tr) / 20) < tol
        assert abs(f["k"] - sigma / ref_sigma) < tol and abs(f["annual_vol"] - vol) < tol


def test_a_fired_cell_satisfies_every_registered_entry_condition():
    bars = _bars(420)
    feats = m.roc_reset_features(bars)
    seen = 0
    for i in range(m.READY_BAR, len(bars)):
        f = feats[i]
        fires = m._decision_row(bars[i], f)["cells"]
        for cell, hit in zip(m.V1_GRID, fires):
            expected = (f["close"] > f["ma"] and f["rising"] and f["peak"] >= cell[0] * f["k"] and abs(f["roc"]) <= cell[1] * f["k"]
                        and f["k"] > 0 and f["annual_vol"] > 0)
            assert bool(hit) is expected
            seen += hit
    assert seen > 0


def test_there_are_eight_registered_cells():
    assert len(m.V1_GRID) == 8 and len(set(m.V1_GRID)) == 8
    assert {c[2] for c in m.V1_GRID} == {D(3), None} and {c[0] for c in m.V1_GRID} == {D("0.10"), D("0.20")} and {c[1] for c in m.V1_GRID} == {D("0.02"), D("0.05")}


def test_decisions_are_a_pure_prefix_function():
    bars = _bars(420)
    full = m.roc_reset_decisions(bars)
    for k in (230, 300, 419):
        assert m.roc_reset_decisions(bars[:k]) == full[:k]


def test_score_attaches_an_atr_stop_and_exact_lots():
    bars = _bars(420)
    i = _fired_index(bars)
    c = m.Mt5Contract("US500", D(1), D("0.1"), D(1), D(1))
    r = m.score_mt5_roc_reset(bars[:i + 1], c, equity_usd=D(10000))
    assert r["decision"] == "ENTER_LONG" and r["long_only"] is True and r["cells_firing"] >= 1 and len(r["cells"]) == 8
    f = m.roc_reset_features(bars[:i + 1])[-1]
    entry = f["close"]
    stop = m.round_to_tick(entry - 3 * f["atr"], D("0.1"), m.ROUND_FLOOR)
    s = r["sizing"]
    assert s["stop_price"] == stop and stop <= entry - 3 * f["atr"] and stop % D("0.1") == 0 and s["entry_reference"] == entry
    weight = D(r["cells_firing"]) / 8
    assert s["weight"] == weight and s["risk_pct_applied"] == D("0.50") * weight
    budget = D(10000) * D("0.50") * weight / 100
    assert s["lots"] % D("0.01") == 0 and s["lots"] * (entry - stop) <= budget
    assert (s["lots"] + D("0.01")) * (entry - stop) > budget or s["lots"] == c.lot_max
    assert s["stop_distance_pips"] == (entry - stop) / D(1)
    assert s["status"] in ("OK", "BELOW_MIN_LOT")


def test_score_without_a_contract_returns_the_signal_only_and_warmup_is_explicit():
    bars = _bars(420)
    i = _fired_index(bars)
    assert m.score_mt5_roc_reset(bars[:i + 1])["sizing"] is None
    w = m.score_mt5_roc_reset(bars[:100])
    assert w["decision"] == "WARMUP" and w["ready"] is False and w["features"] is None
    with pytest.raises(m.Mt5DemoDeskError):
        m.score_mt5_roc_reset([])
    with pytest.raises(m.Mt5DemoDeskError):
        m.score_mt5_roc_reset(bars[:i + 1], m.Mt5Contract("BTCUSDT", D(1), D("0.1"), D(1), D(1)), equity_usd=D(10000))


def test_v1_proof_passes_and_a_leaky_scorer_is_caught():
    bars = _bars(420)
    ok = m._v1_proof(bars, 270)
    assert ok["invariant"] is True and ok["prefix_sha256"] == ok["truncated_prefix_sha256"] == ok["shuffled_prefix_sha256"]
    assert ok["perturbed_future_rows"] == 149 and len(ok["prefix_sha256"]) == 64

    def peeks_next_close(rows):
        out = m.roc_reset_decisions(rows)
        for i, row in enumerate(out):
            row["next_close"] = rows[i + 1].close if i + 1 < len(rows) else None
        return out

    def global_normaliser(rows):
        top = max(b.close for b in rows)
        return [dict(row, z=rows[i].close / top) for i, row in enumerate(m.roc_reset_decisions(rows))]

    for leaky in (peeks_next_close, global_normaliser):
        bad = m.prove_prefix_causality(leaky, bars, 270, m.perturb_future_bars)
        assert bad["invariant"] is False and not (bad["prefix_sha256"] == bad["truncated_prefix_sha256"] == bad["shuffled_prefix_sha256"])


def test_a_proof_that_changes_nothing_is_vacuous_and_reports_false():
    bars = _bars(420)
    same = m.prove_prefix_causality(m.roc_reset_decisions, bars, 270, lambda rows, cut: list(rows))
    assert same["perturbed_future_rows"] == 0 and same["invariant"] is False
    with pytest.raises(m.Mt5DemoDeskError):
        m.prove_prefix_causality(m.roc_reset_decisions, bars, len(bars) - 1, m.perturb_future_bars)


def test_changing_the_future_changes_no_earlier_decision():
    bars = _bars(420)
    shuffled = m.perturb_future_bars(bars, 300)
    assert m.roc_reset_decisions(shuffled)[:301] == m.roc_reset_decisions(bars)[:301]
    assert m.roc_reset_decisions(shuffled)[301:] != m.roc_reset_decisions(bars)[301:]


def _flat_cost_spell_return(bars, sp):
    with localcontext(m._CTX):
        r = D(1)
        for _, x in m._spell_daily(bars, sp, D(0), D(0)):
            r *= 1 + x
        return r - 1


def test_a_zero_cost_spell_compounds_to_exactly_open_to_open():
    bars = _bars(420)
    feats = m.roc_reset_features(bars)
    spells = []
    for ci in range(8):
        spells += m._cell_spells("US500", bars, feats, ci, 1, 0)
    assert spells
    for sp in spells[:25]:
        assert sp.fill == sp.decision + 1 and sp.exit_fill > sp.fill
        px_out = bars[sp.exit_fill].close if sp.reason == "open_at_end" else bars[sp.exit_fill].open
        with localcontext(m._CTX):
            assert abs(_flat_cost_spell_return(bars, sp) - (px_out / bars[sp.fill].open - 1)) < D("1e-40")


def test_costs_and_financing_reduce_the_spell_return_exactly():
    bars = _bars(420)
    feats = m.roc_reset_features(bars)
    sp = next(s for ci in range(8) for s in m._cell_spells("US500", bars, feats, ci, 1, 0) if s.reason != "open_at_end")
    c = D("10") * m.BP
    r = D(1)
    for _, x in m._spell_daily(bars, sp, D(10), D("0.10")):
        r *= 1 + x
    # entry pays +c on price, exit -c, financing 10%/365 per calendar day held (additive per day, so compounding differs by a hair)
    days = (bars[sp.exit_fill].day - bars[sp.fill].day).days
    approx = bars[sp.exit_fill].open * (1 - c) / (bars[sp.fill].open * (1 + c)) - 1 - D("0.10") * days / 365
    assert abs((r - 1) - approx) < D("0.002")
    assert (r - 1) < _flat_cost_spell_return(bars, sp)


def test_v1_backtest_fills_next_open_and_one_session_late_never_improves_a_zero_cost_fill():
    histories = {"A": _bars(420, 7), "B": _bars(420, 11)}
    base = m.backtest_roc_reset(histories)
    late = m.backtest_roc_reset(histories, delay=1)
    assert base["trades"] > 0 and base["eval_from"] == histories["A"][m.READY_BAR].day
    assert sum(base["trades_by_cell"]) == base["trades"] and sum(base["exit_reasons"].values()) == base["trades"]
    assert set(base["exit_reasons"]) <= {"below_ma200", "roc_stop", "max_hold", "trail_atr", "open_at_end"}
    assert late["trades"] <= base["trades"] + 2
    with pytest.raises(m.Mt5DemoDeskError):
        m.backtest_roc_reset(histories, delay=2)
    with pytest.raises(m.Mt5DemoDeskError):
        m.backtest_roc_reset({})


# --------------------------------------------------------------------------------------------- S1-S3 session desk
def _calendar(n, start=date(2020, 1, 1)):
    return [start + timedelta(days=i) for i in range(n)]


def _drift_rows(days, overnight_bp, intraday_bp, start_px=D(100), swap_bp=None):
    rows, prev = [], start_px
    for d in days:
        o = prev * (1 + D(overnight_bp) * m.BP)
        c = o * (1 + D(intraday_bp) * m.BP)
        rows.append(m.SessionDay(d, o, c, swap_bp))
        prev = c
    return rows


def _book(n=300):
    days = _calendar(n)
    return {"A": _drift_rows(days, 10, -4), "B": _drift_rows(days, 1, 2), "C": _drift_rows(days, -5, 1), "D": _drift_rows(days, 0, 0)}


def test_s2_ranks_by_trailing_overnight_and_shorts_only_a_negative_intraday():
    decs = m.session_decisions(_book())
    assert decs[252]["s2_ranks"] == [] and decs[253]["s2_ranks"] != []
    last = decs[-1]
    assert [r[0] for r in last["s2_ranks"]] == ["A", "B", "D", "C"]
    assert last["s2_long"] == ["A"] and last["s2_short_intraday"] == ["A"]
    flip = dict(_book(), A=_drift_rows(_calendar(300), 10, 4))
    assert m.session_decisions(flip)[-1]["s2_short_intraday"] == []


def test_the_rank_uses_pairs_that_end_the_prior_session():
    book = _book()
    base = m.session_decisions(book)
    rows = list(book["A"])
    mutated_day = 260
    r = rows[mutated_day]
    rows[mutated_day] = m.SessionDay(r.day, r.open * D("0.5"), r.close * D("0.5"))
    other = m.session_decisions(dict(book, A=rows))
    assert other[mutated_day] == base[mutated_day]                   # day D's own open and close are not in day D's rank
    assert other[mutated_day + 1]["s2_ranks"] != base[mutated_day + 1]["s2_ranks"]


def test_s1_financing_is_exact_act_360_on_elapsed_hours():
    days = _calendar(300)
    book = {"A": _drift_rows(days, 10, 0), "B": _drift_rows(days, 3, 0)}
    s1 = m.session_decisions(book, financing_annual=D("0.055"))[-1]["s1"]
    expect = (D("0.055") * (24 - D("6.5")) / (24 * 360) / m.BP).quantize(D("1e-8"))
    a = next(x for x in s1 if x["symbol"] == "A")
    assert a["financing_bp"] == expect and a["round_trip_cost_bp"] == 20
    assert abs(a["overnight_gross_bp"] - 10) < D("0.0001")
    assert abs(a["overnight_net_bp"] - (a["overnight_gross_bp"] - a["financing_bp"] - 20)) < D("1e-6")
    assert a["signal"] == "FLAT"
    cheap = m.session_decisions(book, financing_annual=D("0.055"), side_cost_bp=D("1"))[-1]["s1"]
    assert next(x for x in cheap if x["symbol"] == "A")["signal"] == "LONG_OVERNIGHT"
    assert next(x for x in cheap if x["symbol"] == "B")["signal"] == "FLAT"


def test_a_broker_swap_in_bp_replaces_the_model_rate():
    days = _calendar(300)
    book = {"A": _drift_rows(days, 10, 0, swap_bp=D("-0.7")), "B": _drift_rows(days, 4, 0, swap_bp=D("0.3"))}
    s1 = {x["symbol"]: x for x in m.session_decisions(book)[-1]["s1"]}
    assert s1["A"]["financing_bp"] == D("0.7") and s1["B"]["financing_bp"] == D("-0.3")


def test_a_data_gap_discards_the_trailing_window():
    days = [d for d in _calendar(600) if not (300 <= (d - date(2020, 1, 1)).days <= 310)]
    book = {"A": _drift_rows(days, 10, 0), "B": _drift_rows(days, 4, 0)}
    decs = m.session_decisions(book)
    by_day = {d["day"]: d for d in decs}
    gap_end = date(2020, 1, 1) + timedelta(days=311)
    assert by_day[gap_end]["s1"] == []
    assert by_day[days[-1]]["s1"] != []
    assert all(d["s1"] == [] for d in decs if gap_end <= d["day"] < gap_end + timedelta(days=250))


def test_session_rows_are_validated():
    ok = _drift_rows(_calendar(5), 1, 1)
    for bad in ([ok[1], ok[0]], [m.SessionDay(date(2020, 1, 1), D(0), D(1))], [m.SessionDay(date(2020, 1, 1), 1.0, 1.0)], ["row"]):
        with pytest.raises(m.Mt5DemoDeskError):
            m.session_decisions({"A": bad})
    with pytest.raises(m.Mt5DemoDeskError):
        m.session_decisions({"A": ok}, side_cost_bp=D(-1))


def test_score_session_drift_ignores_rows_after_the_as_of_day():
    book = _book()
    cut = date(2020, 1, 1) + timedelta(days=280)
    a = m.score_mt5_session_drift(book, as_of_day=cut)
    junk = {s: rows[:281] + [m.SessionDay(r.day, r.open * D(9), r.close * D(9)) for r in rows[281:]] for s, rows in book.items()}
    assert m.score_mt5_session_drift(junk, as_of_day=cut) == a
    assert a["as_of_day"] == cut and a["s2"]["long_overnight"] == ["A"] and a["s3"] is None
    with pytest.raises(m.Mt5DemoDeskError):
        m.score_mt5_session_drift(book, as_of_day="2020-10-01")


def test_session_proof_passes_and_a_peeking_session_scorer_is_caught(monkeypatch):
    book = _book()
    cut = date(2020, 1, 1) + timedelta(days=270)
    ok = m.prove_session_causality(book, cut)
    assert ok["invariant"] is True and ok["perturbed_future_rows"] > 0
    real = m.session_decisions

    def leaky(history, **kw):
        out = real(history, **kw)
        for d in out:
            future = [r for rows in history.values() for r in rows if r.day > d["day"]]
            d["peek"] = future[0].open if future else None
        return out

    monkeypatch.setattr(m, "session_decisions", leaky)
    bad = m.prove_session_causality(book, cut)
    assert bad["invariant"] is False


def _hours(start, n, step_bp=1):
    out, px, t = [], D(2000), start
    for _ in range(n):
        o = px
        px = px * (1 + D(step_bp) * m.BP)
        out.append(m.HourBar(t, o, px))
        t += timedelta(hours=1)
    return out


def test_session_labels_follow_each_venues_own_daylight_saving_clock():
    L = lambda y, mo, d, h: m.session_label(datetime(y, mo, d, h, tzinfo=UTC))
    assert L(2026, 7, 15, 0) == "TOKYO" and L(2026, 7, 15, 5) == "TOKYO" and L(2026, 7, 15, 6) == "OFF"      # Tokyo ends 15:30 JST = 06:30Z
    assert L(2026, 7, 15, 7) == "LONDON" and L(2026, 7, 15, 8) == "LONDON"       # London opens 08:00 BST = 07:00Z in summer
    assert L(2026, 12, 15, 7) == "OFF" and L(2026, 12, 15, 8) == "LONDON"        # ... and 08:00 GMT = 08:00Z in winter
    assert L(2026, 7, 15, 13) == "US"                # midpoint 13:30Z = 09:30 EDT: the US open
    assert L(2026, 12, 15, 13) == "LONDON"           # midpoint 13:30Z = 08:30 EST: before the US open
    assert L(2026, 12, 15, 14) == "US"               # 09:30 EST
    assert L(2026, 12, 15, 21) == "OFF" and L(2026, 7, 15, 20) == "OFF"
    assert L(2026, 7, 18, 14) == "OFF"               # Saturday
    with pytest.raises(m.Mt5DemoDeskError):
        m.session_label(datetime(2026, 7, 15, 13))


def test_s3_selects_a_window_only_from_earlier_window_days():
    rows = []
    for k in range(200):
        day = datetime(2025, 1, 6, tzinfo=UTC) + timedelta(days=k)
        if day.weekday() >= 5:
            continue
        rows += [m.HourBar(day + timedelta(hours=h), D(2000), D(2000) * (1 + D(3) * m.BP)) for h in range(0, 7)]
    decs = m.session_window_decisions(rows)
    tokyo = [d for d in decs if d["window"] == "TOKYO"]
    assert all(d["selected"] is False for d in tokyo if d["prior_n"] < m.S3_MIN_OBS)
    assert all(d["prior_n"] <= m.S3_LOOKBACK for d in tokyo)
    assert tokyo[0]["prior_n"] == 0
    noisy = [m.HourBar(r.start, r.open, r.close * (1 + D(int(i % 5) - 2) * m.BP)) for i, r in enumerate(rows)]
    assert any(d["t"] is not None for d in m.session_window_decisions(noisy))
    # mutating a window-day's own bars never moves that day's selection: it is decided from earlier days only
    k = next(i for i, d in enumerate(decs) if d["window"] == "TOKYO" and d["prior_n"] >= m.S3_MIN_OBS)
    day = tokyo[[i for i, d in enumerate(tokyo) if d["day"] == decs[k]["day"]][0]]["day"]
    mutated = [m.HourBar(r.start, r.open, r.close * D("1.5")) if r.start.date() == day else r for r in rows]
    after = {(d["day"], d["window"]): d for d in m.session_window_decisions(mutated)}
    before = {(d["day"], d["window"]): d for d in decs}
    assert after[(day, "TOKYO")]["selected"] == before[(day, "TOKYO")]["selected"]
    assert after[(day, "TOKYO")]["prior_mean_bp"] == before[(day, "TOKYO")]["prior_mean_bp"]


def test_hours_proof_passes_and_the_cut_never_splits_a_day():
    hours = _hours(datetime(2025, 1, 6, tzinfo=UTC), 24 * 140)
    proof = m.prove_hours_causality(hours, 24 * 100 + 5)
    assert proof["invariant"] is True and proof["cut_index"] % 24 == 23 and proof["perturbed_future_rows"] > 0


# --------------------------------------------------------------------------------------------- cfd_triple_swap
WED = date(2026, 7, 1)        # a Wednesday, US daylight time
WED_STD = date(2026, 12, 2)   # a Wednesday, US standard time


def _obs(contract=None, day=WED, bid="1.10000", ask="1.10002", swap_long="40", swap_short="-60", mult=3, mins=5, symbol_contract=None):
    roll = m.wednesday_rollover_utc(day)
    at = roll - timedelta(minutes=mins)
    c = contract or m.Mt5Contract("EURUSD", D(100000), D("0.00001"), D("0.0001"), D(1), commission_usd_per_side=D("3.50"))
    return m.CarryObservation(c, D(bid), D(ask), at - timedelta(seconds=3), roll, at - timedelta(hours=2), mult, D(swap_long), D(swap_short)), at


def test_the_wednesday_rollover_is_17_new_york_in_both_clock_regimes():
    assert m.wednesday_rollover_utc(WED) == datetime(2026, 7, 1, 21, 0, tzinfo=UTC)
    assert m.wednesday_rollover_utc(WED_STD) == datetime(2026, 12, 2, 22, 0, tzinfo=UTC)
    assert m.wednesday_rollover_utc(date(2026, 7, 2)) is None and m.wednesday_rollover_utc(date(2026, 7, 3)) is None
    assert m.wednesday_rollover_utc("2026-07-01") is None


def test_a_carry_candidate_matches_the_hand_calculation():
    o, at = _obs()
    out = m.score_mt5_triple_swap([o], as_of=at, equity_usd=D(10000))
    assert out["skipped"] == [] and [c["legs"][0]["side"] for c in out["candidates"]] == ["long"]     # the short side pays -60 x 3
    leg = out["candidates"][0]["legs"][0]
    # mid 1.10001; slip 0.000110001; ask fill ceil(1.100130001)=1.10014, bid fill floor(1.099889999)=1.09988 -> 26.00 USD a lot
    # commission 7.00; adverse 5 bp of 110,001 = 55.0005; swap 3 x 40 = 120 -> net 31.9995 a lot
    # stop loss a lot: 110,001 x 50 bp = 550.005 + 26 + 7 = 583.005; budget 50 -> 0.0857 -> 0.08 lots
    assert leg["lots"] == D("0.08") and leg["swap_usd"] == D("9.60") and leg["price_cost_usd"] == D("2.08") and leg["commission_usd"] == D("0.56")
    assert leg["adverse_reserve_usd"] == D("4.40004") and leg["net_usd"] == D("0.08") * D("31.9995") and leg["stop_loss_usd"] == D("0.08") * D("583.005")
    assert leg["notional_usd"] == D("0.08") * D("110001")


def test_the_carry_test_is_strictly_greater_than_cost():
    zero_net = D("88.0005") / 3                      # 3 x swap == 26 + 7 + 55.0005 exactly
    for swap, expect in ((zero_net - D("0.0001"), False), (zero_net, False), (zero_net + D("0.0001"), True)):
        o, at = _obs(swap_long=str(swap.quantize(D("0.0000000001"))))
        # quantised swap keeps the equality exact at zero_net = 29.3335
        assert bool(m.score_mt5_triple_swap([o], as_of=at, equity_usd=D(10000))["candidates"]) is expect


def test_standard_time_wednesday_uses_the_22_utc_rollover():
    o, at = _obs(day=WED_STD)
    assert at == datetime(2026, 12, 2, 21, 55, tzinfo=UTC)
    assert m.score_mt5_triple_swap([o], as_of=at, equity_usd=D(10000))["candidates"]


def test_non_wednesday_low_multiplier_and_out_of_window_are_skipped_not_guessed():
    tue_roll = datetime(2026, 6, 30, 21, 0, tzinfo=UTC)
    c = _obs()[0].contract
    tue = m.CarryObservation(c, D("1.1"), D("1.10002"), tue_roll - timedelta(minutes=5, seconds=3), tue_roll, tue_roll - timedelta(hours=3), 1, D(40), D(-60))
    res = m.score_mt5_triple_swap([tue], as_of=tue_roll - timedelta(minutes=5), equity_usd=D(10000))
    assert res["candidates"] == [] and res["skipped"] == [{"symbol": "EURUSD", "reason": "NOT_WEDNESDAY_ROLLOVER"}]
    one, at = _obs(mult=1)
    assert m.score_mt5_triple_swap([one], as_of=at, equity_usd=D(10000))["skipped"][0]["reason"] == "MULTIPLIER_NOT_ELEVATED"
    early, at = _obs(mins=16)
    assert m.score_mt5_triple_swap([early], as_of=at, equity_usd=D(10000))["skipped"][0]["reason"] == "OUTSIDE_15_MIN_ENTRY_WINDOW"
    zero, at = _obs(mult=0)
    assert m.score_mt5_triple_swap([zero], as_of=at, equity_usd=D(10000))["candidates"] == []


@pytest.mark.parametrize("what", ["stale_quote", "future_quote", "old_terms", "future_terms", "naive_time", "bad_multiplier", "off_tick", "crossed",
                                  "float_swap", "duplicate", "bad_equity", "bad_contract", "friday_rollover", "wrong_clock"])
def test_carry_inputs_are_validated_and_fail_closed(what):
    o, at = _obs()
    c = o.contract
    kw = {}
    obs = [o]
    if what == "stale_quote":
        obs = [m.CarryObservation(c, o.bid, o.ask, at - timedelta(seconds=31), o.rollover_at, o.known_at, 3, o.swap_long_usd_per_lot, o.swap_short_usd_per_lot)]
    elif what == "future_quote":
        obs = [m.CarryObservation(c, o.bid, o.ask, at + timedelta(seconds=1), o.rollover_at, o.known_at, 3, o.swap_long_usd_per_lot, o.swap_short_usd_per_lot)]
    elif what == "old_terms":
        obs = [m.CarryObservation(c, o.bid, o.ask, o.quote_at, o.rollover_at, at - timedelta(hours=25), 3, o.swap_long_usd_per_lot, o.swap_short_usd_per_lot)]
    elif what == "future_terms":
        obs = [m.CarryObservation(c, o.bid, o.ask, o.quote_at, o.rollover_at, at + timedelta(minutes=1), 3, o.swap_long_usd_per_lot, o.swap_short_usd_per_lot)]
    elif what == "naive_time":
        obs = [m.CarryObservation(c, o.bid, o.ask, datetime(2026, 7, 1, 20, 56), o.rollover_at, o.known_at, 3, o.swap_long_usd_per_lot, o.swap_short_usd_per_lot)]
    elif what == "bad_multiplier":
        obs = [m.CarryObservation(c, o.bid, o.ask, o.quote_at, o.rollover_at, o.known_at, 8, o.swap_long_usd_per_lot, o.swap_short_usd_per_lot)]
    elif what == "off_tick":
        obs = [m.CarryObservation(c, D("1.100001"), o.ask, o.quote_at, o.rollover_at, o.known_at, 3, o.swap_long_usd_per_lot, o.swap_short_usd_per_lot)]
    elif what == "crossed":
        obs = [m.CarryObservation(c, D("1.10005"), D("1.10002"), o.quote_at, o.rollover_at, o.known_at, 3, o.swap_long_usd_per_lot, o.swap_short_usd_per_lot)]
    elif what == "float_swap":
        obs = [m.CarryObservation(c, o.bid, o.ask, o.quote_at, o.rollover_at, o.known_at, 3, 40.0, o.swap_short_usd_per_lot)]
    elif what == "duplicate":
        obs = [o, o]
    elif what == "bad_equity":
        kw["equity_usd"] = D(0)
    elif what == "bad_contract":
        obs = [m.CarryObservation(m.Mt5Contract("BTCUSDT", D(1), D("0.1"), D(1), D(1)), o.bid, o.ask, o.quote_at, o.rollover_at, o.known_at, 3, D(1), D(1))]
    elif what == "friday_rollover":
        fri = datetime(2026, 7, 3, 21, 0, tzinfo=UTC)
        obs = [m.CarryObservation(c, o.bid, o.ask, fri - timedelta(minutes=5, seconds=3), fri, fri - timedelta(hours=2), 3, D(40), D(-60))]
        at = fri - timedelta(minutes=5)
    elif what == "wrong_clock":
        wrong = datetime(2026, 7, 1, 22, 0, tzinfo=UTC)           # 18:00 New York in daylight time: not the 17:00 rollover
        obs = [m.CarryObservation(c, o.bid, o.ask, wrong - timedelta(minutes=5, seconds=3), wrong, wrong - timedelta(hours=2), 3, D(40), D(-60))]
        at = wrong - timedelta(minutes=5)
    args = dict(as_of=at, equity_usd=D(10000))
    args.update(kw)
    if what == "friday_rollover":
        # a Friday rollover is a valid weekday rollover but not Wednesday: skipped, never a candidate
        res = m.score_mt5_triple_swap(obs, **args)
        assert res["candidates"] == [] and res["skipped"][0]["reason"] == "NOT_WEDNESDAY_ROLLOVER"
        return
    with pytest.raises(m.Mt5DemoDeskError):
        m.score_mt5_triple_swap(obs, **args)


def _gbp(**kw):
    c = m.Mt5Contract("GBPUSD", D(100000), D("0.00001"), D("0.0001"), D(1), commission_usd_per_side=D("3.50"))
    return _obs(contract=c, bid=kw.pop("bid", "1.30000"), ask=kw.pop("ask", "1.30002"), **kw)


def test_a_pair_hedge_charges_both_legs_and_matches_notional():
    eu, at = _obs(swap_long="40", swap_short="-60")
    gb, _ = _gbp(swap_long="-70", swap_short="55")
    res = m.score_mt5_triple_swap([eu, gb], as_of=at, equity_usd=D(100000), hedge_pairs=[("EURUSD", "GBPUSD")])
    pair = next(c for c in res["candidates"] if c["kind"] == "PAIR_HEDGED")
    a, b = pair["legs"]
    assert (a["symbol"], a["side"], b["symbol"], b["side"]) == ("EURUSD", "long", "GBPUSD", "short")
    big, small = max(a["notional_usd"], b["notional_usd"]), min(a["notional_usd"], b["notional_usd"])
    assert pair["residual_notional_usd"] == big - small and big - small <= big * D("0.05")
    assert pair["net_usd"] == a["net_usd"] + b["net_usd"] and a["adverse_reserve_usd"] > 0 and b["adverse_reserve_usd"] > 0
    assert a["lots"] % D("0.01") == 0 and b["lots"] % D("0.01") == 0 and a["lots"] <= D("0.25") and b["lots"] <= D("0.25")
    assert [c["net_usd"] for c in res["candidates"]] == sorted((c["net_usd"] for c in res["candidates"]), reverse=True)


def test_a_pair_that_loses_after_costs_or_cannot_match_is_dropped():
    eu, at = _obs(swap_long="5", swap_short="-60")
    gb, _ = _gbp(swap_long="-70", swap_short="5")
    res = m.score_mt5_triple_swap([eu, gb], as_of=at, equity_usd=D(100000), hedge_pairs=[("EURUSD", "GBPUSD")])
    assert all(c["kind"] != "PAIR_HEDGED" for c in res["candidates"])


@pytest.mark.parametrize("pair", [("EURUSD", "USDJPY"), ("EURUSD", "EURUSD"), ("XAUUSD", "EURUSD"), ("EURUSD", "XAGUSD"), ("US500", "USTEC"),
                                  ("BTCUSDT", "ETHUSDT"), ("EURUSD", "AUDNZD")])
def test_a_hedge_pair_must_be_correlated_fx_or_gold_silver(pair):
    eu, at = _obs()
    gb, _ = _gbp()
    with pytest.raises(m.Mt5DemoDeskError):
        m.score_mt5_triple_swap([eu, gb], as_of=at, equity_usd=D(10000), hedge_pairs=[pair])


def test_a_hedge_leg_must_be_observed_and_gold_silver_is_allowed():
    eu, at = _obs()
    with pytest.raises(m.Mt5DemoDeskError):
        m.score_mt5_triple_swap([eu], as_of=at, equity_usd=D(10000), hedge_pairs=[("EURUSD", "GBPUSD")])
    xau = m.Mt5Contract("XAUUSD", D(100), D("0.01"), D("0.10"), D(1), commission_usd_per_side=D("3.50"))
    xag = m.Mt5Contract("XAGUSD", D(5000), D("0.001"), D("0.01"), D(1), commission_usd_per_side=D("3.50"))
    gold, at = _obs(contract=xau, bid="2000.00", ask="2000.20", swap_long="250", swap_short="-300")
    silver, _ = _obs(contract=xag, bid="40.000", ask="40.010", swap_long="-300", swap_short="260")
    res = m.score_mt5_triple_swap([gold, silver], as_of=at, equity_usd=D(100000), hedge_pairs=[("XAUUSD", "XAGUSD")])
    assert all(c["kind"] in ("SINGLE", "PAIR_HEDGED") for c in res["candidates"])
    assert m._fx_relation_ok("XAUUSD", "XAGUSD") and m._fx_relation_ok("XAGUSD", "XAUUSD")


def _frames(n=12):
    return m._synthetic_frames(n)


def test_triple_swap_series_buffer_reads_only_the_past():
    frames = _frames(20)
    decs = m.triple_swap_decisions(frames)
    assert [d["adverse_bp"] for d in decs][:3] == [D(5), D(5), D(5)]
    spiked = [m.CarryFrame(f.as_of, f.observations, f.equity_usd, f.hedge_pairs, D(300) if i == 6 else f.prior_overnight_move_bp) for i, f in enumerate(frames)]
    after = m.triple_swap_decisions(spiked)
    assert [d["adverse_bp"] for d in after[:6]] == [d["adverse_bp"] for d in decs[:6]]
    assert after[6]["adverse_bp"] == D(300) and after[7]["adverse_bp"] == D(300)
    assert after[6]["candidates"] != decs[6]["candidates"] or decs[6]["candidates"] == []
    assert after[6 + m.TRIPLE_BUFFER_HISTORY]["adverse_bp"] < D(300)


def test_triple_swap_proof_passes_and_a_peeking_scorer_is_caught():
    frames = _frames()
    ok = m.prove_prefix_causality(m.triple_swap_decisions, frames, 7, m.perturb_future_frames)
    assert ok["invariant"] is True and ok["perturbed_future_rows"] == 4

    def peeks(rows):
        out = m.triple_swap_decisions(rows)
        for i, d in enumerate(out):
            d["tomorrow_move"] = rows[i + 1].prior_overnight_move_bp if i + 1 < len(rows) else None
        return out

    bad = m.prove_prefix_causality(peeks, frames, 7, m.perturb_future_frames)
    assert bad["invariant"] is False
    with pytest.raises(m.Mt5DemoDeskError):
        m.triple_swap_decisions([frames[1], frames[0]])


# --------------------------------------------------------------------------------------------- loaders: sealed rows stay unread
def _write_etf(root: Path, name: str, rows: list[str]):
    folder = root / "etf_live"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}_D1.csv").write_text("time,open,high,low,close,volume\n" + "\n".join(rows) + "\n", encoding="utf-8")


def test_the_loader_never_parses_a_sealed_row(tmp_path):
    _write_etf(tmp_path, "SPY", ["2018-12-28,100,101,99,100.5,1000", "2018-12-31,100.5,101,100,100.7,1000",
                                 "2019-01-02,GARBAGE,GARBAGE,GARBAGE,GARBAGE,GARBAGE", "2026-01-02,not,a,number,at,all"])
    got = m.load_etf_proxy(tmp_path, "SPY")
    assert [b.day for b in got["bars"]] == [date(2018, 12, 28), date(2018, 12, 31)]
    assert got["sealed_rows_skipped"] == 2 and got["rows_dropped"] == 0 and len(got["sha256"]) == 64


def test_the_loader_applies_the_roc_reset_bar_hygiene(tmp_path):
    _write_etf(tmp_path, "GLD", [
        "2018-01-02,100,101,99,100.5,1000",
        "2018-01-03,100,101,99,10950000.0,1000",       # volume written into the close: no bar
        "2018-01-04,100,101,99,100.5,0",              # zero traded volume: no bar
        "2018-01-05,100,100.2,99,100.4,1000",         # open above the high by a hair: range widened, bar kept
        "2018-01-08,0,101,99,100.5,1000",             # a zero price: no bar
        "2018-01-09,100,101,99,100.5,1000",
        "2018-01-09,100,101,99,100.5,1000"])          # duplicate day: no bar
    got = m.load_etf_proxy(tmp_path, "GLD")
    assert [b.day.day for b in got["bars"]] == [2, 5, 9]
    assert got["rows_dropped"] == 4 and got["ranges_widened"] == 1
    _write_etf(tmp_path, "QQQ", ["2018-01-02,100.3,100.2,99,100.1,1000", "2018-01-03,100,101,99,100.5,1000"])
    assert m.load_etf_proxy(tmp_path, "QQQ")["ranges_widened"] == 1


def test_an_inverted_proxy_swaps_high_and_low_and_stays_valid(tmp_path):
    _write_etf(tmp_path, "FXY", ["2018-01-02,90,91,89,90.5,1000", "2018-01-03,90.5,92,90,91,1000"])
    got = m.load_etf_proxy(tmp_path, "FXY", inverted=True)
    b = got["bars"][0]
    assert b.high == (D(1) / D(89)).quantize(D("1e-12")) and b.low == (D(1) / D(91)).quantize(D("1e-12")) and b.high >= max(b.open, b.close)


def test_missing_data_dir_degrades_to_a_labelled_snapshot_not_a_crash(tmp_path):
    assert m.resolve_data_dir(tmp_path) is None
    doc = m.build_mt5_demo_desk_snapshot(data_dir=tmp_path, now_ms=1)
    assert doc["data"] == {"status": "NO_LOCAL_DATA"} and doc["v1_roc_reset"] == {"status": "NOT_SCORED_NO_LOCAL_DATA"}
    assert doc["causality"]["source"] == "SYNTHETIC_FIXTURE" and doc["causality"]["v1"]["invariant"] is True and doc["causality"]["triple_swap"]["invariant"] is True
    assert m.verify_mt5_demo_desk_snapshot(doc)


# --------------------------------------------------------------------------------------------- snapshot
@pytest.fixture(scope="module")
def synth_snapshot(tmp_path_factory):
    return m.build_mt5_demo_desk_snapshot(data_dir=tmp_path_factory.mktemp("nodata"), now_ms=1_764_460_800_000)


def _walk(o, path=()):
    yield path, o
    if isinstance(o, dict):
        for k, v in o.items():
            yield from _walk(v, path + (k,))
    elif isinstance(o, list):
        for i, v in enumerate(o):
            yield from _walk(v, path + (i,))


def test_snapshot_is_zero_float_demo_only_and_deterministic(synth_snapshot, tmp_path):
    doc = synth_snapshot
    assert doc["schema"] == m.SCHEMA and doc["generated_at_ms_pc"] == 1_764_460_800_000
    assert doc["mt5_demo_only"] is True and doc["mt5_live_execution_blocked"] is True and doc["paper_shadow_only"] is True
    assert doc["live_order_capable"] is False and doc["promotion_claim"] == "NONE" and doc["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert doc["preset"]["magic_number"] == 22041 and doc["preset"]["max_risk_per_trade_pct"] == "0.5" and doc["preset"]["lot_step"] == "0.01"
    assert not any(isinstance(v, float) for _, v in _walk(doc))
    again = m.build_mt5_demo_desk_snapshot(data_dir=tmp_path, now_ms=1_764_460_800_000)
    assert again["snapshot_sha256"] == doc["snapshot_sha256"] and json.dumps(again, sort_keys=True) == json.dumps(doc, sort_keys=True)
    assert m.verify_mt5_demo_desk_snapshot(json.loads(json.dumps(doc)))


def test_snapshot_is_viewer_safe(synth_snapshot, tmp_path):
    state = tmp_path / "state"
    (state / "mt5_demo").mkdir(parents=True)
    (state / "mt5_demo" / "account.json").write_text(json.dumps({"trade_mode": "DEMO", "is_demo": True, "server": "ICMarketsSC-Demo", "login": 123456789}))
    doc = m.build_mt5_demo_desk_snapshot(data_dir=tmp_path, state_dir=state, now_ms=5)
    text = json.dumps(doc)
    for needle in ("ICMarketsSC", "123456789", "C:\\\\", "/Users/", "http://", "https://", "0x", "password", "token"):
        assert needle not in text, needle
    assert doc["account_gate"] == {"status": "DEMO_VERIFIED", "reason_code": "OK"} and doc["halt_marker_present"] is False


def test_the_snapshot_gate_reports_a_live_account_and_a_halt_marker(tmp_path):
    state = tmp_path / "state"
    (state / "mt5_demo").mkdir(parents=True)
    acct = state / "mt5_demo" / "account.json"
    cases = [({"trade_mode": "REAL", "is_demo": False, "server": "ICMarketsSC-Live05"}, "MT5_NOT_DEMO_MODE"),
             ({"trade_mode": "DEMO", "is_demo": True, "server": "ICMarketsSC-Live05"}, "MT5_SERVER_NOT_DEMO"),
             ({"trade_mode": "DEMO", "is_demo": True, "server": "ICMarketsSC-Demo-Live05"}, "MT5_SERVER_LIVE_TOKEN"),
             ({"trade_mode": "DEMO", "is_demo": True, "server": "MetaQuotes-Demo"}, "MT5_SERVER_NOT_IC_MARKETS"),
             ({"trade_mode": "DEMO"}, "MT5_IS_DEMO_FLAG")]
    for descriptor, code in cases:
        acct.write_text(json.dumps(descriptor))
        gate = m.build_mt5_demo_desk_snapshot(data_dir=tmp_path, state_dir=state, now_ms=5)["account_gate"]
        assert gate == {"status": "BLOCKED_NOT_DEMO", "reason_code": code}
    acct.write_text("{not json")
    assert m.build_mt5_demo_desk_snapshot(data_dir=tmp_path, state_dir=state, now_ms=5)["account_gate"]["reason_code"] == "MT5_ACCOUNT_UNREADABLE"
    acct.unlink()
    (state / "mt5_demo" / "HALT").write_text("")
    doc = m.build_mt5_demo_desk_snapshot(data_dir=tmp_path, state_dir=state, now_ms=5)
    assert doc["account_gate"]["status"] == "NO_ACCOUNT_OBSERVATION" and doc["halt_marker_present"] is True
    assert m.build_mt5_demo_desk_snapshot(data_dir=tmp_path, now_ms=5)["halt_marker_present"] is None


def test_snapshot_rejects_a_bad_clock():
    for bad in (-1, 1.5, "1", True, None.__class__):
        with pytest.raises(m.Mt5DemoDeskError):
            m.build_mt5_demo_desk_snapshot(now_ms=bad)


def _resign(doc):
    body = {k: v for k, v in doc.items() if k != "snapshot_sha256"}
    doc["snapshot_sha256"] = __import__("hashlib").sha256(m._canonical(body).encode("ascii")).hexdigest()
    return doc


def test_a_tampered_snapshot_is_rejected(synth_snapshot):
    good = json.loads(json.dumps(synth_snapshot))
    assert m.verify_mt5_demo_desk_snapshot(good)
    for path, value in list(_walk(good)):
        if path in ((), ("snapshot_sha256",)) or not path:
            continue
        if isinstance(value, (dict, list)):
            continue
        mutated = json.loads(json.dumps(good))
        node = mutated
        for step in path[:-1]:
            node = node[step]
        node[path[-1]] = ("x" if value is None else (not value) if isinstance(value, bool) else value + 1 if isinstance(value, int) else value + "x")
        assert m.verify_mt5_demo_desk_snapshot(mutated) is False, path


def test_flipping_a_safety_flag_is_rejected_even_when_the_hash_is_recomputed(synth_snapshot):
    for key, value in (("mt5_demo_only", False), ("mt5_live_execution_blocked", False), ("paper_shadow_only", False), ("live_order_capable", True),
                       ("schema", "apex.mt5_demo_desk.v2")):
        doc = json.loads(json.dumps(synth_snapshot))
        doc[key] = value
        assert m.verify_mt5_demo_desk_snapshot(_resign(doc)) is False, key


def test_a_float_or_a_missing_hash_or_a_wrong_shape_is_rejected(synth_snapshot):
    doc = json.loads(json.dumps(synth_snapshot))
    doc["generated_at_ms_pc"] = 1.5
    assert m.verify_mt5_demo_desk_snapshot(_resign(doc)) is False
    doc = json.loads(json.dumps(synth_snapshot))
    del doc["snapshot_sha256"]
    assert m.verify_mt5_demo_desk_snapshot(doc) is False
    for bad in (None, [], "doc", 7, {}, {"schema": m.SCHEMA}):
        assert m.verify_mt5_demo_desk_snapshot(bad) is False
    doc = json.loads(json.dumps(synth_snapshot))
    doc["snapshot_sha256"] = doc["snapshot_sha256"].upper()
    assert m.verify_mt5_demo_desk_snapshot(doc) is False
    doc = json.loads(json.dumps(synth_snapshot))
    doc["extra"] = "added"
    assert m.verify_mt5_demo_desk_snapshot(doc) is False


def test_the_wire_form_refuses_floats_and_unknown_types():
    for bad in (1.5, float("nan"), D("NaN"), D("Infinity"), object(), {1, 2}, b"x"):
        with pytest.raises(TypeError):
            m._wire({"x": bad})
    assert m._wire({"d": D("1.2300"), "z": D("0.000"), "i": 5, "b": True, "n": None, "t": (D(1), D(2))}) == {"d": "1.23", "z": "0", "i": 5, "b": True, "n": None, "t": ["1", "2"]}
    assert m._wire(date(2026, 1, 2)) == "2026-01-02" and m._wire(datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)) == "2026-01-02T03:04:05Z"


def test_cli_snapshot_and_verify_round_trip(tmp_path, capsys):
    out = tmp_path / "snap.json"
    assert m.main(["snapshot", "--data-dir", str(tmp_path), "--out", str(out)]) == 0
    assert m.main(["verify", str(out)]) == 0 and "VERIFIED" in capsys.readouterr().out
    doc = json.loads(out.read_text())
    doc["promotion_claim"] = "PROMOTED"
    out.write_text(json.dumps(doc))
    assert m.main(["verify", str(out)]) == 1 and "REJECTED" in capsys.readouterr().out


# --------------------------------------------------------------------------------------------- real local data (skipped where none exists)
@pytest.fixture(scope="module")
def real_snapshot():
    return m.build_mt5_demo_desk_snapshot(now_ms=1_764_460_800_000)


@needs_data
def test_real_snapshot_reads_nothing_at_or_after_the_seal(real_snapshot):
    doc = real_snapshot
    assert doc["data"]["status"] == "LOCAL_REAL_PROXY" and doc["sealed"]["rows_read_at_or_after_seal"] == 0
    for p in doc["data"]["proxies"]:
        assert p["last"] < "2019-01-01" and p["sealed_rows_skipped"] > 0 and p["bars"] > 2000 and len(p["sha256"]) == 64
    assert {u["symbol"] for u in doc["data"]["unmapped"]} == {"DE40", "GBPUSD", "US30"}
    assert doc["data"]["gold_hours"]["sealed_rows_skipped"] > 0
    assert m.verify_mt5_demo_desk_snapshot(doc)
    assert not any(isinstance(v, float) for _, v in _walk(doc))


@needs_data
def test_real_proofs_pass_and_results_are_diagnostic_only(real_snapshot):
    doc = real_snapshot
    for name in ("v1", "s1_s2", "s3", "triple_swap"):
        assert doc["causality"][name]["invariant"] is True, name
    v1 = doc["v1_roc_reset"]
    assert v1["status"] == "DEV_DIAGNOSTIC_ETF_PROXY" and v1["base"]["trades"] > 0 and doc["promotion_claim"] == "NONE"
    assert v1["dev_bar"]["dev_bar_passed"] is all(v1["dev_bar"]["checks"].values())
    assert (v1["dev_bar"]["verdict"] == "DEV_BAR_FAILED") is (not v1["dev_bar"]["dev_bar_passed"])
    assert doc["triple_swap"]["status"] == "NOT_SCORED_NO_LOCAL_SWAP_LEDGER"
    assert "holdout" in v1["dev_bar"]["not_run_here"]


@needs_data
def test_real_proxy_bars_are_valid_and_the_inverted_pair_is_dollar_yen():
    fxy = m.load_etf_proxy(DATA, "FXY", inverted=True)["bars"]
    raw = m.load_etf_proxy(DATA, "FXY")["bars"]
    assert len(fxy) == len(raw) and 60 < 1 / fxy[-1].close < 160 + 1000
    m.validate_bars(fxy)
    for sym, etf, inv in m.PROXIES:
        bars = m.load_etf_proxy(DATA, etf, inverted=inv)["bars"]
        assert bars[-1].day < m.ETF_SEAL_FROM

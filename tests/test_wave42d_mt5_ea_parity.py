"""Wave 42-D: the MQL5 Expert Advisor twin of apex/mt5_demo_desk.py. Static safety checks plus 1-to-1 parameter parity.

mt5/APEX_Demo_ROC_Session_TripleSwap.mq5 is the one executor for mt5/sets/APEX_Demo_ROC_Session_TripleSwap.set. Nothing here runs MetaTrader: the EA
source is parsed (comments and string literals neutralised, so a brace inside a JSON string cannot fool a counter) and checked against the preset
(UTF-16), the Python desk module and the tester config. The EA also carries known-answer tables generated from the Python module and refuses to
start unless its own MQL5 code reproduces them; every table is re-derived here from the Python module, so a drift on either side fails this file.
"""
from __future__ import annotations

import codecs
import hashlib
import itertools
import math
import re
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from decimal import Decimal as D
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from apex import mt5_demo_desk as m

ROOT = Path(__file__).resolve().parents[1]
EA = ROOT / "mt5" / "APEX_Demo_ROC_Session_TripleSwap.mq5"
PRESET = ROOT / "mt5" / "sets" / "APEX_Demo_ROC_Session_TripleSwap.set"
INI = ROOT / "mt5" / "tester" / "apex_demo_parity_week.ini"
GOLDSAR_INI = ROOT / "mt5" / "tester" / "parity_week.ini"
DESK = ROOT / "apex" / "mt5_demo_desk.py"
RUNBOOK = ROOT / "docs" / "MT5_DEMO_GOLIVE_RUNBOOK.md"
NY = ZoneInfo("America/New_York")

EA_ONLY_INPUTS = {"RequireICMarketsDemoServer", "DryRunSignalJournalOnly", "CommissionUsdPerLotPerSide", "SessionSideCostBp", "SessionFinancingAnnualPct"}


# ----------------------------------------------------------------------------------------------------------------- source views
_TOKEN = re.compile(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'', re.S)


def _views(src: str) -> tuple[str, str]:
    """Two same-length views of the source. S: comments blanked, literals intact. B: comments blanked and every literal's interior replaced by
    underscores, so braces, parentheses and keywords inside a string cannot be mistaken for code."""
    def comment_blank(match: re.Match) -> str:
        return re.sub(r"[^\n]", " ", match.group(0))

    def literal_blank(match: re.Match) -> str:
        text = match.group(0)
        if text.startswith(("//", "/*")):
            return comment_blank(match)
        return text[0] + "_" * (len(text) - 2) + text[-1]

    def comment_only(match: re.Match) -> str:
        text = match.group(0)
        return comment_blank(match) if text.startswith(("//", "/*")) else text

    return _TOKEN.sub(comment_only, src), _TOKEN.sub(literal_blank, src)


SRC = EA.read_text(encoding="ascii")
S, B = _views(SRC)
assert len(S) == len(B)


def body_of(name: str) -> str:
    """The body (S view) of the top-level function `name`: found and brace-matched on the literal-blanked view B."""
    found = re.search(rf"(?m)^[A-Za-z_][\w \t\*&<>\[\]]*?\b{name}\s*\([^;{{}}]*\)\s*\{{", B)
    assert found, f"function {name} not found"
    start = found.end() - 1
    depth = 0
    for i in range(start, len(B)):
        depth += (B[i] == "{") - (B[i] == "}")
        if depth == 0:
            return S[start:i + 1]
    raise AssertionError(f"unbalanced body for {name}")


def inputs() -> dict[str, tuple[str, object]]:
    rows = re.findall(r'(?m)^\s*input\s+(?!group\b)(bool|int|long|double|string)\s+(\w+)\s*=\s*("[^"\n]*"|[^;\n]+?)\s*;', S)
    out: dict[str, tuple[str, object]] = {}
    for typ, name, raw in rows:
        raw = raw.strip()
        if typ == "bool":
            assert raw in ("true", "false"), (name, raw)
            value: object = raw == "true"
        elif typ == "string":
            assert raw.startswith('"') and raw.endswith('"'), (name, raw)
            value = raw[1:-1]
        elif typ in ("int", "long"):
            value = int(raw)
        else:
            value = D(raw)
        assert name not in out, f"duplicate input {name}"
        out[name] = (typ, value)
    return out


def preset() -> dict[str, str]:
    raw = PRESET.read_bytes()
    assert raw.startswith(codecs.BOM_UTF16_LE)
    out: dict[str, str] = {}
    for line in raw.decode("utf-16").splitlines():
        if line and not line.startswith(";"):
            key, rest = line.split("=", 1)
            assert key not in out, f"duplicate preset key {key}"
            out[key] = rest.split("||")[0]
    return out


def kat(name: str) -> list[str]:
    found = re.search(rf"const\s+string\s+{name}\[\]\s*=\s*\{{(.*?)\}};", S, re.S)
    assert found, f"table {name} not found"
    return re.findall(r'"([^"]*)"', found.group(1))


def const_value(name: str) -> str:
    found = re.search(rf"(?m)^(?:const\s+\w+\s+{name}\s*=\s*|#define\s+{name}\s+)([^;/\n]+?)\s*(?:;|(?://.*)?$)", S)
    assert found, f"constant {name} not found"
    return found.group(1).strip()


# ----------------------------------------------------------------------------------------------------------------- file hygiene
def test_ea_file_is_ascii_lf_and_clean():
    raw = EA.read_bytes()
    assert raw and b"\r" not in raw and b"\x08" not in raw and b"\x00" not in raw
    assert all(b < 128 for b in raw)
    assert INI.read_bytes() and b"\r" not in INI.read_bytes()


def test_ea_has_no_network_dll_or_credential_surface():
    for needle in ("WebRequest", "SocketCreate", "SocketConnect", "#import", "ShellExecute", "WinExec", "AccountInfoInteger(ACCOUNT_LOGIN)",
                   "ACCOUNT_LOGIN", "TerminalInfoString(TERMINAL_PATH)", "FILE_COMMON", "StringToCharArray(password", "InpPassword", "Password"):
        assert needle not in S, needle
    assert re.search(r"(?i)\b(api[_-]?key|secret|passw(or)?d|access[_-]?token|bearer)\b", S) is None


# ----------------------------------------------------------------------------------------------------------------- structure
def test_balanced_braces_parentheses_and_brackets():
    for open_, close in (("{", "}"), ("(", ")"), ("[", "]")):
        depth = 0
        for ch in B:
            depth += (ch == open_) - (ch == close)
            assert depth >= 0, f"stray {close}"
        assert depth == 0, f"unclosed {open_}"
    assert B.count('"') % 2 == 0


def test_properties_include_and_entry_points():
    assert "#property strict" in S
    assert '#property copyright "APEX Quant Desk"' in S
    assert '#property version   "22.10"' in S or '#property version "22.10"' in S
    assert "#include <Trade\\Trade.mqh>" in S
    assert re.search(r"(?m)^int OnInit\(\)\s*$", B)
    assert re.search(r"(?m)^void OnDeinit\(const int reason\)\s*$", B)
    assert re.search(r"(?m)^void OnTick\(\)\s*$", B)
    assert re.search(r"(?m)^void OnTimer\(\)\s*$", B)
    assert "EventSetTimer(" in body_of("OnInit") and "EventKillTimer()" in body_of("OnDeinit")
    assert "CTrade" in S


def test_every_function_body_is_closed_and_top_level():
    for name in ("VerifyDemoOnlyAccount", "ServerNameVerdict", "DemoGateOrRemove", "SendDemoOrder", "RefuseOrder", "CloseOurPosition", "RiskGateOpen",
                 "ValidateInputs", "SelfTests", "RunDesk", "RunV1", "RunS12", "RunS3", "RunTripleSwap", "ManagePositions", "V1Compute", "TsEconomics",
                 "LotsMath", "FloorToStep", "CatastropheStop", "MarketOpenNow", "ClientId", "Sha24", "Journal"):
        assert body_of(name).startswith("{") and body_of(name).endswith("}")


# ----------------------------------------------------------------------------------------------------------------- preset <-> EA parity
def test_preset_is_utf16_and_has_the_36_registered_keys():
    keys = preset()
    assert len(keys) == 36
    assert keys["DemoOnlyGuard"] == "true" and keys["LiveAccountHardBlock"] == "true" and keys["MagicNumber"] == "22041"


def test_every_preset_key_is_an_ea_input_with_the_same_default():
    ins, keys = inputs(), preset()
    for key, text in keys.items():
        assert key in ins, f"orphan preset key {key}: no such input in the EA"
        typ, value = ins[key]
        if typ == "bool":
            assert text in ("true", "false") and value is (text == "true"), key
        elif typ == "string":
            assert value == text, key
        elif typ in ("int", "long"):
            assert re.fullmatch(r"-?\d+", text) and value == int(text), key
        else:
            assert re.fullmatch(r"-?\d+(\.\d+)?", text) and value == D(text), key


def test_no_orphan_preset_keys_and_ea_only_inputs_are_exactly_the_documented_five():
    ins, keys = inputs(), preset()
    assert set(keys) - set(ins) == set()
    assert set(ins) - set(keys) == EA_ONLY_INPUTS
    assert len(ins) == 36 + len(EA_ONLY_INPUTS)


def test_input_order_follows_the_preset_order():
    ea_order = [k for k in inputs() if k not in EA_ONLY_INPUTS]
    assert ea_order == list(preset())


def test_every_input_is_consumed_by_ea_code():
    for name in inputs():
        uses = [mt for mt in re.finditer(rf"\b{name}\b", B)]
        assert len(uses) >= 2, f"input {name} is declared but never used"


def test_ea_only_defaults_are_the_safe_ones():
    ins = inputs()
    assert ins["DryRunSignalJournalOnly"] == ("bool", True)
    assert ins["RequireICMarketsDemoServer"] == ("bool", True)
    assert ins["CommissionUsdPerLotPerSide"][1] == D("3.50")
    assert ins["SessionSideCostBp"][1] == m.SIDE_COST_BP
    assert ins["SessionFinancingAnnualPct"][1] / 100 == m.SOFR_PLUS_MARKUP


def test_ea_defaults_equal_the_python_module_constants():
    ins = {k: v[1] for k, v in inputs().items()}
    assert ins["MagicNumber"] == m.MAGIC_NUMBER == 22041
    assert ins["MaxRiskPerTradePct"] == m.MAX_RISK_PER_TRADE_PCT == D("0.50")
    assert ins["MaxDailyLossPct"] == m.MAX_DAILY_LOSS_PCT == D("2.00")
    assert ins["MaxDrawdownPct"] == m.MAX_DRAWDOWN_PCT == D("8.00")
    assert ins["LotStep"] == m.LOT_STEP == D("0.01")
    assert (ins["V1RocPeriod"], ins["V1PeakWindow"], ins["V1MaPeriod"], ins["V1MaSlopeBars"], ins["V1AtrPeriod"]) == (m.ROC_N, m.PEAK_N, m.MA_N, m.SLOPE_N, m.ATR_N)
    assert ins["V1AtrStopMult"] == m.ATR_STOP_MULT and ins["V1RocStopPct"] / 100 == m.STOP_ROC and ins["V1MaxHoldSessions"] == m.MAX_HOLD
    assert tuple(ins["V1Symbols"].split(",")) == m.V1_SYMBOLS and tuple(ins["SessionSymbols"].split(",")) == m.SESSION_SYMBOLS
    assert ins["SessionRankLookback"] == m.S2_LOOKBACK and ins["SessionWindowLookback"] == m.S3_LOOKBACK and ins["SessionWindowTMin"] == m.S3_T_MIN
    assert ins["TripleSwapEntryWindowMin"] * 60 == m.TRIPLE_ENTRY_WINDOW.total_seconds()
    assert ins["TripleSwapQuoteMaxAgeSec"] == m.TRIPLE_QUOTE_MAX_AGE.total_seconds()
    assert ins["TripleSwapAdverseFloorBp"] == m.TRIPLE_ADVERSE_FLOOR_BP and ins["TripleSwapSlippageBp"] == m.TRIPLE_SLIPPAGE_BP
    assert ins["TripleSwapMaxLotPerLeg"] == m.TRIPLE_MAX_LOT_PER_LEG and ins["TripleSwapStopBp"] == m.TRIPLE_STOP_BP
    assert ins["TripleSwapHedgeResidualPct"] / 100 == m.TRIPLE_HEDGE_RESIDUAL
    assert ins["TripleSwapRolloverClock"] == "NY1700_WEDNESDAY"


def test_the_default_v1_lists_build_the_python_grid_in_the_same_order():
    ins = {k: v[1] for k, v in inputs().items()}
    peaks = [D(x) / 100 for x in ins["V1PeakMinPctList"].split(",")]
    bands = [D(x) / 100 for x in ins["V1ResetBandPctList"].split(",")]
    trails = [None if x == "off" else D(x) for x in ins["V1TrailAtrList"].split(",")]
    assert list(itertools.product(peaks, bands, trails)) == list(m.V1_GRID)
    # the EA's known-answer test hard-codes the same grid; its trail group is the even cells, the no-trail group the odd ones
    assert [c[2] is not None for c in m.V1_GRID] == [i % 2 == 0 for i in range(8)]


def test_ea_registered_constants_match_the_module():
    assert int(const_value("SIGMA_YEAR")) == m.SIGMA_YEAR and int(const_value("SIGMA_MIN")) == m.SIGMA_MIN and int(const_value("VOL_N")) == m.VOL_N
    assert int(const_value("S3_MIN_OBS")) == m.S3_MIN_OBS and int(const_value("S3_MIN_BARS")) == m.S3_MIN_BARS
    assert D(const_value("CASH_SESSION_HOURS")) == m.CASH_SESSION_HOURS
    assert int(const_value("REGISTERED_MAGIC")) == m.MAGIC_NUMBER
    assert D(const_value("CAP_RISK_PCT")) == m.MAX_RISK_PER_TRADE_PCT and D(const_value("CAP_DAILY_LOSS_PCT")) == m.MAX_DAILY_LOSS_PCT
    assert D(const_value("CAP_DRAWDOWN_PCT")) == m.MAX_DRAWDOWN_PCT
    assert int(const_value("NY_PLUS_SERVER_SEC")) == 7 * 3600
    assert const_value("kClientPrefix").strip('"') == "APEXD-"
    # the desk module points at this very preset, and its session windows are the minute ranges the EA labels hours with
    assert m.PRESET_PATH == "mt5/sets/APEX_Demo_ROC_Session_TripleSwap.set" and PRESET.is_file()
    label = body_of("SessionLabelUtc")
    for (name, _zone, opens, closes), tag in zip(m.SESSION_WINDOWS, ("US", "LONDON", "TOKYO")):
        assert name == tag
        assert f"m >= {opens.hour * 60 + opens.minute} && m < {closes.hour * 60 + closes.minute}" in label, name
    assert 'return "US"' in label and 'return "LONDON"' in label and 'return "TOKYO"' in label and 'return "OFF"' in label


# ----------------------------------------------------------------------------------------------------------------- known answers from Python
def _utc_day(iso: str) -> datetime:
    return datetime.fromisoformat(iso).replace(tzinfo=UTC)


def test_kat_session_hours_match_python_session_label():
    rows = kat("kKatHours")
    assert len(rows) >= 10
    code = {"US": "U", "LONDON": "L", "TOKYO": "T", "OFF": "-"}
    dates = set()
    for row in rows:
        iso, pattern = row.split("|")
        dates.add(iso)
        start = _utc_day(iso)
        assert pattern == "".join(code[m.session_label(start + timedelta(hours=h))] for h in range(24)), iso
    # the table covers the daylight-time edge weeks of both venues and a weekend
    assert {"2026-03-09", "2026-03-30", "2026-10-26", "2026-11-02", "2026-12-05", "2026-12-06"} <= dates


def test_kat_rollover_matches_python_new_york_1700():
    rows = kat("kKatRollover")
    assert len(rows) >= 10
    seen = {}
    for row in rows:
        iso, hour = row.split("|")
        utc = datetime.combine(date.fromisoformat(iso), dtime(17), NY).astimezone(UTC)
        assert utc.hour == int(hour) and utc.minute == 0, iso
        seen[iso] = int(hour)
    assert set(seen.values()) == {21, 22}
    assert seen["2026-12-02"] == 22 and seen["2026-07-01"] == 21 and seen["2026-03-08"] == 21 and seen["2026-11-01"] == 22
    assert m.wednesday_rollover_utc(date(2026, 12, 2)).hour == 22 and m.wednesday_rollover_utc(date(2026, 7, 1)).hour == 21


def test_kat_server_verdicts_match_the_python_demo_gate():
    rows = kat("kKatServers")
    assert len(rows) >= 30

    def verdict(name: str, ic: bool) -> int:
        try:
            m.validate_mt5_demo_account({"trade_mode": "DEMO", "is_demo": True, "server": name}, require_ic_markets=ic)
            return 1
        except m.Mt5LiveAccountBlockedError:
            return 0

    for row in rows:
        name, with_ic, without_ic = row.split("|")
        assert verdict(name, True) == int(with_ic), name
        assert verdict(name, False) == int(without_ic), name
    names = {row.split("|")[0] for row in rows}
    for needle in ("ICMarketsSC-Demo", "ICMarketsSC-Live", "ICMarketsSC-Real", "ICMarketsSC-Demo-Contest", "ICMarketsSC-Demo-Prod", "MetaQuotes-Demo",
                   "ICMarketsSC-Demo ", " ICMarketsSC-Demo", "ICMarketsSC-Demo-Live"):
        assert needle in names, needle
    # no name containing live, real, contest or prod is ever accepted, with or without the IC Markets requirement
    for row in rows:
        name, with_ic, without_ic = row.split("|")
        if any(t in name.lower() for t in ("live", "real", "contest", "prod")):
            assert (with_ic, without_ic) == ("0", "0"), name


def test_kat_client_ids_match_hashlib_and_the_python_order_instruction():
    rows = kat("kKatClientId")
    assert len(rows) >= 4
    for row in rows:
        strategy, day, symbol, side, leg, cid = row.split("|")
        text = f"{strategy}|{day}|{symbol}|{side}" + (f"|{leg}" if leg else "")
        assert hashlib.sha256(text.encode("ascii")).hexdigest()[:24] == cid, row
    # the four-field form is exactly the id apex.mt5_demo_desk.build_demo_order_instruction issues
    contract = m.Mt5Contract("US500", D(1), D("0.01"), D("0.1"), D(1), D("0.01"), D("0.01"), D(100), D(0))
    risk = {"allowed_new_entries": True}
    record = m.build_demo_order_instruction({"trade_mode": "DEMO", "is_demo": True, "server": "ICMarketsSC-Demo"}, strategy="V1_ROC_RESET",
                                            decision_day=date(2026, 12, 2), symbol="US500", side="BUY", lots=D("0.10"), entry_reference=D("6000.00"),
                                            stop_price=D("5800.00"), contract=contract, risk_state=risk)
    by_text = {r.rsplit("|", 1)[0]: r.rsplit("|", 1)[1] for r in rows}
    assert by_text["V1_ROC_RESET|2026-12-02|US500|BUY|"] == record["client_id"]
    assert record["comment"] == "APEXD-" + record["client_id"][:12] and record["magic"] == 22041


def test_kat_lots_match_python_size_mt5_lots():
    rows = kat("kKatLots")
    assert len(rows) >= 4
    contract = m.Mt5Contract("XAUUSD", D(100), D("0.01"), D("0.1"), D(1), D("0.01"), D("0.01"), D(100), D("3.5"))
    for row in rows:
        equity, risk, distance, usd_per_price, commission, step, vmin, vmax, expected = row.split("|")
        assert (D(usd_per_price), D(commission), D(step), D(vmin), D(vmax)) == (D(100), D("3.5"), D("0.01"), D("0.01"), D(100))
        entry, stop = D("2650.00"), D("2650.00") - D(distance)
        lots = m.size_mt5_lots(contract, equity_usd=D(equity), risk_pct=D(risk), entry_price=entry, stop_price=stop)
        assert lots == D(expected), row
    assert any(r.endswith("|0") for r in rows), "the table must include a below-minimum-lot case"


def test_kat_triple_swap_legs_match_python_leg():
    rows = kat("kKatTs")
    assert {r.split("|")[0] for r in rows} == {"long", "short"}
    contract = m.Mt5Contract("EURUSD", D(100000), D("0.00001"), D("0.0001"), D(1), D("0.01"), D("0.01"), D(100), D("3.5"))
    now = datetime(2026, 12, 2, 21, 50, tzinfo=UTC)
    roll = datetime(2026, 12, 2, 22, 0, tzinfo=UTC)
    for row in rows:
        side, bid, ask, tick, upp, slip, comm, adverse, stop_bp, mult, swap_one, *expected = row.split("|")
        assert (D(tick), D(upp), D(slip), D(comm), D(adverse), D(stop_bp), int(mult)) == (D("0.00001"), D(100000), D(1), D("3.5"), D(5), D(50), 3)
        long_swap, short_swap = (D(swap_one), D("2.1")) if side == "long" else (D("-6.2"), D(swap_one))
        obs = m.CarryObservation(contract, D(bid), D(ask), now, roll, now, 3, long_swap, short_swap)
        leg = m._leg(obs, side, D(adverse), D(slip))
        keys = ("swap_per_lot", "notional_per_lot", "price_cost_per_lot", "commission_per_lot", "adverse_per_lot", "net_per_lot", "loss_at_stop_per_lot")
        for key, text in zip(keys, expected):
            assert math.isclose(float(leg[key]), float(text), rel_tol=1e-9), (side, key)
    # and the module's own accept rule: multiplier x swap > spread + slippage + commission + adverse reserve
    body = body_of("TsEconomics")
    assert "L.net = L.swap_usd - L.price_cost - L.commission - L.adverse;" in body


def _synthetic_bars(n: int = 340) -> list:
    found = re.search(r"NormalizeDouble\(100\.0 \* \(1\.0 \+ ([\d.]+) \* i \+ ([\d.]+) \* MathSin\(([\d.]+) \* i\) \+ ([\d.]+) \* MathSin\(([\d.]+) \* i\)\), 6\)", body_of("KatClose"))
    assert found, "the EA's synthetic close formula changed"
    a, b, c, d, e = (float(x) for x in found.groups())
    assert (a, b, c, d, e) == (0.0009, 0.05, 0.07, 0.015, 0.5)

    def close(i: int) -> float:
        return round(100.0 * (1.0 + a * i + b * math.sin(c * i) + d * math.sin(e * i)), 6)

    bars = []
    for i in range(n):
        o, cl = (close(i - 1) if i else close(0)), close(i)
        hi, lo = round(max(o, cl) * 1.004, 6), round(min(o, cl) * 0.996, 6)
        bars.append(m.Mt5Bar(date(2024, 1, 1) + timedelta(days=i), D(f"{o:.6f}"), D(f"{hi:.6f}"), D(f"{lo:.6f}"), D(f"{cl:.6f}")))
    return bars


def test_kat_v1_features_and_cells_match_python_roc_reset():
    rows = kat("kKatV1")
    assert len(rows) >= 6
    bars = _synthetic_bars()
    assert "const int n = 340;" in body_of("SelfTestV1")
    feats, decisions = m.roc_reset_features(bars), m.roc_reset_decisions(bars)
    firing_seen = set()
    for row in rows:
        idx, close, roc, peak, ma, atr, k, vol, rising, f_trail, f_plain = row.split("|")
        f, cells = feats[int(idx)], decisions[int(idx)]["cells"]
        for key, text in (("close", close), ("roc", roc), ("peak", peak), ("ma", ma), ("atr", atr), ("k", k), ("annual_vol", vol)):
            assert math.isclose(float(f[key]), float(text), rel_tol=1e-12, abs_tol=1e-15), (idx, key)
        assert int(f["rising"]) == int(rising)
        assert sum(cells[0::2]) == int(f_trail) and sum(cells[1::2]) == int(f_plain), idx
        firing_seen.add(int(f_trail) + int(f_plain))
    assert 0 in firing_seen and max(firing_seen) >= 2, "the table must cover both quiet bars and bars where cells fire"


def test_kat_hedge_relation_is_python_fx_relation_ok():
    rows = {tuple(r.split("|")) for r in kat("kKatHedge")}
    universe = ["EURUSD", "GBPUSD", "USDJPY", "USDCHF", "AUDUSD", "XAUUSD", "XAGUSD", "US500", "USTEC", "DE40", "EURGBP", "EURJPY"]
    expected = {(a, b) for a in universe for b in universe if m._fx_relation_ok(a, b)}
    assert rows == expected
    assert ("XAUUSD", "XAGUSD") in rows and ("EURUSD", "USDJPY") not in rows


# ----------------------------------------------------------------------------------------------------------------- the hard demo-only block
def test_gate_refuses_every_non_demo_trade_mode_and_server_name():
    gate = body_of("VerifyDemoOnlyAccount")
    assert re.search(r"AccountInfoInteger\(\s*ACCOUNT_TRADE_MODE\s*\)", gate)
    assert re.search(r"mode\s*!=\s*ACCOUNT_TRADE_MODE_DEMO", gate)
    assert "ACCOUNT_TRADE_MODE_REAL" in gate and "ACCOUNT_TRADE_MODE_CONTEST" in gate and "ACCOUNT_TRADE_MODE_UNKNOWN" in gate
    assert "DemoOnlyGuard != true" in gate and "LiveAccountHardBlock != true" in gate
    assert gate.count("return false") >= 3 and gate.rstrip().endswith("return ServerNameVerdict(AccountInfoString(ACCOUNT_SERVER), need_ic, reason);\n}")
    assert "RequireICMarketsDemoServer" in gate
    names = body_of("ServerNameVerdict")
    assert 'StringFind(low, "demo") < 0' in names
    for token in ("live", "real", "contest", "prod"):
        assert f'StringFind(low, "{token}") >= 0' in names, token
    assert "IsPlainAsciiServer(server)" in names and "IsICMarketsDemoServer(server)" in names
    # the gate has no tester bypass and no other way to return true
    for part in (gate, names, body_of("DemoGateOrRemove")):
        assert "MQL_TESTER" not in part
    assert "return true" not in gate


def test_every_order_gate_demands_ic_markets_when_orders_may_be_sent():
    gate = body_of("VerifyDemoOnlyAccount")
    assert "bool need_ic = RequireICMarketsDemoServer || (order_path && !DryRunSignalJournalOnly);" in gate


def test_oninit_gates_before_anything_else_and_removes_the_ea():
    init = body_of("OnInit")
    gate_at = init.index("VerifyDemoOnlyAccount(")
    for later in ("SelfTests(", "ValidateInputs(", "SymbolSelect(", "EventSetTimer(", "RiskStateInit(", "ParseSymbolList("):
        assert init.index(later) > gate_at, later
    refusal = init[gate_at:init.index("ValidateInputs(")]
    assert "ExpertRemove();" in refusal and "return INIT_FAILED;" in refusal
    guard = init[:gate_at]
    assert "DemoOnlyGuard != true" in guard and "ExpertRemove();" in guard and "return INIT_FAILED;" in guard
    # and every later refusal in OnInit also removes the EA
    assert init.count("return INIT_FAILED;") == init.count("ExpertRemove();") >= 5


def test_every_event_re_checks_the_gate_and_removes_the_ea_on_failure():
    for handler in ("OnTick", "OnTimer"):
        assert "DemoGateOrRemove(" in body_of(handler), handler
    guard = body_of("DemoGateOrRemove")
    assert "VerifyDemoOnlyAccount(" in guard and "ExpertRemove();" in guard and "g_removed = true;" in guard and "return false;" in guard
    run = body_of("RunDesk")
    assert run.lstrip("{\n ").startswith("if(g_removed) return;")


def test_order_path_re_checks_the_gate_immediately_before_the_send():
    send = body_of("SendDemoOrder")
    calls = [x.start() for x in re.finditer(r"VerifyDemoOnlyAccount\(reason, true\)", send)]
    assert len(calls) >= 2, "once at the top and once immediately before the send"
    first_buy = send.index("g_trade.Buy(")
    first_sell = send.index("g_trade.Sell(")
    assert calls[0] < min(first_buy, first_sell) and calls[-1] < min(first_buy, first_sell)
    # nothing but the settings of the CTrade object sits between the last gate and the send
    between = send[calls[-1]:min(first_buy, first_sell)]
    assert between.count("ExpertRemove();") == 1 and between.count("return SEND_REFUSED;") == 1
    assert "RiskGateOpen(" not in between and "SymbolInfoTick" not in between
    top = send[:calls[0] + 400]
    assert "ExpertRemove();" in top and "g_removed = true;" in top


def test_there_is_no_allow_live_input_or_environment_escape_hatch():
    ins = inputs()
    for name in ins:
        assert not re.search(r"(?i)allow|override|force|bypass|unlock|enable_?live", name), name
        assert not re.search(r"(?i)live|real", name) or name == "LiveAccountHardBlock", name
    assert not re.search(r"(?i)allow[_ ]?live|allow[_ ]?real|APEX_MT5_ALLOW_LIVE|live[_ ]?override|force[_ ]?live|GetEnvironmentVariable", S)
    assert not re.search(r"(?i)allow[_ ]?live|APEX_MT5_ALLOW_LIVE", SRC)
    assert not re.search(r"(?i)allow[_ ]?live|APEX_MT5_ALLOW_LIVE", PRESET.read_bytes().decode("utf-16"))
    assert ins["DemoOnlyGuard"] == ("bool", True) and ins["LiveAccountHardBlock"] == ("bool", True)
    assert ins["ProtectiveStopRequired"] == ("bool", True) and ins["RiskReductionsNeverBlocked"] == ("bool", True)
    # the module the preset mirrors has the same property
    assert "APEX_MT5_ALLOW_LIVE" not in re.sub(r'"""(.*?)"""', "", DESK.read_text(encoding="utf-8"), flags=re.S).replace("never touches APEX_MT5_ALLOW_LIVE", "")


def test_the_four_switches_and_the_magic_cannot_be_loosened_at_start_up():
    ok = body_of("ValidateInputs")
    for needle in ("DemoOnlyGuard != true || LiveAccountHardBlock != true", "ProtectiveStopRequired != true", "RiskReductionsNeverBlocked != true",
                   "MagicNumber != REGISTERED_MAGIC", "MaxRiskPerTradePct <= CAP_RISK_PCT", "MaxDailyLossPct <= CAP_DAILY_LOSS_PCT",
                   "MaxDrawdownPct <= CAP_DRAWDOWN_PCT", "TripleSwapRolloverClock != \"NY1700_WEDNESDAY\""):
        assert needle in ok, needle
    ins = {k: v[1] for k, v in inputs().items()}
    assert ins["MaxRiskPerTradePct"] == D(const_value("CAP_RISK_PCT")) and ins["MaxDailyLossPct"] == D(const_value("CAP_DAILY_LOSS_PCT"))
    assert ins["MaxDrawdownPct"] == D(const_value("CAP_DRAWDOWN_PCT"))


# ----------------------------------------------------------------------------------------------------------------- one order path, protective stop
def test_only_one_function_opens_positions_and_no_raw_order_send_exists():
    send_start = S.index(body_of("SendDemoOrder"))
    send_end = send_start + len(body_of("SendDemoOrder"))
    for pattern in (r"g_trade\.Buy\(", r"g_trade\.Sell\("):
        spots = [x.start() for x in re.finditer(pattern, B)]
        assert len(spots) == 1 and send_start <= spots[0] < send_end, pattern
    for banned in ("OrderSend(", "OrderSendAsync(", "PositionOpen(", "BuyStop(", "SellStop(", "BuyLimit(", "SellLimit(", "OrderOpen(", "PositionModify(",
                   "OrderModify(", "PositionClosePartial(", "CTrade trade"):
        assert banned not in B, banned
    # closing is the only other trade call, it lives in one function, and it is never routed through the risk gate or the dry-run flag
    close = body_of("CloseOurPosition")
    assert [x.start() for x in re.finditer(r"PositionClose\(", B)] and len(re.findall(r"g_trade\.PositionClose\(", B)) == 1
    assert "g_trade.PositionClose(ticket)" in close
    for part in (close, body_of("ManagePositions"), body_of("V1ServiceExits")):
        assert "RiskGateOpen(" not in part and "DryRunSignalJournalOnly" not in part and "MaxDailyLossPct" not in part


def test_every_order_carries_a_protective_stop_on_the_correct_side_and_tick():
    send = body_of("SendDemoOrder")
    assert re.search(r"g_trade\.Buy\(q\.lots, q\.sym, 0\.0, q\.stop, 0\.0, comment\)", send)
    assert re.search(r"g_trade\.Sell\(q\.lots, q\.sym, 0\.0, q\.stop, 0\.0, comment\)", send)
    assert "ProtectiveStopRequired != true || q.stop <= 0.0" in send and "NO_PROTECTIVE_STOP" in send
    assert "q.buy && q.stop >= tk.bid" in send and "!q.buy && q.stop <= tk.ask" in send
    assert "STOP_OFF_TICK" in send and "STOP_INSIDE_STOPS_LEVEL" in send and "SYMBOL_TRADE_STOPS_LEVEL" in send
    assert "RISK_ABOVE_PER_TRADE_CAP" in send and "MathMin(MaxRiskPerTradePct, CAP_RISK_PCT)" in send
    assert "LOTS_OFF_STEP" in send and "LOTS_OUT_OF_BOUNDS" in send
    assert "DUPLICATE_CLIENT_ID" in send and "ClientIdSeen(" in send and send.index("ClientIdSeen(") < send.index("g_trade.Buy(")
    assert "MARGIN_ABOVE_20_PCT_OF_EQUITY" in send and "MARKET_CLOSED" in send and "RiskGateOpen(why)" in send


def test_stops_round_away_from_price_and_lots_floor_to_the_step():
    assert "MathFloor(price / tick + 1e-9) * tick" in body_of("FloorTickV")
    assert "MathCeil(price / tick - 1e-9) * tick" in body_of("CeilTickV")
    for name in ("FloorToStep", "LotsMath", "PlanLots"):
        body = body_of(name)
        assert "MathRound" not in body and "MathCeil" not in body and "MathPow" not in body, name
    assert "MathFloor(v / step + 1e-9) * step" in body_of("FloorToStep") and "FloorToStep(" in body_of("LotsMath")
    step = body_of("LotStepFor")
    assert "SYMBOL_VOLUME_STEP" in step and "LotStep" in step
    assert "SYMBOL_VOLUME_MIN" in body_of("PlanLots") and "LotMaxFor(" in body_of("PlanLots") and "SYMBOL_VOLUME_MAX" in body_of("LotMaxFor")
    # V1: entry reference - V1AtrStopMult x ATR20, rounded DOWN to the tick (a long); the session catastrophe stop rounds away from price on both sides
    assert "FloorToTick(sym, g_v1s[si].close - V1AtrStopMult * g_v1s[si].atr)" in body_of("V1TryEntries")
    cat = body_of("CatastropheStop")
    assert "FloorToTick(sym, tk.bid - V1AtrStopMult * atr)" in cat and "CeilToTick(sym, tk.ask + V1AtrStopMult * atr)" in cat
    ts = body_of("RunTripleSwap")
    assert "FloorToTick(L.sym, L.bid - dist)" in ts and "CeilToTick(L.sym, L.ask + dist)" in ts and "TripleSwapStopBp * 0.0001" in ts
    assert "0.98" in const_value("kRiskHeadroom") and "kRiskHeadroom" in body_of("PlanLots")


def test_v1_uses_the_registered_exit_order_and_atr3_stop():
    exits = body_of("V1ExitReason")
    order = [exits.index(x) for x in ('return "below_ma200"', 'return "roc_stop"', 'return "max_hold"', 'return "trail_atr"')]
    assert order == sorted(order)
    assert "V1RocStopPct / 100.0" in exits and "V1MaxHoldSessions" in exits and "g_trail_mult" in exits
    compute = body_of("V1Compute")
    for needle in ("p.roc", "p.peak", "p.ma", "p.slope", "p.atr", "SIGMA_YEAR", "SIGMA_MIN", "VOL_N", "sigma / ref", "0.16 * MathSqrt("):
        assert needle in compute, needle
    assert "V1AtrStopMult" in body_of("V1TryEntries") and "MaxRiskPerTradePct * weight" in body_of("V1TryEntries")
    assert "V1ServiceExits(si)" in body_of("RunV1")


# ----------------------------------------------------------------------------------------------------------------- risk, journal, clocks
def test_circuit_breakers_halt_and_latches():
    gate = body_of("RiskGateOpen")
    for needle in ("MaxDailyLossPct", "MaxDrawdownPct", "FileIsExist(kHaltFile)", "DAILY_LOSS_CAP", "DRAWDOWN_CAP", "g_day_start_equity", "g_peak_equity", "EQUITY_UNREADABLE"):
        assert needle in gate, needle
    assert "ACCOUNT_EQUITY" in body_of("RiskStateUpdate") and "GlobalVariableSet(" in body_of("GvStore")
    assert "RiskGateOpen(why)" in body_of("SendDemoOrder")
    assert const_value("kHaltFile").strip('"') == "APEX_Demo_HALT.flag"


def test_signal_only_mode_is_the_default_and_stops_before_the_send():
    assert inputs()["DryRunSignalJournalOnly"] == ("bool", True)
    send = body_of("SendDemoOrder")
    dry = send.index("if(DryRunSignalJournalOnly)")
    assert dry < send.index("g_trade.Buy(") and dry < send.index("g_trade.Sell(")
    block = send[dry:send.index("TERMINAL_TRADE_ALLOWED")]
    assert 'Journal(q.strategy, q.sym, "WOULD_ENTER", d);' in block and "return SEND_DRYRUN;" in block and '"NONE"' in block
    # every other gate runs before the dry-run return, so what the journal says would be sent is what would pass
    for gate in ("VerifyDemoOnlyAccount(", "RiskGateOpen(", "ClientIdSeen(", "OrderCalcMargin(", "STOP_OFF_TICK", "RISK_ABOVE_PER_TRADE_CAP"):
        assert send.index(gate) < dry, gate


def test_journal_is_sandboxed_jsonl_with_structured_fields():
    assert const_value("kJournalFile").strip('"') == "APEX_Demo_Signals.jsonl"
    journal = body_of("Journal")
    for needle in ("FILE_TXT", "FILE_WRITE", "FileSeek(h, 0, SEEK_END)", "FileWriteString(h, line", "JOURNAL_SCHEMA", "server_time", "utc", "strategy", "decision", "detail", "mode"):
        assert needle in journal, needle
    assert "apex.mt5_ea_journal.v1" in S and "FILE_COMMON" not in S
    for decision in ("INIT_OK", "WOULD_ENTER", "ENTERED", "ENTRY_REFUSED", "CLOSE_POSITION", "NO_CANDIDATE", "CANDIDATE_SELECTED", "REFUSED_NOT_DEMO",
                     "SELFTEST_FAILED", "S3_WINDOW_SELECTED", "S1_LONG_OVERNIGHT", "ENTER_LONG"):
        assert f'"{decision}"' in S, decision
    jq = body_of("JQ")
    assert "c == 34" in jq and "c == 92" in jq and "c < 32" in jq


def test_triple_swap_follows_the_registered_wednesday_rollover_rule():
    ts = body_of("RunTripleSwap")
    assert "d.day_of_week != 3" in ts and "17 * 3600" in ts and "left <= 0 || left > TripleSwapEntryWindowMin * 60" in ts
    assert "SYMBOL_SWAP_ROLLOVER3DAYS" in ts and "WEDNESDAY" in ts and "mult < 2" in ts and "MULTIPLIER_NOT_ELEVATED" in ts
    assert "TripleSwapQuoteMaxAgeSec" in ts and "TripleSwapAdverseFloorBp" in ts and "TripleSwapMaxLotPerLeg" in ts and "TripleSwapHedgeResidualPct" in ts
    swap = body_of("SwapUsdPerLot")
    assert "SYMBOL_SWAP_LONG" in swap and "SYMBOL_SWAP_SHORT" in swap and "SYMBOL_SWAP_MODE" in swap
    for mode in ("SYMBOL_SWAP_MODE_POINTS", "SYMBOL_SWAP_MODE_CURRENCY_DEPOSIT", "SYMBOL_SWAP_MODE_INTEREST_CURRENT"):
        assert mode in swap, mode
    assert "default:" in swap and "return false;" in swap.split("default:")[1], "an unmodelled swap mode must never be guessed"
    # the carry is closed shortly after the rollover, never held over the next session
    manage = body_of("ManagePositions")
    assert "kCarryExitDelaySec" in manage and '"TSW"' in manage and int(const_value("kCarryExitDelaySec")) == 300
    assert '"after_rollover"' in manage


def test_new_york_clock_is_server_minus_seven_hours_with_us_daylight_rules():
    assert int(const_value("NY_PLUS_SERVER_SEC")) == 25200
    dst = body_of("UsDstNyLocal")
    assert "NthSunday(d.year, 3, 2, 2)" in dst and "NthSunday(d.year, 11, 1, 2)" in dst
    assert "UsDstUtc" in S and "UkDstUtc" in S and "LastSunday(d.year, 3, 1)" in body_of("UkDstUtc") and "LastSunday(d.year, 10, 1)" in body_of("UkDstUtc")
    clock = body_of("ServerClockOk")
    assert "TimeGMT()" in clock and "MQL_TESTER" in clock
    assert "ServerClockOk()" in body_of("SendDemoOrder")


def test_session_desk_uses_the_registered_rank_window_and_costs():
    s12 = body_of("S12Compute")
    for needle in ("SessionRankLookback", "SessionSideCostBp", "SessionFinancingAnnualPct", "CASH_SESSION_HOURS", "(n_rank + 3) / 4", "> 5", "id_comp < 0.0"):
        assert needle in s12, needle
    rows = body_of("BuildSessionRows")
    assert "PERIOD_M30" in rows and "mod == 570" in rows and "mod == 930" in rows and "SrvToNy(" in rows
    s3 = body_of("S3Selected")
    assert "SessionWindowTMin" in s3 and "SessionWindowLookback" in s3 and "S3_MIN_OBS" in s3 and "2.0 * SessionSideCostBp * 0.0001" in s3
    assert "SpreadWithinRegisteredCost(" in body_of("SessionEntry")


# ----------------------------------------------------------------------------------------------------------------- tester config + runbook
def _ini(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="ascii").splitlines():
        if line and not line.startswith((";", "[")):
            key, value = line.split("=", 1)
            out[key] = value
    return out


def test_tester_ini_points_at_this_ea_and_this_preset_and_mirrors_parity_week():
    ini, gold = _ini(INI), _ini(GOLDSAR_INI)
    assert INI.read_text(encoding="ascii").count("[Tester]") == 1
    assert ini["Expert"].endswith("APEX_Demo_ROC_Session_TripleSwap.ex5") and ini["Expert"] == "APEX_Demo\\APEX_Demo_ROC_Session_TripleSwap.ex5"
    assert ini["ExpertParameters"] == PRESET.name == "APEX_Demo_ROC_Session_TripleSwap.set"
    assert set(ini) == set(gold)
    for key in ("Model", "ExecutionMode", "Optimization", "FromDate", "ToDate", "ForwardMode", "Currency", "Leverage", "ReplaceReport", "ShutdownTerminal", "Visual",
                "UseLocal", "UseRemote", "UseCloud", "Symbol"):
        assert ini[key] == gold[key], key
    assert ini["Model"] == "4" and ini["Report"] != gold["Report"] and ini["Report"].startswith("APEX_Demo_ROC_Session_TripleSwap")
    config_lines = [ln for ln in INI.read_text(encoding="ascii").splitlines() if not ln.startswith(";")]
    assert re.search(r"(?i)login|password|server", "\n".join(config_lines)) is None
    assert date(2026, 2, 4).weekday() == 2, "the parity week contains a Wednesday carry window"
    head = INI.read_text(encoding="ascii").splitlines()[:3]
    assert all(line.startswith(";") for line in head) and "IC Markets DEMO" in head[0]


def test_runbook_documents_compile_tester_attach_and_the_live_abort():
    text = RUNBOOK.read_text(encoding="utf-8")
    for needle in ("mt5/APEX_Demo_ROC_Session_TripleSwap.mq5", "mt5/tester/apex_demo_parity_week.ini", "MetaEditor", "F7", "0 errors, 0 warnings",
                   "DryRunSignalJournalOnly", "APEX_Demo_Signals.jsonl", "APEX_Demo_HALT.flag", "ExpertRemove", "SERVER_NOT_IC_MARKETS_DEMO",
                   "ACCOUNT_TRADE_MODE_REAL", "Abort drill", "RequireICMarketsDemoServer", "SELFTEST_FAILED", "APEXD22041_DD_LATCH",
                   "22041", "live MT5 stays read-only", "hard-blocked", "validate_mt5_demo_account", "21:00 UTC", "22:00 UTC", "apex_demo_parity_week.ini"):
        assert needle in text, needle
    assert "**Does not exist.**" not in text and "none yet" not in text.lower()
    lowered = text.lower()
    assert "never log a terminal into a live account" in lowered
    assert "password:" not in lowered and "api_key" not in lowered and "secret:" not in lowered
    # the runbook may say the EA has no AllowLive input; it must never tell anyone to set one or to use the desk override
    assert "allowlive=true" not in lowered.replace(" ", "")
    for hit in re.finditer("apex_mt5_allow_live", lowered):
        assert "not read" in lowered[hit.start():hit.start() + 90] or "do not set it" in lowered[hit.start():hit.start() + 90]

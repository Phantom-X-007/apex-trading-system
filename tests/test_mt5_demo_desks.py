"""Synthetic broker fixtures. No terminal or network access."""

import ast
import json
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal as D, localcontext
from pathlib import Path

import pytest

from apex import mt5_demo_desks as desk


WED = datetime(2026, 6, 10, 21, tzinfo=UTC)
NOW = WED - timedelta(minutes=2)
TICK = D("0.0001")


def account(**changes):
    return replace(desk.DemoAccount(
        "DEMO", "ICMarketsSC-Demo01", "USD", NOW, NOW.date(),
        D("100000"), D("100000"), D("0"), D("0"), D("0"), D("0"),
    ), **changes)


def contract(symbol="EURUSD", *, size="100000", tick=TICK, commission="3.50"):
    return desk.Contract(symbol, D(size), tick, D("0.01"), D("0.01"), D("10"),
                         D(commission), D(".05"))


def quote(at, midpoint, *, half_spread=TICK, fx=D(1)):
    return desk.Quote(at, midpoint - half_spread, midpoint + half_spread, fx)


def market(symbol="EURUSD", *, event=WED, now=NOW, multiple=3, long="50", short="-60"):
    return desk.CarryMarket(
        contract(symbol), quote(now, D(1)),
        desk.Rollover(event, now - timedelta(hours=1), multiple, D(long), D(short)),
    )


@pytest.fixture
def halt(tmp_path):
    return tmp_path / "HALT"


@pytest.mark.parametrize("mode", ["REAL", "LIVE", "CONTEST", "demo", "0", 1, 2, None,
                                 False, True, 0.0, D(0), "DEMO REAL", ["DEMO"]])
def test_blocks_non_demo_mode(mode, halt):
    with pytest.raises(desk.Mt5LiveAccountBlockedError):
        desk.assert_mt5_demo_account(account(trade_mode=mode), as_of=NOW, halt_path=halt)


@pytest.mark.parametrize("server", [None, "", "Demo", "OtherBroker-Demo", "ICMarketsSC",
                                   "ICMarketsSC-Live", "ICMarketsSC-Demo-live",
                                   "ICMarketsSC-DemoReal", "ICMarketsSC-NotDemo",
                                   "ICMarketsSC-Demo01/Live", "ICMarketsSC-DemoContest", 123])
def test_blocks_unverified_server(server, halt):
    with pytest.raises(desk.Mt5LiveAccountBlockedError):
        desk.assert_mt5_demo_account(account(server=server), as_of=NOW, halt_path=halt)


def test_raw_incomplete_live_record_is_blocked_by_identity():
    with pytest.raises(desk.Mt5LiveAccountBlockedError):
        desk.assert_mt5_demo_account({"trade_mode": 2, "server": "ICMarketsSC-Demo01"})


@pytest.mark.parametrize("mode,server", [("DEMO", "IC Markets Demo"), (0, "ICMarketsSC-Demo01"),
                                        ("DEMO", "ICMarkets-Demo"), (0, "ICMarketsEU-Demo")])
def test_accepts_demo_identity_and_fresh_risk(mode, server, halt):
    desk.assert_mt5_demo_account(account(trade_mode=mode, server=server), as_of=NOW, halt_path=halt)


@pytest.mark.parametrize("changes", [
    {"currency": "EUR"}, {"as_of": NOW - timedelta(seconds=31)},
    {"as_of": NOW + timedelta(microseconds=1)}, {"risk_day": NOW.date() - timedelta(days=1)},
    {"equity_usd": D(0)}, {"day_start_equity_usd": D(0)}, {"daily_pnl_usd": D("-1000")},
    {"equity_usd": D("99000")}, {"open_lots": D(1)}, {"open_lots": D("-.1")},
    {"open_notional_usd": D("100000")}, {"used_margin_usd": D("20000")},
    {"open_lots": None}, {"daily_pnl_usd": D("NaN")}, {"used_margin_usd": 0.0},
])
def test_account_risk_fails_closed(changes, halt):
    with pytest.raises(desk.Mt5DemoRiskBlockedError):
        desk.assert_mt5_demo_account(account(**changes), as_of=NOW, halt_path=halt)


def test_halt_blocks_carry_and_empty_snapshot(halt):
    halt.touch()
    with pytest.raises(desk.Mt5DemoRiskBlockedError, match="HALT"):
        desk.evaluate_cfd_triple_swap(account(), [market()], as_of=NOW, halt_path=halt)
    with pytest.raises(desk.Mt5DemoRiskBlockedError, match="HALT"):
        desk.build_mt5_demo_desks_snapshot(account(), as_of=NOW, halt_path=halt)


def test_unreadable_halt_location_fails_closed(tmp_path):
    parent = tmp_path / "not_a_directory"
    parent.touch()
    with pytest.raises(desk.Mt5DemoRiskBlockedError, match="HALT"):
        desk.assert_mt5_demo_account(account(), as_of=NOW, halt_path=parent / "HALT")


@pytest.mark.parametrize("symbol", ["EURUSD", "EURJPY", "XAUUSD", "XAGUSD", "US500", "USTEC", "US30"])
def test_carry_supports_registered_universe(symbol, halt):
    candidate, = desk.evaluate_cfd_triple_swap(account(), [market(symbol)], as_of=NOW, halt_path=halt)
    assert candidate["legs"][0]["symbol"] == symbol


@pytest.mark.parametrize("offset,multiple,gross", [(0, 3, "150"), (-1, 1, "50"), (2, 3, "150")])
def test_settlement_multiplier_is_symbol_spec(offset, multiple, gross, halt):
    event = WED + timedelta(days=offset)
    now = event - timedelta(minutes=2)
    asset = market(event=event, now=now, multiple=multiple, long="100" if multiple == 1 else "50")
    if multiple == 1:
        asset = replace(asset, contract=replace(asset.contract, commission_usd_per_side=D(0)),
                        quote=quote(now, D(1), half_spread=D(0)),
                        rollover=replace(asset.rollover, long_usd_per_lot=D(50)))
    row, = desk.evaluate_cfd_triple_swap(account(as_of=now, risk_day=now.date()), [asset],
                                         as_of=now, halt_path=halt, widening_bp=D(0))
    leg, = row["legs"]
    assert leg["swap_usd"] == D(gross) * leg["lots"]
    assert leg["multiplier"] == multiple


def test_carry_costs_and_rounding_are_exact(halt):
    row, = desk.evaluate_cfd_triple_swap(account(), [market()], as_of=NOW, halt_path=halt)
    leg, = row["legs"]
    assert leg["lots"] == D(".25")
    assert leg["spread_usd"] == D("5")
    assert leg["slippage_usd"] == D("5")
    assert leg["commission_usd"] == D("1.75")
    assert leg["widening_usd"] == D("12.50")
    assert leg["swap_usd"] == D("37.50")
    assert row["net_usd"] == D("13.25")


@pytest.mark.parametrize("budget,expected", [
    ({"open_lots": D(".93"), "open_notional_usd": D("25000"), "used_margin_usd": D("1000")}, ".07"),
    ({"open_lots": D(".5"), "open_notional_usd": D("96800"), "used_margin_usd": D("1000")}, ".03"),
    ({"open_lots": D(".5"), "open_notional_usd": D("50000"), "used_margin_usd": D("19810")}, ".03"),
    ({"daily_pnl_usd": D("-999")}, ".01"),
])
def test_carry_consumes_remaining_risk_budgets(budget, expected, halt):
    row, = desk.evaluate_cfd_triple_swap(account(**budget), [market()], as_of=NOW, halt_path=halt)
    assert row["legs"][0]["lots"] == D(expected)


@pytest.mark.parametrize("long,multiplier,open_lots", [
    ("1", 3, "0"), ("1000", 0, "0"), ("1000", 3, ".999"), ("97", 1, "0"),
])
def test_no_candidate_without_positive_net_or_minimum_lot(long, multiplier, open_lots, halt):
    assert desk.evaluate_cfd_triple_swap(account(open_lots=D(open_lots), open_notional_usd=D(open_lots),
                                                used_margin_usd=D(open_lots)),
                                         [market(long=long, multiple=multiplier)],
                                         as_of=NOW, halt_path=halt) == []


@pytest.mark.parametrize("bad", [0.99, D("NaN"), D("Infinity"), D("-Infinity"), D(0), None])
def test_invalid_quotes_rejected(bad, halt):
    asset = market()
    with pytest.raises(desk.Mt5DeskValidationError):
        desk.evaluate_cfd_triple_swap(account(), [replace(asset, quote=replace(asset.quote, bid=bad))],
                                    as_of=NOW, halt_path=halt)


@pytest.mark.parametrize("delta", [timedelta(seconds=-31), timedelta(seconds=1)])
def test_stale_and_future_quotes_rejected(delta, halt):
    asset = market()
    with pytest.raises(desk.Mt5DeskValidationError):
        desk.evaluate_cfd_triple_swap(account(), [replace(asset, quote=replace(asset.quote, at=NOW + delta))],
                                    as_of=NOW, halt_path=halt)


@pytest.mark.parametrize("changes", [
    {"multiplier": True}, {"multiplier": 8}, {"long_usd_per_lot": 1.0},
    {"short_usd_per_lot": D("NaN")}, {"known_at": NOW + timedelta(seconds=1)},
    {"known_at": NOW - timedelta(days=1, seconds=1)}, {"at": WED + timedelta(hours=1)},
])
def test_invalid_rollover_terms_rejected(changes, halt):
    asset = market()
    with pytest.raises(desk.Mt5DeskValidationError):
        desk.evaluate_cfd_triple_swap(account(), [replace(asset, rollover=replace(asset.rollover, **changes))],
                                    as_of=NOW, halt_path=halt)


def test_winter_rollover_and_no_signal_after_cutoff(halt):
    event = datetime(2026, 1, 7, 22, tzinfo=UTC)
    now = event - timedelta(minutes=1)
    assert desk.evaluate_cfd_triple_swap(account(as_of=now, risk_day=now.date()),
                                        [market(event=event, now=now)], as_of=now, halt_path=halt)
    assert desk.evaluate_cfd_triple_swap(account(as_of=event, risk_day=event.date()),
                                        [market(event=event, now=event)], as_of=event, halt_path=halt) == []


def test_hedged_carry_includes_both_legs_and_volume(halt):
    assets = [market("EURUSD", long="110"), market("GBPUSD", short="-5")]
    risk = account(open_lots=D(".7"), open_notional_usd=D("20000"), used_margin_usd=D("1000"))
    results = desk.evaluate_cfd_triple_swap(risk, assets, as_of=NOW, halt_path=halt,
                                            hedges=[("EURUSD", "GBPUSD")])
    pair = next(result for result in results if len(result["legs"]) == 2)
    long, short = pair["legs"]
    assert (long["side"], short["side"]) == ("long", "short")
    assert pair["lots"] == D(".30")
    assert pair["net_usd"] == sum(leg["net_usd"] for leg in pair["legs"])
    assert short["swap_usd"] == D("-2.25")
    assert pair["residual_notional_usd"] == 0


@pytest.mark.parametrize("pair", [("EURUSD", "EURUSD"), ("EURUSD", "USDJPY"), ("EURUSD", "XAUUSD")])
def test_hedge_requires_distinct_fx_legs_with_offsetting_currency(pair, halt):
    with pytest.raises(desk.Mt5DeskValidationError, match="hedge"):
        desk.evaluate_cfd_triple_swap(account(), [market(symbol) for symbol in sorted(set(pair))],
                                    as_of=NOW, halt_path=halt, hedges=[pair])


def session_rows(number, *, overnight="1", intraday="-1"):
    rows = []
    day = date(2024, 1, 2)
    prior = None
    last_close = D("100")
    while len(rows) < number:
        if day.weekday() < 5:
            opened = last_close + D(overnight)
            closed = opened + D(intraday)
            rows.append(desk.SessionDay(
                day, prior,
                quote(datetime.combine(day, time(9, 30), desk.NY), opened, half_spread=D(".01")),
                quote(datetime.combine(day, time(16), desk.NY), closed, half_spread=D(".01")),
                D("-.10") if prior else None,
            ))
            prior, last_close = day, closed
        day += timedelta(days=1)
    return rows


def session_contract(symbol="US500"):
    return contract(symbol, size="1", tick=D(".01"), commission=".03")


def test_session_actual_and_prorated_financing_math():
    rows = session_rows(2)
    result = desk.evaluate_mt5_session_s1_s2({"US500": session_contract()}, {"US500": rows},
                                              as_of=rows[-1].closing.at)
    assert result["s1"]["overnight"][0]["swap_usd"] == D("-.10")
    assert all(row["swap_usd"] == 0 for row in result["s1"]["intraday"])
    finance = result["s1"]["financing"]
    with localcontext(desk.DECIMAL_CONTEXT):
        assert finance["exposure_years"] == D("17.5") / (24 * 360)
        assert finance["net_at_sofr_plus_markup"] == (
            finance["before_financing"] - D(".055") * finance["exposure_years"]
        )
        assert finance["zero_net_annual_rate"] == finance["before_financing"] / finance["exposure_years"]
        assert finance["rate_headroom_vs_hl_xyz"] == finance["zero_net_annual_rate"] - D(".101")
        assert finance["net_at_hl_xyz_funding"] == (
            finance["before_financing"] - D(".101") * finance["exposure_years"]
        )
    assert result["s1"]["overnight"][0]["net_usd"] == D(".79")


def test_session_window_weekend_uses_elapsed_utc_across_dst():
    friday = date(2024, 3, 8)
    monday = date(2024, 3, 11)
    first, second = session_rows(2)
    first = replace(first, day=friday, closing=replace(first.closing, at=datetime.combine(friday, time(16), desk.NY)),
                    opening=replace(first.opening, at=datetime.combine(friday, time(9, 30), desk.NY)))
    second = replace(second, day=monday, prior_cash_day=friday,
                     opening=replace(second.opening, at=datetime.combine(monday, time(9, 30), desk.NY)),
                     closing=replace(second.closing, at=datetime.combine(monday, time(16), desk.NY)))
    result = desk.evaluate_mt5_session_s1_s2({"US500": session_contract()}, {"US500": [first, second]},
                                              as_of=second.closing.at)
    with localcontext(desk.DECIMAL_CONTEXT):
        assert result["s1"]["financing"]["exposure_years"] == D("64.5") / (24 * 360)


@pytest.mark.parametrize("delay", [-1, 31, 600])
def test_session_rejects_stale_boundary_quote(delay):
    row = session_rows(1)[0]
    row = replace(row, opening=replace(row.opening, at=row.opening.at + timedelta(seconds=delay)))
    with pytest.raises(desk.Mt5DeskValidationError, match="boundary"):
        desk.evaluate_mt5_session_s1_s2({"US500": session_contract()}, {"US500": [row]}, as_of=row.closing.at)


def test_session_does_not_bridge_missing_cash_day():
    rows = session_rows(3)
    result = desk.evaluate_mt5_session_s1_s2({"US500": session_contract()}, {"US500": rows[::2]},
                                              as_of=rows[-1].closing.at)
    assert not result["s1"]["overnight"]
    assert result["s1"]["financing"]["zero_net_annual_rate"] is None


def test_session_rejects_missing_realized_swap():
    first, second = session_rows(2)
    second = replace(second, overnight_swap_usd_per_lot=None)
    with pytest.raises(desk.Mt5DeskValidationError, match="swap"):
        desk.evaluate_mt5_session_s1_s2({"US500": session_contract()}, {"US500": [first, second]},
                                       as_of=second.closing.at)


def test_session_buy_and_hold_charges_one_round_trip_and_all_swaps():
    rows = session_rows(4)
    baseline, = desk.evaluate_mt5_session_s1_s2(
        {"US500": session_contract()}, {"US500": rows}, as_of=rows[-1].closing.at
    )["s1"]["buy_and_hold"]
    assert baseline["entry_at"] == rows[0].opening.at
    assert baseline["exit_at"] == rows[-1].closing.at
    assert baseline["swap_usd"] == D("-.30")
    assert baseline["commission_usd"] == D(".06")


def test_session_buy_and_hold_does_not_bridge_missing_data():
    rows = session_rows(3)
    baseline = desk.evaluate_mt5_session_s1_s2(
        {"US500": session_contract()}, {"US500": rows[::2]}, as_of=rows[-1].closing.at
    )["s1"]["buy_and_hold"]
    assert len(baseline) == 2
    assert all(row["swap_usd"] == 0 for row in baseline)


def test_session_rejects_cash_calendar_that_reuses_an_older_close():
    rows = session_rows(3)
    rows[2] = replace(rows[2], prior_cash_day=rows[0].day)
    with pytest.raises(desk.Mt5DeskValidationError, match="calendar"):
        desk.evaluate_mt5_session_s1_s2({"US500": session_contract()}, {"US500": rows},
                                        as_of=rows[-1].closing.at)


@pytest.mark.parametrize("s2_intraday,has_short", [("-2", True), ("1", False)])
def test_s2_rank_is_trailing_and_uses_actual_reversal(s2_intraday, has_short):
    leader = session_rows(255, overnight="2", intraday=s2_intraday)
    other = session_rows(255, overnight=".5", intraday="-.5")
    result = desk.evaluate_mt5_session_s1_s2(
        {"US500": session_contract(), "USTEC": session_contract("USTEC")},
        {"US500": leader, "USTEC": other}, as_of=leader[-1].closing.at,
    )["s2"]
    assert result["decisions"][0]["day"] == leader[253].day
    assert result["decisions"][0]["long"] == ["US500"]
    assert bool(result["intraday"]) is has_short
    assert all(row["symbol"] == "US500" for row in result["overnight"])


def roc_rows(number=360, *, crash=True):
    start = datetime(2024, 1, 2, 0, tzinfo=UTC)
    rows = []
    for index in range(number):
        close = D("100") + D(index) / 2
        if 250 <= index < 325:
            close = D("224.5") + D(index % 3) / 100
        if crash and index >= 325:
            close = D("140")
        elif index >= 325:
            close = D("224.5") + D(index % 3) / 100
        opened_at = start + timedelta(days=index)
        opened = rows[-1].close if rows else close
        rows.append(desk.DailyBar(
            quote(opened_at, opened, half_spread=D(".01")), opened_at, opened_at + timedelta(hours=23),
            max(opened, close) + 1, min(opened, close) - 1, close, D("-.15"),
        ))
    return rows


def test_roc_exact_grid_next_open_costs_and_spell_control():
    rows = roc_rows()
    result = desk.evaluate_mt5_roc_reset({"US500": session_contract()}, {"US500": rows},
                                         as_of=rows[-1].close_at, control_draws=8)
    assert len(result["cells"]) == 8
    active = [cell for cell in result["cells"] if cell["trades"]]
    assert active
    for cell in active:
        trade = cell["trades"][0]
        entry = next(index for index, bar in enumerate(rows) if bar.opening.at == trade["entry_at"])
        assert trade["entry_decision_at"] == rows[entry - 1].close_at
        assert trade["exit_reason"] in {"below_ma200", "roc_stop", "trail_atr", "max_hold"}
        assert trade["swap_usd"] == D("-.15") * trade["held_sessions"]
        assert trade["commission_usd"] == D(".06")
        assert 0 < trade["weight"] <= D(".50")
        assert len(cell["control_net_returns"]) == 8
        assert len(trade["controls"]) == 8
        assert all(control["held_sessions"] == trade["held_sessions"] for control in trade["controls"])
        assert all(control["symbol"] == trade["symbol"] and control["weight"] == trade["weight"]
                   for control in trade["controls"])


@pytest.mark.parametrize("field,value", [("close", 100.0), ("close", D("NaN")),
                                        ("high", D(0)), ("low", D("Infinity")),
                                        ("swap_since_previous_open_usd_per_lot", 0.0)])
def test_roc_rejects_invalid_observed_data(field, value):
    row = roc_rows(1)[0]
    with pytest.raises(desk.Mt5DeskValidationError):
        desk.evaluate_mt5_roc_reset({"US500": session_contract()}, {"US500": [replace(row, **{field: value})]},
                                   as_of=row.close_at)


def test_roc_future_close_is_unavailable():
    rows = roc_rows(260)
    cutoff = rows[-1].opening.at
    kwargs = dict(contracts={"US500": session_contract()}, as_of=cutoff, control_draws=2)
    original = desk.evaluate_mt5_roc_reset(history={"US500": rows}, **kwargs)
    broken_future = [*rows[:-1], replace(rows[-1], close=D("NaN"))]
    assert original == desk.evaluate_mt5_roc_reset(history={"US500": broken_future}, **kwargs)


def test_roc_rejects_stale_opening_quote():
    row = roc_rows(1)[0]
    row = replace(row, opening=replace(row.opening, at=row.opening.at + timedelta(seconds=31)))
    with pytest.raises(desk.Mt5DeskValidationError, match="boundary"):
        desk.evaluate_mt5_roc_reset({"US500": session_contract()}, {"US500": [row]}, as_of=row.close_at)


def test_snapshot_is_json_and_invariant_to_input_order_and_decimal_context(halt):
    assets = [market("EURUSD"), market("GBPUSD")]
    kwargs = dict(as_of=NOW, halt_path=halt)
    original = desk.build_mt5_demo_desks_snapshot(account(), carry_markets=assets, **kwargs)
    with localcontext() as context:
        context.prec = 8
        other = desk.build_mt5_demo_desks_snapshot(account(), carry_markets=assets[::-1], **kwargs)
    assert original == other
    assert len(original["snapshot_sha256"]) == 64
    json.dumps(original, allow_nan=False)
    modified = desk.build_mt5_demo_desks_snapshot(account(), carry_markets=[market(long="51"), assets[1]], **kwargs)
    assert original["snapshot_sha256"] != modified["snapshot_sha256"]


def test_prefix_includes_three_desks_and_changes_only_with_observed_payloads(halt):
    sessions = session_rows(257)
    bars = roc_rows()
    cutoff = sessions[-3].opening.at
    carry_before = desk.CarryFrame(bars[-1].close_at, account(as_of=bars[-1].close_at,
                                                            risk_day=bars[-1].close_at.date()), ())
    carry_after = desk.CarryFrame(WED, account(as_of=WED, risk_day=WED.date()), ())
    kwargs = dict(contracts={"US500": session_contract()}, session_history={"US500": sessions},
                  roc_history={"US500": bars}, carry_history=[carry_before, carry_after], control_draws=2)
    result = desk.prove_causality(cutoff, **kwargs)
    assert result["invariant"]
    assert len(result["prefix_sha256"]) == 64
    assert result["prefix_sha256"] == result["truncated_prefix_sha256"] == result["shuffled_prefix_sha256"]
    assert result["perturbed_payloads"]["session"] > 0
    assert result["perturbed_payloads"]["carry"] > 0
    old = sessions[20]
    sessions[20] = replace(old, overnight_swap_usd_per_lot=D("-3"))
    assert result["prefix_sha256"] != desk.prove_causality(cutoff, **kwargs)["prefix_sha256"]


def test_roc_prefix_shuffles_future_ohlc_and_open_payloads(halt):
    rows = roc_rows()
    result = desk.prove_causality(rows[300].opening.at, contracts={"US500": session_contract()},
                                  roc_history={"US500": rows}, control_draws=2)
    assert result["invariant"] and result["perturbed_payloads"]["roc"] >= 59


def test_module_has_no_terminal_or_live_imports():
    assert desk.PAPER_SHADOW_ONLY and not desk.LIVE_ORDER_CAPABLE
    assert desk.MT5_DEMO_ONLY and desk.LIVE_MT5_FORBIDDEN
    tree = ast.parse(Path(desk.__file__).read_text(encoding="utf-8"))
    roots = ("MetaTrader5", "apex.live", "ccxt", "apex.execution.brokers")
    imports = [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
    imports += [node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
    assert all(not name.startswith(roots) for name in imports)

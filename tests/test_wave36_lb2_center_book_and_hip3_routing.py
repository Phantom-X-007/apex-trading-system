from decimal import Decimal, localcontext

import pytest

from apex.live import mainnet, stack_exec


def test_center_book_conserves_deltas_and_sorts_inputs():
    inputs = {
        "xyz:NVDA": {"fade": Decimal("0")},
        "BTC": {"trend": Decimal("1200"), "fade": Decimal("-800")},
    }
    result = stack_exec.net_sleeve_deltas_center_book(inputs)
    btc = result["BTC"]
    assert list(result) == ["BTC", "xyz:NVDA"]
    assert list(btc["sleeve_deltas"]) == ["fade", "trend"]
    assert btc["gross_abs_delta"] == Decimal("2000")
    assert btc["net_external_delta"] == Decimal("400")
    assert btc["internal_crossed_abs"] == Decimal("800")
    assert btc["external_fee_reduction_pct"] == Decimal("80")
    assert result["xyz:NVDA"]["external_fee_reduction_pct"] == Decimal("0")
    reversed_inputs = {coin: dict(reversed(sleeves.items())) for coin, sleeves in reversed(inputs.items())}
    assert stack_exec.net_sleeve_deltas_center_book(reversed_inputs) == result


def test_center_book_keeps_exact_weights_in_low_precision_context():
    small = Decimal("0.000000000000000001")
    with localcontext(prec=4):
        plan = stack_exec.center_book_targets(
            {"BTC": {"carry": Decimal("0.123456789123456790"), "fade": Decimal("-0.123456789123456789")}},
            {"BTC": Decimal("0.05"), "xyz:NVDA": Decimal("-0.02")},
        )
    assert plan["center_book"]["BTC"]["net_external_delta"] == small
    assert plan["center_book"]["BTC"]["internal_crossed_abs"] == Decimal("0.123456789123456789")
    assert list(plan["external_targets"]) == ["BTC", "xyz:NVDA"]
    assert plan["external_targets"] == {"BTC": Decimal("0.050000000000000001"), "xyz:NVDA": Decimal("-0.02")}


@pytest.mark.parametrize("flags", [{"halt_active": True}, {"flatten_active": True}, {"reduce_only_symbols": {"BTC"}}])
@pytest.mark.parametrize("sign", [1, -1])
def test_center_book_preserves_exit_when_other_sleeves_offset_it(flags, sign):
    held = sign * Decimal("0.08")
    plan = stack_exec.center_book_targets(
        {"BTC": {"exit": -held, "entry": sign * Decimal("0.12")}}, {"BTC": held}, **flags,
    )
    btc = plan["center_book"]["BTC"]
    assert btc["risk_reduction_priority"]
    assert btc["netting_refused"]
    assert btc["net_external_delta"] == sign * Decimal("0.04")
    assert plan["external_targets"]["BTC"] == Decimal("0")


def test_center_book_prioritizes_reductions_even_when_the_net_is_reducing():
    options = {"reduce_only_symbols": {"BTC"}}
    deltas = {"BTC": {"exit": Decimal("-0.04"), "entry": Decimal("0.03")}}
    plan = stack_exec.center_book_targets(deltas, {"BTC": Decimal("0.10")}, **options)
    assert plan["external_targets"]["BTC"] == Decimal("0.06")
    assert stack_exec.net_sleeve_deltas_center_book(deltas, **options)["BTC"]["external_target"] is None
    assert stack_exec.center_book_targets(deltas, {}, **options)["external_targets"]["BTC"] == Decimal("0")


def test_center_book_clamps_reduction_at_flat():
    plan = stack_exec.center_book_targets(
        {"BTC": {"exit": Decimal("-0.20")}}, {"BTC": Decimal("0.08")}, halt_active=True,
    )
    assert plan["external_targets"]["BTC"] == Decimal("0")
    assert plan["center_book"]["BTC"]["netting_refused"]


@pytest.mark.parametrize("bad", [True, Decimal("NaN"), Decimal("sNaN"), Decimal("Inf"), float("-inf"), "bad", None])
def test_center_book_rejects_invalid_deltas_and_positions(bad):
    with pytest.raises(ValueError):
        stack_exec.net_sleeve_deltas_center_book({"BTC": {"fade": bad}})
    with pytest.raises(ValueError):
        stack_exec.center_book_targets({"BTC": {"fade": Decimal("0")}}, {"BTC": bad})


@pytest.mark.parametrize("bad", [b"BTC", bytearray(b"BTC"), "BTC", {"BTC": 1}, 7, [1, None], ["BTC", " "], ["BTC "], [""], [["BTC"]]])
def test_center_book_rejects_malformed_reduce_only_symbols(bad):
    deltas = {"BTC": {"exit": Decimal("-0.04")}}
    with pytest.raises(ValueError):
        stack_exec.net_sleeve_deltas_center_book(deltas, reduce_only_symbols=bad, current_positions={"BTC": Decimal("0.1")})
    with pytest.raises(ValueError):
        stack_exec.center_book_targets(deltas, {"BTC": Decimal("0.1")}, reduce_only_symbols=bad)


@pytest.mark.parametrize("coin", ["BTC ", " BTC", "BTC\n", " ", ""])
def test_center_book_rejects_untrimmed_or_blank_symbol_keys(coin):
    with pytest.raises(ValueError):
        stack_exec.net_sleeve_deltas_center_book({coin: {"fade": Decimal("1")}})
    with pytest.raises(ValueError):
        stack_exec.net_sleeve_deltas_center_book({"BTC": {"fade": Decimal("1")}}, current_positions={coin: Decimal("1")})
    with pytest.raises(ValueError):
        stack_exec.center_book_targets({"BTC": {"fade": Decimal("1")}}, {coin: Decimal("1")})


def test_center_book_accepts_any_iterable_of_clean_reduce_only_symbols():
    deltas = {"BTC": {"exit": Decimal("-0.04"), "entry": Decimal("0.03")}}
    for symbols in (["BTC"], ("BTC",), frozenset({"BTC"}), (s for s in ["BTC"])):
        plan = stack_exec.center_book_targets(deltas, {"BTC": Decimal("0.10")}, reduce_only_symbols=symbols)
        assert plan["center_book"]["BTC"]["risk_reduction_priority"]


@pytest.mark.parametrize(("symbol", "growth", "maker", "expected"), [
    ("xyz:NVDA", True, False, "0.9"),
    ("xyz:NVDA", True, True, "0.3"),
    ("xyz:NVDA", False, False, "9.0"),
    ("xyz:NVDA", False, True, "3.0"),
    ("io:XYZ", True, False, "0.9"),
    ("io:XYZ", False, False, "9.0"),
    ("para:ABC", True, True, "0.3"),
    ("para:ABC", False, False, "9.0"),
    ("BTC", True, True, "1.5"),
    ("BTC", False, False, "4.5"),
    ("BTC", True, False, "4.5"),
])
def test_hip3_builder_markets_pay_double_core_fees_with_growth_discount(symbol, growth, maker, expected):
    rate = mainnet.hip3_effective_fee_bps(symbol, growth_mode_active=growth, is_maker=maker)
    assert isinstance(rate, Decimal)
    assert rate == Decimal(expected)


def test_hip3_fee_uses_supplied_schedule_with_exact_decimal():
    with localcontext(prec=2):
        assert mainnet.hip3_effective_fee_bps(
            "xyz:NVDA", base_taker_bps=Decimal("9.123456789"), growth_mode_active=True,
        ) == Decimal("1.8246913578")
        assert mainnet.hip3_effective_fee_bps("xyz:NVDA", base_taker_bps=Decimal("9.123456789")) == Decimal("18.246913578")
        assert mainnet.hip3_effective_fee_bps("BTC", base_taker_bps=Decimal("9.123456789")) == Decimal("9.123456789")


@pytest.mark.parametrize("symbol", ["xyz:NVDA ", " xyz:NVDA", "xyz:NVDA\n", "BTC ", " ", "", ":NVDA", "xyz:", " :NVDA", "xyz: ", "xyz :NVDA", "xyz: NVDA", None, 7])
def test_hip3_rejects_blank_untrimmed_or_malformed_symbols(symbol):
    with pytest.raises(ValueError):
        mainnet.hip3_effective_fee_bps(symbol)


@pytest.mark.parametrize("bad", [True, Decimal("NaN"), Decimal("Inf"), Decimal("-0.1"), Decimal("1001"), "bad"])
def test_hip3_rejects_invalid_fee_on_either_side(bad):
    for symbol in ("xyz:NVDA", "BTC"):
        for field in ("base_taker_bps", "base_maker_bps"):
            with pytest.raises(ValueError):
                mainnet.hip3_effective_fee_bps(symbol, **{field: bad})


@pytest.mark.parametrize("flag", ["growth_mode_active", "is_maker"])
@pytest.mark.parametrize("bad", ["False", "True", 1, 0, None])
def test_hip3_rejects_non_bool_mode_flags(flag, bad):
    with pytest.raises(ValueError):
        mainnet.hip3_effective_fee_bps("xyz:NVDA", **{flag: bad})


@pytest.mark.parametrize("requested", ["ALO", "Alo", "alo", "Gtc", "GTC"])
@pytest.mark.parametrize("exit_state", [{"is_reduce_only": True}, {"flatten_active": True}, {"halt_active": True, "is_reduce_only": True}])
@pytest.mark.parametrize("rtt", [None, Decimal("0"), Decimal("41"), Decimal("NaN"), True, Decimal("-1")])
def test_protective_reductions_cross_as_ioc_whether_alo_or_gtc(requested, exit_state, rtt):
    result = mainnet.resolve_order_tif_with_alo_guard(
        requested, rtt_ms=rtt, measured_alo_edge_bps=Decimal("NaN"), **exit_state,
    )
    assert result["tif"] == "Ioc"
    assert result["urgent_exit_alo_override"] is True
    assert result["allow_alo"] is False
    assert result["fallback_reason"] == f"{requested.upper()}_URGENT_EXIT"


@pytest.mark.parametrize("requested", ["Alo", "Ioc", "Gtc"])
@pytest.mark.parametrize("flags", [{"halt_active": True}, {"halt_active": True, "rtt_ms": Decimal("1")}])
def test_halt_refuses_new_entry_and_never_labels_it_an_urgent_exit(requested, flags):
    result = mainnet.resolve_order_tif_with_alo_guard(requested, measured_alo_edge_bps=Decimal("1"), **flags)
    assert result["tif"] is None
    assert result["allow_alo"] is False
    assert result["fallback_reason"] == "HALT_BLOCKS_NEW_ENTRY"
    assert result["urgent_exit_alo_override"] is False


@pytest.mark.parametrize("requested", ["Alo", "Ioc", "Gtc"])
def test_halt_still_lets_reductions_cross(requested):
    result = mainnet.resolve_order_tif_with_alo_guard(requested, halt_active=True, is_reduce_only=True)
    assert result["tif"] == "Ioc"
    assert result["fallback_reason"] in {None, "ALO_URGENT_EXIT", "GTC_URGENT_EXIT"}


@pytest.mark.parametrize("field", ["is_reduce_only", "halt_active", "flatten_active"])
@pytest.mark.parametrize("bad", ["False", "True", "", 1, 0, None, Decimal("1")])
def test_alo_guard_rejects_non_bool_flags_and_never_leaks_them(field, bad):
    with pytest.raises(ValueError):
        mainnet.resolve_order_tif_with_alo_guard("Alo", **{field: bad})


def test_gtc_entry_is_left_passive_without_a_protective_flag():
    result = mainnet.resolve_order_tif_with_alo_guard("Gtc")
    assert (result["tif"], result["fallback_reason"], result["urgent_exit_alo_override"]) == ("Gtc", None, False)


@pytest.mark.parametrize(("telemetry", "reason"), [
    ({"rtt_ms": Decimal("40.00000000001")}, "ALO_RTT_TOO_HIGH"),
    ({"measured_alo_edge_bps": Decimal("-0.31")}, "ALO_NEGATIVE_TAPE_EDGE"),
    ({"measured_alo_edge_bps": Decimal("0")}, "ALO_NEGATIVE_TAPE_EDGE"),
    ({"rtt_ms": True}, "ALO_INVALID_RTT"),
    ({"rtt_ms": Decimal("-1")}, "ALO_INVALID_RTT"),
    ({"rtt_ms": Decimal("NaN")}, "ALO_INVALID_RTT"),
    ({"max_alo_rtt_ms": Decimal("Infinity")}, "ALO_INVALID_RTT"),
    ({"measured_alo_edge_bps": False}, "ALO_INVALID_TAPE_EDGE"),
    ({"measured_alo_edge_bps": Decimal("Inf")}, "ALO_INVALID_TAPE_EDGE"),
    ({}, "ALO_MISSING_TELEMETRY"),
    ({"rtt_ms": Decimal("12")}, "ALO_MISSING_TELEMETRY"),
    ({"measured_alo_edge_bps": Decimal("0.01")}, "ALO_MISSING_TELEMETRY"),
])
def test_alo_refuses_bad_entry_telemetry(telemetry, reason):
    result = mainnet.resolve_order_tif_with_alo_guard("Alo", **telemetry)
    assert result["tif"] == "Ioc"
    assert result["fallback_reason"] == reason
    assert not result["allow_alo"]
    assert not result["urgent_exit_alo_override"]


def test_alo_accepts_entry_at_rtt_limit_and_leaves_existing_ioc_alone():
    decision = mainnet.resolve_order_tif_with_alo_guard("ALO", rtt_ms=Decimal("40"), measured_alo_edge_bps=Decimal("0.01"))
    assert decision["allow_alo"]
    assert decision["tif"] == "Alo"
    assert decision["fallback_reason"] is None
    result = mainnet.resolve_order_tif_with_alo_guard("Ioc", rtt_ms=True, flatten_active=True)
    assert result["tif"] == "Ioc"
    assert not result["urgent_exit_alo_override"]

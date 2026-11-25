"""Outage accounting regressions; all inputs are synthetic, no files or venue."""
import pandas as pd
import pytest

from apex import stress_committee as sc

MECH_USD = 5_000.0      # a fixed mainnet book size: books() otherwise reads the PC's state/mainnet/config.json cap


def run_path(returns, funding, up, weight=0.05):
    book = {"weights": {"ALT": weight}, "parts": {"carry": {"ALT": weight}, "band": {}, "fade": {}}}
    shock = sc.Shock("audit", "synthetic outage", pd.DataFrame({"ALT": returns}),
                     pd.DataFrame({"ALT": funding}), up=up, pc=[False] * len(up))
    return sc.simulate_shock(book, sc.books(mainnet_equity=MECH_USD)["mainnet"], shock, sc.Liquidity(), exch=False)


def test_terminal_outage_keeps_market_loss_and_no_execution():
    result = run_path([-0.1, -0.1], [0, 0], [False, False])
    assert result["loss"] == pytest.approx(0.0095)
    assert result["worst"] == pytest.approx(0.0095)
    assert result["slippage_pct"] == 0
    assert result["pc_stop"] is None


@pytest.mark.parametrize("weight,expected", [(0.05, 0.001), (-0.05, -0.001)])
def test_outage_books_supplied_funding_with_position_sign(weight, expected):
    result = run_path([0, 0], [0.01, 0.01], [False, False], weight)
    assert result["loss"] == pytest.approx(expected)


def test_reopening_does_not_double_book_outage_moves_or_drop_funding():
    result = run_path([-0.1, -0.1, 0.1], [0.01, 0.01, 0], [False, False, True])
    # Price loss .05 * (1 - .9*.9*1.1), funding .045*.01 + .0405*.01.
    assert result["loss"] == pytest.approx(round(0.00545 + 0.000855, 4))


def test_outage_recovery_retains_economic_low():
    result = run_path([-0.2, 0.25, 0], [0, 0, 0], [False, False, True])
    assert result["loss"] == 0
    assert result["worst"] == pytest.approx(0.01)

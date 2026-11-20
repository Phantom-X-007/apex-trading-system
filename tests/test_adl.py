"""ADL estimate: the formula as written, the bands, read-only behaviour, and that a broken read never becomes a problem line."""
import pytest

from apex import adl


def pos(coin, szi, upnl, margin, value):
    return {"position": {"coin": coin, "szi": str(szi), "unrealizedPnl": str(upnl), "marginUsed": str(margin), "positionValue": str(value)}}


def state(av, *ps):
    return {"marginSummary": {"accountValue": str(av)}, "assetPositions": list(ps)}


def test_formula_is_pnl_on_margin_times_size_against_the_account():
    assert adl.adl_priority(30.0, 100.0, 300.0, 1000.0) == pytest.approx(0.3 * 0.3)
    assert adl.adl_priority(-5.0, 100.0, 300.0, 1000.0) == 0.0          # only winners are deleveraged
    assert adl.adl_priority(5.0, 0.0, 300.0, 1000.0) == 0.0             # no margin: no ratio
    assert adl.adl_priority(5.0, 10.0, 300.0, 0.0) == 0.0


def test_rows_are_ranked_and_banded():
    s = state(1000, pos("BTC", 1, 90, 100, 1500), pos("ETH", -2, 10, 100, 400), pos("SOL", 5, -20, 50, 300), pos("DOGE", 0, 99, 1, 1))
    rows = adl.estimate([s])
    assert [r["coin"] for r in rows] == ["BTC", "ETH", "SOL"]            # a zero-size entry is not a position
    assert rows[0]["score"] == pytest.approx(0.9 * 1.5) and rows[0]["band"] == "HIGH"
    assert rows[1]["score"] == pytest.approx(0.1 * 0.4) and rows[1]["band"] == "low" and rows[1]["side"] == "short"
    assert rows[2]["score"] == 0.0 and rows[2]["band"] == "low"


def test_the_builder_dex_positions_count_and_account_value_can_be_given():
    a, b = state(1000, pos("BTC", 1, 10, 100, 100)), state(0, pos("xyz:TSLA", 1, 50, 50, 500))
    assert [r["coin"] for r in adl.estimate([a, b])] == ["xyz:TSLA", "BTC"]
    assert adl.estimate([a, b], account_value=2000.0)[0]["size_vs_account"] == pytest.approx(0.25)    # a unified account's USDC equity


def test_status_line_says_unverified_and_names_the_top_band():
    assert adl.status_line([]) == "ADL estimate: no open positions"
    loss = adl.estimate([state(1000, pos("SOL", 5, -20, 50, 300))])
    assert "none of 1 positions is in profit" in adl.status_line(loss)
    rows = adl.estimate([state(1000, pos("BTC", 1, 90, 100, 1500), pos("ETH", 1, 1, 100, 100))])
    line = adl.status_line(rows)
    assert "unverified" in line and "TOP-RISK band: BTC" in line and "highest BTC 1.35" in line
    assert "none in the top-risk band" in adl.status_line(adl.estimate([state(1000, pos("ETH", 1, 1, 100, 100))]))


def test_only_the_top_band_raises_an_alert_and_only_two_public_reads_are_made():
    asked = []

    def fake(body):
        asked.append(body)
        return state(1000, pos("BTC", 1, 90, 100, 1500), pos("ETH", 1, 1, 100, 100)) if "dex" not in body else {"assetPositions": []}

    lines, bad = adl.adl_lines("0xabc", post=fake)
    assert len(lines) == 1 and len(bad) == 1 and bad[0].startswith("BTC long is in the top ADL-risk band") and "unverified" in bad[0]
    assert [a["type"] for a in asked] == ["clearinghouseState"] * 2 and all(a["user"] == "0xabc" for a in asked)    # reads only, no signed action


def test_no_address_means_nothing_to_say_and_a_failed_read_is_a_line_not_a_problem(monkeypatch):
    monkeypatch.delenv("HL_MAINNET_ADDRESS", raising=False)
    assert adl.adl_lines(post=lambda b: {}) == ([], [])

    def down(body):
        raise RuntimeError("gave up")

    lines, bad = adl.adl_lines("0xabc", post=down)
    assert bad == [] and "could not be read" in lines[0]


def test_module_only_reads_and_never_touches_keys_or_orders():
    src = open(adl.__file__, encoding="utf-8").read()
    assert "AGENT_KEY" not in src and "/exchange" not in src and "sign_" not in src and "import requests" not in src
    assert adl.ADL_DOCS_URL.startswith("<")             # the docs link is still a placeholder: the formula is unverified

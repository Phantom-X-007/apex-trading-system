"""ADL estimate: Hyperliquid's verified formula (mark/entry * notional/account_value), bands, read-only behaviour, and fault isolation."""
import pytest

from apex import adl


def pos(coin, szi, upnl, margin, value, entry_px=None):
    p = {"coin": coin, "szi": str(szi), "unrealizedPnl": str(upnl), "marginUsed": str(margin), "positionValue": str(value)}
    if entry_px is not None:
        p["entryPx"] = str(entry_px)
    return {"position": p}


def state(av, *ps):
    return {"marginSummary": {"accountValue": str(av)}, "assetPositions": list(ps)}


def test_formula_matches_hyperliquid_docs_for_longs_and_symmetric_shorts():
    # Long: mark 150, entry 100 -> 1.5; notional 2000 / account 1000 -> 2.0 => index 3.0
    assert adl.adl_priority(150.0, 100.0, 2000.0, 1000.0, upnl=500.0, side="long") == pytest.approx(1.5 * 2.0)
    # Short winner: entry 100, mark 80 -> symmetric gain 100/80 = 1.25; notional 800 / account 1000 -> 0.8 => index 1.0
    assert adl.adl_priority(80.0, 100.0, 800.0, 1000.0, upnl=200.0, side="short") == pytest.approx(1.25 * 0.8)
    # Only positions in profit are ADL candidates
    assert adl.adl_priority(90.0, 100.0, 2000.0, 1000.0, upnl=-100.0, side="long") == 0.0
    assert adl.adl_priority(150.0, 100.0, 2000.0, 0.0, upnl=500.0, side="long") == 0.0
    assert adl.adl_priority(150.0, 100.0, 0.0, 1000.0, upnl=500.0, side="long") == 0.0


def test_pilot_5pct_leg_ranks_low_while_concentrated_levered_winner_flags_high():
    # Pilot leg: 5% of account ($50 notional on $1000 equity) up +50% -> index = 1.5 * 0.05 = 0.075 (low)
    pilot_leg = adl.adl_priority(150.0, 100.0, 50.0, 1000.0, upnl=16.67, side="long")
    assert pilot_leg == pytest.approx(0.075)
    assert adl.band_of(pilot_leg) == "low"
    # Concentrated 2.5x leg up +40% -> index = 1.4 * 2.5 = 3.5 (HIGH)
    conc_leg = adl.adl_priority(140.0, 100.0, 2500.0, 1000.0, upnl=714.0, side="long")
    assert conc_leg == pytest.approx(3.5)
    assert adl.band_of(conc_leg) == "HIGH"


def test_rows_are_ranked_and_banded():
    s = state(
        1000,
        pos("BTC", 2, 1000, 300, 3000, entry_px=1000),      # mark 1500 / entry 1000 = 1.5; 3000/1000 = 3.0 -> 4.5 (HIGH)
        pos("ETH", -10, 200, 100, 1000, entry_px=120),      # mark 100, entry 120 -> 1.2; 1000/1000 = 1.0 -> 1.2 (low)
        pos("SOL", 5, -20, 50, 300, entry_px=64),           # losing -> 0.0
        pos("DOGE", 0, 99, 1, 1, entry_px=1),               # zero size -> omitted
    )
    rows = adl.estimate([s])
    assert [r["coin"] for r in rows] == ["BTC", "ETH", "SOL"]
    assert rows[0]["score"] == pytest.approx(4.5) and rows[0]["band"] == "HIGH"
    assert rows[1]["score"] == pytest.approx(1.2) and rows[1]["band"] == "low" and rows[1]["side"] == "short"
    assert rows[2]["score"] == 0.0 and rows[2]["band"] == "low"


def test_the_builder_dex_positions_count_and_account_value_can_be_given():
    a = state(1000, pos("BTC", 1, 10, 100, 100, entry_px=90))
    b = state(0, pos("xyz:TSLA", 2, 200, 50, 600, entry_px=200))
    assert [r["coin"] for r in adl.estimate([a, b])] == ["xyz:TSLA", "BTC"]
    assert adl.estimate([a, b], account_value=2000.0)[0]["size_vs_account"] == pytest.approx(0.30)


def test_status_line_cites_verified_formula_and_names_the_top_band():
    assert adl.status_line([]) == "ADL estimate: no open positions"
    loss = adl.estimate([state(1000, pos("SOL", 5, -20, 50, 300, entry_px=64))])
    assert "none of 1 positions is in profit" in adl.status_line(loss)
    rows = adl.estimate([state(1000, pos("BTC", 2, 1000, 300, 3000, entry_px=1000), pos("ETH", 1, 1, 100, 100, entry_px=99))])
    line = adl.status_line(rows)
    assert "HL formula 2026-11-22" in line and "TOP-RISK band: BTC" in line and "highest BTC 4.50" in line
    assert "unverified" not in line
    assert "none in the top-risk band" in adl.status_line(adl.estimate([state(1000, pos("ETH", 1, 1, 100, 100, entry_px=99))]))


def test_only_the_top_band_raises_an_alert_and_only_two_public_reads_are_made():
    asked = []

    def fake(body):
        asked.append(body)
        return state(1000, pos("BTC", 2, 1000, 300, 3000, entry_px=1000), pos("ETH", 1, 1, 100, 100, entry_px=99)) if "dex" not in body else {"assetPositions": []}

    lines, bad = adl.adl_lines("0xabc", post=fake)
    assert len(lines) == 1 and len(bad) == 1 and bad[0].startswith("BTC long is in the top ADL-risk band")
    assert "previous mark price" in bad[0] and "unverified" not in bad[0]
    assert [a["type"] for a in asked] == ["clearinghouseState"] * 2 and all(a["user"] == "0xabc" for a in asked)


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
    assert adl.ADL_DOCS_URL.startswith("https://hyperliquid.gitbook.io/")

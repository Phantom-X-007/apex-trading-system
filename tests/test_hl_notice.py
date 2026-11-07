import numpy as np
import pandas as pd
import pytest

from apex import hl_notice as hn
from apex.data import notices as dn

COLS = ["BTCUSDT", "ACTUSDT", "BLURUSDT", "QKCUSDT", "1000PEPEUSDT", "EPICUSDT", "INSUSDT"]
MS = int(pd.Timestamp("2024-06-18 07:00").timestamp() * 1000)


@pytest.mark.parametrize("title,want", [
    ("Binance Will Extend the Monitoring Tag to Include ACT, BLUR, PIVX & QKC on 2026-06-18", ["ACT", "BLUR", "PIVX", "QKC"]),
    ("Binance Will Extend the Monitoring Tag to GPS on 2025-03-07", ["GPS"]),
    ("Binance Will Extend the Monitoring Tag to Include BETA, BOND, WTC and XEM on 2023-10-04", ["BETA", "BOND", "WTC", "XEM"]),
    ("Binance Will Extend the Monitoring Tag to Include STMX & TROY, Remove the Monitoring Tag for CVX & SUN, and Remove the Seed Tag for A on 2025-02-01", ["STMX", "TROY"]),
    ("Binance Will Extend the Monitoring Tag to Include BLZ, KEY & VITE and Remove the Seed Tag for PENDLE & SEI on 2024-12-01", ["BLZ", "KEY", "VITE"]),
    ("Binance Will Change the Monitoring Tag Inclusion Frequency to Monthly and Extend the Monitoring Tag to Include AERGO, ALCX on 2025-04-01", ["AERGO", "ALCX"]),
    ("Binance Will Remove the Monitoring Tag for ZEC and the Seed Tag for ENA on 2025-07-09", []),
    ("Introducing Seed Tags & Monitoring Tags for Tokens with High Volatility and Risks", []),
])
def test_parse_tag(title, want):
    assert dn.parse_tag(title) == want


@pytest.mark.parametrize("title,want", [
    ("Binance Will Delist EPIC, QUICK on 2026-10-28", ["EPIC", "QUICK"]),
    ("Binance Will Delist AE & HC on 2020/12/30", ["AE", "HC"]),
    ("Binance Will Delist ARN, FUEL and LUN on 2020/07/20", ["ARN", "FUEL", "LUN"]),
    ("Binance Will Delist Insolar (INS) on 2020/09/11", ["INS"]),
    ("Binance Will Delist All FTX Leveraged Tokens", []),
    ("Binance Will Delist Non-MiCA Compliant Stablecoin Trading Pairs For EEA Users on 2025-03-31", []),
    ("Notice of Removal of Spot Trading Pairs - 2026-10-30", []),
    ("Binance Futures Will Delist PTBUSDT and MITOUSDT USD-M Perpetual Contracts (2026-10-23)", []),
])
def test_parse_delist(title, want):
    assert dn.parse_delist(title) == want


def test_to_perp_finds_scaled_contracts_and_nothing_else():
    assert dn.to_perp("ACT", COLS) == "ACTUSDT" and dn.to_perp("PEPE", COLS) == "1000PEPEUSDT" and dn.to_perp("NOPE", COLS) is None


def test_events_keep_release_day_kind_and_drop_coins_without_a_perp():
    rows = [{"title": "Binance Will Extend the Monitoring Tag to Include ACT & NOPE on 2024-06-18", "release_ms": MS},
            {"title": "Binance Will Extend the Monitoring Tag to Include ACT & NOPE on 2024-06-18", "release_ms": MS},
            {"title": "Binance Will Delist EPIC on 2024-07-01", "release_ms": MS + 3600000}]
    e = dn.events(rows, COLS)
    assert list(zip(e["kind"], e["coin"])) == [("tag", "ACTUSDT"), ("delist", "EPICUSDT")]
    assert e["date"].iloc[0] == pd.Timestamp("2024-06-18") and e["released"].iloc[0] == pd.Timestamp("2024-06-18 07:00")


def test_events_on_nothing_keeps_the_columns():
    assert list(dn.events([], COLS).columns) == ["date", "released", "kind", "coin", "title"]


def test_fetch_stops_before_the_first_date_and_raises_on_a_failed_page():
    old, new = int(pd.Timestamp("2021-06-01").timestamp() * 1000), int(pd.Timestamp("2024-06-01").timestamp() * 1000)
    pages = {1: [{"title": "a", "releaseDate": new}], 2: [{"title": "b", "releaseDate": old}], 3: [{"title": "c", "releaseDate": old}]}
    assert [r["title"] for r in dn.fetch(1, lambda c, p: {"articles": pages[p]}, pause=0)] == ["a", "b"]

    def bad(c, p):
        raise OSError("down")
    with pytest.raises(OSError):
        dn.fetch(1, bad, pause=0)


def _elig():
    idx = pd.date_range("2024-06-01", periods=30)
    e = pd.DataFrame(True, index=idx, columns=["BTCUSDT", "ACTUSDT", "EPICUSDT"])
    e.loc[:"2024-06-10", "EPICUSDT"] = False
    return e


def _notices(rows):
    return pd.DataFrame([{"date": pd.Timestamp(d), "kind": k, "coin": c} for d, k, c in rows])


def test_sides_merge_both_kinds_on_the_release_day_and_only_when_eligible():
    s = hn.notice_sides(_notices([("2024-06-05", "tag", "ACTUSDT"), ("2024-06-06", "tag", "EPICUSDT"), ("2024-06-20", "delist", "EPICUSDT"),
                                  ("2030-01-01", "tag", "ACTUSDT"), ("2024-06-07", "tag", "GONEUSDT"), ("2024-06-08", "other", "ACTUSDT")]), _elig())
    assert s.at[pd.Timestamp("2024-06-05"), "ACTUSDT"] == -1.0 and s.at[pd.Timestamp("2024-06-20"), "EPICUSDT"] == -1.0
    assert (s != 0).sum().sum() == 2                 # under the floor, other kinds, off the calendar and unknown coins are not events


def test_floor_uses_only_earlier_volume_and_needs_age():
    idx = pd.date_range("2024-01-01", periods=100)
    P = pd.DataFrame({"X": 1.0}, index=idx)
    Q = pd.DataFrame({"X": 3e6}, index=idx)
    m = hn.floor_mask(P, Q)["X"]
    assert not m.iloc[59] and m.iloc[60]             # 60 days of history before the day
    Q2 = Q.copy()
    Q2.iloc[80:] = 0.0
    assert hn.floor_mask(P, Q2)["X"].iloc[80]        # the crash on a day cannot change that day's mask
    Q3 = pd.DataFrame({"X": 1e6}, index=idx)
    assert not hn.floor_mask(P, Q3)["X"].any()


def test_no_position_before_the_notice_and_it_ends_after_the_hold():
    """The notice is public by the close, and the book must hold nothing earlier. Lookahead here would be the whole result."""
    idx = pd.date_range("2024-01-01", periods=150)
    rng = np.random.default_rng(1)
    P = pd.DataFrame(np.exp(rng.normal(0, 0.02, (150, 2)).cumsum(axis=0)), index=idx, columns=["BTCUSDT", "ACTUSDT"])
    sides = pd.DataFrame(0.0, index=idx, columns=P.columns)
    t = idx[100]
    sides.at[t, "ACTUSDT"] = -1.0
    w = hn.spike_weights(sides, P, hold=hn.HOLD_DAYS)["ACTUSDT"]
    assert (w.loc[:idx[99]] == 0).all() and w.loc[t] < 0
    held = w[w != 0]
    assert len(held) == hn.HOLD_DAYS and held.index[0] == t and (held < 0).all()


def test_counts_split_by_the_registered_dates():
    idx = pd.to_datetime([hn.DEV_START, hn.DEV_END, hn.HOLD_START, hn.HOLD_END])
    s = pd.DataFrame({"X": [-1.0, -1.0, -1.0, 0.0]}, index=idx)
    assert hn.counts(s) == (2, 1)


REAL_CELLS = ["Fellow Binancians,", "Binance Futures will update the leverage and margin tiers of IPUSDT, BANUSDT, and OMUSDT USD-M Perpetual Contracts at", "2025-02-23 07:30 (UTC),",
              "Updates to Leverage & Margin Tiers:", "IPUSDT (USD-M Perpetual Contract)", "Previous Leverage and Margin Tiers", "New Leverage and Margin Tiers",
              "Leverage Before Change", "Position Before Change (Notional Value in USDT)", "Maintenance Margin Rate Before Change",
              "Leverage After Change", "Position After Change (Notional Value in USDT)", "Maintenance Margin Rate After Change",
              "21 - 25x", "0 < Position ≤ 5,000", "1.00%", "16 - 20x", "5,000 < Position ≤ 10,000", "1.50%", "8x", "0 < Position ≤ 10,000", "1.50%", "11 - 15x", "10,000 < Position ≤ 30,000", "2.00%",
              "USD-M STPTUSDT Perpetual Contract", "Previous Leverage and Margin Tiers", "9 - 10x", "0 < Position ≤ 5,000", "1.00%", "9 - 10x", "0 < Position ≤ 5,000", "2.00%",
              "BANUSDT (USD-M Perpetual Contract)", "Previous Leverage and Margin Tiers", "20x", "0 < Position ≤ 5,000", "1.00%"]


def test_parse_leverage_reads_old_and_new_maximum_and_leaves_out_half_tables():
    assert dn.parse_leverage(REAL_CELLS) == {"IPUSDT": (25, 8), "STPTUSDT": (10, 10)}


@pytest.mark.parametrize("cell,want", [("21 - 25x", 25), ("8x", 8), ("1 - 2 x", 2), ("1.00%", None), ("Fellow", None)])
def test_max_leverage(cell, want):
    assert dn.max_leverage(cell) == want


def test_body_cells_walks_the_stored_tree_and_decodes():
    body = '{"node":"root","child":[{"node":"element","child":[{"node":"text","text":"0 &lt; Position"},{"node":"text","text":"  "}]},{"node":"text","text":"8x"}]}'
    assert dn.body_cells(body) == ["0 < Position", "8x"]


@pytest.mark.parametrize("title,want", [
    ("Updates on the Leverage & Margin Tiers of Multiple USD-M Perpetual Contracts (2025-02-23)", True),
    ("Binance Futures Will Delist and Update the Leverage & Margin Tiers of USD-M REEFUSDT Perpetual Contract", False),
    ("Updates on Funding Rate Settlement Frequency of USD-M BANUSDT Perpetual Contract", False),
])
def test_is_leverage_notice(title, want):
    assert dn.is_leverage_notice(title) is want


def test_leverage_events_count_unparsed_notices_and_keep_known_contracts():
    rows = [{"title": "Updates on the Leverage & Margin Tiers of X", "release_ms": MS, "code": "a"},
            {"title": "Updates on the Leverage & Margin Tiers of Y", "release_ms": MS, "code": "b"},
            {"title": "Something else", "release_ms": MS, "code": "c"}]
    bodies = {"a": '[' + ','.join('{"node":"text","text":%s}' % __import__("json").dumps(c) for c in REAL_CELLS) + ']', "b": '{"node":"text","text":"no table"}'}
    e, read, empty = dn.leverage_events(rows, ["IPUSDT"], get=bodies.__getitem__, pause=0)
    assert (read, empty) == (2, 1)
    assert e[["coin", "before", "after"]].to_dict("records") == [{"coin": "IPUSDT", "before": 25, "after": 8}]


def _too_many(after="7"):
    import urllib.error
    return urllib.error.HTTPError("u", 429, "slow", {"Retry-After": after} if after else {}, None)


def test_cached_detail_reads_once_and_resumes_from_disk(tmp_path):
    calls = []

    def get(code):
        calls.append(code)
        return "BODY"
    assert dn.cached_detail("a", get, tmp_path, sleep=lambda s: None) == "BODY"
    assert dn.cached_detail("a", get, tmp_path, sleep=lambda s: None) == "BODY"
    assert calls == ["a"]


def test_cached_detail_waits_as_asked_on_429_then_gives_up_without_saving(tmp_path):
    waits, seq = [], [_too_many("7"), "BODY"]

    def get(code):
        v = seq.pop(0)
        if isinstance(v, Exception):
            raise v
        return v
    assert dn.cached_detail("a", get, tmp_path, pause=0, sleep=waits.append) == "BODY"
    assert waits[0] == 7.0

    def always(code):
        raise _too_many()
    with pytest.raises(Exception):
        dn.cached_detail("b", always, tmp_path, pause=0, sleep=lambda s: None, tries=2)
    assert not (tmp_path / "b.json").exists()


def test_cut_sides_take_only_cuts_over_the_floor():
    ch = pd.DataFrame([{"date": pd.Timestamp("2024-06-05"), "coin": "ACTUSDT", "before": 25, "after": 8},
                       {"date": pd.Timestamp("2024-06-06"), "coin": "ACTUSDT", "before": 8, "after": 25},
                       {"date": pd.Timestamp("2024-06-07"), "coin": "ACTUSDT", "before": 10, "after": 10},
                       {"date": pd.Timestamp("2024-06-08"), "coin": "EPICUSDT", "before": 50, "after": 20}])
    s = hn.cut_sides(ch, _elig())                    # EPIC is under the floor until 06-10
    assert s.at[pd.Timestamp("2024-06-05"), "ACTUSDT"] == -1.0 and (s != 0).sum().sum() == 1


def test_cut_cluster_is_registered():
    from apex.idea_mill import EDGE_LOG
    assert "**Cluster 207: `leverage_cut`.**" in EDGE_LOG.read_text(encoding="utf-8")


def test_cluster_is_registered_and_counted():
    from apex.hl_edge import FIRM_TRIALS
    from apex.idea_mill import EDGE_LOG
    assert FIRM_TRIALS >= 202 and "**Cluster 204: `warned_short`.**" in EDGE_LOG.read_text(encoding="utf-8")

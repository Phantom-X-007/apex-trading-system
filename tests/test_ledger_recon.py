"""Fund P&L reconciliation (apex/fund/ledger_recon.py): every network call is a fake `post`, the journal is a synthetic file."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from apex.fund import ledger_recon as R

ADDR = "0x" + "a" * 40
T0 = 1_700_000_000_000
H = 3600_000


class Resp:
    def __init__(self, j):
        self.j = j

    def raise_for_status(self):
        pass

    def json(self):
        return self.j


def iso(ms):
    import pandas as pd
    return pd.Timestamp(ms, unit="ms").isoformat()


def journal(tmp_path, rows):
    p = tmp_path / "journal.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return p


def fake(mode="default", fills=None, funding=None, ledger_updates=None, av_hist=None, spot_usdc=1000.0, spot_hype=0.0, mids=None, perp=800.0, calls=None):
    def post(url, json=None, timeout=None):
        if calls is not None:
            calls.append((url, json["type"]))
        t = json["type"]
        if t == "userFillsByTime":
            return Resp([f for f in (fills or []) if json["startTime"] <= f["time"] <= json["endTime"]])
        if t == "userFunding":
            return Resp([f for f in (funding or []) if json["startTime"] <= f["time"] <= json["endTime"]])
        if t == "userNonFundingLedgerUpdates":
            return Resp(ledger_updates or [])
        if t == "portfolio":
            return Resp([["perpAllTime", {"accountValueHistory": av_hist or []}]])
        if t == "userAbstraction":
            return Resp(mode)
        if t == "clearinghouseState":
            return Resp({"marginSummary": {"accountValue": str(perp), "totalMarginUsed": "0"}})
        if t == "spotClearinghouseState":
            bals = [{"coin": "USDC", "total": str(spot_usdc), "hold": "0"}, {"coin": "PURR", "total": "99999"}]
            if spot_hype:
                bals.append({"coin": "HYPE", "total": str(spot_hype)})
            return Resp({"balances": bals})
        if t == "allMids":
            return Resp(mids if mids is not None else {})
        raise AssertionError(t)
    return post


def fill(t, pnl, fee, i=0):
    return {"time": t, "closedPnl": str(pnl), "fee": str(fee), "tid": t * 10 + i, "hash": "h", "oid": i, "coin": "BTC", "sz": "1", "px": "1"}


def test_tolerance_is_the_larger_of_abs_and_relative():
    assert R.tolerance(100) == R.TOL_ABS_USD
    assert R.tolerance(10_000) == pytest.approx(R.TOL_REL * 10_000)


def test_compare_ok_flag_unknown():
    assert R.compare("x", 10.0, 10.4, 1000).status == R.OK
    p = R.compare("x", 10.0, 15.0, 1000)
    assert p.status == R.FLAG and p.diff == pytest.approx(-5.0)
    assert R.compare("x", None, 1.0, 1000).status == R.UNKNOWN
    assert R.compare("x", 1.0, None, 1000).status == R.UNKNOWN


def test_fills_sum_and_paging_and_dedupe():
    rows = [fill(T0 + i, 1.0, 0.1, i) for i in range(2500)]
    pages = []

    def post(url, json=None, timeout=None):
        sel = [f for f in rows if json["startTime"] <= f["time"] <= json["endTime"]][:2000]
        pages.append(json["startTime"])
        return Resp(sel)
    closed, fees, n = R.fills_between(ADDR, T0, T0 + 10_000, post, R.TESTNET_INFO)
    assert n == 2500 and closed == pytest.approx(2500.0) and fees == pytest.approx(250.0)
    assert len(pages) == 2


def test_funding_sum_signed():
    rows = [{"time": T0 + 1, "delta": {"coin": "BTC", "usdc": "-2.5"}}, {"time": T0 + 2, "delta": {"coin": "ETH", "usdc": "1.0"}}]
    total, n = R.funding_between(ADDR, T0, T0 + 10, fake(funding=rows), R.TESTNET_INFO)
    assert total == pytest.approx(-1.5) and n == 2


def test_transfers_net_and_other_named():
    ups = [{"delta": {"type": "deposit", "usdc": "500"}}, {"delta": {"type": "withdraw", "usdc": "100", "fee": "1"}},
           {"delta": {"type": "internalTransfer", "usdc": "5"}}]
    net, other = R.transfers_between(ADDR, T0, T0 + 1, fake(ledger_updates=ups), R.TESTNET_INFO)
    assert net == pytest.approx(399.0) and other == ["internalTransfer"]


def test_ledger_window_equity_and_reset_left_out(tmp_path):
    j = journal(tmp_path, [
        {"ran": iso(T0 - H), "equity": 1000},
        {"ran": iso(T0 + H), "equity": 1010, "fees": 1.0, "funding": -0.5},
        {"ran": iso(T0 + 2 * H), "equity": 1510, "event": "deposit"},       # +500 is a deposit, not P&L
        {"ran": iso(T0 + 3 * H), "equity": 1520, "fees": 2.0},
    ])
    w = R.ledger_window(j, T0, T0 + 4 * H)
    assert w["start_equity"] == 1000 and w["end_equity"] == 1520
    assert w["equity_change"] == pytest.approx(20.0)
    assert w["fees"] == pytest.approx(3.0) and w["funding"] == pytest.approx(-0.5) and w["closed_pnl"] is None


def test_ledger_window_missing_journal(tmp_path):
    w = R.ledger_window(tmp_path / "none.jsonl", T0, T0 + H)
    assert w["equity_change"] is None and w["fees"] is None


def good_journal(tmp_path, end_change=20.0, **extra):
    return journal(tmp_path, [{"ran": iso(T0 - H), "equity": 1000},
                              {"ran": iso(T0 + H), "equity": 1000 + end_change, "closed_pnl": 25.0, "fees": 3.0, "funding": -1.0, **extra}])


def test_plain_account_all_ok(tmp_path):
    post = fake(fills=[fill(T0 + 10, 25.0, 3.0)], funding=[{"time": T0 + 20, "delta": {"coin": "BTC", "usdc": "-1.0"}}],
                av_hist=[[T0 - H, 1000.0], [T0 + 2 * H, 1020.0]])
    rep = R.reconcile(ADDR, good_journal(tmp_path), T0, T0 + 2 * H, post=post, now_ms=T0 + 3 * H)
    assert rep["status"] == R.OK and rep["flagged"] == [] and rep["mode"] == "default"
    by = {p["name"]: p for p in rep["parts"]}
    assert by["equity_change"]["status"] == R.OK and by["equity_level"]["status"] == R.UNKNOWN
    assert "OK" in R.status_line(rep)


def test_plain_account_flags_a_fee_gap_and_names_worst(tmp_path):
    post = fake(fills=[fill(T0 + 10, 25.0, 30.0)], funding=[{"time": T0 + 20, "delta": {"coin": "BTC", "usdc": "-1.0"}}],
                av_hist=[[T0 - H, 1000.0], [T0 + 2 * H, 1020.0]])
    rep = R.reconcile(ADDR, good_journal(tmp_path), T0, T0 + 2 * H, post=post, now_ms=T0 + 3 * H)
    assert rep["status"] == R.FLAG and rep["flagged"] == ["fees"]
    line = R.status_line(rep)
    assert line.startswith("ledger reconciliation: FLAG fees") and "-27.00" in line


def test_deposit_is_taken_off_the_account_value_change(tmp_path):
    post = fake(fills=[fill(T0 + 10, 25.0, 3.0)], funding=[], av_hist=[[T0 - H, 1000.0], [T0 + 2 * H, 1520.0]],
                ledger_updates=[{"delta": {"type": "deposit", "usdc": "500"}}])
    rep = R.reconcile(ADDR, good_journal(tmp_path), T0, T0 + 2 * H, post=post, now_ms=T0 + 3 * H)
    assert {p["name"]: p for p in rep["parts"]}["equity_change"]["status"] == R.OK


def test_unified_account_uses_spot_usdc_not_the_sum(tmp_path):
    post = fake(mode=R.UNIFIED, spot_usdc=1020.0, perp=800.0, fills=[fill(T0 + 10, 25.0, 3.0)])
    rep = R.reconcile(ADDR, good_journal(tmp_path), T0, T0 + 2 * H, post=post, now_ms=T0 + 2 * H + 600_000)
    by = {p["name"]: p for p in rep["parts"]}
    assert by["equity_change"]["status"] == R.UNKNOWN
    assert by["equity_level"]["hl"] == pytest.approx(1020.0) and by["equity_level"]["status"] == R.OK


def test_unified_account_equity_level_flags_and_stale_is_unknown(tmp_path):
    post = fake(mode=R.UNIFIED, spot_usdc=1100.0, perp=800.0)
    rep = R.reconcile(ADDR, good_journal(tmp_path), T0, T0 + 2 * H, post=post, now_ms=T0 + 2 * H + 600_000)
    assert {p["name"]: p for p in rep["parts"]}["equity_level"]["status"] == R.FLAG
    old = R.reconcile(ADDR, good_journal(tmp_path), T0, T0 + 2 * H, post=post, now_ms=T0 + 20 * H)
    assert {p["name"]: p for p in old["parts"]}["equity_level"]["status"] == R.UNKNOWN


def test_unified_spot_below_perp_is_not_read():
    with pytest.raises(RuntimeError):
        R.equity_now(ADDR, fake(mode=R.UNIFIED, spot_usdc=100.0, perp=800.0), R.TESTNET_INFO, R.UNIFIED)


def test_network_failure_makes_a_part_unknown_not_a_crash(tmp_path):
    def post(url, json=None, timeout=None):
        raise OSError("down")
    rep = R.reconcile(ADDR, good_journal(tmp_path), T0, T0 + 2 * H, post=post, now_ms=T0 + 3 * H)
    assert rep["status"] == R.UNKNOWN and rep["errors"] and "UNKNOWN" in R.status_line(rep)


def test_urls_come_from_the_repo_constants():
    from apex.live.hl_core_exec import HL_MAINNET_INFO
    calls = []
    R.reconcile(ADDR, Path("none"), T0, T0 + H, post=fake(calls=calls), testnet=False, now_ms=T0 + H)
    assert calls and all(u == HL_MAINNET_INFO for u, _ in calls)
    calls.clear()
    R.reconcile(ADDR, Path("none"), T0, T0 + H, post=fake(calls=calls), testnet=True, now_ms=T0 + H)
    assert all(u.startswith("https://api.hyperliquid-testnet") for u, _ in calls)


def test_only_info_reads_are_made(tmp_path):
    calls = []
    R.reconcile(ADDR, good_journal(tmp_path), T0, T0 + 2 * H, post=fake(calls=calls), now_ms=T0 + 3 * H)
    assert {t for _, t in calls} <= {"userFillsByTime", "userFunding", "userNonFundingLedgerUpdates", "portfolio", "userAbstraction",
                                     "clearinghouseState", "spotClearinghouseState"}


def test_run_writes_the_one_file(tmp_path):
    out = tmp_path / "state" / "fund" / "ledger_verify.json"
    rep = R.run(ADDR, good_journal(tmp_path), hours=2, post=fake(av_hist=[[0, 1000.0]]), out=out, now_ms=T0 + 2 * H)
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["line"] == rep["line"] and saved["address"] == ADDR[:6] + "…" + ADDR[-4:]          # shortened: the file goes to the evidence backup


def test_status_line_not_run():
    assert R.status_line(None) == "ledger reconciliation: not run"


def test_unified_account_with_hype_spot_hedge_values_sleeve_hype_strictly(tmp_path):
    # Runner journal holds 30,000 total equity (20,000 USDC + 160 sleeve HYPE @ 62.50); owner had 10 HYPE outside.
    j = journal(tmp_path, [
        {"ran": iso(T0 - H), "equity": 30_000.0},
        {"ran": iso(T0 + H), "equity": 30_000.0, "closed_pnl": 0.0, "fees": 0.0, "funding": 0.0},
    ])
    (tmp_path / "hedge.json").write_text(json.dumps({"outside": 10.0, "at": iso(T0 - H)}), encoding="utf-8")
    calls = []
    post = fake(mode=R.UNIFIED, spot_usdc=20_000.0, spot_hype=170.0, mids={"HYPE": "62.50"}, perp=4_000.0, calls=calls)
    rep = R.reconcile(ADDR, j, T0, T0 + 2 * H, post=post, testnet=False, now_ms=T0 + 2 * H + 600_000)
    by = {p["name"]: p for p in rep["parts"]}
    assert by["equity_level"]["hl"] == pytest.approx(30_000.0)
    assert by["equity_level"]["status"] == R.OK
    assert "sleeve HYPE" in by["equity_level"]["note"]
    assert any(t == "allMids" for _, t in calls)

    # Missing HYPE mid fails closed (equity_level UNKNOWN with error, never silently drops HYPE to $0).
    blind = fake(mode=R.UNIFIED, spot_usdc=20_000.0, spot_hype=170.0, mids={}, perp=4_000.0)
    rep_blind = R.reconcile(ADDR, j, T0, T0 + 2 * H, post=blind, testnet=False, now_ms=T0 + 2 * H + 600_000)
    by_blind = {p["name"]: p for p in rep_blind["parts"]}
    assert by_blind["equity_level"]["status"] == R.UNKNOWN
    assert any("HYPE mid price" in e for e in rep_blind["errors"])

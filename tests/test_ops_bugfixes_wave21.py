"""Wave 21 live operational & Windows resilience bug-fix regression tests (offline, hermetic, zero network)."""
from __future__ import annotations

import gzip
import json
import os
import time
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import requests

from apex import fsutil
from apex import hl_status as hs
from apex import llm_desk as ld
from apex import venue_recorder as vr
from apex import xyz_orb as orb
from apex.desk import execution as E
from apex.desk.execution import TIER_SKIP, Order
from apex.fund import estate_shadow as es
from apex.live import stack_testnet as tn
from apex.live import testnet_check as tc
from apex.live import twin_exec as te


def _win_perm_error(winerror: int = 5) -> PermissionError:
    e = PermissionError(13, "Access is denied" if winerror == 5 else "The process cannot access the file")
    e.winerror = winerror  # type: ignore[attr-defined]
    return e


# ================================================================================================
# 1. Windows WinError 5 / 32 Atomic-Rename Resilience (twin_exec, estate_shadow, fsutil)
# ================================================================================================

def test_twin_exec_atomic_writes_and_log_rotation_retry_winerror5(tmp_path, monkeypatch):
    """PaperTwinVenue._save, TwinExecutor._save, write_status, and journal rotation survive transient WinError 5."""
    real_replace = fsutil.os.replace
    fail_budget = {"n": 0}
    calls = {"total": 0}

    def flaky_replace(src, dst):
        calls["total"] += 1
        if fail_budget["n"] > 0:
            fail_budget["n"] -= 1
            raise _win_perm_error(5)
        return real_replace(src, dst)

    monkeypatch.setattr(fsutil.os, "replace", flaky_replace)
    monkeypatch.setattr(fsutil.time, "sleep", lambda _s: None)

    board = te.Board()
    venue = te.PaperTwinVenue(tmp_path, board)
    fail_budget["n"] = 3
    venue._save()
    assert (tmp_path / "paper_venue.json").exists() and fail_budget["n"] == 0

    ex = te.TwinExecutor(venue, board, tmp_path, now_ms=1_763_373_600_000)
    fail_budget["n"] = 2
    ex._save()
    assert json.loads((tmp_path / "book.json").read_text(encoding="utf-8"))["rule"] == te.RULE and fail_budget["n"] == 0

    fail_budget["n"] = 2
    st = ex.write_status(1_763_373_605_000)
    assert st["paper"] is True and json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))["rule"] == te.RULE
    assert fail_budget["n"] == 0

    # Journal rotation when over JOURNAL_MAX_BYTES retries transient WinError 32
    monkeypatch.setattr(te, "JOURNAL_MAX_BYTES", 5)
    (tmp_path / "events.jsonl").write_text("1234567890\n", encoding="utf-8")
    fail_budget["n"] = 2
    ex._append("events.jsonl", {"event": "rotated"})
    assert (tmp_path / "events.jsonl.1").read_text(encoding="utf-8") == "1234567890\n"
    assert json.loads((tmp_path / "events.jsonl").read_text(encoding="utf-8"))["event"] == "rotated"
    assert fail_budget["n"] == 0
    # No leftover temporary files
    assert not list(tmp_path.glob("*.tmp"))


def test_estate_shadow_append_days_marks_summary_and_torn_aside_retry_winerror5(tmp_path, monkeypatch):
    """estate_shadow parquet append, marks, summary, and torn-bars move all retry WinError 5 cleanly."""
    real_replace = fsutil.os.replace
    fail_budget = {"n": 0}
    replaces = []

    def flaky_replace(src, dst):
        replaces.append(Path(dst).name)
        if fail_budget["n"] > 0:
            fail_budget["n"] -= 1
            raise _win_perm_error(5)
        return real_replace(src, dst)

    monkeypatch.setattr(fsutil.os, "replace", flaky_replace)
    monkeypatch.setattr(fsutil.time, "sleep", lambda _s: None)

    store = tmp_path / "estate"
    idx1 = pd.date_range("2026-11-10", periods=3, freq="D")
    s1 = pd.Series([0.01, -0.005, 0.02], index=idx1)
    row = {}
    fail_budget["n"] = 3
    kept = es.keep("lab_scalp_slayer", s1, pd.Timestamp("2026-11-13"), store, row)
    assert len(kept) == 3 and row["stored_days"] == 3 and fail_budget["n"] == 0
    p = store / "lab_scalp_slayer_daily.parquet"
    assert p.exists() and not list(store.glob("*.tmp"))

    # No new days -> does NOT redundantly rewrite the immutable parquet file
    replaces_before = len(replaces)
    kept_same = es.keep("lab_scalp_slayer", s1, pd.Timestamp("2026-11-13"), store, row)
    assert len(kept_same) == 3 and len(replaces) == replaces_before

    # New final day appended atomically via write_parquet with retry; earlier days untouched
    idx2 = pd.date_range("2026-11-10", periods=4, freq="D")
    s2 = pd.Series([9.99, 9.99, 9.99, 0.03], index=idx2)
    fail_budget["n"] = 2
    kept2 = es.keep("lab_scalp_slayer", s2, pd.Timestamp("2026-11-14"), store, row)
    assert len(kept2) == 4 and kept2.iloc[0] == pytest.approx(0.01) and kept2.iloc[-1] == pytest.approx(0.03)
    assert fail_budget["n"] == 0

    # Provisional mark survives WinError 5
    marks = tmp_path / "estate_marks"
    mark_row = {}
    fail_budget["n"] = 2
    es.provisional("lab_scalp_slayer", lambda: s1, marks, pd.Timestamp("2026-11-13 01:00"), 1, mark_row)
    assert "mark_error" not in mark_row and (marks / "lab_scalp_slayer.json").exists() and fail_budget["n"] == 0

    # Torn PAXG parquet move-aside + summary.json write both survive WinError 5
    bad_bars = tmp_path / "PAXG_5m.parquet"
    bad_bars.write_bytes(b"corrupted-parquet-bytes")
    fail_budget["n"] = 2
    out = es.run(
        tmp_path / "estate_shadow",
        now=pd.Timestamp("2026-11-10 01:00"),
        post=lambda _body: (_ for _ in ()).throw(ConnectionError("offline")),
        bars_path=bad_bars,
        hours_root=tmp_path / "hours",
    )
    assert "paxg_skipped" in out and (tmp_path / "estate_shadow" / "summary.json").exists()
    assert not list((tmp_path / "estate_shadow").glob("*.tmp"))


# ================================================================================================
# 2. stack_testnet TIER_SKIP False-Failure Inflation & hl_status Journal Skip Hygiene
# ================================================================================================

def test_tier_skip_logs_to_skipped_with_explicit_fields_and_does_not_inflate_fills_jsonl(tmp_path, monkeypatch):
    """TIER_SKIP returns Fill(ok=False, error=TIER_SKIP...), records skipped=True/skip_reason=TIER_SKIP in
    testnet_skipped.jsonl, and does NOT pollute testnet_fills.jsonl with ok:false pseudo-failures."""
    from tests.test_batch_orders import book, lines, venue

    monkeypatch.setattr(tc, "LEVERAGE_SWITCH", tmp_path / "LEVERAGE_AUTO")
    monkeypatch.setattr(E, "BATCH_FILE", tmp_path / "BATCH_FLAG")

    tier_err = "Order would exceed maximum position size for current leverage. asset=5"
    orders = [("AAA", -1, 30.0, True), ("BBB", 1, 20.0, False), ("CCC", 1, 4.0, False)]

    # Single-order path
    v1, _, _ = venue(tmp_path / "single", held={"AAA": 100.0}, script={"BBB": tier_err}, batch=False)
    one = [v1.submit(o) for o in book(orders)]
    assert [f.ok for f in one] == [True, False, True]
    assert one[1].error.startswith(TIER_SKIP) and E.is_venue_skip(one[1])

    fills_single = lines(tmp_path / "single" / tn.FILLS)
    skips_single = lines(tmp_path / "single" / tn.SKIPPED)
    assert [r["coin"] for r in fills_single] == ["AAA", "CCC"]
    assert all(r["ok"] is True for r in fills_single)
    assert len(skips_single) == 1
    assert skips_single[0]["coin"] == "BBB"
    assert skips_single[0]["skipped"] is True and skips_single[0]["skip_reason"] == "TIER_SKIP"

    # Batch-order path must leave the exact same trail
    v2, _, _ = venue(tmp_path / "batch", held={"AAA": 100.0}, script={"BBB": tier_err}, batch=True)
    many = v2.submit_many(book(orders))
    assert many == one
    assert lines(tmp_path / "batch" / tn.FILLS) == fills_single
    assert lines(tmp_path / "batch" / tn.SKIPPED) == skips_single


def test_hl_status_excludes_tier_skip_from_failed_detail_and_stuck_closes_only(tmp_path):
    """TIER_SKIP rows in journal.jsonl never appear as exchange failures or break stuck_closes_only."""
    tier_fill = {"coin": "AVAX", "ok": False, "filled_qty": 0.0, "avg_px": None,
                 "error": TIER_SKIP + ": the position stays at the size the testnet allows"}
    stuck_close = {"coin": "SPX", "ok": False, "error": "Order could not immediately match against any resting orders."}
    j = tmp_path / "journal.jsonl"
    j.write_text(json.dumps({
        "ran": "2026-11-24T12:00:00",
        "orders": [
            {"coin": "AVAX", "qty": 100.0, "mid": 20.0, "reduce_only": False},
            {"coin": "SPX", "qty": 50.0, "mid": 0.4, "reduce_only": True},
        ],
        "fills": [tier_fill, stuck_close],
    }) + "\n", encoding="utf-8")
    detail = hs.failed_detail(j)
    assert "SPX" in detail and "AVAX" not in detail
    assert hs.stuck_closes_only(j, equity=1000.0) is True

    # Journal with ONLY TIER_SKIP has empty failed_detail
    j2 = tmp_path / "journal_only_tier.jsonl"
    j2.write_text(json.dumps({"ran": "2026-11-24T12:00:00", "fills": [tier_fill]}) + "\n", encoding="utf-8")
    assert hs.failed_detail(j2) == ""


# ================================================================================================
# 3. Retired stack_max_1k Alert Exemption in apex/hl_status.py
# ================================================================================================

def test_retired_stack_max_1k_is_exempt_from_stale_alerts_unless_active_in_runner_txt(tmp_path, monkeypatch):
    """Retired stack_max_1k displays its historical line cleanly without emitting stale-runner alerts in `bad`,
    but re-enables full alerting if state/testnet/runner.txt switches back to stack_max_1k."""
    monkeypatch.chdir(tmp_path)
    now = pd.Timestamp("2026-11-24 12:00:00")
    sh, ex, tp = tmp_path / "sh", tmp_path / "ex", tmp_path / "tape"
    sh.mkdir()
    (ex / "paper").mkdir(parents=True)
    (ex / "stack_max_1k").mkdir(parents=True)
    (sh / "summary.json").write_text(json.dumps({"ran": (now - pd.Timedelta(hours=1)).isoformat(), "start": "2026-11-05",
                                                 "hl_core": {"verdict": "COLLECTING", "weeks": 1, "total_return": 0.01, "max_dd": 0.002}}))
    (ex / "paper" / "last_run.json").write_text(json.dumps({"ran": (now - pd.Timedelta(hours=1)).isoformat(), "status": "traded", "trigger": "schedule", "hedge_gap": 0.0}))
    (ex / "paper" / "risk.json").write_text(json.dumps({"peak": 100.0}))
    # Stale 105-hour-old stack_max_1k from Nov 20 retirement
    old = (now - pd.Timedelta(hours=105)).isoformat()
    (ex / "stack_max_1k" / "last_run.json").write_text(json.dumps({"ran": old, "last_traded": old, "status": "traded", "trigger": "sleeves", "hedge_gap": 0.0}))
    (ex / "stack_max_1k" / "last_watch.json").write_text(json.dumps({"ran": (now - pd.Timedelta(hours=6)).isoformat()}))
    (ex / "stack_max_1k" / "risk.json").write_text(json.dumps({"peak": 1000.0}))
    bbo = tp / "bbo" / "2026-11-24"
    bbo.mkdir(parents=True)
    f = bbo / "11.csv.gz"
    with gzip.open(f, "wt") as g:
        g.write("x")
    ts = now.timestamp() - 30
    os.utime(f, (ts, ts))

    flags = tmp_path / "state" / "testnet"
    flags.mkdir(parents=True)
    (flags / "runner.txt").write_text("stack_core\n", encoding="utf-8")
    monkeypatch.setattr(hs, "TESTNET_FLAGS", flags)

    lines, bad = hs.check(shadow=sh, exec_dir=ex, tape=tp, now=now, commit_gb=30.0)
    assert any("Runner stack_max_1k (retired):" in ln for ln in lines)
    assert not any("stack_max_1k" in b for b in bad), bad

    # Switching runner.txt back to stack_max_1k immediately re-activates stale-runner & limit alerts
    (flags / "runner.txt").write_text("stack_max_1k\n", encoding="utf-8")
    lines2, bad2 = hs.check(shadow=sh, exec_dir=ex, tape=tp, now=now, commit_gb=30.0)
    assert any("stack_max_1k runner has not traded for 105 h" in b for b in bad2)
    assert any("stack_max_1k runner's limits have not been checked for 6 h" in b for b in bad2)
    assert not any("(retired)" in ln for ln in lines2)


# ================================================================================================
# 4. apex/xyz_orb.py Coverage, Causal L2 Fallback, and TAPE_WAIT Settlement
# ================================================================================================

def test_xyz_orb_quote_spread_partial_window_book_fallback_and_causal_guards(tmp_path):
    """quote_spread accepts >= 5 min valid two-sided quotes in [open, or_end), rejects pre-open/invalid quotes,
    and causally falls back to l2Book level 0 when bbo is absent."""
    day = pd.Timestamp("2026-11-17")
    st = orb.session_times(day)
    t0 = int(st["open"].timestamp() * 1000)

    # 6 minutes of valid two-sided quotes inside [open, or_end) -> accepted (previously rejected by 10m threshold)
    tape_partial = tmp_path / "partial"
    bbo_dir = tape_partial / "bbo" / f"{st['open']:%Y-%m-%d}"
    bbo_dir.mkdir(parents=True)
    ms6 = np.arange(t0 + 60_000, t0 + 7 * 60_000, 10_000)
    pd.DataFrame({"time": ms6, "coin": "xyz:TSLA", "bid": 99.99, "bid_sz": 5.0, "ask": 100.01, "ask_sz": 5.0}).to_csv(
        bbo_dir / f"{st['open']:%H}.csv.gz", index=False
    )
    sp = orb.quote_spread(tape_partial, day, ["xyz:TSLA"])
    assert sp is not None and sp["xyz:TSLA"] == pytest.approx(1.0, rel=1e-3)

    # Pre-open quotes only (like 2026-11-17 stopping at 14:21 UTC) -> strictly rejected (None, causal safety)
    tape_pre = tmp_path / "preopen"
    bbo_pre = tape_pre / "bbo" / f"{st['open']:%Y-%m-%d}"
    bbo_pre.mkdir(parents=True)
    ms_pre = np.arange(t0 - 20 * 60_000, t0 - 5 * 60_000, 10_000)
    pd.DataFrame({"time": ms_pre, "coin": "xyz:TSLA", "bid": 99.99, "bid_sz": 5.0, "ask": 100.01, "ask_sz": 5.0}).to_csv(
        bbo_pre / f"{st['open']:%H}.csv.gz", index=False
    )
    assert orb.quote_spread(tape_pre, day, ["xyz:TSLA"]) is None

    # Crossed/non-positive quotes cannot fake span
    tape_bad = tmp_path / "crossed"
    bbo_bad = tape_bad / "bbo" / f"{st['open']:%Y-%m-%d}"
    bbo_bad.mkdir(parents=True)
    pd.DataFrame({"time": [t0, t0 + 14 * 60_000], "coin": ["xyz:TSLA", "xyz:TSLA"],
                  "bid": [101.0, 101.0], "bid_sz": [1.0, 1.0], "ask": [99.0, 99.0], "ask_sz": [1.0, 1.0]}).to_csv(
        bbo_bad / f"{st['open']:%H}.csv.gz", index=False
    )
    assert orb.quote_spread(tape_bad, day, ["xyz:TSLA"]) is None

    # Missing bbo, but l2Book level 0 exists in [open, or_end) -> causal fallback succeeds
    tape_book = tmp_path / "book_only"
    bk_dir = tape_book / "book" / f"{st['open']:%Y-%m-%d}"
    bk_dir.mkdir(parents=True)
    rows = []
    for t in ms6:
        rows.append({"time": t, "coin": "xyz:NVDA", "side": "B", "level": 0, "px": 99.98, "sz": 10.0, "n": 1})
        rows.append({"time": t, "coin": "xyz:NVDA", "side": "A", "level": 0, "px": 100.02, "sz": 10.0, "n": 1})
    pd.DataFrame(rows).to_csv(bk_dir / f"{st['open']:%H}.csv.gz", index=False)
    sp_book = orb.quote_spread(tape_book, day, ["xyz:NVDA"])
    assert sp_book is not None and sp_book["xyz:NVDA"] == pytest.approx(2.0, rel=1e-3)


def test_xyz_orb_forward_settles_unrecorded_session_after_tape_wait_without_blocking_16_days(tmp_path):
    """Same-evening missing tape waits (`waiting_tape`); after TAPE_WAIT (24 h past close) it settles cleanly as
    `unscored_no_tape` so chronological verdicts are never frozen for 16 days."""
    day = pd.Timestamp("2026-11-17")
    # 1 hour after close -> still waiting_tape
    r_soon = orb.forward(day, state=tmp_path, tape=tmp_path / "empty_tape",
                         now=pd.Timestamp("2026-11-17 22:00"), listed=["xyz:TSLA"])
    assert r_soon["status"] == "waiting_tape" and not orb.journal(tmp_path)

    # 25 hours after close -> settles as terminal unscored_no_tape (well before 16-day CANDLE_REACH)
    r_settled = orb.forward(day, state=tmp_path, tape=tmp_path / "empty_tape",
                            now=pd.Timestamp("2026-11-18 22:05"), listed=["xyz:TSLA"])
    assert r_settled["status"] == "unscored_no_tape"
    assert len(orb.journal(tmp_path)) == 1 and orb.journal(tmp_path)[0]["status"] == "unscored_no_tape"


# ================================================================================================
# 5. apex/venue_recorder.py Bybit ConnectionResetError(10054) Resilience
# ================================================================================================

class _FakeResp:
    def __init__(self, payload, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


def test_venue_recorder_get_retries_connection_reset_10054_with_connection_close(monkeypatch):
    """Transient ConnectionResetError(10054) / TimeoutError / URLError retries up to 3 attempts with exponential
    backoff and sends Connection: close headers."""
    attempts_seen = []
    sleeps = []

    def flaky_get(url, params=None, timeout=None, headers=None):
        attempts_seen.append({"url": url, "params": params, "headers": headers})
        if len(attempts_seen) == 1:
            raise requests.ConnectionError(ConnectionResetError(10054, "An existing connection was forcibly closed"))
        if len(attempts_seen) == 2:
            raise urllib.error.URLError("transient reset")
        return _FakeResp({"retCode": 0, "time": 1763600001000, "result": {"list": [
            {"symbol": "BTCUSDT", "fundingRate": "0.0001", "nextFundingTime": "1763625600000", "fundingIntervalHour": "8"}
        ]}})

    monkeypatch.setattr(requests, "get", flaky_get)
    ans = vr._get(f"{vr.BYBIT}/v5/market/tickers", params={"category": "linear"}, sleep=sleeps.append)
    assert ans["retCode"] == 0 and len(attempts_seen) == 3
    assert sleeps == [vr.RETRY_BACKOFF_S, vr.RETRY_BACKOFF_S * 2]
    assert all(a["headers"] == {"Connection": "close"} for a in attempts_seen)


def test_venue_recorder_does_not_retry_http_or_ssl_errors_and_caps_retries(monkeypatch):
    """Non-transient HTTP 4xx and SSLError fail immediately; persistent ConnectionResetError raises after 3 tries."""
    calls = {"n": 0}

    def ssl_boom(*a, **k):
        calls["n"] += 1
        raise requests.exceptions.SSLError("cert verify failed")

    monkeypatch.setattr(requests, "get", ssl_boom)
    with pytest.raises(requests.exceptions.SSLError):
        vr._get("https://fapi.binance.com/fapi/v1/premiumIndex", sleep=lambda _s: None)
    assert calls["n"] == 1

    calls["n"] = 0

    def http_403(*a, **k):
        calls["n"] += 1
        return _FakeResp({}, status_code=403)

    monkeypatch.setattr(requests, "get", http_403)
    with pytest.raises(requests.HTTPError):
        vr._get("https://api.bybit.com/v5/market/tickers", sleep=lambda _s: None)
    assert calls["n"] == 1

    calls["n"] = 0

    def always_reset(*a, **k):
        calls["n"] += 1
        raise ConnectionResetError(10054, "forcibly closed")

    monkeypatch.setattr(requests, "get", always_reset)
    with pytest.raises(ConnectionResetError):
        vr._get("https://api.bybit.com/v5/market/tickers", sleep=lambda _s: None)
    assert calls["n"] == vr.RETRY_ATTEMPTS == 3


# ================================================================================================
# 6. apex/llm_desk.py Stale Data, Billing 402 Fail-Fast, Parser & Diagnostics
# ================================================================================================

def _synth_universe(end_day: str, n_coins: int = 12, days: int = 60):
    rng = np.random.default_rng(7)
    idx = pd.date_range(end=pd.Timestamp(end_day), periods=days, freq="D")
    out = {}
    for i in range(n_coins):
        ret = rng.normal(0.0, 0.015, days)
        out[f"C{i:02d}USDT"] = pd.DataFrame({
            "close": 100.0 * np.exp(np.cumsum(ret)),
            "qvol": (n_coins - i) * 1e8,
            "funding": rng.normal(1e-4, 5e-5, days),
        }, index=idx)
    return out


def test_llm_desk_fails_closed_on_stale_universe_data_without_calling_provider(tmp_path):
    """Stale universe data (like 2026-09-30 read on 2026-11-21) returns `stale data` and spends zero API calls."""
    called = []

    class Client:
        def complete(self, system, user):
            called.append(user)
            return SimpleNamespace(text='{"call":"flat","confidence":0.5,"reason":"ok"}', model="m")

    stale_data = _synth_universe("2026-09-30")
    out = ld.record_day(Client(), stale_data, now=pd.Timestamp("2026-11-21 02:45"), state=tmp_path)
    assert out["status"] == "stale data" and out["asof"] == "2026-09-30" and out["lag_days"] == 52
    assert called == [] and not (tmp_path / "calls.jsonl").exists()


def test_llm_desk_billing_402_fails_fast_without_poisoning_calls_jsonl_or_locking_day(tmp_path):
    """HTTP 402 insufficient_credits aborts on the first coin without writing 10 invalid rows or setting last_run.txt."""
    (tmp_path / "enabled").write_text("1", encoding="utf-8")
    called = []

    class BrokeClient:
        def complete(self, system, user):
            called.append(user)
            raise RuntimeError('abliteration: HTTP 402: {"error":{"code":"insufficient_credits","message":"Billing account is not in good standing"}}')

    data = _synth_universe("2026-11-20")
    out = ld.tick(tmp_path, now=pd.Timestamp("2026-11-21 02:45"), data=data, client=BrokeClient())
    assert out["status"] == "provider_error" and out["error_kind"] == "billing"
    assert len(called) == 1
    assert not (tmp_path / "calls.jsonl").exists()
    assert not (tmp_path / "last_run.txt").exists()


def test_llm_desk_validate_think_tag_bom_nonstring_and_score_invalid_diagnostics(tmp_path):
    """validate tolerates leading <think>...</think> and UTF-8 BOM, rejects non-strings as BadReply,
    and score()/status_line() expose structured invalid_reasons diagnostics."""
    good = '{"call":"long","confidence":0.65,"reason":"momentum and benign funding"}'
    assert ld.validate("<think>weighing returns</think>\n" + good)["call"] == "long"
    assert ld.validate("\ufeff```json\n" + good + "\n```")["confidence"] == 0.65
    for bad in (123, {"call": "long"}, b'{"call":"long"}'):
        with pytest.raises(ld.BadReply):
            ld.validate(bad)  # type: ignore[arg-type]

    # Existing legacy invalid rows (e.g. 10/10 HTTP 402 rows on disk) surface clear diagnostics in summary & status_line
    (tmp_path / "enabled").write_text("1", encoding="utf-8")
    ld.append(tmp_path, {"symbol": "BTCUSDT", "coin": "BTC", "asof": "2026-09-30", "status": "invalid",
                         "error": 'LLMError: abliteration: HTTP 402: {"error":{"code":"insufficient_credits"}}'})
    s = ld.score(tmp_path, data={})
    assert s["invalid"] == 1 and s["invalid_reasons"] == {"billing": 1} and "HTTP 402" in s["last_invalid_error"]
    line = ld.status_line(tmp_path)
    assert "1 invalid (billing: 1)" in line

    # Corrupt running.txt lock does not crash tick()
    (tmp_path / "running.txt").write_text("not-a-timestamp", encoding="utf-8")
    ok_client = SimpleNamespace(complete=lambda _s, _u: SimpleNamespace(text=good, model="m"))
    res = ld.tick(tmp_path, now=pd.Timestamp("2026-11-21 02:30"), data=_synth_universe("2026-11-20"), client=ok_client)
    assert res["status"] == "recorded" and res["calls"] == 10

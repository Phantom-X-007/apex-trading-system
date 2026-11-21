"""Regression tests for deterministic-simulation reconciliation findings DST-2 and DST-3
(docs/DST_FINDINGS_2026-11-20.md)."""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

from apex.live import reconcile as R


ADDR = "0x" + "1" * 40


def _fill(coin: str, sz: float, t: int, tid: int, cloid: str, side: str = "B") -> dict:
    return {"coin": coin, "side": side, "sz": str(sz), "time": t, "tid": tid, "cloid": cloid}


# ------------------------------------------------------------------------------------------------ DST-2
def test_dst2_testnet_pass_without_at_ms_reads_fills_from_zero(tmp_path):
    """DST-2: when owned.json has sent cloids but no at_ms yet (e.g. unsnapshotted first pass),
    testnet_pass must read fills from 0 instead of now_ms, otherwise every opened position triggers
    a false unknown_position ALERT."""
    state = tmp_path / "stack_core" / "testnet"
    state.mkdir(parents=True)
    cid = "0x" + "a" * 32
    (state / "owned.json").write_text(json.dumps({"cloids": [cid], "perp": {}}), encoding="utf-8")

    now = pd.Timestamp("2026-11-21 00:20:00")
    now_ms = R.to_ms(now)
    fill_t = now_ms - 60_000
    seen_starts = []

    def post(url, json=None, timeout=None):
        t = json["type"]
        if t == "clearinghouseState":
            body = {"assetPositions": [{"position": {"coin": "AVAX", "szi": "36.41"}}]}
        elif t == "frontendOpenOrders":
            body = []
        elif t == "userFillsByTime":
            seen_starts.append(json["startTime"])
            body = [_fill("AVAX", 36.41, fill_t, 101, cid)] if json["startTime"] <= fill_t else []
        elif t == "meta":
            body = {"universe": [{"name": "AVAX", "szDecimals": 2}]}
        else:
            raise AssertionError(t)

        class _Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return body

        return _Resp()

    rep = R.testnet_pass(state, ADDR, post, now=now, runner="stack_core")
    assert seen_starts and seen_starts[0] == 0, f"expected startTime=0 without at_ms, got {seen_starts}"
    assert rep["inputs"]["fills_read"] == 1
    assert rep["inputs"]["expected"] == {"AVAX": 36.41}
    assert rep["worst"] == R.OK, rep["findings"]


def test_dst2_testnet_pass_flat_without_cloids_keeps_now_ms(tmp_path):
    """When owned.json has no cloids and no at_ms, nothing was sent so we do not scan from epoch 0."""
    state = tmp_path / "stack_core" / "testnet"
    state.mkdir(parents=True)
    (state / "owned.json").write_text(json.dumps({"cloids": [], "perp": {}}), encoding="utf-8")

    now = pd.Timestamp("2026-11-21 00:20:00")
    now_ms = R.to_ms(now)
    seen_starts = []

    def post(url, json=None, timeout=None):
        t = json["type"]
        if t == "clearinghouseState":
            body = {"assetPositions": []}
        elif t == "frontendOpenOrders":
            body = []
        elif t == "userFillsByTime":
            seen_starts.append(json["startTime"])
            body = []
        elif t == "meta":
            body = {"universe": []}
        else:
            raise AssertionError(t)

        class _Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return body

        return _Resp()

    rep = R.testnet_pass(state, ADDR, post, now=now, runner="stack_core")
    assert seen_starts == [now_ms]
    assert rep["worst"] == R.OK


# ------------------------------------------------------------------------------------------------ DST-3
def test_dst3_expected_from_fills_counts_late_out_of_order_fill():
    """DST-3: a fill listed later with an older timestamp than an already-seen fill must still be
    counted once, never permanently skipped by a monotonic at_ms watermark."""
    ours = lambda c: c.startswith("0x")
    f_new = _fill("ETH", 1.0, t=100_000, tid=2, cloid="0x02")
    f_late = _fill("ETH", 1.0, t=90_000, tid=1, cloid="0x01")

    pos1, led1, why1 = R.expected_from_fills({}, [f_new], ours, ADDR, "2026-11-21T00:00:00", armed_ms=0)
    assert why1 == "" and pos1 == {"ETH": 1.0}

    # Late fill arrives in the next read alongside the already-seen fill
    pos2, led2, why2 = R.expected_from_fills(led1, [f_late, f_new], ours, ADDR, "2026-11-21T00:00:00", armed_ms=0)
    assert why2 == ""
    assert pos2 == {"ETH": 2.0}, f"late fill skipped: {pos2}"

    # Idempotence: re-reading both fills does not double-count
    pos3, led3, why3 = R.expected_from_fills(led2, [f_late, f_new], ours, ADDR, "2026-11-21T00:00:00", armed_ms=0)
    assert why3 == "" and pos3 == {"ETH": 2.0}


def test_dst3_legacy_ledger_upgrade_does_not_double_count():
    """Upgrading from a pre-fix ledger (which lacked `seen` and `floor_ms`) must not double-count
    fills earlier than its saved `at_ms`."""
    ours = lambda c: c.startswith("0x")
    legacy = {"armed_at": "2026-11-21T00:00:00", "at_ms": 100_000, "tids_at": ["2"], "pos": {"ETH": 1.0}}
    fills = [
        _fill("ETH", 1.0, t=90_000, tid=1, cloid="0x01"),   # already counted before upgrade
        _fill("ETH", 1.0, t=100_000, tid=2, cloid="0x02"),  # already counted in tids_at
        _fill("ETH", 0.5, t=110_000, tid=3, cloid="0x03"),  # genuinely new
    ]
    pos, led, why = R.expected_from_fills(legacy, fills, ours, ADDR, "2026-11-21T00:00:00", armed_ms=0)
    assert why == ""
    assert pos == {"ETH": 1.5}


def test_dst3_seen_ids_pruned_as_watermark_advances():
    """Seen fill ids older than the lookback window are pruned so reconcile.json stays bounded."""
    ours = lambda c: c.startswith("0x")
    t0 = 1_000_000
    f1 = _fill("BTC", 1.0, t=t0, tid=1, cloid="0x01")
    _, led1, _ = R.expected_from_fills({}, [f1], ours, ADDR, "2026-11-21T00:00:00", armed_ms=t0)
    assert "BTC:1" in (led1.get("seen") or {})

    t_later = t0 + R.LATE_FILL_LOOKBACK_MS + 60_000
    f2 = _fill("BTC", 0.5, t=t_later, tid=2, cloid="0x02")
    pos2, led2, _ = R.expected_from_fills(led1, [f1, f2], ours, ADDR, "2026-11-21T00:00:00", armed_ms=t0)
    assert pos2 == {"BTC": 1.5}
    assert "BTC:1" not in (led2.get("seen") or {})
    assert "BTC:2" in (led2.get("seen") or {})


def test_dst3_mainnet_readiness_reads_back_for_late_fills(tmp_path, monkeypatch):
    """End-to-end mainnet_readiness: a HYPE fill listed 300 s behind a SOL fill must be fetched
    within the lookback window and produce zero unknown_position ALERTs."""
    monkeypatch.setenv("APEX_HOST_ID", "test-host")
    from apex.live import exch_stops as xs
    from apex.live import mainnet as M

    armed_ts = "2026-11-21T00:00:00"
    armed_ms = R.to_ms(pd.Timestamp(armed_ts))
    M._save(tmp_path / M.ARMED.name, {"at": armed_ts, "by": "owner", "host": "test-host"})

    tag = xs.host_tag()
    c_sol = M.ORDER_PREFIX + tag + "0" * (32 - len(M.ORDER_PREFIX + tag) + 2)
    c_hype = M.ORDER_PREFIX + tag + "1" * (32 - len(M.ORDER_PREFIX + tag) + 2)
    t_hype = armed_ms + 60_000
    t_sol = armed_ms + 360_000  # 300 s newer than HYPE

    pass_num = {"n": 0}
    seen_starts = []

    def post(url, json=None, timeout=None):
        t = json["type"]
        if t == "frontendOpenOrders":
            body = []
        elif t == "userFillsByTime":
            seen_starts.append(json["startTime"])
            all_fills = [_fill("SOL", 2.0, t_sol, 20, c_sol)]
            if pass_num["n"] >= 2:
                all_fills.append(_fill("HYPE", 1.63, t_hype, 19, c_hype, side="A"))
            body = [f for f in all_fills if f["time"] >= json["startTime"]]
        elif t == "meta":
            body = {"universe": [{"name": "SOL", "szDecimals": 2}, {"name": "HYPE", "szDecimals": 2}]}
        else:
            raise AssertionError(t)

        class _Resp:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return body

        return _Resp()

    # Pass 1: only SOL fill listed so far
    pass_num["n"] = 1
    rep1 = R.mainnet_readiness(ADDR, post, {"SOL": 2.0}, state=tmp_path, now_ms=t_sol + 5_000)
    assert rep1["worst"] == R.OK

    # Pass 2: HYPE fill (t_hype = t_sol - 300s) appears late; venue now reports both SOL and HYPE
    pass_num["n"] = 2
    rep2 = R.mainnet_readiness(ADDR, post, {"SOL": 2.0, "HYPE": -1.63}, state=tmp_path, now_ms=t_sol + 60_000)
    assert rep2["worst"] == R.OK, f"late HYPE fill caused false alert: {rep2['findings']}"
    assert rep2["inputs"]["expected"] == {"SOL": 2.0, "HYPE": -1.63}

"""W61 A11: O1 realized-liquidation shadow log. Landing model, causality, provenance of latency inputs, resume, summary."""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

from apex.liq_desk import o1_liquidation_shadow_log as m

POOL = m.DEFAULT_POOLS[0]
CLOCK_MS = (m.FIXTURE_T0_S + 120 * 12) * 1000 + 800
LAT = {"head_lag_ms": {"ms": 800, "source": "MEASURED_UPPER_BOUND_CROSS_CLOCK"},
       "submit_ms": {"ms": 300, "source": "MEASURED_RPC_RTT_LOWER_BOUND"},
       "detect_ms": {"ms": 200, "source": "ASSUMED"}, "builder_cutoff_ms": {"ms": 1000, "source": "ASSUMED"}}


def _scan(tmp_path, **kw):
    kw.setdefault("transport", m.fixture_transport())
    return m.run_scan(clock=lambda: CLOCK_MS, rows_path=tmp_path / "rows.jsonl", cursor_path=tmp_path / "cursor.json",
                      summary_path=tmp_path / "daily.json", **kw)


def test_fixture_scan_verdicts_and_economics(tmp_path):
    res = _scan(tmp_path)
    assert res["status"] == "OK"
    slow, backrun = res["rows"]
    assert slow["landing"]["verdict"] == "WOULD_LAND_FIRST_EARLIER_BLOCK" and slow["landing"]["would_land_first"] is True
    assert slow["open_since_block"] == slow["block"] - 4 and slow["landing"]["our_land_block"] == slow["block"] - 3
    assert backrun["landing"]["verdict"] == "LOST_SAME_BLOCK_BACKRUN" and backrun["landing"]["would_land_first"] is False
    e = slow["economics"]
    # 0.525 WETH at $3000 = $1575 collateral for $1500 USDC debt: 500 bp gross
    assert (e["gross_bonus_usd"], e["gross_bonus_bps_of_debt"]) == ("75", "500")
    assert e["flash_fee_usd"] == "0.75"                           # Aave 5 bp of the debt
    assert e["swap_cost_usd"] == "9.45"                           # 60 bp assumed of the collateral
    assert e["gas_usd"] == "24"                                   # 400k gas x 20 gwei x $3000
    assert e["net_bonus_usd"] == "40.8"
    assert e["cost_provenance"]["swap"] == "ASSUMED" and e["cost_provenance"]["gas"] == "MEASURED_WINNER_RECEIPT"
    assert all(m.verify_row(r) for r in res["rows"])
    assert "0x" not in slow["tx_hash"] and len(slow["borrower_tag"]) == 16


def test_rows_never_read_past_their_block(tmp_path):
    for r in _scan(tmp_path)["rows"]:
        assert r["max_block_read"] == r["block"]


def test_future_chain_state_changes_nothing(tmp_path):
    base_tx = m.fixture_transport()

    def future_poisoned(url, payload, t):
        doc = base_tx(url, payload, t)
        p = payload["params"]
        block = p[1] if payload["method"] == "eth_call" and p[1] != "latest" else (p[0] if payload["method"] == "eth_getBlockByNumber" else None)
        if isinstance(block, str) and block.startswith("0x") and int(block, 16) > 21_000_105:
            doc["result"] = "0x" + "f" * 64 * 6 if payload["method"] == "eth_call" else {**doc["result"], "timestamp": hex(1)}
        return doc
    a = _scan(tmp_path / "a")["rows"]
    b = _scan(tmp_path / "b", transport=future_poisoned)["rows"]
    assert [r["row_sha256"] for r in a] == [r["row_sha256"] for r in b]


def test_landing_model_edges():
    ts = {n: 1000 + (n - 90) * 12 for n in range(90, 101)}
    with pytest.raises(m.O1LogError, match="LOOKAHEAD"):
        m.landing_verdict(99, 95, ts, LAT)
    same = m.landing_verdict(100, 99, ts, LAT)
    assert same["verdict"] == "SAME_BLOCK_PRIORITY_RACE" and same["would_land_first"] is None
    slow_lat = {**LAT, "detect_ms": {"ms": 30_000, "source": "ASSUMED"}}
    assert m.landing_verdict(100, 99, ts, slow_lat)["verdict"] == "LOST_TOO_SLOW"
    assert m.landing_verdict(100, None, ts, LAT)["verdict"] == "LOST_SAME_BLOCK_BACKRUN"
    assert m.landing_verdict(100, 95, ts, LAT, state_known=False)["verdict"] == "UNDETERMINED_STATE_UNAVAILABLE"


def test_latency_provenance_measured_assumed_and_external(tmp_path):
    lat = _scan(tmp_path)["latency"]
    assert lat["head_lag_ms"] == {"ms": 800, "source": "MEASURED_UPPER_BOUND_CROSS_CLOCK"}
    assert lat["submit_ms"]["source"] == "MEASURED_RPC_RTT_LOWER_BOUND"
    assert lat["detect_ms"]["source"] == lat["builder_cutoff_ms"]["source"] == "ASSUMED"
    over = _scan(tmp_path / "o", latency_overrides={"detect_ms": 90, "submit_ms": "bad"})["latency"]
    assert over["detect_ms"] == {"ms": 90, "source": "MEASURED_EXTERNAL"}
    assert over["submit_ms"]["source"] != "MEASURED_EXTERNAL"


def test_network_is_off_by_default(tmp_path):
    res = m.run_scan(rows_path=tmp_path / "r.jsonl", cursor_path=tmp_path / "c.json", summary_path=tmp_path / "d.json")
    assert res["status"] == "NO_CHAIN_ACCESS" and res["errors"][0]["code"] == "NETWORK_DISABLED"
    assert not (tmp_path / "r.jsonl").exists()


def test_request_guard_allows_only_the_reads_it_needs():
    url, call = POOL.rpc_url, lambda meth, params: {"jsonrpc": "2.0", "id": 1, "method": meth, "params": params}
    m.check_request(url, call("eth_call", [{"to": POOL.oracle, "data": m.SEL_GET_ASSET_PRICE + "0" * 64}, "0x1"]))
    bad = [
        (url, call("eth_sendRawTransaction", ["0x00"])),
        (url, call("eth_call", [{"to": POOL.oracle, "data": "0xa9059cbb" + "0" * 64}, "0x1"])),
        (url, call("eth_getLogs", [{"address": "0x" + "1" * 40, "topics": [m.TOPIC_LIQUIDATION_CALL], "fromBlock": "0x1", "toBlock": "0x2"}])),
        ("https://evil.example/", call("eth_blockNumber", [])),
        ("http://ethereum-rpc.publicnode.com", call("eth_blockNumber", [])),
    ]
    for u, p in bad:
        with pytest.raises(m.O1LogError, match="REFUSED"):
            m.check_request(u, p)


def test_resume_dedupe_tamper_and_summary(tmp_path):
    _scan(tmp_path)
    second = _scan(tmp_path)
    assert second["rows"] == [] and second["scanned"][1] < second["scanned"][0]       # nothing new past the cursor
    rows_path = tmp_path / "rows.jsonl"
    lines = rows_path.read_text().splitlines()
    rows_path.write_text("\n".join(lines + [lines[0]]) + "\n")                        # a crash re-logged one row
    tampered = json.loads(lines[1])
    tampered["landing"]["would_land_first"] = True
    with rows_path.open("a") as fh:
        fh.write(json.dumps(tampered) + "\n")
    doc = m.write_summary(rows_path, tmp_path / "daily.json", now_ms=CLOCK_MS + 2 * 86_400_000)
    assert doc["events_logged"] == 2 and doc["tampered_rows_ignored"] == 1
    day = next(iter(doc["days"].values()))
    assert day["won_events"] == 1 and Decimal(day["won_net_bonus_usd"]) == Decimal("40.8")
    assert doc["week"]["week_complete"] is False and len(doc["week"]["days"]) == 1


def test_events_outside_the_public_state_window_are_undetermined(tmp_path):
    cfg = m.O1LogConfig(state_window_blocks=8)
    rows = _scan(tmp_path, cfg=cfg)["rows"]
    assert [r["landing"]["verdict"] for r in rows] == ["UNDETERMINED_STATE_UNAVAILABLE"] * 2
    assert rows[0]["economics"] is None and rows[0]["economics_error"] == "OUTSIDE_PUBLIC_STATE_WINDOW"


def test_flags_say_read_only():
    assert m.PAPER_SHADOW_ONLY is True and m.LIVE_ORDER_CAPABLE is False and m.READ_ONLY_PUBLIC_DATA is True

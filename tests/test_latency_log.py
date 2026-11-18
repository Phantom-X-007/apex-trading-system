"""The hourly latency line (apex/app/latency_log.py): one probe an hour appended to state/app/latency.jsonl, a bounded file. No network:
the probe is a fake everywhere here."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from apex.app import latency_log as LL


def probe(i=[0]):
    i[0] += 1
    return {"ok": True, "at": f"2026-11-18T{i[0] % 24:02d}:07:00", "n": 8,
            "mainnet": {"host": "api.hyperliquid.xyz", "ip": "1.2.3.4", "tcp_connect_ms": 61.0, "new_connection_ms": 222.0 + i[0], "kept_alive_ms": 70.5,
                        "kept_alive_min_ms": 66.0, "kept_alive_max_ms": 90.1, "edge": {"x-amz-cf-pop": "SIN2-P1"}},
            "testnet": {"host": "api.hyperliquid-testnet.xyz", "error": "TimeoutError: timed out"}}


def test_each_call_appends_the_probes_whole_answer_as_one_line(tmp_path):
    p = tmp_path / "app" / "latency.jsonl"
    a = LL.record(probe, p)
    b = LL.record(probe, p)
    lines = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2 and b["lines"] == 2 and a["lines"] == 1
    assert lines[0]["mainnet"]["edge"] == {"x-amz-cf-pop": "SIN2-P1"} and lines[1]["mainnet"]["new_connection_ms"] == lines[0]["mainnet"]["new_connection_ms"] + 1
    assert b["mainnet"] == {"tcp_connect_ms": 61.0, "new_connection_ms": lines[1]["mainnet"]["new_connection_ms"], "kept_alive_ms": 70.5}
    assert b["testnet"] == "TimeoutError: timed out" and lines[1]["testnet"]["error"] == "TimeoutError: timed out"      # a host not reached is still a line


def test_the_file_is_bounded(tmp_path):
    p = tmp_path / "latency.jsonl"
    seen = []
    for _ in range(40):
        LL.record(probe, p, keep=5, slack=2)
        seen.append(len(p.read_text(encoding="utf-8").splitlines()))
    assert seen[:10] == [1, 2, 3, 4, 5, 6, 7, 5, 6, 7] and max(seen) == 7    # grows to keep + slack, then is cut back to keep
    kept = [json.loads(x)["mainnet"]["new_connection_ms"] for x in p.read_text(encoding="utf-8").splitlines()]
    assert kept == sorted(kept) and kept[-1] == probe()["mainnet"]["new_connection_ms"] - 1      # the newest lines are the ones kept, in order
    assert not p.with_suffix(".tmp").exists()
    assert LL.KEEP == 24 * 90 and LL.FILE.parts[-3:] == ("state", "app", "latency.jsonl")


def test_the_hourly_tick_runs_it_in_its_own_process_with_a_short_limit(monkeypatch):
    spec = importlib.util.spec_from_file_location("fund_tick_for_latency", Path("scripts/fund_tick.py"))
    ft = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ft)
    seen = {}
    monkeypatch.setattr(ft, "run_child", lambda label, code, limit_s, own_allowance=False: seen.update(label=label, code=code, limit=limit_s, own=own_allowance) or "ok")
    assert ft.latency() == "ok"
    assert seen["label"] == "latency" and seen["limit"] == ft.LATENCY_LIMIT_S == 150 and seen["own"] is False      # never past the tick's deadline
    compile(seen["code"], "<latency>", "exec")
    assert "latency_log.record()" in seen["code"]
    src = Path("scripts/fund_tick.py").read_text(encoding="utf-8")
    assert src.index('isolated("stack_combo", stack_combo)') < src.index('isolated("latency", latency)') < src.index('isolated("hl_health", hl_health)')

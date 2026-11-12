import json
import socket
from datetime import datetime, timezone
from pathlib import Path

import pytest

from apex import daily_report as dr


NOW = datetime(2026, 11, 12, 12, tzinfo=timezone.utc)


def put(path, text):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    def forbidden(*args, **kwargs):
        pytest.fail("daily report attempted network access")
    monkeypatch.setattr(socket.socket, "connect", forbidden)


def test_missing_sources_survive_and_format():
    report = dr.build_report(now=NOW)
    for heading in ("1. Headline", "2. Data recorders", "3. Forward research", "4. Operations", "5. Owner actions"):
        assert "## " + heading in report
    assert "unavailable:" in report
    assert "28/56/112/182 at t 3.9" in report
    assert not list(Path.cwd().rglob("*"))  # status calls did not create state


def test_broken_functions_are_isolated(monkeypatch):
    original = dr.call
    def broken(module, name, *args, **kwargs):
        if module == "fwd_desk":
            raise ValueError("private data must not leak")
        return original(module, name, *args, **kwargs)
    monkeypatch.setattr(dr, "call", broken)
    put("state/fwd_desk/summary.json", '{"cells":[{"source":"vault","days":29}]}')
    report = dr.build_report(now=NOW)
    assert "private data" not in report
    assert "next checkpoint 56 (27 remaining)" in report
    assert "## 5. Owner actions" in report


def test_running_figures_never_become_research_verdicts(monkeypatch):
    original = dr.call
    def supplied(module, name, *args, **kwargs):
        if module == "desk_books":
            return [{"book": "demo", "days": 3, "total": 123.456, "t": 987.654, "verdict": "CANDIDATE"}]
        if module == "fwd_desk":
            return ["Desk books: running 123.456", "Forward desk: scored days vault 3; first look at 28 days"]
        return original(module, name, *args, **kwargs)
    monkeypatch.setattr(dr, "call", supplied)
    report = dr.build_report(now=NOW)
    research = report.split("## 3. Forward research")[1].split("## 4.")[0]
    assert "123.456" not in research and "987.654" not in research
    assert "CANDIDATE" not in research
    assert "demo: 3 scored days; next checkpoint 28" in research


def test_equity_uses_existing_return_transfer_rule():
    rows = [{"ran": "2026-11-11T23:59:00", "equity": 100}, {"ran": "2026-11-12T01:00:00", "equity": 101}, {"ran": "2026-11-12T02:00:00", "equity": 202}]
    put("state/hl_core_exec/stack_max/testnet/journal.jsonl", "\n".join(json.dumps(r) for r in rows))
    result = dr.equity_line(NOW)
    assert "202.00" in result and "return +1.00%" in result
    assert "1 transfers excluded" in result


def test_ticks_failures_nulls_and_lower_bounds():
    put("logs/fund_tick.log", '--- 2026-11-12T01:00:00+00:00 fund tick\nnormal {"failed": null}\nstep {"ran":"2026-11-12T01:10:00"}\n--- 2026-11-12T02:00:00+00:00 fund tick\nfwd_desk FAILED timed out\n')
    result = " ".join(dr.tick_health(NOW))
    assert "1 with failure markers" in result
    assert "10.0–10.0 min" in result
    assert "fwd_desk" in result


def test_ticket_window_and_forecasts():
    put("state/hl_core_exec/demo/tickets.log", "2026-11-10T12:00:00+00:00 demo\n  ORDER 1/1 BLOCK: old\n2026-11-12T01:00:00+00:00 demo\n  ORDER 1/2 PASS: one\n  ORDER 2/2 BLOCK: two\n")
    put("state/kronos_fwd/preds/2026-11-12/01.parquet", "")
    assert "2 tickets; 1 passed; 1 blocked" in dr.tickets(NOW)
    assert "1 forecast batches" in dr.kronos(NOW)


def test_recorder_gaps_and_disk_baseline():
    put("data/hl/tape/bbo/2026-11-12/11.jsonl.gz", "")
    assert "23/24" in dr.recorder("data/hl/tape/bbo", NOW, True)
    assert "no previous daily disk baseline" in dr.disk(NOW)
    put("reports/daily_2026-11-11.md", "<!-- disk_free_bytes=100 -->")
    assert "volume used since previous report" in dr.disk(NOW)


def test_cli_writes_and_prints_same_report(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["daily_report", "--day", "2026-11-12"])
    dr.main()
    saved = Path("reports/daily_2026-11-12.md").read_text(encoding="utf-8")
    assert capsys.readouterr().out == saved + "\n"


def test_ledger_summary_omits_running_verdict_and_scored_comparison(monkeypatch):
    monkeypatch.setattr(dr, "call", lambda *a, **k: [
        "Forward ledger: verifies offline", "demo registered 2026-11-01",
        "  proven: 4 intervals, +1.00%, Sharpe 30.00",
        "  rule: Verdict now: COLLECTING", "  demo's scored record: +99.00%"])
    result = " ".join(dr.ledger_lines())
    assert "4 intervals, +1.00%" in result
    assert "Verdict" not in result and "Sharpe" not in result and "99.00" not in result


def test_tick_window_excludes_old_failure_and_future_tick():
    blocks = ["--- 2026-11-10T00:00:00+00:00 fund tick\nold FAILED\n"]
    from datetime import timedelta
    for i in range(24, 0, -1):
        blocks.append(f"--- {(NOW-timedelta(hours=i)).isoformat()} fund tick\nnormal\n")
    blocks.append("--- 2026-11-13T00:00:00+00:00 fund tick\nfuture FAILED\n")
    put("logs/fund_tick.log", "".join(blocks))
    result = " ".join(dr.tick_health(NOW))
    assert "Last 24 ticks" in result and "0 with failure markers" in result


def test_saved_gap_shows_same_span_and_split():
    gap = {"runner": "stack_max", "status": "ok", "from": "2026-11-09 05:05:45", "to": "2026-11-12 06:20:00", "testnet_return": -0.0203,
           "paper_return_modelled": -0.0114, "gap_to_paper": -0.0089, "gap_to_paper_prices": -0.0085,
           "parts": {"testnet_prices": -0.0041, "tracking": -0.0074, "funding_testnet": 0.0046, "funding_tracking": -0.0001,
                     "fees": -0.0008, "slippage": -0.0011, "paper_costs": -0.0016, "rest": 0.0016},
           "execution": {"filled_orders": 105, "minimum_rejections": 162, "no_book_rejections": 59, "minimum_skips": 605}}
    put("state/hl_core_exec/stack_max/testnet/gap.json", json.dumps(gap))
    text = " ".join(dr.gap_lines())
    assert "same span" in text and "testnet -2.03%" in text and "paper -1.14%" in text and "gap -0.89%" in text
    assert "funding testnet +0.46%" in text and "paper costs -0.16%" in text and "rest +0.16%" in text
    assert "605 skipped below minimum" in text

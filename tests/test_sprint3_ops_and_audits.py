"""Offline tests for Sprint 3 ops & audit fixes: Y17, Y16, Y05/Y02-PC, Y07, E08 (perp_book), S20 (statarb_band)."""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pandas as pd

from apex import hl_status as HS
from apex import perp_book as PB
from apex import recovery as REC


def test_y17_stale_clock_measurement_alerts_red(tmp_path):
    health = tmp_path / "health.json"
    now = pd.Timestamp("2026-11-21T12:00:00Z")
    stale_at = (now - pd.Timedelta(hours=HS.CLOCK_STALE_H + 1.5)).isoformat()
    health.write_text(json.dumps({"clock": {"skew_s": 0.2, "prev_skew_s": 0.1, "at": stale_at}}), encoding="utf-8")
    lines, bad = HS.clock_lines(health, now)
    assert len(lines) == 1
    assert len(bad) == 1 and "stale" in bad[0].lower()

    fresh_at = (now - pd.Timedelta(minutes=30)).isoformat()
    health.write_text(json.dumps({"clock": {"skew_s": 0.2, "prev_skew_s": 0.1, "at": fresh_at}}), encoding="utf-8")
    _, bad_fresh = HS.clock_lines(health, now)
    assert bad_fresh == []


def test_y16_recovery_includes_mainnet_records_and_excludes_armed_and_keys(tmp_path):
    for rel, body in [
        ("apex/a.py", "x = 1\n"),
        ("configs/c.toml", "a = 1\n"),
        ("docs/d.md", "hi\n"),
        ("scripts/s.py", "pass\n"),
        ("tests/t.py", "pass\n"),
        ("deploy/compose.yml", "services: {}\n"),
        ("pyproject.toml", "[project]\n"),
        ("README.md", "hi\n"),
        ("AGENTS.md", "hi\n"),
        ("state/ledger/l.json", "{}\n"),
        ("state/hl_core_exec/e.json", "{}\n"),
        ("state/crypto_book/c.json", "{}\n"),
        ("state/desk/d.json", "{}\n"),
        ("state/fund/f.json", "{}\n"),
        ("state/mainnet/book/risk.json", '{"peak": 5000}\n'),
        ("state/mainnet/sent_cloids.jsonl", '{"c": 1}\n'),
        ("state/mainnet/ARMED", "armed\n"),
        ("state/mainnet/ARMED.host", "tokyo-1\n"),
        ("state/mainnet/server_key.json", '{"k": "secret"}\n'),
        ("state/mainnet/run.ps1", "secret\n"),
        ("state/mainnet/wallet.key", "0xsecret\n"),
    ]:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")

    out_zip = tmp_path / "out" / "rec.zip"
    rep = REC.create(tmp_path, out_zip)
    assert rep["status"] == "verified"
    with zipfile.ZipFile(out_zip) as zf:
        names = set(zf.namelist())
    assert "state/mainnet/book/risk.json" in names
    assert "state/mainnet/sent_cloids.jsonl" in names
    for forbidden in (
        "state/mainnet/ARMED",
        "state/mainnet/ARMED.host",
        "state/mainnet/server_key.json",
        "state/mainnet/run.ps1",
        "state/mainnet/wallet.key",
    ):
        assert forbidden not in names


def test_y05_and_y02_fund_tick_order_and_step_times(monkeypatch, tmp_path):
    import scripts.fund_tick as FT

    src = Path(FT.__file__).read_text(encoding="utf-8")
    assert src.index('isolated("hl_health"') < src.index('isolated("tape_lab"')
    assert src.index('isolated("heartbeat"') < src.index('isolated("llm_desk"')
    assert src.index('isolated("venue_funding"') < src.index('isolated("fwd_desk"')

    health = tmp_path / "health.json"
    monkeypatch.setattr(FT, "HEALTH", health)
    FT._STEP_TIMES.clear()
    FT.isolated("demo_step", lambda: {"ok": True})
    FT.flush_step_times()
    data = json.loads(health.read_text(encoding="utf-8"))
    assert "steps_s" in data and "demo_step" in data["steps_s"]
    assert data["steps_s"]["demo_step"] >= 0.0


def test_y07_compose_mounts_state_mainnet_readonly_by_default():
    compose = (Path(__file__).resolve().parents[1] / "deploy" / "compose.yml").read_text(encoding="utf-8")
    assert "../state/mainnet:/app/state/mainnet:ro" in compose


def test_e08_perp_book_post_meters_ratelimit(monkeypatch):
    calls = []
    from apex import ratelimit
    from apex.data import funding as DF

    monkeypatch.setattr(ratelimit, "acquire", lambda weight, priority="research", *a, **kw: calls.append((weight, priority)))
    monkeypatch.setattr(DF, "_get", lambda url, data: b'{"ok": true}')
    body = {"type": "metaAndAssetCtxs"}
    res = PB._post(body)
    assert res == {"ok": True}
    assert calls == [(ratelimit.info_weight(body), "research")]


def test_s20_statarb_band_holdout_uses_controls():
    src = (Path(__file__).resolve().parents[1] / "apex" / "statarb_band.py").read_text(encoding="utf-8")
    assert "judge(s, P, Q, F, HOLD_START, HOLD_END, controls)" in src

"""Malformed policy inputs must never authorize trading."""
import json
from types import SimpleNamespace

import pytest

from apex.desk.risk import RiskLimits, review
from apex import cli


@pytest.mark.parametrize("change", [
    {"size_scale": float("nan")}, {"size_scale": -1},
    {"current": {"BTC": float("nan")}}, {"data_age_h": -1},
    {"limits": RiskLimits(max_gross=float("nan"))},
    {"limits": RiskLimits(max_turnover=float("inf"))},
    {"limits": RiskLimits(max_coin=-0.2)},
])
def test_risk_officer_rejects_invalid_inputs(change):
    args = dict(targets={"BTC": 0.1}, current={}, equity=1000, data_age_h=0.1, cycle_id="audit")
    args.update(change)
    assert review(**args).approved is False


@pytest.mark.parametrize("record", [{}, {"other": {"go_live": True}},
                                    {"trend_vt": {"go_live": "false"}},
                                    {"trend_vt": {"go_live": 1}}, []])
def test_live_requires_explicit_approval_for_every_enabled_alpha(tmp_path, monkeypatch, record):
    monkeypatch.setenv("APEX_LIVE_CONFIRM", "I_UNDERSTAND")
    monkeypatch.setattr(cli, "_out", lambda cfg, name: str(tmp_path / name))
    monkeypatch.setattr(cli, "_make_broker", lambda *a: pytest.fail("must not initialize broker"))
    (tmp_path / "research_BTC.json").write_text(json.dumps(record))
    cfg = {"symbol": "BTC", "live": {"live": True, "broker": "ccxt", "sandbox": True},
           "alphas": {"trend_vt": {"enabled": True}}}
    with pytest.raises(SystemExit, match="refusing"):
        cli.cmd_live(cfg, SimpleNamespace())


def test_explicit_valid_gate_can_reach_mock_runner(tmp_path, monkeypatch):
    monkeypatch.setenv("APEX_LIVE_CONFIRM", "I_UNDERSTAND")
    monkeypatch.setattr(cli, "_out", lambda cfg, name: str(tmp_path / name))
    broker, ran = object(), []
    monkeypatch.setattr(cli, "_make_broker", lambda cfg: broker)
    monkeypatch.setattr(cli, "_live_runner", lambda cfg, b: SimpleNamespace(run=lambda: ran.append(b)))
    (tmp_path / "research_BTC.json").write_text(json.dumps({"trend_vt": {"go_live": True}}))
    cli.cmd_live({"symbol": "BTC", "live": {"live": True, "broker": "ccxt", "sandbox": True},
                  "alphas": {"trend_vt": {"enabled": True}}}, SimpleNamespace())
    assert ran == [broker]


def test_future_targets_never_buy_spot_before_rejection(tmp_path):
    import pandas as pd
    from apex.desk.execution import PaperVenue
    from apex.live import hl_core_exec as hx
    mids = {"HYPE": 10., "BTC": 100.}
    v, spot = PaperVenue(tmp_path, lambda: mids, equity=10000, cost_bp=0), hx.PaperSpot(tmp_path, cost_bp=0)
    targets = {"as_of": "2026-11-12", "binance_sleeve_perps": {"BTC": .1},
               "hype_sleeve": {"spot_HYPE": 1/3, "perp_HYPE": -1/3}}
    r = hx.cycle(v, spot, targets, tmp_path, pd.Timestamp("2026-11-12 04:00"))
    assert r["status"] == "held" and r["spot_orders"] == []
    assert spot.holding() == 0 and v.account()[1] == {}

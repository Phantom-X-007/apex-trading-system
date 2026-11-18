"""Phone alerts, the morning summary, the portfolio registry and plans, the accounting export (HL_EDGE 85, 86)."""
from __future__ import annotations

import pytest

from apex import alert_config as AC
from apex.app import daily, portfolio as P, trading as T


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(AC, "FILE", tmp_path / "alerts.json")
    monkeypatch.delenv("APEX_ALERT_URL", raising=False)
    monkeypatch.delenv("APEX_HEARTBEAT_URL", raising=False)
    return tmp_path / "alerts.json"


def test_alert_and_heartbeat_addresses_come_from_the_app_unless_the_environment_sets_them(cfg, monkeypatch):
    assert AC.alert_url() == "" and AC.heartbeat_url() == ""
    AC.save({"topic": "apex-abc", "heartbeat_url": "https://hc-ping.com/x"})
    assert AC.alert_url() == "https://ntfy.sh/apex-abc" and AC.heartbeat_url() == "https://hc-ping.com/x"
    monkeypatch.setenv("APEX_ALERT_URL", "https://example.test/t")
    assert AC.alert_url() == "https://example.test/t"


DESK = {"active": "testnet", "live": {"ok": True, "equity": 1043.2, "upnl": 45.6, "open": [1, 2], "track_since": "2026-11-14T16:00:00Z",
                                        "windows": {"1d": {"net_realized": 3.5, "win_rate": 0.5, "closed": 4, "funding": 1.0},
                                                    "track": {"net_realized": 11.98, "win_rate": 0.4, "closed": 15, "funding": 7.6}}},
        "mainnet": {"ok": False}, "risk": {"leverage": 1.2, "drawdown": 0.01, "max_dd": 0.10},
        "paper": {"books": [{"book": "a", "stats": {"realized": 1}, "upnl": 2}, {"book": "b", "stats": {"realized": 10}, "upnl": 0}]}}


def test_the_morning_summary_says_what_matters_once_a_day(cfg):
    t = daily.text(DESK, [{"text": "x is ready"}])
    assert "testnet" in t and "+$11.98" in t and "40% of 15" in t and "Best paper book: b" in t and "x is ready" in t
    sent = []
    assert daily.send_if_due(now=0, notify=sent.append, build=lambda: (DESK, [])) == "off"      # no phone set up: nothing
    AC.save({"topic": "apex-abc"})
    assert daily.send_if_due(now=86_400, notify=sent.append, build=lambda: (DESK, [])) == "sent" and len(sent) == 1
    assert daily.send_if_due(now=86_400 + 3600, notify=sent.append, build=lambda: (DESK, [])) == "sent already"
    AC.save({**AC.load(), "daily": False})
    assert daily.send_if_due(now=3 * 86_400, notify=sent.append, build=lambda: (DESK, [])) == "off"


@pytest.fixture()
def pf(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "DIR", tmp_path / "portfolio")
    return P


def test_watched_accounts_are_validated_and_removable(pf):
    with pytest.raises(ValueError):
        pf.add_account("x", "mainnet", "not-an-address", "stack_combo", None)
    a = pf.add_account("Carry account", "mainnet", "0x" + "a" * 40, "stack_combo", 2500)
    assert a["status"] == "monitored"
    with pytest.raises(ValueError):
        pf.add_account("again", "mainnet", "0x" + "A" * 40, "stack_combo", None)
    assert any(x["id"] == a["id"] for x in pf.accounts())
    pf.remove_account(a["id"])
    assert not any(x["id"] == a["id"] for x in pf.accounts())


def test_a_plan_needs_a_positive_share_and_is_a_draft(pf):
    with pytest.raises(ValueError):
        pf.save_plan({"name": "empty", "weights": {"a": 0}})
    p = pf.save_plan({"name": "Calm carry", "capital": 5000, "method": "rp", "weights": {"hl_core": 0.6, "hype_carry": 0.4}})
    assert p["status"].startswith("draft") and pf.plans()[0]["weights"] == {"hl_core": 0.6, "hype_carry": 0.4}
    pf.remove_plan(p["id"])
    assert pf.plans() == []


def test_risk_reads_exposure_liquidation_and_distance_to_the_stops():
    A = {"ok": True, "equity": 1000.0, "track_since": "1970-01-01T00:00:00Z",
         "open": [{"coin": "SOL", "side": "long", "value": 600.0, "mark": 100.0, "liq": 60.0, "margin": 100.0},
                  {"coin": "ETH", "side": "short", "value": 400.0, "mark": 50.0, "liq": 70.0, "margin": 80.0},
                  {"coin": "HYPE spot", "side": "long", "value": 300.0}],
         "history": {"perpAllTime": {"value": [[0, 1000.0], [1, 1100.0]]}, "perpDay": {"value": [[0, 1020.0]]}}}
    r = T.risk_view(A, None, "testnet")
    assert r["gross"] == 1000 and r["net"] == 200 and r["leverage"] == pytest.approx(1.0)
    assert r["liquidation"][0]["coin"] == "SOL" and r["liquidation"][0]["dist"] == pytest.approx(0.4)
    assert r["drawdown"] == pytest.approx(1 - 1000 / 1100) and r["day"] == pytest.approx(1000 / 1020 - 1)


def test_the_accounting_export_lists_every_fill_and_closed_position(monkeypatch, tmp_path):
    monkeypatch.setattr(T.D, "APP", tmp_path)              # its fill cache goes in a temporary folder, never the real state/app/cache
    monkeypatch.setattr(T.D, "testnet_address", lambda: "0x" + "9" * 40)
    fills = [{"time": 1000, "coin": "SOL", "side": "B", "sz": "1", "px": "100", "startPosition": "0", "closedPnl": "0", "fee": "0.1", "dir": "Open Long", "tid": 1, "crossed": True},
             {"time": 2000, "coin": "SOL", "side": "A", "sz": "1", "px": "110", "startPosition": "1", "closedPnl": "10", "fee": "0.1", "dir": "Close Long", "tid": 2}]
    monkeypatch.setattr(T, "_info", lambda body, testnet=True, timeout=12: fills if body["type"] == "userFillsByTime" and body["startTime"] == 0
                        else [] if body["type"] in ("userFillsByTime", "userFunding") else {} if body["type"] != "portfolio" else [])
    rows = T.export_rows("fills")
    assert [r["direction"] for r in rows] == ["Open Long", "Close Long"] and rows[0]["liquidity"] == "taker"
    closed = T.export_rows("closed")
    assert len(closed) == 1 and closed[0]["net_pnl_usd"] == pytest.approx(9.8)

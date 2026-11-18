"""Shared test isolation."""
import pytest


@pytest.fixture(autouse=True)
def no_owner_gear(monkeypatch, tmp_path_factory):
    """The owner's state/testnet/gear.txt must not reach a test: each one starts with no gear file unless it writes its own."""
    from apex.live import stack_testnet as tn
    monkeypatch.setattr(tn, "GEAR_FILE", tmp_path_factory.mktemp("gear") / "gear.txt")


@pytest.fixture(autouse=True)
def no_owner_exch_stops(monkeypatch, tmp_path_factory):
    """The owner's state/testnet/EXCH_STOPS must not reach a test: each one starts with the rehearsal of the exchange-side stops off
    (no trigger order passes the testnet signer, no stop is synced) unless it creates the file itself."""
    from apex.live import testnet_check as tc
    monkeypatch.setattr(tc, "STOPS_SWITCH", tmp_path_factory.mktemp("exch_stops") / "EXCH_STOPS")


@pytest.fixture(autouse=True)
def no_owner_alerts(monkeypatch, tmp_path_factory):
    """The owner's phone-alert topic (state/app/alerts.json) must not reach a test: once it was set up, a test of the alert path
    read it and sent a real "recorder stopped" push (2026-11-17). Each test starts with no alert config unless it writes its own."""
    from apex import alert_config
    monkeypatch.setattr(alert_config, "FILE", tmp_path_factory.mktemp("alerts") / "alerts.json")
    monkeypatch.delenv("APEX_ALERT_URL", raising=False)
    monkeypatch.delenv("APEX_HEARTBEAT_URL", raising=False)

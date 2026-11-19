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


@pytest.fixture(autouse=True)
def no_carried_backfill(monkeypatch):
    """The desk's carried-curve rebuild reads mainnet candles in a thread and writes state/app/carried_backfill.json: a test that builds
    the full stack must start neither (the review of 2026-11-18 found a test run calling mainnet and clobbering the owner's record).
    Tests of the rebuild call carried_backfill directly or replace _start_backfill themselves."""
    from apex.app import trading as T
    monkeypatch.setattr(T, "_start_backfill", lambda key, *a: None)


@pytest.fixture(autouse=True)
def no_mainnet_funding_fetch(monkeypatch):
    """The desk re-prices testnet funding at mainnet's rates, fetched from mainnet in a thread: no test may start that fetch."""
    from apex.app import trading as T
    monkeypatch.setattr(T, "_start_mf_refresh", lambda coins, start_ms: None)


@pytest.fixture(autouse=True)
def no_mainnet_minutes_fetch(monkeypatch):
    """The desk re-prices the testnet's trades at mainnet's 1-minute closes, fetched in a thread: no test may start that fetch, or read mainnet's mids."""
    from apex.app import trading as T
    monkeypatch.setattr(T, "_start_m1_refresh", lambda coins, start_ms: None)
    monkeypatch.setattr(T, "mainnet_minutes", lambda coin: [])
    monkeypatch.setattr(T, "_trade_mids", lambda coins: {})


@pytest.fixture(autouse=True)
def no_owner_exit_escalation(monkeypatch, tmp_path_factory):
    """The owner's state/testnet/EXIT_ESCALATE must not reach a test: stuck whole closes are only recorded unless a test creates it."""
    from apex.live import stack_testnet as tn
    monkeypatch.setattr(tn, "EXIT_SWITCH", tmp_path_factory.mktemp("exit_escalate") / "EXIT_ESCALATE")


@pytest.fixture(autouse=True)
def no_owner_funding_shadow(monkeypatch, tmp_path_factory):
    """The owner's state/testnet/FUNDING_SHADOW must not reach a test: no testnet funding is read unless a test creates it."""
    from apex.live import stack_testnet as tn
    monkeypatch.setattr(tn, "FUNDING_SWITCH", tmp_path_factory.mktemp("funding_shadow") / "FUNDING_SHADOW")


@pytest.fixture(autouse=True)
def no_owner_rate_budget(monkeypatch, tmp_path_factory):
    """The shared Hyperliquid request budget (apex.ratelimit, state/ratelimit) must not reach a test: each one starts with a full bucket of
    its own, so a test never waits on the owner's loops and never spends their budget."""
    from apex import ratelimit
    monkeypatch.setattr(ratelimit, "DIR", tmp_path_factory.mktemp("ratelimit"))
    monkeypatch.delenv("APEX_RATELIMIT", raising=False)

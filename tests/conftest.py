"""Shared test isolation."""
import pytest


@pytest.fixture(autouse=True)
def no_owner_gear(monkeypatch, tmp_path_factory):
    """The owner's state/testnet/gear.txt must not reach a test: each one starts with no gear file unless it writes its own."""
    from apex.live import stack_testnet as tn
    monkeypatch.setattr(tn, "GEAR_FILE", tmp_path_factory.mktemp("gear") / "gear.txt")

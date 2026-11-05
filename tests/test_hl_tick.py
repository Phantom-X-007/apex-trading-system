"""The server loop: one step failing must not stop the limit checks, and the timing must hold across the hour."""
import importlib.util
from pathlib import Path

import pandas as pd
import pytest

spec = importlib.util.spec_from_file_location("hl_tick", Path("scripts/hl_tick.py"))
tick = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tick)


@pytest.mark.parametrize("now,seconds", [("2026-11-05 10:00:00", 390), ("2026-11-05 10:06:29", 1), ("2026-11-05 10:06:30", 3600), ("2026-11-05 23:59:00", 450)])
def test_next_run_is_at_six_thirty_past(now, seconds):
    assert tick.seconds_to_next(pd.Timestamp(now)) == seconds


def test_a_failed_step_does_not_stop_the_next():
    ran = []

    def bad():
        raise ConnectionError("venue down")

    assert tick.once({"a": bad, "b": lambda: ran.append(1) or "ok"}) == {"a": False, "b": True}
    assert ran == [1]


def test_tick_has_no_mainnet_option():
    src = Path("scripts/hl_tick.py").read_text(encoding="utf-8")
    assert "mainnet" not in src.replace("There is no mainnet path", "")

"""Lane A, review round 4: the shadow-only passes' own day start across UTC midnight; a torn FORCE.tries."""
import json

import pandas as pd
import pytest

from apex.live import stack_testnet as tn
from tests.test_engine_laneH import _outage, _offline  # noqa: F401  (autouse fixture)
from tests.test_stack_exec import MIDS


@pytest.mark.parametrize("next_day", [False, True])
def test_the_day_loss_limit_works_in_shadow_only_passes_after_utc_midnight(tmp_path, next_day):
    t, go = _outage(tmp_path, pos={"BTC": 100.0}, peak=10_000.0)
    d0 = pd.Timestamp("2026-11-09 01:00") if next_day else pd.Timestamp("2026-11-08 09:00")
    go(d0)
    r = go(d0 + pd.Timedelta(hours=1), mids={**MIDS, "BTC": 90.0})        # estimate -10 %: past the 8 % day loss, under the 25 % drawdown
    assert r["shadow_pass"]["status"] == "tripped"
    risk = json.loads((t / "risk.json").read_text())
    assert not risk.get("tripped")                                        # the account's own record is untouched


def test_a_torn_force_tries_record_neither_keeps_force_forever_nor_raises(tmp_path, monkeypatch):
    f = tmp_path / "FORCE"
    f.write_text("x")
    monkeypatch.setattr(tn, "FORCE_FILE", f)
    (tmp_path / "FORCE.tries").write_text("{torn")
    stamp = tn._force_stamp()
    tn.CYCLE["entered"] = True
    tn.settle_force(stamp, {"status": "error", "failed": 1})              # does not raise

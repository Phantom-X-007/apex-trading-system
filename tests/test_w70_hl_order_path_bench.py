"""W70: the Hyperliquid order path benchmark's own gate (tests/hl_order_path_bench.py; Fast Gate runs every tests/test_wNN_*.py).

Pinned here, on a short run of the real path against the fake venue:
  1. determinism: two runs send the same orders, at the same sizes and prices, under the same client ids;
  2. the scenario is what the docstring says: every measured pass sends 40 orders, 20 of them reductions, and all fill;
  3. every stage of the path is exercised (a stage that stops being timed would silently drop out of the report);
  4. request weight per fill never rises past WEIGHT_PER_FILL_CEILING (29.5 measured 2026-12-09; the slack is for the few reads the
     clock paces, see the bench's docstring). Lower it in the PR that reduces the weight.
Wall-clock time is reported by `python tests/hl_order_path_bench.py`, never asserted: microsecond bounds flake on shared runners.
"""
from __future__ import annotations

import json
import os

import pytest

pytest.importorskip("ccxt")

from tests import hl_order_path_bench as B  # noqa: E402

pytestmark = pytest.mark.real_arm_defaults      # the shipped posture: only an ARMED record that carries arm()'s signature counts

WEIGHT_PER_FILL_CEILING = 32.0
STAGES = {"target.build", "target.watch", "target.risk", "target.plan", "target.account", "gate", "order.venue", "order.checks",
          "order.lookup", "order.intent", "order.build", "order.sign", "order.send", "order.ack_parse", "order.ack_record",
          "ack.account", "ack.journal", "reconcile", "edge"}


@pytest.fixture(scope="module")
def reports(tmp_path_factory):
    out = []
    for name in ("a", "b"):
        with pytest.MonkeyPatch.context() as mp:
            out.append(B.run(tmp_path_factory.mktemp(f"bench_{name}"), mp, passes=2, pacing=False))
    return out


def test_two_runs_send_the_same_orders_under_the_same_client_ids(reports):
    a, b = reports
    assert a["orders_sha256"] == b["orders_sha256"]
    assert [(p["orders"], p["fills"], p["failed"]) for p in a["passes"]] == [(p["orders"], p["fills"], p["failed"]) for p in b["passes"]]


def test_every_measured_pass_trades_the_whole_mix_and_reconciles_clean(reports):
    for p in reports[0]["passes"]:
        assert p["status"] == "traded" and p["orders"] == p["fills"] == 40 and p["failed"] == 0, p
        assert p["reconcile_worst"] in ("ok", "info"), p


def test_every_stage_of_the_path_is_timed(reports):
    assert STAGES <= set(reports[0]["stages_ms"]), sorted(STAGES - set(reports[0]["stages_ms"]))
    assert reports[0]["order_us"]["internal"]["n"] == 80


def test_weight_per_fill_stays_under_its_ceiling(reports):
    assert reports[0]["weight"]["per_fill"] <= WEIGHT_PER_FILL_CEILING, reports[0]["weight"]


def test_full_run(tmp_path, capsys):
    """The long run behind `python tests/hl_order_path_bench.py`; skipped unless APEX_HL_BENCH is set."""
    raw = os.environ.get("APEX_HL_BENCH")
    if not raw:
        pytest.skip("set by tests/hl_order_path_bench.py's command line")
    opt = json.loads(raw)
    with pytest.MonkeyPatch.context() as mp:
        rep = B.run(tmp_path, mp, passes=int(opt.get("passes", B.PASSES)), batch=bool(opt.get("batch")), pacing=bool(opt.get("pacing", True)),
                    switches=tuple(opt.get("switches") or ()))
    with capsys.disabled():
        print("\n" + B.table(rep))
    if opt.get("json"):
        with open(opt["json"], "w", encoding="utf-8") as f:
            json.dump(rep, f, indent=1)

"""Deterministic simulation tests of APEX's live loops (apex/sim): the venue's own rules first, then the harness's checks on a known
fault, then the sweep of seeds through the real loops (stack_testnet.main --loop and mainnet.main --loop) with the invariants on.

The sweep:
    APEX_DST_SEEDS   seeds to run: "0-39" (the default), "17", or "3,8,40-45"
    APEX_DST_HOURS   simulated hours a seed (default 48)
    APEX_DST_REPORT  a folder: each seed writes <seed>.json there (its stats, violations and their traces)
    APEX_DST_STRICT  1: any violation fails its seed. Otherwise a violation of a kind already written up in
                     docs/DST_FINDINGS_2026-11-20.md (KNOWN below) is reported, not failed, and a new kind fails.
A failing seed prints its seed, its violations and the steps that led to each; the same seed replays the same run:
    APEX_DST_SEEDS=<seed> python -m pytest -q -p no:cacheprovider tests/sim/test_dst.py -k sweep -s
(Python's set order follows PYTHONHASHSEED; a replay in another process may differ in the order of a few calls. Set PYTHONHASHSEED=0 for
both runs to have them identical.)

Run time (state on /dev/shm): a testnet seed of 48 hours takes about 1 s, a mainnet seed about 9 s (576 five-minute passes, each the
real readiness check, limit pass and stop sync). 200 seeds take about 17 CPU minutes (8.5 minutes in two processes, 0-99 and 100-199);
the default 40 about 3.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex.sim.clock import SimClock, install, wall
from apex.sim.venue import ERR, CoinSpec, FakeHL, px_decimals, round_px, valid_px, valid_sz
from apex.sim.world import Proc, World

# Violation kinds written up in docs/DST_FINDINGS_2026-11-20.md: reported by the sweep, not failed, until the fix lands (then remove).
KNOWN = {
    "reconcile_false_alert": "DST-2/DST-3",
    "reconcile_wrong_lost_intent": "DST-2",
    "two_fills_one_cloid": "DST-4",
    "torn_jsonl": "DST-5",
}


def _seeds(spec: str):
    out = []
    for part in str(spec).split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return out


@pytest.fixture
def sim_root():
    base = "/dev/shm" if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK) else None      # every pass renames files: tmpfs is 30x faster
    root = tempfile.mkdtemp(prefix="apex_dst_", dir=base)
    home = os.getcwd()
    yield Path(root)
    os.chdir(home)      # back where the test started, never /dev/shm: later tests read deploy/... from the repo root
    shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------------------------------------- the venue's rules
def venue(t0=1_795_000_000.0, px=100.0, sz_dec=2, depth=5_000.0, levels=3, dedupe=True):
    clock = SimClock(pd.Timestamp(t0, unit="s"))
    n, h = 4 * 3600, 6
    spec = CoinSpec("SOL", px, sz_dec, lev=10, max_lev=20, depth_usd=depth, levels=levels, spread_bp=10, step_bp=10)
    paths = {"SOL": np.full(n, px)}
    v = FakeHL("t", clock, clock.t, [spec], paths, {"SOL": np.full(h, 1e-4)}, seed=1, dedupe_cloid=dedupe)
    v.add_account("0xa", 10_000.0)
    return v, clock


def order(v, side, sz, px, ro=False, tif="Ioc", cloid=None, trigger=None):
    w = {"a": 0, "b": side > 0, "p": str(px), "s": str(sz), "r": ro, "t": {"trigger": trigger} if trigger else {"limit": {"tif": tif}}}
    if cloid:
        w["c"] = cloid
    return v.exchange("0xa", {"action": {"type": "order", "orders": [w], "grouping": "na"}})["response"]["data"]["statuses"][0]


def test_prices_follow_hyperliquids_tick_rule():
    assert px_decimals(95_123.0, 5) == 0 and px_decimals(150.12, 2) == 2 and px_decimals(0.18, 0) == 5
    assert valid_px(95123, 5) and valid_px(123456, 0) and not valid_px(150.123, 2) and valid_px(0.18001, 0) and not valid_px(0.180011, 0)
    assert round_px(150.126, 2, "down") == 150.12 and round_px(150.121, 2, "up") == 150.13
    assert valid_sz(0.12, 2) and not valid_sz(0.123, 2)


def test_an_ioc_order_takes_the_book_in_price_and_time_order_and_a_thin_book_fills_in_part():
    v, _ = venue(depth=1_000.0, levels=2)
    l2 = v.info({"type": "l2Book", "coin": "SOL"})["levels"][1]
    avail = sum(float(x["sz"]) for x in l2)
    st = order(v, 1, 100.0, 101.0)
    assert "filled" in st and float(st["filled"]["totalSz"]) == pytest.approx(avail)
    assert float(st["filled"]["avgPx"]) >= float(l2[0]["px"])
    assert order(v, 1, 1.0, 101.0) == {"error": ERR["ioc"]}                    # the asks are gone until the makers quote again


def test_the_minimum_reduce_only_and_a_whole_close_below_the_minimum():
    v, _ = venue()
    assert order(v, 1, 0.05, 101.0) == {"error": ERR["min"]}                    # $5
    assert order(v, -1, 1.0, 99.0, ro=True) == {"error": ERR["ro"]}            # nothing to reduce
    assert "filled" in order(v, 1, 1.0, 101.0)
    q = v.positions("0xa")["SOL"]
    assert order(v, -1, 0.05, 99.0, ro=True) == {"error": ERR["min"]}          # a $5 trim is refused
    assert "filled" in order(v, -1, 5.0, 99.0, ro=True)                         # a whole close is clipped to the position and taken
    assert "SOL" not in v.positions("0xa") and q == pytest.approx(1.0)


def test_lot_and_tick_mistakes_are_refused():
    v, _ = venue()
    assert order(v, 1, 1.001, 101.0) == {"error": ERR["size"]}
    assert order(v, 1, 1.0, 101.005) == {"error": ERR["tick"]}


def test_a_stop_rests_fires_on_the_mark_and_survives_a_restart_that_loses_the_other_orders():
    clock = SimClock(pd.Timestamp(1_795_000_000.0, unit="s"))
    path = np.concatenate([np.full(600, 100.0), np.full(600, 80.0)])
    v = FakeHL("t", clock, clock.t, [CoinSpec("SOL", 100.0, 2, depth_usd=50_000, spread_bp=5, step_bp=5)], {"SOL": path}, {"SOL": np.zeros(4)}, seed=1)
    v.add_account("0xa", 10_000.0)
    assert "filled" in order(v, 1, 10.0, 101.0)
    assert order(v, -1, 10.0, 75.0, ro=True, trigger={"triggerPx": "85", "tpsl": "sl", "isMarket": True}, cloid="0x" + "1" * 32) == "waitingForTrigger"
    assert "resting" in order(v, -1, 1.0, 120.0, ro=True, tif="Gtc", cloid="0x" + "2" * 32)
    v.schedule(clock.t + 100, "restart")
    clock.advance(200)
    rows = v.info({"type": "frontendOpenOrders", "user": "0xa"})
    assert [r["cloid"] for r in rows] == ["0x" + "1" * 32] and rows[0]["isTrigger"]
    clock.advance(500)                                                          # the mark falls through 85
    assert "SOL" not in v.positions("0xa") and not v.info({"type": "frontendOpenOrders", "user": "0xa"})
    f = v.info({"type": "userFillsByTime", "user": "0xa", "startTime": 0})[-1]
    assert f["cloid"] == "0x" + "1" * 32 and f["side"] == "A"


def test_funding_settles_on_the_hour_and_the_unified_account_reads_as_its_spot_dollars():
    v, clock = venue()
    assert "filled" in order(v, 1, 10.0, 101.0)
    cash = v.accounts["0xa"].cash
    clock.advance(3600)
    assert v.accounts["0xa"].cash == pytest.approx(cash - 10.0 * 100.0 * 1e-4)
    ch = v.info({"type": "clearinghouseState", "user": "0xa"})
    sp = v.info({"type": "spotClearinghouseState", "user": "0xa"})
    eq = v.equity(v.accounts["0xa"])
    assert float(sp["balances"][0]["total"]) == pytest.approx(eq) and float(ch["marginSummary"]["accountValue"]) <= eq
    assert v.info({"type": "userAbstraction", "user": "0xa"}) == "unifiedAccount"


def test_a_reused_client_id_is_refused_or_taken_as_the_seed_says():
    v, _ = venue(dedupe=True)
    c = "0x" + "3" * 32
    assert "filled" in order(v, 1, 1.0, 101.0, cloid=c)
    assert order(v, 1, 1.0, 101.0, cloid=c) == {"error": ERR["dup"]}
    v2, _ = venue(dedupe=False)
    assert "filled" in order(v2, 1, 1.0, 101.0, cloid=c) and "filled" in order(v2, 1, 1.0, 101.0, cloid=c)


def test_late_fills_are_listed_only_once_their_lag_has_passed():
    v, clock = venue()
    v.fill_lag_s = lambda f: 30.0
    assert "filled" in order(v, 1, 1.0, 101.0)
    assert v.info({"type": "userFillsByTime", "user": "0xa", "startTime": 0}) == []
    clock.advance(31)
    assert len(v.info({"type": "userFillsByTime", "user": "0xa", "startTime": 0})) >= 1


# ---------------------------------------------------------------------------------------------------- the clock
def test_the_clock_drives_sleep_now_and_the_defaults_bound_at_import(monkeypatch):
    import time
    from apex.live import hl_core_exec as hx
    from apex.live import stack_exec as se
    c = SimClock(pd.Timestamp("2026-11-24 00:00"), skew_s=30)
    install(monkeypatch, c)
    t = time.time()
    time.sleep(3600)
    assert time.time() - t == pytest.approx(3600) and str(pd.Timestamp.now(tz="UTC")) == "2026-11-24 01:00:30+00:00"
    import inspect                         # by name, not position: #633 added degrade_token after state_lock's pause
    assert inspect.signature(hx.confirmed_halt).parameters["pause"].default == c.sleep   # the 20-second confirmation is simulated time
    assert inspect.signature(se.state_lock.__wrapped__).parameters["pause"].default == c.sleep


# ---------------------------------------------------------------------------------------------------- the harness's own checks
def test_an_order_sent_before_its_id_is_on_disk_is_caught(sim_root, monkeypatch):
    from apex.desk import execution as E
    w = World(14, sim_root, hours=2)
    p = Proc("pc", sim_root / "pc", "h", "testnet")
    p.root.mkdir()
    w.procs_all, w.procs = [p], [p]
    monkeypatch.chdir(p.root)
    w.install(monkeypatch)
    ex = w.ccxt_factory()({"walletAddress": w.tn_addr, "privateKey": "0x" + "1" * 64, "options": dict(E.CCXT_QUIET)})
    ex.set_sandbox_mode(True)
    ex.load_markets()
    mid = w.testnet.mark("ETH")
    leg = E.BatchLeg(E.Order("ETH", 1, 0.01, False, mid, "0x" + "a" * 32), "ETH/USDC:USDC", 0.01, float(ex.price_to_precision("ETH/USDC:USDC", mid)))
    r = E.send_batch(ex, [leg], lambda: None, w.testnet.info, w.tn_addr)
    assert r[0].state == E.LEG_FILLED
    assert [v.kind for v in w.violations] == ["write_ahead"] and "ETH" in w.violations[0].detail and w.violations[0].trace


def test_a_fsync_is_remembered_where_there_is_no_proc_folder(sim_root, monkeypatch):
    """Audit 2026-11-21 (the PC's seed 3): World.fsync named the file through /proc/self/fd, which only Linux has. On Windows no fsync was
    remembered, so a power cut cut fsynced lines too and the sweep reported fills of this machine's own orders as another machine's."""
    w = World(14, sim_root, hours=2)
    f = sim_root / "pc" / "state" / "mainnet" / "sent_cloids.jsonl"
    f.parent.mkdir(parents=True)
    real = os.readlink
    monkeypatch.setattr(os, "readlink", lambda p, *a, **k: (_ for _ in ()).throw(OSError("no /proc")) if str(p).startswith("/proc") else real(p, *a, **k))
    with open(f, "ab") as h:
        h.write(b'{"since": 1}\n{"c": "0xab", "t": 2}\n')
        h.flush()
        w.fsync(h.fileno())
    assert w._durable.get(str(f)) == f.stat().st_size


def test_one_seed_replays_exactly(sim_root, monkeypatch):
    a = World(14, sim_root / "a", hours=6).run(monkeypatch)
    monkeypatch.undo()
    b = World(14, sim_root / "b", hours=6).run(monkeypatch)
    strip = lambda tr: [x.split(" ", 2)[-1] for x in tr if "secrets" not in x]       # noqa: E731
    assert a.stats == b.stats and strip(a.trace) == strip(b.trace) and a.stats["passes"] >= 6


# ---------------------------------------------------------------------------------------------------- the sweep
SEEDS = _seeds(os.environ.get("APEX_DST_SEEDS", "0-39"))
HOURS = float(os.environ.get("APEX_DST_HOURS", "48"))


@pytest.mark.parametrize("seed", SEEDS)
def test_sweep(seed, sim_root, monkeypatch):
    t = wall()
    w = World(seed, sim_root, hours=HOURS)
    try:
        w.run(monkeypatch)
    finally:
        os.chdir(sim_root)
    rec = {"seed": seed, "scenario": w.scenario, "level": w.level, "wall_s": round(wall() - t, 1), "stats": w.stats, "errors": w.errors,
           "ended": w.ended, "violations": [{"kind": v.kind, "t": v.t, "proc": v.proc, "detail": v.detail, "trace": v.trace[-80:]} for v in w.violations]}
    out = os.environ.get("APEX_DST_REPORT")
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        (Path(out) / f"{seed}.json").write_text(json.dumps(rec, indent=1, default=str), encoding="utf-8")
    assert w.stats["passes"] >= (HOURS * 0.5 if w.scenario == "testnet" else HOURS * 6), f"seed {seed}: the loop ran too few passes: {w.stats}"
    strict = os.environ.get("APEX_DST_STRICT") == "1"
    bad = [v for v in w.violations if strict or v.kind not in KNOWN]
    if bad:
        lines = [f"seed {seed} ({w.scenario}, {w.level} faults): {len(bad)} violation(s). Replay: APEX_DST_SEEDS={seed} python -m pytest -q "
                 "-p no:cacheprovider tests/sim/test_dst.py -k sweep -s"]
        for v in bad[:3]:
            lines += ["", v.text(), "  steps before it:"] + ["    " + x for x in v.trace[-40:]]
        pytest.fail("\n".join(lines), pytrace=False)
    for v in w.violations:
        print(f"known ({KNOWN[v.kind]}): {v.text()}")

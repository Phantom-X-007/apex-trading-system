"""Wave 60 PR-B8: the Stage 2 live carry runner (apex/carry_exec/live_runner.py) and the HL same-day carry + weekend fade execution bridge
(apex/live/hl_carry_and_fade_bridge.py). Deterministic: the two-venue simulator, injected clocks, a recording router transport. No network,
no keys, no live orders; the production gate is opened only by monkeypatching its constants inside a test, with a test-only Ed25519 key."""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import socket
from decimal import Decimal as D
from pathlib import Path

import pytest

from apex.carry_exec import engine as E
from apex.carry_exec import executor as X
from apex.carry_exec import gate
from apex.carry_exec import live_runner as LR
from apex.carry_exec import sim as S
from apex.live import center_book_netting_seam as NS
from apex.live import hl_carry_and_fade_bridge as B
from apex.live import hl_universal_router as R

HOST = "host-w60-b8"
SECRETS = {"APEX_BN_API_KEY": "bnkeyvalue-AAAA1111", "APEX_BN_API_SECRET": "bnsecretvalue-BBBB2222",
           "APEX_PAIR_HL_ADDRESS": "0xabcdefabcdef0123456789abcdef", "APEX_PAIR_HL_AGENT_KEY": "hlagentkey-CCCC3333",
           "APEX_BN_TESTNET_API_KEY": "tnkeyvalue-DDDD4444", "APEX_BN_TESTNET_API_SECRET": "tnsecretvalue-EEEE5555",
           "APEX_PAIR_HL_TESTNET_ADDRESS": "0x1234567890abcdef12345678", "APEX_PAIR_HL_TESTNET_KEY": "tnhlkey-FFFF6666"}
PROD_ENV = {"APEX_HOST_ID": HOST, gate.OPT_IN_ENV: gate.OPT_IN_VALUE, **SECRETS}


def iso(ms: int) -> str:
    return _dt.datetime.fromtimestamp(ms / 1000, tz=_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ================================================================================================ runner fixtures
def world(usdt="20000", av="20000", funding=True):
    clock = S.SimClock()
    m = S.SimMarket({"SOL": S.CoinSim(mid=D("100"), level_qty=D("200"))}, seed=7)
    bn = S.SimBinance(m, clock, seed=1, balances={"USDT": D(usdt)})
    hl = S.SimHyperliquid(m, clock, seed=2, account_value=D(av))
    if funding:
        hl.funding = {"SOL": D("0.0000125")}            # production never opens a short it cannot price the carry of
        hl.margin_lev = D("5")                           # production fails closed on unread HL margin
    return clock, m, bn, hl


def runner(mode, d, clock, bn, hl, target="1500", cfg=None, env=None, halts=None, **kw):
    cfg = cfg or E.Config(clip_usdc=D("300"), pair_cap_usdc=D("1500"), total_cap_usdc=D("3000"))
    return LR.CarryLiveRunner(mode, Path(d), bn=bn, hl=hl, targets_fn=X.fixed_targets({"SOL": D(target)}), wall_ms=clock.wall_ms,
                              mono_ms=clock.mono_ms, sleep=clock.sleep, cfg=cfg, rc=X.RunConfig(coins=("SOL",), lock_stale_ms=30_000),
                              env=PROD_ENV if env is None else env, global_halt_paths=halts if halts is not None else (Path(d) / "GH",),
                              log=lambda s: None, **kw)


def passes(r, clock, n, step=20_000):
    reps = []
    for _ in range(n):
        reps.append(r.run_pass())
        clock.advance(step)
    return reps


@pytest.fixture
def owner_key(monkeypatch):
    """A promoted build with a TEST owner key pinned: only inside this test, never in the shipped module."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    pub = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
    monkeypatch.setattr(gate, "LIVE_ORDER_CAPABLE", True)
    monkeypatch.setattr(gate, "OWNER_ARMING_KEYS", (pub,))
    gate.reset_runtime()
    yield key
    gate.reset_runtime()


def write_armed(d: Path, key, wall_ms: int, stage="ceiling", cap="30000", pair="20000", age_ms=3_600_000, sig=None):
    rec = {"by": "owner", "at": iso(wall_ms - age_ms), "host": HOST, "stage": stage, "cap_usdc": cap, "pair_cap_usdc": pair}
    signed = gate.sign_armed(rec, key)
    if sig is not None:
        signed["sig"] = sig
    d.mkdir(parents=True, exist_ok=True)
    (d / "ARMED").write_text(json.dumps(signed), encoding="utf-8")


def sent_opens(reps):
    return [o for r in reps for o in r["orders"] if o["kind"] == E.OPEN]


# ================================================================================================ module posture
def test_module_posture_is_disarmed_and_mainnet_strict():
    assert LR.LIVE_ORDER_CAPABLE is False and LR.STRICT_MAINNET_ONLY is True
    assert B.LIVE_ORDER_CAPABLE is False and B.STRICT_MAINNET_ONLY is True
    assert gate.LIVE_ORDER_CAPABLE is False and gate.OWNER_ARMING_KEYS == ()
    assert LR.CANARY_CAP_USDC == D("5000") and LR.CLI_MODES["paper"] == LR.PAPER_SHADOW


def test_live_modes_refuse_to_start_in_this_build(tmp_path):
    clock, _, bn, hl = world()
    for mode in (LR.LIVE_MAINNET_CANARY, LR.LIVE_MAINNET_FULL):
        with pytest.raises(gate.GateRefused, match="testnet-only"):
            runner(mode, tmp_path / mode, clock, bn, hl)
    assert not bn.sends and not hl.sends and not gate.production_open()


# ================================================================================================ PAPER_SHADOW: zero send
def test_paper_shadow_sends_nothing_and_journals_what_it_would_send(tmp_path):
    clock, m, bn, hl = world(funding=False)
    r = runner(LR.PAPER_SHADOW, tmp_path / "st", clock, bn, hl, target="1500")
    try:
        reps = passes(r, clock, 6)
    finally:
        r.stop()
    assert not bn.sends and not hl.sends and not bn.orders and not hl.orders      # R1: no venue saw an order
    assert hl.pos == {} and bn.free == {"USDT": D("20000")}
    assert all(rep["orders"] == [] for rep in reps)
    would = [rep["would_send"] for rep in reps if rep["would_send"]]
    assert would and all(w["kind"] == E.OPEN and w["coin"] == "SOL" for w in would)
    shadow = X.Journal(tmp_path / "st" / LR.SHADOW_JOURNAL).read()
    assert len(shadow) == len(would) and all(rec["k"] == "shadow" for rec in shadow)
    st = json.loads((tmp_path / "st" / LR.STATUS_NAME).read_text(encoding="utf-8"))
    assert st["mode"] == LR.PAPER_SHADOW and st["posture"]["sends"] is False and st["env"] == gate.TESTNET
    assert st["live_order_capable"] is False and st["strict_mainnet_only"] is True


def test_shadow_leg_never_reaches_the_venue_even_when_called_directly(tmp_path):
    clock, m, bn, hl = world()
    r = runner(LR.PAPER_SHADOW, tmp_path / "st", clock, bn, hl)
    it = E.Intent("0xabc", E.HL, "SOL", "SOL", E.SELL, D("1"), D("100"), None, D("10"), False, E.LEAD, E.OPEN, 1, 0)
    out = r.hl.send(it)
    assert out.state == E.UNSENT and "paper shadow" in out.reason and r.hl.refused == 1
    assert r.hl.lookup(it).state == E.UNKNOWN and not hl.sends            # paper never settles an order: it stays pending
    with pytest.raises(gate.GateRefused):
        r.bn.enable_ws_orders("wss://ws-api.binance.com/ws-api/v3")
    assert r.bn.warm() is False
    r.bn.need_resync = True                                  # attributes the executor sets land on the venue leg itself
    assert bn.need_resync is True


# ================================================================================================ LIVE_MAINNET_CANARY: caps
def test_canary_clamps_to_the_pilot_cap_and_sends_inside_it(tmp_path, owner_key):
    clock, m, bn, hl = world()
    d = tmp_path / "prod"
    write_armed(d, owner_key, clock.wall_ms())
    cfg = E.Config(clip_usdc=D("8000"), pair_cap_usdc=D("20000"), total_cap_usdc=D("20000"))
    r = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, target="20000", cfg=cfg)
    assert r.posture.reduce_only is False and r.posture.cap_usdc == D("5000") and r.posture.clip_cap_usdc == D("5000")
    assert (r.cfg.env, r.cfg.total_cap_usdc, r.cfg.pair_cap_usdc) == (gate.PRODUCTION, D("5000"), D("5000"))
    assert r.cfg.clip_usdc <= D("5000")
    try:
        reps = passes(r, clock, 12)
    finally:
        r.stop()
    assert sent_opens(reps), "an armed canary opens"
    assert all(rep["invariants"] == [] for rep in reps)
    spot_val = r.ex.pairs["SOL"].spot * m.coins["SOL"].mid / D("1.0012")
    assert D(0) < spot_val <= D("5000") + r.cfg.dust_usdc
    for rep in reps:
        for o in rep["orders"]:
            if o["kind"] == E.OPEN and o["role"] == E.LEAD:
                assert D(o["qty"]) * D("101") <= D("5000")          # no opening lead above the clip ceiling (mid ~100)
    st = json.loads((d / LR.STATUS_NAME).read_text(encoding="utf-8"))
    assert st["posture"]["mode"] == LR.LIVE_MAINNET_CANARY and st["caps"]["total_cap_usdc"] == "5000"


def test_cap_guard_refuses_an_opening_lead_above_the_clip_cap_but_never_a_reduction(tmp_path, owner_key):
    clock, m, bn, hl = world()
    d = tmp_path / "prod"
    write_armed(d, owner_key, clock.wall_ms())
    r = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl)
    r.boot = LR.BootReconcile(True, True)
    big = E.Intent("0x1", E.HL, "SOL", "SOL", E.SELL, D("60"), D("100"), None, D("10"), False, E.LEAD, E.OPEN, 1, 0)
    assert "clip cap" in r.clip_guard(big)
    out = r.hl.send(big)
    assert out.state == E.UNSENT and out.via == "cap_guard" and not hl.sends
    for role, kind in ((E.HEDGE, E.OPEN), (E.LEAD, E.CLOSE), (E.UNWIND, E.REPAIR)):
        assert r.clip_guard(E.Intent("0x2", E.HL, "SOL", "SOL", E.BUY, D("60"), D("100"), None, D("10"), True, role, kind, 1, 0)) == ""
    small = E.Intent("0x3", E.HL, "SOL", "SOL", E.SELL, D("2"), D("100"), None, D("10"), False, E.LEAD, E.OPEN, 1, 0)
    assert r.clip_guard(small) == ""
    r.boot = LR.BootReconcile(False, False, ("venue read failed",))
    assert "boot reconciliation" in r.clip_guard(small)


def test_full_mode_runs_to_the_armed_cap_only_with_every_condition(tmp_path, owner_key):
    clock, _, bn, hl = world()
    d = tmp_path / "prod"
    write_armed(d, owner_key, clock.wall_ms(), cap="30000", pair="20000")
    cfg = E.Config(clip_usdc=D("500"), pair_cap_usdc=D("20000"), total_cap_usdc=D("60000"))
    r = runner(LR.LIVE_MAINNET_FULL, d, clock, bn, hl, cfg=cfg)
    assert r.posture.reduce_only is False and r.posture.cap_usdc == D("30000") and r.cfg.total_cap_usdc == D("30000")
    assert gate.production_open()
    gate.reset_runtime()
    no_opt = {k: v for k, v in PROD_ENV.items() if k != gate.OPT_IN_ENV}
    r2 = runner(LR.LIVE_MAINNET_FULL, tmp_path / "prod", clock, bn, hl, cfg=cfg, env=no_opt)
    assert r2.posture.reduce_only is True and any(gate.OPT_IN_ENV in w for w in r2.posture.reasons)


# ================================================================================================ unsigned / expired ARMED -> reduce-only
@pytest.mark.parametrize("case", ["unsigned", "expired", "missing", "wrong_host"])
def test_bad_armed_record_falls_back_to_reduce_only_and_opens_nothing(tmp_path, owner_key, case):
    clock, _, bn, hl = world()
    d = tmp_path / case
    if case == "unsigned":
        write_armed(d, owner_key, clock.wall_ms(), sig="QUFBQQ==")
    elif case == "expired":
        write_armed(d, owner_key, clock.wall_ms(), age_ms=8 * 86_400_000)
    elif case == "wrong_host":
        rec = {"by": "owner", "at": iso(clock.wall_ms() - 3_600_000), "host": "elsewhere", "stage": "pilot", "cap_usdc": "5000",
               "pair_cap_usdc": "5000"}
        d.mkdir(parents=True)
        (d / "ARMED").write_text(json.dumps(gate.sign_armed(rec, owner_key)), encoding="utf-8")
    r = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl)
    assert r.posture.reduce_only is True and r.posture.sends is True
    assert any("reductions" in w for w in r.posture.reasons)
    try:
        reps = passes(r, clock, 4)
    finally:
        r.stop()
    assert not sent_opens(reps) and not bn.sends and not hl.sends
    assert all(rep["flags"]["reduce_only"] for rep in reps)
    assert any("reduce-only" in dd["reason"] for rep in reps for dd in rep["decisions"])


# ================================================================================================ boot reconciliation
def test_boot_reconcile_drift_writes_halt_and_blocks_openings(tmp_path):
    clock, m, bn, hl = world(funding=False)
    d = tmp_path / "st"
    a = runner(LR.PAPER_SHADOW, d, clock, bn, hl)
    a.run_pass()
    assert a.boot.ok and not (d / X.HALT).exists()
    a.stop()
    hl.pos["SOL"] = D("-2")                                # a position the journal never made appears on the account
    bn.free["SOL"] = D("2")
    b = runner(LR.PAPER_SHADOW, d, clock, bn, hl)
    try:
        b.start()
        assert b.boot.ok is False and b.boot.read_ok is True
        assert any("Hyperliquid holds -2" in f for f in b.boot.findings) and any("Binance holds 2" in f for f in b.boot.findings)
        assert (d / X.HALT).exists() and "boot reconciliation drift" in (d / X.HALT).read_text(encoding="utf-8")
        events = [rec for rec in X.Journal(d / X.JOURNAL).read() if rec.get("event") == "BOOT_RECONCILE_DRIFT"]
        assert len(events) == 1
        rep = b.run_pass()
        rep2 = b.run_pass()
        assert rep["flags"]["halt"] and rep["flags"]["reduce_only"] and rep["would_send"] is None
        assert len([rec for rec in X.Journal(d / X.JOURNAL).read() if rec.get("event") == "BOOT_RECONCILE_DRIFT"]) == 1
        assert rep2["status"]["boot_reconcile"]["ok"] is False
    finally:
        b.stop()


def test_pure_reconcile_drift_skips_pending_and_respects_lot_steps():
    specs = X.specs_for(["SOL", "ETH"])
    pend = E.Pair("ETH", spot=D("1"))
    pend.pending["0xp"] = None
    pairs = {"SOL": E.Pair("SOL", spot=D("5"), perp=D("-5")), "ETH": pend}
    base = {"bn": {"SOL": D("1")}, "hl": {}}
    found, pending = LR.reconcile_drift(pairs, base, {"SOL": D("6.05")}, {"SOL": D("-5")}, specs, {(E.BN, "SOL"): D("0.1")})
    assert found == [] and pending == ["ETH"]
    found, _ = LR.reconcile_drift(pairs, base, {"SOL": D("6.2")}, {"SOL": D("-4.9")}, specs, {(E.BN, "SOL"): D("0.1")})
    assert len(found) == 2


def test_unreadable_venue_at_boot_keeps_the_run_reduce_only_until_it_reads(tmp_path):
    clock, m, bn, hl = world(funding=False)
    d = tmp_path / "st"
    a = runner(LR.PAPER_SHADOW, d, clock, bn, hl)
    a.start()
    a.stop()
    bn.faults.down = True
    b = runner(LR.PAPER_SHADOW, d, clock, bn, hl)
    try:
        b.start()
        assert b.boot.read_ok is False and b.ex.flags().reduce_only is True
        bn.faults.down = False
        rep = b.run_pass()                                   # the next pass reconciles cleanly
        assert b.boot.ok is True and rep["flags"]["reduce_only"] is False and rep["would_send"] is not None
    finally:
        b.stop()


# ================================================================================================ RED/BLACK deleverage while disarmed; GLOBAL_HALT
def _build_then_disarm(tmp_path, owner_key):
    clock, m, bn, hl = world()
    d = tmp_path / "prod"
    write_armed(d, owner_key, clock.wall_ms())
    a = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, target="1500")
    try:
        passes(a, clock, 12)
    finally:
        a.stop()
    assert a.ex.pairs["SOL"].spot >= D("5") and hl.pos["SOL"] <= D("-5")
    (d / "ARMED").unlink()                                   # the owner disarms: no ARMED record
    gate.reset_runtime()
    b = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, target="1500")
    assert b.posture.reduce_only is True
    return clock, m, bn, hl, d, b


def test_black_margin_defense_deleverages_even_when_disarmed_and_under_global_halt(tmp_path, owner_key):
    clock, m, bn, hl, d, b = _build_then_disarm(tmp_path, owner_key)
    (d / "GH").write_text("halt", encoding="utf-8")         # the fleet-wide kill switch is on as well
    hl.liq_px_override["SOL"] = D("107")                     # ~1.1 sigma from the mark: BLACK
    short_before = -hl.pos["SOL"]
    try:
        rep = b.run_pass()
        assert rep["flags"]["halt"] and rep["flags"]["reduce_only"]
        assert any(ev.get("event") == "MARGIN_DEFENSE_BLACK" for ev in rep["events"])
        hl_buys = [o for o in rep["orders"] if o["venue"] == E.HL and o["side"] == E.BUY]
        assert hl_buys and -hl.pos["SOL"] < short_before
        assert not any(o["kind"] == E.OPEN for o in rep["orders"]) and hl.flip_attempts == 0
        assert rep["status"]["effective"]["global_halt"] is True and rep["status"]["posture"]["reduce_only"] is True
        assert all(o["state"] != E.UNSENT for o in rep["orders"])          # the cap guard never holds a reduction
    finally:
        b.stop()


def test_red_margin_defense_trims_both_legs_even_when_disarmed(tmp_path, owner_key):
    clock, m, bn, hl, d, b = _build_then_disarm(tmp_path, owner_key)
    hl.liq_px_override["SOL"] = D("115")                     # ~2.5 sigma: RED, a proportional trim of both legs
    try:
        b.start()
        assert b.boot.ok is True
        spot_before, short_before = b.ex.pairs["SOL"].spot, -hl.pos["SOL"]
        reps = passes(b, clock, 6, step=500)
        assert any(ev.get("event") == "MARGIN_DEFENSE_RED" for rep in reps for ev in rep["events"])
        assert any(o["kind"] == E.CLOSE for rep in reps for o in rep["orders"])
        assert not sent_opens(reps)
        assert b.ex.pairs["SOL"].spot < spot_before and -hl.pos["SOL"] < short_before
        assert all(rep["invariants"] == [] for rep in reps)
    finally:
        b.stop()


def test_flatten_file_flattens_in_reduce_only_posture(tmp_path, owner_key):
    clock, m, bn, hl, d, b = _build_then_disarm(tmp_path, owner_key)
    (d / X.FLATTEN).write_text("", encoding="utf-8")
    try:
        passes(b, clock, 20, step=500)
    finally:
        b.stop()
    assert hl.pos.get("SOL", D(0)) == 0 and b.ex.pairs["SOL"].spot * D("100") <= b.cfg.dust_usdc


# ================================================================================================ telemetry
def test_status_telemetry_is_atomic_complete_and_secret_free(tmp_path):
    clock, m, bn, hl = world()
    d = tmp_path / "st"
    status = tmp_path / "paper" / LR.STATUS_NAME
    r = runner(LR.PAPER_SHADOW, d, clock, bn, hl, status_path=status)
    try:
        passes(r, clock, 2)
    finally:
        r.stop()
    text = status.read_text(encoding="utf-8")
    for v in SECRETS.values():
        assert v not in text
    st = json.loads(text)
    assert st["secrets_redacted"] == 0
    coin = st["coins"]["SOL"]
    assert coin["basis_bp"] is not None and coin["margin_health"]["color"] == E.DEFENSE_GREEN
    assert coin["funding"]["rate_h"] == "0.0000125" and coin["funding"]["short_yield_ann_pct"] == "10.95"
    assert set(coin["legs"]) >= {"spot", "perp", "imbalance", "spot_usdc", "perp_usdc", "balance_gap_bp", "hedged"}
    assert st["heartbeat"]["wall_ms"] == clock.wall_ms() - 20_000 and st["heartbeat"]["utc"].endswith("Z")
    assert [p.name for p in status.parent.iterdir()] == [LR.STATUS_NAME]          # no temp file or .bak left behind


def test_write_status_scrubs_any_key_value_that_reaches_it(tmp_path):
    p = tmp_path / "s.json"
    out = LR.write_status(p, {"oops": f"key={SECRETS['APEX_BN_API_SECRET']}", "addr": SECRETS["APEX_PAIR_HL_ADDRESS"]}, PROD_ENV)
    text = p.read_text(encoding="utf-8")
    assert out["secrets_redacted"] == 2 and LR.REDACTED in text
    assert all(v not in text for v in SECRETS.values())


# ================================================================================================ CLI: zero network unless opted in
def test_cli_paper_once_opens_no_socket_and_writes_status(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    for k, v in PROD_ENV.items():
        monkeypatch.setenv(k, v)

    def no_net(*a, **kw):
        raise AssertionError("network touched without --network")
    monkeypatch.setattr(socket.socket, "connect", no_net)
    monkeypatch.setattr(socket, "create_connection", no_net)
    assert LR.main(["--mode", "paper", "--once", "--state-dir", str(tmp_path / "st"), "--json"]) == 0
    out = capsys.readouterr().out
    st = json.loads((tmp_path / "st" / LR.STATUS_NAME).read_text(encoding="utf-8"))
    assert st["offline"] is True and st["mode"] == LR.PAPER_SHADOW and st["refused"] is None
    assert json.loads(out)["schema"] == "apex.carry_live_status.v1"
    assert all(v not in out for v in SECRETS.values())
    assert LR.main(["--mode", "canary", "--once", "--state-dir", str(tmp_path / "prod")]) == 2
    st = json.loads((tmp_path / "prod" / LR.STATUS_NAME).read_text(encoding="utf-8"))
    assert "testnet-only" in st["refused"] and st["posture"]["sends"] is False
    assert LR.main(["--mode", "live", "--once", "--network", "--state-dir", str(tmp_path / "prod")]) == 2


def test_cli_default_status_path_is_state_paper(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(socket.socket, "connect", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network")))
    (tmp_path / "state" / "paper").mkdir(parents=True)
    (tmp_path / "state" / "paper" / "GLOBAL_HALT").write_text("", encoding="utf-8")
    assert LR.main(["--mode", "paper", "--once"]) == 0
    st = json.loads((tmp_path / "state" / "paper" / LR.STATUS_NAME).read_text(encoding="utf-8"))
    assert st["effective"]["global_halt"] is True


# ================================================================================================ bridge fixtures
NOW = 1_795_654_800_000


def quote(mid: str, age_ms: int = 100) -> B.Quote:
    m = D(mid)
    return B.Quote(m * D("0.9999"), m * D("1.0001"), NOW - age_ms)


QUOTES = {"BTC": quote("100000"), "ETH": quote("3000"), "HYPE": quote("30"), "xyz:TSLA": quote("400")}
CAPITAL = {B.CARRY_STRATEGY_ID: D("100000"), B.FADE_STRATEGY_ID: D("50000")}


def carry_doc(age_ms=3_600_000, legs=None, perp_hype=-0.0, seal=False):
    doc = {"schema": B.CARRY_SCHEMA, "paper_shadow_only": True, "live_order_capable": False, "as_of": iso(NOW - age_ms)[:10],
           "as_of_utc": iso(NOW - age_ms), "binance_sleeve_perps": legs or {"BTC": 0.05, "ETH": -0.04},
           "hype_sleeve": {"spot_HYPE": -perp_hype, "perp_HYPE": perp_hype}}
    if seal:
        doc["content_sha256"] = hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return doc


def fade_doc(age_ms=600_000, positions=None, expires_in_ms=None):
    doc = {"schema": B.FADE_SCHEMA, "as_of_utc": iso(NOW - age_ms), "positions": positions or {"xyz:TSLA": "-0.05"}}
    if expires_in_ms is not None:
        doc["expires_utc"] = iso(NOW + expires_in_ms)
    return doc


def inputs(positions=None, equity="100000", quotes=None, steps=None, spot=None):
    return B.BridgeInputs(positions=positions or {B.CARRY_STRATEGY_ID: {"ETH": D("1")}}, quotes=quotes or QUOTES,
                          equity_usd=None if equity is None else D(equity), capital_usd=CAPITAL, steps=steps or {},
                          spot_held_frac=spot)


class RecTransport:
    def __init__(self, fail_reduce=False):
        self.orders, self.fail_reduce = [], fail_reduce

    def lookup_order_by_cloid(self, venue, symbol, cloid):
        return None

    def submit(self, order):
        self.orders.append(dict(order))
        if order.get("kind") == "stop_loss":
            return {"status": "resting", "filled_qty": "0"}
        if self.fail_reduce and order.get("reduce_only"):
            raise RuntimeError("venue down")
        return {"status": "filled", "filled_qty": str(order["qty"])}

    def cancel_by_cloid(self, venue, symbol, cloid):
        return {"status": "canceled", "filled_qty": "0"}

    def sent(self):
        return [o for o in self.orders if o.get("kind") == "order"]


def policy(sid):
    return R.StrategyPolicy(strategy_id=sid, family="carry" if "carry" in sid else "fade", venues=frozenset({R.VENUE_HL}),
                            max_notional_usd=D("1000000"), max_leverage=D("5"), proof_gate_passed=True, dsr=D("0.95"), pbo=D("0.2"),
                            forward_record_verified=True)


def router(tmp_path, transport, name="rail.jsonl"):
    r = R.HLUniversalRouter({s: policy(s) for s in (B.CARRY_STRATEGY_ID, B.FADE_STRATEGY_ID, NS.NETTED_POD)}, tmp_path / name,
                            universe={R.VENUE_HL: {"BTC", "ETH", "HYPE", "xyz:TSLA"}}, transport=transport, armed=True, clock=lambda: NOW)
    r.set_margin(R.VENUE_HL, R.MarginSnapshot(D("100000"), D("0"), NOW))
    return r


# ================================================================================================ bridge: sources and freshness
def test_fresh_sources_plan_exact_decimal_targets(tmp_path):
    plan = B.HlCarryAndFadeBridge(carry_source=carry_doc(), fade_source=fade_doc(), netting=False).plan(inputs(), B.BridgeFlags(), NOW)
    legs = {(l.strategy_id, l.symbol, l.role): l for l in plan.legs}
    assert legs[(B.CARRY_STRATEGY_ID, "BTC", "open")].qty == D("0.05")               # 0.05 x 100,000 / 100,000
    assert legs[(B.CARRY_STRATEGY_ID, "ETH", "reduce")].qty == D("1")                # +1 held, target short: sell 1 first
    assert legs[(B.CARRY_STRATEGY_ID, "ETH", "open")].qty == D("1.33333")            # then 4,000 / 3,000 floored to the step
    assert legs[(B.FADE_STRATEGY_ID, "xyz:TSLA", "open")].qty == D("6.25")
    assert all(isinstance(l.qty, D) and isinstance(l.ref_px, D) for l in plan.legs)
    assert plan.snapshots[B.CARRY_STRATEGY_ID].state == B.FRESH


def test_stale_target_file_refuses_openings_but_still_reduces(tmp_path):
    p = tmp_path / "carry.json"
    p.write_text(json.dumps(carry_doc(age_ms=30 * 3_600_000)), encoding="utf-8")
    br = B.HlCarryAndFadeBridge(carry_source=p, fade_source=tmp_path / "missing.json", netting=False)
    plan = br.plan(inputs(), B.BridgeFlags(), NOW)
    assert plan.snapshots[B.CARRY_STRATEGY_ID].state == B.STALE
    assert plan.snapshots[B.FADE_STRATEGY_ID].state == B.MISSING
    assert [(l.symbol, l.role, l.side) for l in plan.legs] == [("ETH", "reduce", R.SELL)]
    assert any("source STALE" in w for w in plan.refused)


@pytest.mark.parametrize("raw,needle", [
    ('{"schema": "apex.hl_core_sameday_targets.v1", "as_of_utc": "%s", "binance_sleeve_perps": {"BTC": NaN}, '
     '"hype_sleeve": {"perp_HYPE": 0}}', "not a number"),
    ('{"schema": "apex.hl_core_sameday_targets.v1", "as_of_utc": "%s", "binance_sleeve_perps": {"BTC": Infinity}, '
     '"hype_sleeve": {"perp_HYPE": 0}}', "not a number"),
    ('{"schema": "apex.hl_core_sameday_targets.v1", "as_of_utc": "%s", "binance_sleeve_perps": {"BTC": tr', "JSON"),
    ('{"schema": "apex.hl_core_sameday_targets.v1", "as_of_utc": "%s", "binance_sleeve_perps": {"BTC": true}, '
     '"hype_sleeve": {"perp_HYPE": 0}}', "bool"),
    ('{"schema": "other", "as_of_utc": "%s"}', "schema"),
])
def test_corrupt_target_file_holds_and_only_an_explicit_flatten_trades(tmp_path, raw, needle):
    p = tmp_path / "carry.json"
    p.write_text(raw % iso(NOW - 60_000) if "%s" in raw else raw, encoding="utf-8")
    br = B.HlCarryAndFadeBridge(carry_source=p, fade_source=None, netting=False)
    plan = br.plan(inputs(), B.BridgeFlags(), NOW)
    snap = plan.snapshots[B.CARRY_STRATEGY_ID]
    assert snap.state == B.CORRUPT and needle in snap.reason and plan.legs == ()
    flat = br.plan(inputs(), B.BridgeFlags(flatten=True, flatten_epoch_ms=NOW), NOW)
    assert [(l.symbol, l.side, l.action, l.reduce_only) for l in flat.legs] == [("ETH", R.SELL, R.FLATTEN, True)]


def test_future_dated_and_unsealed_or_mismatched_seals_fail_closed():
    assert B.load_carry_snapshot(carry_doc(age_ms=-3_600_000), NOW).state == B.CORRUPT
    good = carry_doc(seal=True)
    assert B.load_carry_snapshot(good, NOW).sealed is True
    bad = dict(good, binance_sleeve_perps={"BTC": 0.9})
    assert B.load_carry_snapshot(bad, NOW).state == B.CORRUPT
    assert B.load_carry_snapshot(dict(good, content_sha256="zz"), NOW).state == B.CORRUPT
    assert B.load_carry_snapshot(carry_doc(legs={"BTC": 1.5}), NOW).state == B.CORRUPT        # above 1x capital


def test_fade_signal_rules_expiry_flattens_and_native_symbols_are_refused():
    assert B.load_fade_snapshot(fade_doc(positions={"BTC": "-0.05"}), NOW).state == B.CORRUPT
    assert B.load_fade_snapshot(fade_doc(positions={"abc:TSLA": "-0.05"}), NOW).state == B.CORRUPT
    assert B.load_fade_snapshot(fade_doc(age_ms=13 * 3_600_000), NOW).state == B.STALE
    exp = fade_doc(expires_in_ms=-60_000)
    snap = B.load_fade_snapshot(exp, NOW)
    assert snap.state == B.EXPIRED and snap.weights == {"xyz:TSLA": D(0)}
    br = B.HlCarryAndFadeBridge(carry_source=None, fade_source=exp, netting=False)
    plan = br.plan(inputs(positions={B.FADE_STRATEGY_ID: {"xyz:TSLA": D("-6")}}), B.BridgeFlags(), NOW)
    assert [(l.symbol, l.side, l.qty, l.reduce_only) for l in plan.legs] == [("xyz:TSLA", R.BUY, D("6"), True)]


def test_hype_hedge_short_never_exceeds_the_spot_held():
    snap = B.load_carry_snapshot(carry_doc(perp_hype=-0.1), NOW)
    assert "HYPE" not in snap.weights and snap.hedge_frac == D("0.1")
    assert B.hedge_weights(snap, D("0.03"))[0]["HYPE"] == D("-0.03")
    assert B.hedge_weights(snap, D("0.5"))[0]["HYPE"] == D("-0.1")
    assert B.hedge_weights(snap, None)[0] is None and B.hedge_weights(snap, D("-0.01"))[0] is None
    assert B.hedge_weights(snap, D("NaN"))[0] is None and B.hedge_weights(snap, 0.03)[0] is None       # a float is unread too
    assert "HYPE" not in B.hedge_weights(B.load_carry_snapshot(carry_doc(), NOW), None)[0]          # no hedge wanted: no hold


def test_hype_hedge_is_sized_from_the_spot_held_every_cycle_and_holds_when_unread():
    """Review P1: the spot held is a per-cycle input. Unread, the HYPE short is neither bought back (unhedging the spot) nor grown;
    a later spot sale shrinks the short the next cycle."""
    br = B.HlCarryAndFadeBridge(carry_source=carry_doc(legs={"BTC": 0.05}, perp_hype=-0.1), fade_source=None, netting=False)
    pos = {B.CARRY_STRATEGY_ID: {"BTC": D("0.05"), "HYPE": D("-100")}}           # 0.03 x 100,000 / 30 = 100 HYPE short held
    unread = br.plan(inputs(positions=pos), B.BridgeFlags(), NOW)
    assert [l for l in unread.legs if l.symbol == "HYPE"] == []
    assert any("spot held unread" in w for w in unread.refused)
    same = br.plan(inputs(positions=pos, spot=D("0.03")), B.BridgeFlags(), NOW)
    assert [l for l in same.legs if l.symbol == "HYPE"] == []
    sold = br.plan(inputs(positions=pos, spot=D("0.01")), B.BridgeFlags(), NOW)       # two thirds of the spot sold since
    assert [(l.symbol, l.side, l.qty, l.reduce_only) for l in sold.legs] == [("HYPE", R.BUY, D("66.66667"), True)]
    more = br.plan(inputs(positions=pos, spot=D("0.2")), B.BridgeFlags(), NOW)        # capped at perp_HYPE's 0.1
    assert [(l.symbol, l.side, l.qty) for l in more.legs] == [("HYPE", R.SELL, D("233.33333"))]
    flat = br.plan(inputs(positions=pos), B.BridgeFlags(flatten=True, flatten_epoch_ms=NOW), NOW)    # an owner FLATTEN still goes
    assert ("HYPE", R.BUY, D("100")) in [(l.symbol, l.side, l.qty) for l in flat.legs]
    with pytest.raises(TypeError):
        B.HlCarryAndFadeBridge(spot_held_frac=D("0.03"))                         # no constructor constant to go stale


# ================================================================================================ bridge: caps and fail-closed openings
def test_per_coin_and_gross_leverage_caps_only_ever_shrink_openings():
    cfg = B.BridgeConfig(per_coin_lev_cap=D("0.25"), gross_lev_cap=D("0.3"))
    br = B.HlCarryAndFadeBridge(carry_source=carry_doc(legs={"BTC": 0.5, "ETH": 0.2}), fade_source=None, config=cfg, netting=False)
    plan = br.plan(inputs(positions={}), B.BridgeFlags(), NOW)
    q = {l.symbol: l.qty for l in plan.legs}
    assert any("per-coin cap" in w for w in plan.refused) and any("gross target" in w for w in plan.refused)
    gross = q["BTC"] * QUOTES["BTC"].mid + q["ETH"] * QUOTES["ETH"].mid
    assert gross <= D("0.3") * D("100000") and q["BTC"] * QUOTES["BTC"].mid <= D("25000")
    with pytest.raises(B.BridgeError):
        B.BridgeConfig(gross_lev_cap=D("50"))


def test_unread_equity_halt_and_stale_quotes_refuse_openings_never_reductions():
    br = B.HlCarryAndFadeBridge(carry_source=carry_doc(), fade_source=fade_doc(), netting=False)
    for inp, flags in ((inputs(equity=None), B.BridgeFlags()), (inputs(), B.BridgeFlags(halt=True)),
                       (inputs(quotes={k: quote(str(v.mid), age_ms=60_000) for k, v in QUOTES.items()}), B.BridgeFlags())):
        plan = br.plan(inp, flags, NOW)
        assert [(l.symbol, l.role) for l in plan.legs] == [("ETH", "reduce")]
        assert any("refused" in w for w in plan.refused)


# ================================================================================================ bridge: ordering, netting, idempotency
def test_reduction_first_ordering_through_the_router(tmp_path):
    t = RecTransport()
    br = B.HlCarryAndFadeBridge(router=router(tmp_path, t), carry_source=carry_doc(), fade_source=fade_doc(),
                                ledger_path=tmp_path / "ledger.jsonl", netting=False)
    inp = inputs(positions={B.CARRY_STRATEGY_ID: {"ETH": D("1"), "BTC": D("0.2")}})
    rep = br.cycle(inp, B.BridgeFlags(), NOW)
    flags = [l["reduce_only"] for l in rep["plan"]["legs"]]
    assert flags == sorted(flags, reverse=True) and flags.count(True) == 2
    sent = t.sent()
    ro = [o["reduce_only"] for o in sent]
    assert ro[:2] == [True, True] and not any(ro[2:])
    assert all(r["status"] == R.FILLED for r in rep["results"])
    assert all(isinstance(o["qty"], D) and isinstance(o["price"], D) for o in sent)
    stops = [o for o in t.orders if o.get("kind") == "stop_loss"]
    assert len(stops) == len(sent) - 2                       # every opening carries its exchange stop


def test_a_failed_reduction_holds_every_opening_this_cycle(tmp_path):
    t = RecTransport(fail_reduce=True)
    br = B.HlCarryAndFadeBridge(router=router(tmp_path, t), carry_source=carry_doc(), fade_source=fade_doc(),
                                ledger_path=tmp_path / "ledger.jsonl", netting=False)
    rep = br.cycle(inputs(), B.BridgeFlags(), NOW)
    st = [(r["reduce_only"], r["status"]) for r in rep["results"]]
    assert st[0] == (True, R.UNKNOWN)
    assert all(s == B.HELD for ro, s in st[1:]) and len(t.sent()) == 1


def test_cross_strategy_netting_is_hard_disabled_even_when_requested(tmp_path):
    """Review P1: a crossed leftover sent as center_book is booked by no strategy, so the next snapshot re-sends it. Netting is off
    whatever the env flag or the constructor says; every leg goes under its own strategy and the next snapshot sends nothing more."""
    carry = carry_doc(legs={"xyz:TSLA": 0.02, "BTC": 0.01})           # carry long 5 TSLA, fade short 6.25
    inp = inputs(positions={})
    off = B.HlCarryAndFadeBridge(carry_source=carry, fade_source=fade_doc(), netting=False).plan(inp, B.BridgeFlags(), NOW)
    for br in (B.HlCarryAndFadeBridge(carry_source=carry, fade_source=fade_doc(), netting=True),
               B.HlCarryAndFadeBridge(carry_source=carry, fade_source=fade_doc(), env={NS.ENV_FLAG: "1"})):
        assert br.netting is False and br.netting_requested is True
        on = br.plan(inp, B.BridgeFlags(), NOW)
        assert [l.cloid for l in on.legs] == [l.cloid for l in off.legs]
        assert {l.strategy_id for l in on.legs if l.symbol == "xyz:TSLA"} == {B.CARRY_STRATEGY_ID, B.FADE_STRATEGY_ID}
        assert on.netting["netting_active"] is False and on.netting["requested"] is True
        assert on.netting["disabled_reason"] == B.NETTING_DISABLED and "NETTING_DISABLED" in B.NETTING_DISABLED
    assert B.HlCarryAndFadeBridge(env={}).netting_requested is False and B.HlCarryAndFadeBridge(env={NS.ENV_FLAG: "true"}).netting is False
    t = RecTransport()
    br = B.HlCarryAndFadeBridge(router=router(tmp_path, t), carry_source=carry, fade_source=fade_doc(), ledger_path=tmp_path / "l.jsonl",
                                netting=True)
    rep = br.cycle(inp, B.BridgeFlags(), NOW)
    assert sorted(o["strategy_id"] for o in t.sent() if o["symbol"] == "xyz:TSLA") == [B.CARRY_STRATEGY_ID, B.FADE_STRATEGY_ID]
    assert NS.NETTED_POD not in {o["strategy_id"] for o in t.sent()} and all(r["status"] == R.FILLED for r in rep["results"])
    n = len(t.sent())
    br.carry_source, br.fade_source = carry_doc(age_ms=3_000_000, legs={"xyz:TSLA": 0.02, "BTC": 0.01}), fade_doc(age_ms=500_000)
    booked = inputs(positions={B.CARRY_STRATEGY_ID: {"xyz:TSLA": D("5"), "BTC": D("0.01")}, B.FADE_STRATEGY_ID: {"xyz:TSLA": D("-6.25")}})
    assert br.cycle(booked, B.BridgeFlags(), NOW + 60_000)["results"] == [] and len(t.sent()) == n      # a new snapshot re-sends nothing


def test_cloids_are_deterministic_and_never_dispatched_twice(tmp_path):
    a = B.HlCarryAndFadeBridge(carry_source=carry_doc(), fade_source=fade_doc(), netting=False).plan(inputs(), B.BridgeFlags(), NOW)
    b = B.HlCarryAndFadeBridge(carry_source=carry_doc(), fade_source=fade_doc(), netting=False).plan(inputs(), B.BridgeFlags(), NOW + 5)
    assert [l.cloid for l in a.legs] == [l.cloid for l in b.legs]
    assert len({l.cloid for l in a.legs}) == len(a.legs)                             # ETH reduce and open (both sells) differ
    ts = a.snapshots[B.CARRY_STRATEGY_ID].ts_ms
    assert B.bridge_cloid("carry_sameday", ts, "ETH", R.SELL, "reduce") != B.bridge_cloid("carry_sameday", ts, "ETH", R.SELL, "open")
    assert B.bridge_cloid("carry_sameday", ts, "ETH", R.SELL, "open") != B.bridge_cloid("carry_sameday", ts + 1, "ETH", R.SELL, "open")
    assert B.bridge_cloid("x", 1, "BTC", R.BUY, "open") == B.bridge_cloid("x", 1, "BTC", R.BUY, "open")
    t = RecTransport()
    br = B.HlCarryAndFadeBridge(router=router(tmp_path, t), carry_source=carry_doc(), fade_source=fade_doc(),
                                ledger_path=tmp_path / "ledger.jsonl", netting=False)
    first = br.cycle(inputs(), B.BridgeFlags(), NOW)
    n = len(t.sent())
    second = br.cycle(inputs(), B.BridgeFlags(), NOW + 1000)
    assert n == len(first["results"]) and len(t.sent()) == n
    assert all(r["status"] == B.DUPLICATE_BRIDGE for r in second["results"])
    br2 = B.HlCarryAndFadeBridge(router=router(tmp_path, t, "rail2.jsonl"), carry_source=carry_doc(), fade_source=fade_doc(),
                                 ledger_path=tmp_path / "ledger.jsonl", netting=False)      # a restart reads the same ledger
    assert all(r["status"] == B.DUPLICATE_BRIDGE for r in br2.cycle(inputs(), B.BridgeFlags(), NOW)["results"])


def test_dry_run_without_a_router_sends_nothing_and_keeps_no_ledger(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rep = B.HlCarryAndFadeBridge(carry_source=carry_doc(), fade_source=fade_doc()).cycle(inputs(), B.BridgeFlags(), NOW)
    assert rep["execution_mode"] == B.EXECUTION_MODE and rep["results"]
    assert all(r["status"] == B.PLANNED_DRY_RUN for r in rep["results"])
    assert not (tmp_path / "state").exists()
    with pytest.raises(B.BridgeError):
        B.HlCarryAndFadeBridge(router=object())


def test_disarmed_router_blocks_openings_but_flattens_go(tmp_path):
    t = RecTransport()
    rail = router(tmp_path, t)
    rail.disarm()
    br = B.HlCarryAndFadeBridge(router=rail, carry_source=carry_doc(), fade_source=fade_doc(), ledger_path=tmp_path / "l.jsonl",
                                netting=False)
    rep = br.cycle(inputs(), B.BridgeFlags(), NOW)
    by = {(r["symbol"], r["reduce_only"]): r for r in rep["results"]}
    assert by[("ETH", True)]["status"] == R.FILLED
    assert all(r["status"] == R.BLOCKED and "DISARMED" in r["reasons"] for r in rep["results"] if not r["reduce_only"])
    assert [o["reduce_only"] for o in t.sent()] == [True]


# ================================================================================================ review fixes (PR #511)
class PartialTransport(RecTransport):
    """Every order fills a quarter of its size; stops rest."""

    def submit(self, order):
        self.orders.append(dict(order))
        if order.get("kind") == "stop_loss":
            return {"status": "resting", "filled_qty": "0"}
        return {"status": "partially_filled", "filled_qty": str(D(order["qty"]) / 4)}


def test_the_remainder_of_a_partial_flatten_goes_next_cycle(tmp_path):
    """Review P0: the bridge id had no size and the ledger suppressed any seen id, so a partial FLATTEN's remainder never went."""
    t = PartialTransport()
    br = B.HlCarryAndFadeBridge(router=router(tmp_path, t), carry_source=None, fade_source=None, ledger_path=tmp_path / "l.jsonl",
                                netting=False)
    fl = B.BridgeFlags(flatten=True, flatten_epoch_ms=NOW)
    r1 = br.cycle(inputs(positions={B.CARRY_STRATEGY_ID: {"ETH": D("4")}}), fl, NOW)["results"]
    assert [(r["qty"], r["status"], r["filled_qty"]) for r in r1] == [("4", R.PARTIAL, "1")]
    r2 = br.cycle(inputs(positions={B.CARRY_STRATEGY_ID: {"ETH": D("3")}}), fl, NOW + 2000)["results"]
    assert [(r["qty"], r["status"], r["action"]) for r in r2] == [("3", R.PARTIAL, R.FLATTEN)]
    assert r2[0]["cloid"] != r1[0]["cloid"] and r2[0]["router_cloid"] != r1[0]["router_cloid"]
    lagged = br.cycle(inputs(positions={B.CARRY_STRATEGY_ID: {"ETH": D("3")}}), fl, NOW + 4000)["results"]      # position not re-read yet
    assert [(r["status"], r["attempt"]) for r in lagged] == [(R.PARTIAL, 1)] and lagged[0]["cloid"] != r2[0]["cloid"]
    sent = t.sent()
    assert len(sent) == 3 and all(o["reduce_only"] for o in sent) and [o["qty"] for o in sent] == [D("4"), D("3"), D("3")]


def test_a_partial_reduction_holds_the_cycles_openings(tmp_path):
    """Review P0: PARTIAL is not a completed reduction, so the openings after it wait (B1)."""
    t = PartialTransport()
    br = B.HlCarryAndFadeBridge(router=router(tmp_path, t), carry_source=carry_doc(), fade_source=fade_doc(),
                                ledger_path=tmp_path / "l.jsonl", netting=False)
    st = [(r["reduce_only"], r["status"]) for r in br.cycle(inputs(), B.BridgeFlags(), NOW)["results"]]
    assert st[0] == (True, R.PARTIAL) and len(st) > 1 and all(s == B.HELD for ro, s in st[1:])
    assert len(t.sent()) == 1


def test_a_reduction_that_came_back_unknown_retries_under_a_new_id_and_a_filled_one_never_resends(tmp_path):
    """Review P0: after UNKNOWN (venue down) the retry was DUPLICATE_SUPPRESSED_BRIDGE for the snapshot's whole life."""
    t = RecTransport(fail_reduce=True)
    br = B.HlCarryAndFadeBridge(router=router(tmp_path, t), carry_source=carry_doc(age_ms=30 * 3_600_000), fade_source=None,
                                ledger_path=tmp_path / "l.jsonl", netting=False)
    c1 = br.cycle(inputs(), B.BridgeFlags(), NOW)["results"]
    assert [r["status"] for r in c1] == [R.UNKNOWN] and [r.get("attempt") for r in c1] in ([0], [None])
    t.fail_reduce = False
    c2 = br.cycle(inputs(), B.BridgeFlags(), NOW + 60_000)["results"]
    assert [r["status"] for r in c2] == [R.FILLED] and [r["attempt"] for r in c2] == [1]
    assert c2[0]["base_cloid"] == c1[0]["base_cloid"] and c2[0]["cloid"] == B.attempt_cloid(c1[0]["base_cloid"], 1) != c1[0]["cloid"]
    n = len(t.sent())
    c3 = br.cycle(inputs(), B.BridgeFlags(), NOW + 120_000)["results"]                 # positions not re-read: the same reduction
    assert [r["status"] for r in c3] == [B.DUPLICATE_BRIDGE] and len(t.sent()) == n
    br2 = B.HlCarryAndFadeBridge(router=router(tmp_path, t, "rail2.jsonl"), carry_source=carry_doc(age_ms=30 * 3_600_000),
                                 fade_source=None, ledger_path=tmp_path / "l.jsonl", netting=False)          # a restart: same ledger
    assert [r["status"] for r in br2.cycle(inputs(), B.BridgeFlags(), NOW + 180_000)["results"]] == [B.DUPLICATE_BRIDGE]
    assert len(t.sent()) == n
    hist = B.DispatchLedger(tmp_path / "l.jsonl").history()
    assert hist.attempts[c1[0]["base_cloid"].lower()] == 2 and c1[0]["base_cloid"].lower() in hist.filled


def test_a_flatten_must_name_its_request_and_a_new_request_goes_again(tmp_path):
    """Review P0: flatten_epoch_ms defaulted to 0, so every FLATTEN of a symbol/side shared one id and a later one was suppressed."""
    with pytest.raises(B.BridgeError, match="flatten_epoch_ms"):
        B.BridgeFlags(flatten=True)
    with pytest.raises(B.BridgeError):
        B.BridgeFlags(flatten=True, flatten_epoch_ms=-5)
    assert B.BridgeFlags.from_files(flatten_files=[tmp_path / "nope"]) == B.BridgeFlags()
    f = tmp_path / "FLATTEN"
    f.write_text("", encoding="utf-8")
    os.utime(f, ns=(NOW * 1_000_000, NOW * 1_000_000))
    fl1 = B.BridgeFlags.from_files(flatten_files=[f])
    assert fl1.flatten is True and fl1.flatten_epoch_ms == NOW
    assert B.BridgeFlags.from_files(flatten_files=[f], flatten_epoch_ms=7).flatten_epoch_ms == 7
    t = RecTransport()
    br = B.HlCarryAndFadeBridge(router=router(tmp_path, t), carry_source=None, fade_source=None, ledger_path=tmp_path / "l.jsonl",
                                netting=False)
    pos = inputs(positions={B.CARRY_STRATEGY_ID: {"ETH": D("4")}})
    assert [r["status"] for r in br.cycle(pos, fl1, NOW)["results"]] == [R.FILLED]
    week = NOW + 7 * 86_400_000
    os.utime(f, ns=(week * 1_000_000, week * 1_000_000))                    # the owner re-writes FLATTEN a week later
    fl2 = B.BridgeFlags.from_files(flatten_files=[f])
    assert fl2.flatten_epoch_ms == week
    assert [r["status"] for r in br.cycle(pos, fl2, NOW + 1000)["results"]] == [R.FILLED] and len(t.sent()) == 2


def _crash_live_send_then_reset(tmp_path, owner_key):
    """A canary run that crashes right after its first venue send: the order sits at the venue, its outcome never journaled."""
    clock, m, bn, hl = world()
    d = tmp_path / "prod"
    write_armed(d, owner_key, clock.wall_ms())
    r = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl)

    class Crash(BaseException):
        pass

    def boom(it, out):
        raise Crash()
    r.ex.hooks["after_send"] = boom
    with pytest.raises(Crash):
        r.run_pass()
    if hasattr(r.ex.lock, "release"):
        r.ex.lock.release()
    pairs, _, _ = X.replay(X.Journal(d / X.JOURNAL).read(), E.Config())
    assert pairs["SOL"].pending and hl.pos.get("SOL", D(0)) != 0
    gate.reset_runtime()
    clock.advance(60_000)
    return clock, bn, hl, d


def test_paper_refuses_a_state_folder_that_holds_a_live_book(tmp_path, owner_key):
    """Review P1: paper against the production folder answered the pending lookup UNSENT and booked a real short as flat."""
    clock, bn, hl, d = _crash_live_send_then_reset(tmp_path, owner_key)
    before = (d / X.JOURNAL).read_bytes()
    with pytest.raises(gate.GateRefused, match="live book"):
        runner(LR.PAPER_SHADOW, d, clock, bn, hl)
    assert (d / X.JOURNAL).read_bytes() == before                                  # not a line written
    assert LR.live_journal_findings([{"k": "start", "env": gate.PRODUCTION}]) and not LR.live_journal_findings(
        [{"k": "start", "env": gate.TESTNET}, {"k": "baseline"}, {"k": "event"}])


def test_paper_lookup_leaves_a_pending_order_pending(tmp_path, owner_key, monkeypatch):
    """Review P1, second lock: even with the folder check bypassed, paper's lookup never settles a pending order as unsent."""
    clock, bn, hl, d = _crash_live_send_then_reset(tmp_path, owner_key)
    monkeypatch.setattr(LR, "refuse_paper_on_live_state", lambda state_dir: None, raising=False)
    p = runner(LR.PAPER_SHADOW, d, clock, bn, hl)
    try:
        p.run_pass()
    finally:
        p.stop()
    recs = X.Journal(d / X.JOURNAL).read()
    assert not [x for x in recs if x.get("k") == "outcome" and x.get("via") == "shadow"]
    pairs, _, _ = X.replay(recs, E.Config())
    assert pairs["SOL"].pending, "the real in-flight order is still pending, not booked as never sent"

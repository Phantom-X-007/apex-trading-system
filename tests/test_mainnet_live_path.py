"""The mainnet loop's live path end to end with REAL ccxt.hyperliquid and only HTTP faked (tests/fake_hyperliquid.py, from lane G's
test-realism audit, 2026-11-18): the signer, one_pass -> stack_exec.run -> hl_core_exec.cycle -> MainnetVenue, the dry run on the same
path, the quiet-loop alert after a crash, the mainnet lock apart from the runners', and the app's real-money controls."""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from tests import fake_hyperliquid as fakehl

ccxt = pytest.importorskip("ccxt")

MN_ADDR = "0x" + "a" * 40
KEY = "0x" + "3" * 64
TARGET_W = {"BTC": 0.20, "ETH": -0.15, "SOL": 0.10, "DOGE": -0.08, "AVAX": 0.06, "LINK": -0.06, "ARB": 0.05, "OP": -0.05, "SUI": 0.04,
            "AAVE": -0.04, "WIF": 0.03, "TIA": -0.03}


def _agent() -> str:
    from eth_account import Account
    return Account.from_key(KEY).address.lower()


@pytest.fixture
def live(tmp_path, monkeypatch):
    """A fresh state folder, the fake exchange installed, the mainnet loop ready and armed on this machine."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APEX_HOST_ID", "test-host")
    w = fakehl.standard_world(main_addr=MN_ADDR, agent=_agent())
    fakehl.install(w, monkeypatch)
    from apex.desk import execution as E
    from apex.live import dynamic, hl_core_exec as hx, mainnet as M
    monkeypatch.setattr(hx, "CONFIRM_S", 0)
    monkeypatch.setattr(hx, "MIDS_WAITS_S", (0.0, 0.0, 0.0), raising=False)
    monkeypatch.setattr(E, "SLICE_PAUSE_S", 0.0, raising=False)
    said = []
    monkeypatch.setattr(M, "_alert", lambda msg: said.append(msg) or True)
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    M.set_config({"address": MN_ADDR, "agent_address": _agent()})
    M._save(M.CONFIG, {**M.config(), "allow_non_unified_mode": True})     # the fake account is standard mode (W62 I-4 override)
    M.LAUNCHER.parent.mkdir(parents=True, exist_ok=True)
    M.LAUNCHER.write_text("# the owner's launcher", encoding="utf-8")
    t = Path("state/hl_core_exec/stack_combo/testnet")
    t.mkdir(parents=True, exist_ok=True)
    (t / "testnet_status.json").write_text(json.dumps({"ran": now.isoformat(), "status": "ok"}))
    (t / "journal.jsonl").write_text(json.dumps({"ran": now.isoformat(), "failed": 0, "fills": [{"coin": "BTC", "ok": True}]}) + "\n")
    p = Path("state/fund/hl_shadow/stack_n_targets.json")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"as_of": str((now - pd.Timedelta(days=1)).date()), "capital": 0, "binance_sleeve_perps": TARGET_W,
                             "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0}}))
    dynamic.approve("all")
    M._save(M.ARMED, {"at": now.isoformat(), "by": "owner", "cap_usd": 5000.0, "runner": "stack_combo", "host": M.host_id()})
    env = {"HL_MAINNET_ADDRESS": MN_ADDR, "HL_MAINNET_AGENT_KEY": KEY, "APEX_HOST_ID": "test-host"}
    return w, M, env, said


def _orders(rows):
    return sorted((o["coin"], int(o["side"]), round(float(o["qty"]), 6)) for o in rows)


def test_a_real_ccxt_exchange_is_built_and_a_signed_order_goes_to_mainnet(live, monkeypatch):
    """ccxt 4.5.45 keeps https://api.{hostname} until it signs: require_mainnet refused every real exchange (lane G item 1)."""
    w, M, env, said = live
    urls = []
    real = fakehl._send
    monkeypatch.setattr(fakehl.HTTPAdapter, "send", lambda self, req, **k: urls.append(req.url) or real(self, req, **k))
    ex = M.make_exchange(MN_ADDR, KEY)
    assert ex.urls["api"] == {"public": "https://api.hyperliquid.xyz", "private": "https://api.hyperliquid.xyz"}
    ex.load_markets()
    r = ex.create_order("BTC/USDC:USDC", "market", "buy", 0.001, 100000.0, {"clientOrderId": M.order_cloid("0x" + "1" * 32), "slippage": 0.05})
    assert float(r["filled"]) > 0 and urls[-1] == "https://api.hyperliquid.xyz/exchange"
    assert w.nets["main"].acct(MN_ADDR).pos["BTC"]["szi"] > 0 and w.nets["test"].acct(MN_ADDR).fills == []


def test_the_first_full_pass_of_a_2x_book_trades_with_no_failed_order_and_writes_its_records(live):
    """Each opening is counted at its market's leverage (lane G item 7: at 1x, 7 of 12 were refused at "91% over 80%")."""
    w, M, env, said = live
    r = M.one_pass(env=env)
    assert r["status"] == "traded" and r["failed"] == 0 and len(r["orders"]) == 12 and r["full"]
    assert (M.BOOK / "last_run.json").exists() and (M.BOOK / "journal.jsonl").read_text().strip() and M.ALIVE.exists()
    assert len(w.nets["main"].acct(MN_ADDR).fills) == 12 and said == []
    assert M._load(M.TOLD).get("failed", "") == ""                             # told.json written, nothing to tell
    r = M.one_pass(env=env, limits_only=True)
    assert r["status"] == "watched"


def test_the_dry_run_warms_every_planned_markets_leverage_and_the_first_full_pass_then_reads_none(live, monkeypatch):
    """Track 2 P1: at 10 leverage reads a pass, the rest counted at 1x and were held back at the margin ceiling. With the per-pass cap at
    0, the warm-up alone reads all 12 planned openings once (the dry run), and the live pass finds them in the 12-hour cache."""
    w, M, env, said = live
    monkeypatch.setattr(M, "LEV_READS_PER_PASS", 0)
    reads = []
    real = fakehl._send

    def spy(self, req, **k):
        body = json.loads(req.body) if req.body and req.url.endswith("/info") else {}
        if isinstance(body, dict) and body.get("type") == "activeAssetData":
            reads.append(body["coin"])
        return real(self, req, **k)
    monkeypatch.setattr(fakehl.HTTPAdapter, "send", spy)
    d = M.dry_run()
    assert d["ok"] and d["held_back"] == [] and d["orders"] == 12 and sorted(reads) == sorted(TARGET_W)
    assert d["leverage_reads"] == {"cached": 0, "read": 12, "failed": 0, "skipped": 0}
    r = M.one_pass(env=env)
    assert r["status"] == "traded" and r["failed"] == 0 and len(r["orders"]) == 12 and len(reads) == 12
    assert len(w.nets["main"].acct(MN_ADDR).fills) == 12 and said == []


def test_the_dry_run_takes_the_live_path_and_sends_the_same_orders_as_the_first_pass(live):
    w, M, env, said = live
    before = len(w.log_actions)
    d = M.dry_run()
    assert d["ok"] and d["path"].startswith("the live venue") and d["sent"] == d["orders"] == 12 and len(w.log_actions) == before
    dry = _orders({"coin": x["coin"], "side": x["side"], "qty": abs(x["usd"])} for x in d["legs"])
    r = M.one_pass(env=env)
    live_ = _orders({"coin": o["coin"], "side": o["side"], "qty": abs(float(o["qty"]) * float(o["mid"]))} for o in r["orders"])
    assert [(c, s) for c, s, _ in dry] == [(c, s) for c, s, _ in live_]
    for (c, s, a), (_, _, b) in zip(dry, live_):
        assert a == pytest.approx(b, rel=0.02), c


def test_a_pass_that_raises_after_the_runner_wrote_last_watch_alerts_and_the_quiet_watch_fires(live, monkeypatch, tmp_path):
    """stack_exec.run writes last_watch.json before it trades; the quiet watch now reads the loop's own alive.json (lane G item 3)."""
    w, M, env, said = live
    from apex.live import quiet_alert as qa, stack_exec as se
    real = se.run

    def crash(**k):
        (Path(k["state"]) / "last_watch.json").write_text(json.dumps({"ran": pd.Timestamp.now(tz="UTC").tz_localize(None).isoformat()}))
        raise RuntimeError("after the orders")
    monkeypatch.setattr(se, "run", crash)
    with pytest.raises(RuntimeError):
        M.one_pass(env=env)
    assert len(said) == 1 and "it may have stopped after some orders went" in said[0] and not M.ALIVE.exists()
    for name, p in (("ARMED", M.ARMED), ("HALT", M.HALT), ("WATCH", M.ALIVE), ("HELD", M.HELD), ("STATE", M.STATE / "quiet_alert.json")):
        monkeypatch.setattr(qa, name, tmp_path / p)
    got = []
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    qa.check(now + pd.Timedelta(minutes=13), got.append)
    assert len(got) == 1 and got[0].startswith("APEX MAINNET LOOP IS QUIET")
    monkeypatch.setattr(se, "run", real)
    M.one_pass(env=env, limits_only=True)
    assert M.ALIVE.exists()


def test_the_limits_pass_runs_while_the_runners_lock_is_held_by_a_dead_process(live):
    w, M, env, said = live
    from apex.live import stack_exec as se
    se.LOCK.parent.mkdir(parents=True, exist_ok=True)
    se.LOCK.write_text(json.dumps({"pid": 999999, "at": pd.Timestamp.now(tz="UTC").isoformat()}))     # a testnet pass killed mid-way
    r = M.one_pass(env=env, limits_only=True)
    assert r["status"] == "watched" and se.LOCK.exists() and M.ALIVE.exists()


def test_the_apps_real_money_controls_are_audited_and_answer_ok(live, monkeypatch, tmp_path):
    w, M, env, said = live
    from apex.app import controls as C, data as D
    monkeypatch.setattr(C, "AUDIT", tmp_path / "audit.jsonl")
    monkeypatch.setattr(D, "ROOT", tmp_path)                                 # the app's checkout is this test's folder (as server.main sets cwd)
    for action, params in [("mainnet.halt", {"value": True}), ("mainnet.halt", {"value": False}),
                           ("mainnet.flatten", {"value": True, "confirm": "FLATTEN MAINNET"}),
                           ("mainnet.approve", {"target": "carry", "confirm": "APPROVE carry"}), ("mainnet.disarm", {})]:
        r = C.execute(action, params, client="owner")
        assert r.get("ok"), (action, r)
    assert M.FLATTEN.exists() and not M.ARMED.exists()
    lines = [json.loads(x) for x in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert [x["action"] for x in lines] == ["mainnet.halt", "mainnet.halt", "mainnet.flatten", "mainnet.approve", "mainnet.disarm"]
    assert all(x["ok"] for x in lines)


def test_an_untested_ccxt_holds_the_loop_and_tells_the_owner_once(live, monkeypatch):
    w, M, env, said = live
    monkeypatch.setattr(M, "ccxt_refusal", lambda: "CcxtNotTested: ccxt 9.9.9 is installed")
    r = M.one_pass(env=env)
    assert r["status"] == "held" and "untested ccxt" in r["reason"] and w.log_actions == []
    M.one_pass(env=env)
    assert len(said) == 1 and "ccxt" in said[0]
    with pytest.raises(RuntimeError, match="refusing to sign"):
        M.make_exchange(MN_ADDR, KEY)

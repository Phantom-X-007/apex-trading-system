"""Wave 57 Batch B1 (Lane B) — Core Live Mainnet, Risk Guardrails, Order Gate, Sliced Execution & Rate Limit Hardening.

Offline only (zero network, fake exchanges, isolated tmp_path state dirs).
Reproduces and verifies all 9 P0/P1/P2 fixes plus boundary, reduction, and idempotency invariants.
"""
from __future__ import annotations

import decimal
from decimal import Decimal
import json
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from apex import ratelimit as rl
from apex import risk_guardrails as rg
from apex.desk import execution as exe
from apex.desk.execution import Executioner, Fill, Order, Venue
from apex.desk.risk import RiskDecision, flatten_decision
from apex.live import exch_stops as xs
from apex.live import hl_core_exec as hx
from apex.live import inflight
from apex.live import mainnet as M
from apex.live import oms_switches as sw
from apex.live import order_gate as og
from apex.live import stack_exec as se
from tests.test_mainnet import ADDR, AGENT, NOW, FakeEx, fake_post, ready_cfg
from tests.test_mainnet_spot_leg import CID, V as SpotV, arm as spot_arm

ENV_OK = {"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": "0x" + "1" * 64, "APEX_HOST_ID": "w57-host"}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APEX_HOST_ID", "w57-host")
    monkeypatch.delenv(M.REQUIRE_TESTNET_ENV, raising=False)
    M.drop_exchange()
    return tmp_path


# ============================================================================== 1 [P0] Hard readiness close-only flatten
@pytest.mark.parametrize("fail_item", [
    {"key": "funds", "ok": False, "label": "Funds in the account", "detail": "$45.00"},
    {"key": "approved", "ok": False, "label": "Owner-approved shares", "detail": "0 approved"},
])
@pytest.mark.parametrize("trigger_mode", ["flatten", "tripped"])
def test_b1_1_hard_readiness_failure_runs_flatten_close_only_preserving_stops_until_flat(monkeypatch, fail_item, trigger_mode):
    ready_cfg()
    M.set_config({"cap_usd": 5_000.0, "exch_stops": True})
    green = lambda now=None, post=None, cfg=None: {"items": [{"key": "armed", "ok": False, "label": "x"}, {"key": "limits", "ok": True, "label": "y"}]}
    M.arm("ARM MAINNET $5,000", now=NOW, check=green)
    M.set_config({"flatten_keeps_stops": False})          # off after arming: arm() refuses while it is off (R-017)

    M.BOOK.mkdir(parents=True, exist_ok=True)
    if trigger_mode == "flatten":
        M.FLATTEN.write_text("owner flatten\n", encoding="utf-8")
    else:
        M._save(M.RISK, {"peak": 5_000.0, "day": str(NOW.date()), "day_start": 5_000.0, "tripped": "drawdown 12.5%"})
    M._save(M.STATE / "exch_stops.json", {"ran": NOW.isoformat(), "resting": {"BTC": {"cloid": "0x" + "a" * 32, "trigger": 80000.0}}})

    live_pos = {"BTC": 0.05}
    alerts, stop_calls = [], []
    monkeypatch.setattr(M, "_alert", alerts.append)
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {
        "items": [fail_item],
        "account": {"equity": 45.0, "positions": dict(live_pos), "mode": "default"},
    })
    monkeypatch.setattr(M, "key_refusal", lambda *a, **k: None)
    monkeypatch.setattr(M, "ccxt_refusal", lambda *a, **k: None)
    monkeypatch.setattr(M, "_foreign_fills_checked", lambda *a, **k: ([], True))
    monkeypatch.setattr(M, "_exch_stops", lambda v, cfg, now, flatten=False: stop_calls.append(flatten) or {"on": True, "resting": dict(live_pos)})

    attempts = [0]

    def fake_se_run(**kwargs):
        attempts[0] += 1
        assert kwargs["limits_only"] is True
        assert kwargs["built"][0].close_only is True
        assert getattr(kwargs["built"][0].ex, "_apex_close_only", False) is True
        if attempts[0] == 1:
            return {"status": "flatten_incomplete", "orders": [], "fills": [], "failed": 1}
        live_pos.clear()
        return {"status": "flattened", "orders": [{"coin": "BTC", "side": -1, "qty": 0.05}], "fills": [{"coin": "BTC", "ok": True}], "failed": 0}

    monkeypatch.setattr(se, "run", fake_se_run)
    post = lambda url, json=None, timeout=None: fake_post(equity=45.0, positions=dict(live_pos))(url, json=json, timeout=timeout)

    # Pass 1: incomplete close -> stays armed close-only, NEVER pre-cancels stops while held != []
    r1 = M.one_pass(env=ENV_OK, exchange=FakeEx(), post=post)
    assert r1["status"] == "flatten_incomplete"
    assert "close_only_retry" in r1
    assert M.armed() is not None
    assert True not in stop_calls  # stops were NOT cancelled before closing!

    # Pass 2: closes flat -> disarms cleanly now that positions are flat
    r2 = M.one_pass(env=ENV_OK, exchange=FakeEx(), post=post)
    assert r2["status"] == "flattened"
    assert "disarmed_after_flatten" in r2
    assert M.armed() is None
    assert attempts[0] == 2


@pytest.mark.parametrize("bad_key", ["agent_approved", "mode", "address", "launcher"])
def test_b1_1_identity_hard_failure_disarms_immediately_preserving_stops_when_closing(monkeypatch, bad_key):
    """R-170 (audit 2026-12-05): the launcher is the exception. With a FLATTEN pending and positions open the key is already in the
    loop's environment, so a broken run.ps1 no longer drops the closes: the pass runs close-only, stays armed and keeps the stops."""
    ready_cfg()
    M.set_config({"cap_usd": 5_000.0, "exch_stops": True})
    green = lambda now=None, post=None, cfg=None: {"items": [{"key": "armed", "ok": False, "label": "x"}, {"key": "limits", "ok": True, "label": "y"}]}
    M.arm("ARM MAINNET $5,000", now=NOW, check=green)
    M.set_config({"flatten_keeps_stops": False})          # off after arming: arm() refuses while it is off (R-017)
    M.BOOK.mkdir(parents=True, exist_ok=True)
    M.FLATTEN.write_text("owner flatten\n", encoding="utf-8")
    M._save(M.STATE / "exch_stops.json", {"ran": NOW.isoformat(), "resting": {"ETH": {"cloid": "0x" + "b" * 32, "trigger": 2500.0}}})

    cancelled, ran = [], []
    monkeypatch.setattr(M, "_alert", lambda *a, **k: None)
    monkeypatch.setattr(M, "_stops_before_disarm", lambda *a, **k: cancelled.append(1) or "")
    monkeypatch.setattr(se, "run", lambda **k: ran.append(1) or {"status": "flattened"})
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {
        "items": [{"key": bad_key, "ok": False, "label": f"bad {bad_key}"}],
        # W62 I-4 review: a "mode" failure on a plain (default) account is the owner's policy and goes close-only (see
        # test_w62_i4_a15_account_separation); a mode that cannot be valued, such as portfolio margin, is still an identity failure.
        "account": {"equity": 5_000.0, "positions": {"ETH": 1.0}, "mode": "portfolioMargin" if bad_key == "mode" else "default"},
    })

    r = M.one_pass(env=ENV_OK, exchange=FakeEx(), post=fake_post(positions={"ETH": 1.0}))
    assert cancelled == []  # preserves exchange stops while held != []
    if bad_key == "launcher":
        assert r["status"] != "disarmed" and M.armed() is not None and ran == [1], r
        return
    assert r["status"] == "disarmed"
    assert M.armed() is None
    assert ran == []        # never trades an account whose identity/keys/mode failed


# ============================================================================== 2 [CRITICAL] Transfer adjustment & ZeroDivisionError
def test_b1_2a_large_withdrawal_drops_non_positive_baseline_and_reseeds_cleanly():
    base_ms = 1_700_000_000_000
    risk = {
        "peak": 5_000.0,
        "day": "2026-12-02",
        "day_start": 5_000.0,
        "last": 5_000.0,
        "last_at": "2023-11-14T22:13:20Z",
    }
    transfers = [{"time": base_ms + 5_000, "hash": "0xwd6k", "delta": {"type": "withdraw", "usdc": "6000.0"}}]
    out, net, wm = rg.adjust_risk_for_transfers(risk, transfers, last_transfer_ms=base_ms, day_start_ms=base_ms)
    assert net == -6_000.0 and wm == base_ms + 5_000
    assert "peak" not in out and "day_start" not in out and "day" not in out and "last" not in out and "last_at" not in out

    # Next check_halt reseeds cleanly without ZeroDivisionError
    assert hx.check_halt(4_000.0, out, "2026-12-02") is None
    assert out["peak"] == 4_000.0 and out["day_start"] == 4_000.0 and out["day"] == "2026-12-02"


def test_b1_2b_mainnet_capped_transfer_uses_capped_equity_delta_only(monkeypatch):
    monkeypatch.setattr(sw, "TRANSFER_ADJUST", True)
    day = "2026-12-02"
    now = pd.Timestamp("2026-12-02 12:00:00")
    t_ms = int(now.tz_localize("UTC").timestamp() * 1000)

    # Case 1: cap $5k, real $20k, withdraw $6k -> eq'=$14k; capped delta = min(14k,5k) - min(20k,5k) = 0!
    M._save(M.RISK, {
        "peak": 5_000.0, "day": day, "day_start": 5_000.0,
        "real": {"peak": 20_000.0, "day": day, "day_start": 20_000.0},
    })
    M._save(M.TRANSFER_WATERMARK, {"last_ms": t_ms - 10_000})
    wd6k = [{"time": t_ms - 1_000, "hash": "0xwd6k", "delta": {"type": "withdraw", "usdc": "6000"}}]
    venue1 = SimpleNamespace(address=ADDR, limit_equity=lambda: 14_000.0, non_funding_ledger=lambda since: wd6k)
    delta = M._adjust_risk_for_transfers(venue1, {"cap_usd": 5_000.0, "address": ADDR}, now)
    assert delta == -6_000.0
    st1 = M._load(M.RISK)
    assert st1["peak"] == 5_000.0 and st1["day_start"] == 5_000.0
    assert st1["real"]["peak"] == 14_000.0 and st1["real"]["day_start"] == 14_000.0
    assert hx.check_halt(5_000.0, dict(st1), day) is None

    # Case 2: cap $5k, real $14k, withdraw $11k -> eq'=$3k; capped delta = min(3k,5k) - min(14k,5k) = -2k!
    wd11k = [{"time": t_ms, "hash": "0xwd11k", "delta": {"type": "withdraw", "usdc": "11000"}}]
    venue2 = SimpleNamespace(address=ADDR, limit_equity=lambda: 3_000.0, non_funding_ledger=lambda since: wd11k)
    M._adjust_risk_for_transfers(venue2, {"cap_usd": 5_000.0, "address": ADDR}, now)
    st2 = M._load(M.RISK)
    assert st2["peak"] == 3_000.0 and st2["day_start"] == 3_000.0
    assert st2["real"]["peak"] == 3_000.0 and st2["real"]["day_start"] == 3_000.0
    assert hx.check_halt(3_000.0, dict(st2), day) is None


@pytest.mark.parametrize("bad", [0.0, -10.0, float("nan"), float("inf"), None, "bad", True])
def test_b1_2c_check_halt_reseeds_on_non_positive_or_non_finite_baseline(bad):
    st = {"peak": bad, "day": "2026-12-02", "day_start": bad}
    assert hx.check_halt(4_200.0, st, "2026-12-02") is None
    assert st["peak"] == 4_200.0 and st["day_start"] == 4_200.0
    # Valid baseline + wiped equity (0.0) MUST still trip drawdown!
    st_live = {"peak": 5_000.0, "day": "2026-12-02", "day_start": 5_000.0}
    why = hx.check_halt(0.0, st_live, "2026-12-02")
    assert why is not None and "drawdown 100.0%" in why


@pytest.mark.parametrize("with_hype_mid", [True, False])
def test_b1_2d_watch_evaluates_flatten_independently_of_risk_math_exceptions(tmp_path, monkeypatch, with_hype_mid):
    monkeypatch.setattr(sw, "FLATTEN_WITHOUT_HYPE", True)
    mids = {"HYPE": 40.0, "BTC": 100_000.0} if with_hype_mid else {"BTC": 100_000.0}
    venue = SimpleNamespace(
        name="stub",
        mids=lambda: dict(mids),
        account=lambda: (4_000.0, {"BTC": 0.05}),
        refresh=lambda: None,
    )
    spot = SimpleNamespace(holding=lambda: 0.0, net_value=lambda px: 0.0)
    (tmp_path / "FLATTEN").write_text("owner\n", encoding="utf-8")
    monkeypatch.setattr(hx, "confirmed_halt", lambda *a, **k: (_ for _ in ()).throw(ZeroDivisionError("float division by zero")))

    trigger, px = hx.watch(venue, spot, tmp_path, NOW)
    assert trigger == "operator flatten"
    assert px == (40.0 if with_hype_mid else 0.0)


def test_b1_2e_transfer_delta_supports_send_and_vault_events():
    peer = "0x" + "c" * 40
    assert rg._transfer_delta_usd({"delta": {"type": "send", "user": ADDR, "destination": peer, "usdcValue": "250"}}, ADDR.lower(), True) == -250.0
    assert rg._transfer_delta_usd({"delta": {"type": "send", "user": peer, "destination": ADDR, "usdcValue": "250"}}, ADDR.lower(), True) == 250.0
    assert rg._transfer_delta_usd({"delta": {"type": "send", "user": ADDR, "destination": ADDR.upper(), "usdcValue": "250"}}, ADDR.lower(), True) == 0.0
    assert rg._transfer_delta_usd({"delta": {"type": "send", "user": ADDR, "destination": peer, "token": "USDC", "amount": "75"}}, ADDR.lower(), True) == -75.0
    assert rg._transfer_delta_usd({"delta": {"type": "vaultDeposit", "usdc": "1000"}}, ADDR.lower(), True) == -1000.0
    assert rg._transfer_delta_usd({"delta": {"type": "vaultCreate", "usdc": "500"}}, ADDR.lower(), True) == -500.0
    assert rg._transfer_delta_usd({"delta": {"type": "vaultWithdraw", "netWithdrawnUsd": "880.5"}}, ADDR.lower(), True) == 880.5


def test_b1_2f_transfer_hashes_chronological_eviction_and_boundary_ms_dedup(monkeypatch):
    # 1. Chronological eviction: oldest "zzzz_*" evicted, newest "0000_*" kept (not lexicographic sorted!)
    old_events = [{"time": 1000 + i, "hash": f"zzzz_{i:03d}", "delta": {"type": "deposit", "usdc": "1"}} for i in range(195)]
    new_events = [{"time": 2000 + i, "hash": f"0000_{i:03d}", "delta": {"type": "deposit", "usdc": "1"}} for i in range(10)]
    out, net, wm = rg.adjust_risk_for_transfers({"peak": 1000.0, "day_start": 1000.0}, old_events + new_events, last_transfer_ms=0, day_start_ms=0)
    assert net == 205.0 and len(out["transfer_hashes"]) == 200
    assert all(f"0000_{i:03d}" in out["transfer_hashes"] for i in range(10))
    assert "zzzz_000" not in out["transfer_hashes"] and "zzzz_004" not in out["transfer_hashes"]

    # 2. Same-millisecond boundary event deduplicates seen hash and applies unseen sibling hash
    same_ms = [
        {"time": wm, "hash": "0000_009", "delta": {"type": "deposit", "usdc": "1"}},   # already seen at wm
        {"time": wm, "hash": "0000_same_ms_new", "delta": {"type": "deposit", "usdc": "50"}},  # NEW at exact wm!
    ]
    out2, net2, wm2 = rg.adjust_risk_for_transfers(out, same_ms, last_transfer_ms=wm, day_start_ms=0)
    assert net2 == 50.0 and wm2 == wm and "0000_same_ms_new" in out2["transfer_hashes"]

    # 3. Mainnet persists boundary-ms event even when newest_ms == last_ms
    monkeypatch.setattr(sw, "TRANSFER_ADJUST", True)
    M._save(M.RISK, {"peak": 1000.0, "day": "2026-12-02", "day_start": 1000.0, "transfer_hashes": ["h_seen"]})
    M._save(M.TRANSFER_WATERMARK, {"last_ms": 5000})
    events = [
        {"time": 5000, "hash": "h_seen", "delta": {"type": "deposit", "usdc": "100"}},
        {"time": 5000, "hash": "h_sibling", "delta": {"type": "deposit", "usdc": "25"}},
    ]
    venue = SimpleNamespace(address=ADDR, non_funding_ledger=lambda since: events)
    assert M._adjust_risk_for_transfers(venue, {}, pd.Timestamp("2026-12-02")) == 25.0
    assert M._load(M.RISK)["peak"] == 1025.0 and "h_sibling" in M._load(M.RISK)["transfer_hashes"]


# ============================================================================== 3 [P1] OMS L7 BAK_TRIP_STICKY preservation
def test_b1_3_bak_trip_sticky_when_risk_json_missing_and_preserved_across_transfer_adjust(monkeypatch):
    monkeypatch.setattr(sw, "BAK_TRIP_STICKY", True)
    monkeypatch.setattr(sw, "TRANSFER_ADJUST", True)
    M.BOOK.mkdir(parents=True, exist_ok=True)
    bak = M.RISK.with_name(M.RISK.name + ".bak")

    # 1. risk.json missing, risk.json.bak holds trip -> both hx._load and M.risk_tripped return trip
    bak.write_text(json.dumps({"peak": 5_000.0, "day_start": 5_000.0, "tripped": "drawdown 10.8%"}), encoding="utf-8")
    assert not M.RISK.exists()
    assert hx._load(M.RISK).get("tripped") == "drawdown 10.8%"
    assert M.risk_tripped() == "drawdown 10.8%"

    # 2. risk.json exists without trip (torn replace), .bak holds trip -> deposit in _adjust_risk_for_transfers MUST preserve trip
    M.RISK.write_text(json.dumps({"peak": 5_000.0, "day": "2026-12-02", "day_start": 5_000.0}), encoding="utf-8")
    M._save(M.TRANSFER_WATERMARK, {"last_ms": 1_000})
    dep = [{"time": 2_000, "hash": "0xdep", "delta": {"type": "deposit", "usdc": "500"}}]
    venue = SimpleNamespace(address=ADDR, non_funding_ledger=lambda since: dep)
    M._adjust_risk_for_transfers(venue, {}, pd.Timestamp("2026-12-02"))
    assert json.loads(M.RISK.read_text(encoding="utf-8")).get("tripped") == "drawdown 10.8%"
    assert json.loads(bak.read_text(encoding="utf-8")).get("tripped") == "drawdown 10.8%"


# ============================================================================== 4 [P1] Readiness & Arming gates
def test_b1_4a_zero_testnet_posture_unblocks_arm_and_one_pass_unless_opted_in(monkeypatch):
    ready_cfg()
    M.set_config({"exch_stops": True})
    red_testnet = lambda now=None, post=None, cfg=None: {
        "items": [{"key": "testnet", "ok": False, "label": "stack_combo healthy on the testnet"}, {"key": "limits", "ok": True, "label": "ok"}]
    }
    # Default Zero-Testnet posture: retired testnet does NOT block arm()
    rec = M.arm(M.arm_phrase(), now=NOW, check=red_testnet)
    assert rec and M.armed() is not None

    # Default Zero-Testnet posture: one_pass() does NOT hold in limits_only on retired testnet
    runs = []
    monkeypatch.setattr(M, "MainnetVenue", lambda ex, addr, cap, post, builder=None: object())
    monkeypatch.setattr(se, "run", lambda **k: runs.append(k["limits_only"]) or {"status": "watched"})
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {"items": [{"key": "testnet", "ok": False, "label": "testnet"}], "account": {"mode": "default"}})
    r = M.one_pass(env=ENV_OK, exchange=object())
    assert r["status"] == "watched" and "held" not in r and runs == [False]

    # Opt-in APEX_REQUIRE_TESTNET_GATE=1 restores legacy gate
    M.disarm("test")
    monkeypatch.setenv(M.REQUIRE_TESTNET_ENV, "1")
    with pytest.raises(ValueError, match="not ready"):
        M.arm(M.arm_phrase(), now=NOW, check=red_testnet)


@pytest.mark.parametrize("ran,expected_ok", [
    ((NOW + pd.Timedelta(hours=1)).isoformat(), False),   # future-dated fails closed!
    ((NOW + pd.Timedelta(seconds=5)).isoformat(), False),  # even slightly future fails closed!
    ("NaT", False),
    ("not-a-date", False),
    (NOW.isoformat(), True),
    ((NOW - pd.Timedelta(hours=24)).isoformat(), True),
    ((NOW - pd.Timedelta(hours=24, minutes=1)).isoformat(), False),
])
def test_b1_4b_dry_run_age_requires_finite_non_negative_within_window(ran, expected_ok):
    ready_cfg()
    M._save(M.DRY, {"ran": ran, "ok": True, "preview": False, "cap_usd": 5_000.0, "orders": 5, "gross": 1.0})
    item = {i["key"]: i for i in M.readiness(NOW, fake_post(equity=5_000.0), save=False)["items"]}["dry_run"]
    assert item["ok"] is expected_ok, (ran, item)


def test_b1_4c_exch_stops_enforced_at_arming_but_reductions_unblocked(monkeypatch):
    ready_cfg()
    assert M.config()["exch_stops"] is False
    item_off = {i["key"]: i for i in M.readiness(NOW, fake_post(), save=False)["items"]}["exch_stops"]
    assert item_off["ok"] is False

    check_stops = lambda now=None, post=None, cfg=None: {"items": [i for i in M.readiness(NOW, fake_post(), save=False)["items"] if i["key"] in ("limits", "exch_stops")]}
    with pytest.raises(ValueError, match="not ready"):
        M.arm(M.arm_phrase(), now=NOW, check=check_stops)

    M.set_config({"exch_stops": True})
    assert M.arm(M.arm_phrase(), now=NOW, check=check_stops)

    # Turning exch_stops off while armed never disarms or blocks FLATTEN reductions
    M.set_config({"exch_stops": False})
    M.BOOK.mkdir(parents=True, exist_ok=True)
    M.FLATTEN.write_text("owner\n", encoding="utf-8")
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {
        "items": [{"key": "exch_stops", "ok": False, "label": "Stops resting on the exchange"}],
        "account": {"equity": 5_000.0, "positions": {"BTC": 0.01}, "mode": "default"},
    })
    monkeypatch.setattr(M, "_foreign_fills_checked", lambda *a, **k: ([], True))
    monkeypatch.setattr(M, "_exch_stops", lambda *a, **k: {"on": False})
    monkeypatch.setattr(se, "run", lambda **k: {"status": "flattened", "orders": [{"coin": "BTC", "side": -1, "qty": 0.01}], "fills": []})
    r = M.one_pass(env=ENV_OK, exchange=FakeEx(), post=fake_post(positions={"BTC": 0.01}))
    assert r["status"] == "flattened" and M.armed() is not None


def test_b1_4d_key_in_place_rejects_unfilled_template_without_leaking_secrets():
    tpl = (Path(__file__).resolve().parents[1] / "scripts" / "mainnet_run.ps1.template").read_text(encoding="utf-8")
    M.LAUNCHER.parent.mkdir(parents=True, exist_ok=True)

    # 1. Exact copy (LF and CRLF) rejected
    for raw in (tpl.replace("\r\n", "\n"), tpl.replace("\r\n", "\n").replace("\n", "\r\n")):
        M.LAUNCHER.write_bytes(raw.encode("utf-8"))
        ok, msg = M.key_in_place()
        assert not ok and "template" in msg.lower()

    # 2. Partially filled (still placeholder key or empty key) rejected
    M.LAUNCHER.write_text(tpl.replace("0xYOUR_ACCOUNT_ADDRESS", ADDR), encoding="utf-8")
    assert M.key_in_place()[0] is False
    M.LAUNCHER.write_text('$env:HL_MAINNET_ADDRESS = "' + ADDR + '"\n$env:HL_MAINNET_AGENT_KEY = ""\n', encoding="utf-8")
    assert M.key_in_place()[0] is False

    # 3. Empty file rejected
    M.LAUNCHER.write_text("   \n", encoding="utf-8")
    assert M.key_in_place()[0] is False

    # 4. Filled launcher keeping line 13 (-like "*YOUR_*") accepted, secret sentinel never returned
    sentinel = "0x" + "9a" * 32
    filled = tpl.replace("0xYOUR_ACCOUNT_ADDRESS", ADDR).replace("0xYOUR_API_WALLET_PRIVATE_KEY", sentinel)
    M.LAUNCHER.write_text(filled, encoding="utf-8")
    ok, msg = M.key_in_place()
    assert ok is True
    assert sentinel not in msg and sentinel[2:] not in msg


# ============================================================================== 5 [P1] Stale-metadata drop_exchange keys
@pytest.mark.parametrize("out_payload,stops_payload,should_drop", [
    ({"status": "traded", "orders": [{"coin": "BTC"}], "fills": [{"coin": "BTC", "ok": False, "error": "Invalid tick size"}]}, {"on": False}, True),
    ({"status": "watched", "orders": [], "fills": []}, {"on": True, "failed": {"ETH": "BadSymbol: unknown asset"}}, True),
    ({"status": "watched", "orders": [], "fills": []}, {"on": True, "error": "Invalid size precision"}, True),
    ({"status": "traded", "orders": [], "fills": [{"coin": "BTC", "ok": False, "error": "ConnectionError: timeout"}]}, {"on": True, "failed": {}}, False),
])
def test_b1_5_stale_metadata_refusal_in_fills_or_stops_drops_shared_exchange(monkeypatch, out_payload, stops_payload, should_drop):
    ready_cfg()
    M._save(M.ARMED, {"at": NOW.isoformat(), "host": "w57-host", "cap_usd": 5_000.0})
    dropped = []
    monkeypatch.setattr(M, "drop_exchange", lambda: dropped.append(1))
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {"items": [], "account": {"mode": "default"}})
    monkeypatch.setattr(M, "_foreign_fills_checked", lambda *a, **k: ([], True))
    monkeypatch.setattr(M, "_exch_stops", lambda *a, **k: stops_payload)
    monkeypatch.setattr(se, "run", lambda **k: dict(out_payload))
    monkeypatch.setattr(M, "_alert", lambda *a, **k: None)

    M.one_pass(env=ENV_OK, exchange=FakeEx(), post=fake_post(), reuse_exchange=True)
    assert bool(dropped) is should_drop


# ============================================================================== 6 [P1] MainnetSpot.trade fail-closed lookup_first & Decimal isolation
def test_b1_6_mainnet_spot_trade_fail_closed_lookup_first_and_decimal_context_isolation():
    spot_arm()
    M.STATE.mkdir(parents=True, exist_ok=True)
    M.SENT.write_text('{"since": 1}\n{corrupt_json_line\n', encoding="utf-8")

    # 1. Corrupt SENT blocks spot buy (side > 0) fail-closed, but allows spot sale (side < 0)
    v = SpotV(hype=5.0)
    spot = M.MainnetSpot(v)
    M._save(spot.path, {"outside": 0.0})
    ok_buy, why_buy = spot.trade(1, 2.0, 40.0, CID)
    assert not ok_buy and "corrupt" in why_buy.lower() and v.ex.orders == []
    ok_sell, why_sell = spot.trade(-1, 2.0, 40.0, "0x" + "2" * 32)
    assert ok_sell and why_sell == "" and len(v.ex.orders) == 1

    # 2. Unresolved in-flight spot order blocks new buy under new cloid, while duplicate cloid preserves message
    M.SENT.unlink()
    M._SENT_INDEX.clear()
    M.record_sent(M.order_cloid("0x" + "3" * 32), order={"coin": hx.SPOT_SYMBOL, "side": 1, "qty": 2.0})
    ok_dup, why_dup = spot.trade(1, 2.0, 40.0, "0x" + "3" * 32)
    assert not ok_dup and "already sent" in why_dup
    ok_new, why_new = spot.trade(1, 2.0, 40.0, "0x" + "4" * 32)
    assert not ok_new and "in flight" in why_new.lower()

    # 3. ccxt mutating thread-global Decimal context inside precision/create_order cannot leak out
    M.SENT.unlink()
    M._SENT_INDEX.clear()

    class MutatingEx(SpotV().ex.__class__):
        def amount_to_precision(self, sym, q):
            decimal.getcontext().prec = 6
            decimal.getcontext().rounding = decimal.ROUND_HALF_UP
            return super().amount_to_precision(sym, q)

        def price_to_precision(self, sym, p):
            decimal.getcontext().traps[decimal.Underflow] = True
            return super().price_to_precision(sym, p)

        def create_order(self, *a, **k):
            decimal.getcontext().prec = 5
            return super().create_order(*a, **k)

    orig_prec = decimal.getcontext().prec
    orig_round = decimal.getcontext().rounding
    orig_underflow = decimal.getcontext().traps[decimal.Underflow]
    v_mut = SpotV(ex=MutatingEx())
    ok, _ = M.MainnetSpot(v_mut).trade(1, 2.0, 40.0, "0x" + "5" * 32)
    assert ok
    assert decimal.getcontext().prec == orig_prec
    assert decimal.getcontext().rounding == orig_round
    assert decimal.getcontext().traps[decimal.Underflow] == orig_underflow


# ============================================================================== 7 [P1] OrderGate hedge-coin risk-reducing sells
def test_b1_7_order_gate_never_blocks_hedge_coin_risk_reducing_sells(tmp_path):
    now_ms = int(NOW.tz_localize("UTC").timestamp() * 1000)
    alert = {"now_ms": now_ms, "o4_vetoed_tokens": ["HYPE"]}
    corrupt_alert = tmp_path / "corrupt_alert.json"
    corrupt_alert.write_text("{broken", encoding="utf-8")

    # Even with target=0, tight coin cap (0.05), net_spot=False, day loss tripped, AND HYPE manipulation veto / corrupt alert:
    # a hedge-coin sell within spot_qty reduces net exposure -> MUST PASS!
    for idx, extra in enumerate([{"manipulation_alert": alert}, {"manipulation_alert_path": corrupt_alert}]):
        g = og.OrderGate(
            tmp_path / f"g{idx}", NOW, max_coin=0.05, day_start=1000.0 / 0.90, max_day=0.03,
            hedge_coin="HYPE", spot_qty=10.0, **extra,
        )
        g.net_spot = False
        hedge_sell = Order("HYPE", -1, 10.0, False, 40.0, f"0xh{idx}")  # 0.40 of equity > max_coin 0.05, target absent!
        passed, blocked, summary = g.check([hedge_sell], RiskDecision(True, {}, cycle_id="c1"), 1000.0, {})
        assert passed == [hedge_sell] and blocked == {} and "blocked_codes" not in summary

    # Direct check_manipulation_veto call also never blocks reduces=True
    g_direct = og.OrderGate(tmp_path / "gd", NOW, 0.05, 1000.0, 0.03, hedge_coin="HYPE", spot_qty=5.0)
    assert g_direct.check_manipulation_veto(Order("HYPE", -1, 5.0, False, 40.0, "0xd1"), {}, [], frozenset({"HYPE"})) is None
    assert g_direct.check_manipulation_veto(Order("HYPE", -1, 5.0, False, 40.0, "0xd2"), {}, [], None) is None

    # Non-reducing over-hedge (qty > spot_qty) STILL blocked by manipulation veto, target, and coin cap
    g_over = og.OrderGate(tmp_path / "go", NOW, 0.05, 1000.0, 0.03, hedge_coin="HYPE", spot_qty=5.0, manipulation_alert=alert)
    passed, blocked, summary = g_over.check([Order("HYPE", -1, 6.0, False, 40.0, "0xo1")], RiskDecision(True, {"HYPE": -0.05}, cycle_id="c1"), 1000.0, {})
    assert passed == [] and og.APEX_SELF_DEFENCE_NO_HOLD in blocked["HYPE"] and summary["blocked_codes"]["HYPE"] == og.APEX_SELF_DEFENCE_NO_HOLD


# ============================================================================== 8 [P1] Sliced orders k >= 1 resilience
def test_b1_8_sliced_orders_survive_mids_error_for_reductions_and_skip_stale_openings(tmp_path):
    class FlakySliceVenue(Venue):
        name = "flaky"

        def __init__(self, fail_on_refresh):
            self.fail_on_refresh = fail_on_refresh
            self.refreshes = 0
            self.submitted = []

        def account(self):
            return 10_000.0, {}

        def tradable(self):
            return {"BTC"}

        def refresh(self):
            self.refreshes += 1

        def mids(self):
            if self.refreshes in self.fail_on_refresh:
                val = self.fail_on_refresh[self.refreshes]
                if isinstance(val, BaseException):
                    raise val
                return val
            return {"BTC": 100.0}

        def submit(self, o: Order) -> Fill:
            self.submitted.append(o)
            return Fill(o.coin, True, o.qty, o.mid)

    # 1. Sliced reduce_only flatten (3 slices): refresh 1 raises ConnectionError, refresh 2 returns {} -> ALL 3 closes submit!
    v_red = FlakySliceVenue({1: ConnectionError("mids down"), 2: {}})
    ex_red = Executioner(v_red, band=0.0, min_notional=1.0, slice_usd=100.0, pause=lambda _: None)
    out_red = ex_red.execute(flatten_decision("flatten", "c_flat"), 10_000.0, {"BTC": 3.0}, {"BTC": 100.0})
    assert len(v_red.submitted) == 3 and all(o.reduce_only for o in v_red.submitted)
    assert out_red["failed"] == 0 and all(f["ok"] for f in out_red["fills"])

    # 2. Sliced opening (3 slices): refresh 1 raises ConnectionError, refresh 2 drops BTC -> k=0 submits, k=1,2 skipped with VENUE_SKIP!
    v_open = FlakySliceVenue({1: ConnectionError("mids down"), 2: {"ETH": 50.0}})
    gate = og.OrderGate(tmp_path, NOW, 1.25, 10_000.0, 0.08)
    ex_open = Executioner(v_open, band=0.0, min_notional=1.0, slice_usd=100.0, pause=lambda _: None, gate=gate)
    out_open = ex_open.execute(RiskDecision(True, {"BTC": 0.03}, cycle_id="c_open"), 10_000.0, {}, {"BTC": 100.0})
    assert len(v_open.submitted) == 1  # only k=0 submitted; k=1,2 never sent on stale quote
    assert out_open["failed"] == 0
    assert out_open["venue_skipped"] == 2
    assert exe.VENUE_SKIP in out_open["skipped"]["BTC"]
    assert gate.sent_today() == 1  # 2 skipped slices released from gate reservation


# ============================================================================== 9 [P2] RateLimit NaN/Inf guard & allow_nan=False
@pytest.mark.parametrize("bad_w", [float("nan"), float("inf"), float("-inf"), True, "not-a-num"])
def test_b1_9_ratelimit_rejects_non_finite_weight_and_never_writes_nan_json(tmp_path, monkeypatch, bad_w):
    monkeypatch.setattr(rl, "DIR", tmp_path)
    monkeypatch.delenv("APEX_RATELIMIT", raising=False)
    slept = []

    assert rl.acquire(10.0, priority="research", bucket="b1", sleep=slept.append) is True
    before = rl.level("b1")
    assert before is not None and before < rl.CAPACITY

    # Research caller with non-finite weight returns False safely, never sleeps, never poisons JSON
    assert rl.acquire(bad_w, priority="research", bucket="b1", sleep=slept.append) is False
    assert slept == []
    # Trade caller returns True safely without poisoning tokens
    assert rl.acquire(bad_w, priority="trade", bucket="b1", sleep=slept.append) is True
    # charge() with non-finite weight is a safe no-op
    rl.charge(bad_w, bucket="b1")

    after = rl.level("b1")
    assert after is not None and after >= before - 1.0
    raw = rl._paths("b1")[0].read_text(encoding="utf-8")
    parsed = json.loads(raw, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(f"bad constant {c}")))
    assert "tokens" in parsed and "NaN" not in raw and "Infinity" not in raw

    # json.dumps(allow_nan=False) directly refuses any NaN write in _state()
    with pytest.raises(ValueError):
        with rl._state("b1_nan_guard", 1.0) as st:
            st["tokens"] = float("nan")
    assert not rl._paths("b1_nan_guard")[0].exists()


def test_b1_optional_control_and_runner_use_replace_retry():
    root = Path(__file__).resolve().parents[1]
    for rel in ("apex/live/control.py", "apex/live/runner.py"):
        src = (root / rel).read_text(encoding="utf-8")
        assert "os.replace(" not in src, rel
        assert "replace_retry(" in src, rel


# ============================================================================== Carbon Adversarial Review Fixes (1..6)
def test_carbon_r1_1_close_only_signer_allows_spot_hype_sell_and_closes_unsent(monkeypatch):
    ready_cfg()
    green = lambda now=None, post=None, cfg=None: {"items": [{"key": "armed", "ok": False, "label": "a"}, {"key": "limits", "ok": True, "label": "l"}]}
    M.arm(M.arm_phrase(), now=NOW, check=green)

    class StubEx:
        def __init__(self):
            self.urls = {"api": {"public": M.MAINNET_API, "private": M.MAINNET_API}}
            self.options = {}
            self.markets = {
                hx.SPOT_SYMBOL: {"spot": True, "baseId": "10107"},
                "BTC/USDC:USDC": {"spot": False, "baseId": "3"},
            }
            self.sent = []

        def privatePostExchange(self, req):
            self.sent.append(req)
            return {"status": "ok"}

    stub = StubEx()
    ex = M.make_exchange(ADDR, "0x" + "1" * 64, factory=lambda cfg: stub)
    ex._apex_close_only = True
    cid = M.order_cloid("c-spot-close")

    # Plain HYPE/USDC spot sell (r=False, b=False, a=10107) MUST pass under close-only
    spot_sell = {"type": "order", "grouping": "na", "orders": [{"a": 10107, "b": False, "p": "40", "s": "5", "r": False, "t": {"limit": {"tif": "Ioc"}}, "c": cid}]}
    assert ex.privatePostExchange({"action": spot_sell}) == {"status": "ok"}
    assert len(stub.sent) == 1

    # Reduce-only perp close still passes
    perp_close = {"type": "order", "grouping": "na", "orders": [{"a": 3, "b": False, "p": "100000", "s": "0.1", "r": True, "t": {"limit": {"tif": "Ioc"}}, "c": cid}]}
    assert ex.privatePostExchange({"action": perp_close}) == {"status": "ok"}

    # Spot BUY, trigger order on spot, wrong spot asset, and non-reduceOnly perp sell MUST be refused
    for bad_ord in (
        {"a": 10107, "b": True, "p": "40", "s": "5", "r": False, "t": {"limit": {"tif": "Ioc"}}, "c": cid},
        {"a": 10107, "b": False, "p": "40", "s": "5", "r": False, "t": {"trigger": {"triggerPx": "35", "isMarket": True, "tpsl": "sl"}}, "c": xs.stop_cloid("HYPE", -1, 5.0, 35.0)},
        {"a": 10005, "b": False, "p": "40", "s": "5", "r": False, "t": {"limit": {"tif": "Ioc"}}, "c": cid},
        {"a": 3, "b": False, "p": "100000", "s": "0.1", "r": False, "t": {"limit": {"tif": "Ioc"}}, "c": cid},
    ):
        with pytest.raises(RuntimeError, match="refusing"):
            ex.privatePostExchange({"action": {"type": "order", "grouping": "na", "orders": [bad_ord]}})

    # Local signer refusal in MainnetSpot.trade closes SENT with UNSENT (no orphan OPEN record)
    class RefusingSpotEx:
        urls = {"api": {"public": M.MAINNET_API}}
        options = {}
        def amount_to_precision(self, sym, q): return str(q)
        def price_to_precision(self, sym, p): return str(p)
        def create_order(self, *a, **k): raise RuntimeError("refusing: close-only pass cannot send opening orders")

    M._save(M.BOOK / M.HEDGE_FILE, {"outside": 0.0})
    venue = SpotV(ex=RefusingSpotEx(), hype=5.0)
    venue.close_only = True
    spot = M.MainnetSpot(venue, M.BOOK)
    ok, msg = spot.trade(-1, 2.0, 40.0, "c-local-refuse")
    assert ok is False and "refusing" in msg
    assert inflight.pending(M.SENT) == []
    recs = inflight.read(M.SENT)
    assert recs[M.order_cloid("c-local-refuse")]["outcome"] == inflight.UNSENT


def test_carbon_r1_2_flash_drawdown_below_min_equity_trips_flattens_and_keeps_stops(monkeypatch):
    ready_cfg()
    M.set_config({"exch_stops": True})
    green = lambda now=None, post=None, cfg=None: {"items": [{"key": "armed", "ok": False, "label": "a"}, {"key": "limits", "ok": True, "label": "l"}]}
    M.arm(M.arm_phrase(), now=NOW, check=green)
    M.set_config({"flatten_keeps_stops": False})          # off after arming: arm() refuses while it is off (R-017)
    today = str(pd.Timestamp.now(tz="UTC").tz_localize(None).date())
    # Prior pass was healthy and UNTRIPPED; equity now flash-crashed from $5000 to $45 (< MIN_EQUITY_USD)
    M._save(M.RISK, {"peak": 5_000.0, "day": today, "day_start": 5_000.0,
                     "real": {"peak": 5_000.0, "day": today, "day_start": 5_000.0}})
    assert M.risk_tripped() == "" and not M.FLATTEN.exists()

    stops_cancelled = []
    se_calls = []
    monkeypatch.setattr(M, "_stops_before_disarm", lambda *a, **k: stops_cancelled.append(True) or "")
    monkeypatch.setattr(M, "_exch_stops", lambda *a, **k: {"placed": {}, "cancelled": {}})
    monkeypatch.setattr(M, "_foreign_fills_checked", lambda venue, now: ([], True))
    monkeypatch.setattr(M, "_adjust_risk_for_transfers", lambda *a, **k: 0.0)
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {
        "items": [{"key": "funds", "ok": False, "label": "Account funded ($45 < $100)"}],
        "account": {"equity": 45.0, "positions": {"BTC": 0.1}, "mode": "default", "unread": []},
    })
    monkeypatch.setattr(M, "MainnetVenue", lambda ex, addr, cap, post, builder=None: SimpleNamespace(
        ex=ex, close_only=False, unread=[], account=lambda: (45.0, {}),
    ))

    def fake_se_run(**kwargs):
        se_calls.append(kwargs["limits_only"])
        assert kwargs["built"][0].close_only is True
        assert getattr(kwargs["built"][0].ex, "_apex_close_only", False) is True
        M._save(M.RISK, {"peak": 5_000.0, "day": today, "day_start": 5_000.0, "tripped": "drawdown 99.1%"})
        return {"status": "flattened", "fills": []}

    monkeypatch.setattr(se, "run", fake_se_run)
    res = M.one_pass(env=ENV_OK, exchange=SimpleNamespace())
    assert se_calls == [True]
    assert res["status"] == "flattened"
    assert M.armed() is None  # disarmed only AFTER flattening cleanly

    # If identity_bad ALSO fails alongside funds while positions are held, disarm immediately WITHOUT cancelling stops!
    M.set_config({"flatten_keeps_stops": True})
    M.arm(M.arm_phrase(), now=NOW, check=green)
    M.set_config({"flatten_keeps_stops": False})
    xs.remember(M.STATE, ran="2026-12-02T12:00:00", resting={"BTC": {"c": "0x1"}}, failed={}, error="")
    se_calls.clear()
    stops_cancelled.clear()
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {
        "items": [
            {"key": "funds", "ok": False, "label": "Account funded ($45 < $100)"},
            {"key": "agent_approved", "ok": False, "label": "Agent revoked"},
        ],
        "account": {"equity": 45.0, "positions": {"BTC": 0.1}, "mode": "default", "unread": []},
    })
    res2 = M.one_pass(env=ENV_OK, exchange=SimpleNamespace())
    assert res2["status"] == "disarmed" and se_calls == [] and stops_cancelled == []


def test_carbon_r1_3_hx_cycle_and_watch_survive_malformed_fields_and_load_oserror(tmp_path, monkeypatch):
    class FlattenVenue(Venue):
        name = "test"
        def __init__(self, mids_d):
            self._mids = mids_d
            self.pos = {"BTC": 1.0}
            self.submitted = []
        def tradable(self): return set(self._mids)
        def mids(self): return dict(self._mids)
        def account(self): return 1_000.0, dict(self.pos)
        def submit(self, o):
            self.submitted.append(o)
            self.pos.pop(o.coin, None)
            return Fill(o.coin, True, o.qty, o.mid)

    targets = {"as_of": "2026-12-02", "binance_sleeve_perps": {"BTC": 0.5}, "hype_sleeve": {"spot_HYPE": 0.0}}

    # 1. cycle() with not px + FLATTEN + _load raising PermissionError MUST still flatten
    s1 = tmp_path / "s1"
    s1.mkdir()
    (s1 / "FLATTEN").write_text("now\n", encoding="utf-8")
    monkeypatch.setattr(hx, "_load", lambda p: (_ for _ in ()).throw(PermissionError("locked")))
    v1 = FlattenVenue({"BTC": 100.0})  # HYPE missing -> not px
    rec1 = hx.cycle(v1, hx.PaperSpot(s1), targets, s1, NOW)
    assert rec1["status"] == "flattened" and len(v1.submitted) == 1 and v1.submitted[0].reduce_only is True
    monkeypatch.undo()

    # 2. cycle() with malformed non-numeric day_start in risk.json + FLATTEN MUST not crash on OrderGate
    s2 = tmp_path / "s2"
    s2.mkdir()
    (s2 / "FLATTEN").write_text("now\n", encoding="utf-8")
    (s2 / "risk.json").write_text(json.dumps({"day": str(NOW.date()), "day_start": "corrupt", "peak": 1000.0}), encoding="utf-8")
    v2 = FlattenVenue({"BTC": 100.0, "HYPE": 40.0})
    rec2 = hx.cycle(v2, hx.PaperSpot(s2), targets, s2, NOW)
    assert rec2["status"] == "flattened" and len(v2.submitted) == 1

    # 3. watch() with malformed hedge_ref ("0", "bad", True) and spot held MUST not raise ZeroDivisionError/ValueError
    for bad_ref in ("0", "bad", True, -5.0, float("nan")):
        sw_dir = tmp_path / f"w_{abs(hash(str(bad_ref)))}"
        sw_dir.mkdir(exist_ok=True)
        (sw_dir / "risk.json").write_text(json.dumps({"peak": 1_000.0, "day": str(NOW.date()), "day_start": 1_000.0, "hedge_ref": bad_ref}), encoding="utf-8")
        v_w = SimpleNamespace(mids=lambda: {"HYPE": 40.0}, account=lambda: (800.0, {}), refresh=lambda: None)
        sp_w = SimpleNamespace(holding=lambda: 5.0, net_value=lambda px: 200.0)
        why, px_out = hx.watch(v_w, sp_w, sw_dir, NOW)
        assert why is None and px_out == 40.0


def test_carbon_r1_4_transfer_delta_usd_token_filter_self_send_dex_and_missing_address():
    me, peer = ADDR.lower(), "0x" + "b" * 40

    # Non-USDC spot tokens with usdcValue MUST be ignored (None)
    for kind in ("spotTransfer", "send"):
        for tok in ("PURR:0xc1fb593aeffbeb02f85e0308e9956a90", "HYPE", "UBTC:0x1234"):
            assert rg._transfer_delta_usd({"delta": {"type": kind, "token": tok, "amount": "9", "usdcValue": "400", "user": peer, "destination": me}}, me, True) is None

    # USDC:0x... token format accepted with amount fallback
    assert rg._transfer_delta_usd({"delta": {"type": "spotTransfer", "token": "USDC:0x6d1e7cde53ba9467b783cb7c530ce054", "amount": "125", "user": me, "destination": peer}}, me, True) == -125.0
    assert rg._transfer_delta_usd({"delta": {"type": "send", "token": "USDC:0x6d1e7cde53ba9467b783cb7c530ce054", "amount": "125", "user": peer, "destination": me}}, me, True) == 125.0

    # Self-send with sourceDex/destinationDex on non-unified vs unified
    assert rg._transfer_delta_usd({"delta": {"type": "send", "token": "USDC", "amount": "200", "user": me, "destination": me.upper(), "sourceDex": "spot", "destinationDex": ""}}, me, False) == 200.0
    assert rg._transfer_delta_usd({"delta": {"type": "send", "token": "USDC", "amount": "200", "user": me, "destination": me.upper(), "sourceDex": "", "destinationDex": "spot"}}, me, False) == -200.0
    assert rg._transfer_delta_usd({"delta": {"type": "send", "token": "USDC", "amount": "200", "user": me, "destination": me.upper(), "sourceDex": "spot", "destinationDex": "xyz"}}, me, False) == 0.0
    assert rg._transfer_delta_usd({"delta": {"type": "send", "token": "USDC", "amount": "200", "user": me, "destination": me.upper(), "sourceDex": "spot", "destinationDex": ""}}, me, True) == 0.0
    assert rg._transfer_delta_usd({"delta": {"type": "send", "token": "USDC", "amount": "200", "user": me, "destination": me.upper()}}, me, False) == 0.0

    # Addressed transfers with missing/empty address MUST return None (never unsigned amt)
    for kind in ("spotTransfer", "internalTransfer", "subAccountTransfer", "send"):
        assert rg._transfer_delta_usd({"delta": {"type": kind, "usdc": "50", "user": me, "destination": peer}}, None, True) is None
        assert rg._transfer_delta_usd({"delta": {"type": kind, "usdc": "50", "user": me, "destination": peer}}, "", False) is None


def test_carbon_r1_5_order_gate_reduces_rejects_bad_qty_bools_and_accepts_decimal(tmp_path):
    g = og.OrderGate(tmp_path, NOW, 0.15, 10_000.0, 0.03)
    g.spot_qty = 5.0

    # qty <= 0, NaN, bool rejected
    for bad_qty in (0.0, -1.0, float("nan"), float("inf"), True, False):
        assert g._reduces(Order("HYPE", -1, bad_qty, False, 40.0, "c1"), {}) is False

    # Decimal qty handled without TypeError
    assert g._reduces(Order("HYPE", -1, Decimal("5.0"), False, 40.0, "c2"), {}) is True
    assert g._reduces(Order("HYPE", -1, Decimal("5.5"), False, 40.0, "c3"), {}) is False

    # bool spot_qty / pos / passed qty rejected
    g.spot_qty = True
    assert g._reduces(Order("HYPE", -1, 1.0, False, 40.0, "c4"), {}) is False
    g.spot_qty = 5.0
    assert g._reduces(Order("HYPE", -1, 1.0, False, 40.0, "c5"), {"HYPE": True}) is False
    assert g._reduces(Order("HYPE", -1, 1.0, False, 40.0, "c6"), {}, passed=[Order("HYPE", -1, True, False, 40.0, "c0")]) is False


def test_carbon_r1_6_utf16_launcher_by_weight_readiness_exec_retry_and_ratelimit_edge(tmp_path, monkeypatch):
    # 1. UTF-16LE BOM run.ps1 template / placeholder detection vs filled
    tpl = Path(__file__).resolve().parents[1] / "scripts" / "mainnet_run.ps1.template"
    M.LAUNCHER.parent.mkdir(parents=True, exist_ok=True)
    M.LAUNCHER.write_bytes(tpl.read_text(encoding="utf-8").encode("utf-16"))
    ok, msg = M.key_in_place()
    assert ok is False and "template" in msg and "0xYOUR_" not in msg

    M.LAUNCHER.write_bytes(('$env:HL_MAINNET_ADDRESS = "0x' + 'a' * 40 + '"\n$env:HL_MAINNET_AGENT_KEY = "0x' + '9' * 64 + '"\n').encode("utf-16"))
    ok2, msg2 = M.key_in_place()
    assert ok2 is True and ("9" * 16) not in msg2

    # 2. exch_stop_by_weight with invalid exch_stop_leg_loss fails closed in readiness/stops_line/arm
    ready_cfg()
    M.set_config({"exch_stops": True, "exch_stop_by_weight": True})
    M._save(M.CONFIG, {**M.config(), "exch_stop_leg_loss": 0.05})  # outside [0.001, 0.01]
    assert M.stops_line(M.config()).startswith("on, but")
    r_items = {i["key"]: i for i in M.readiness(NOW, fake_post(), save=False)["items"]}
    assert r_items["exch_stops"]["ok"] is False
    with pytest.raises(ValueError, match="not ready"):
        M.arm(M.arm_phrase(), now=NOW, check=lambda **_: {"items": [r_items["exch_stops"]]})

    # 3. execution.py: failed forced refresh on slice k=2 does not strand next parent order k=0
    class RecoveringVenue(Venue):
        name = "test"
        def __init__(self):
            self.refreshes = 0
            self.submitted = []
        def tradable(self): return {"BTC", "ETH"}
        def mids(self):
            if self.refreshes == 2:
                raise ConnectionError("transient mids outage")
            return {"BTC": 100.0, "ETH": 50.0}
        def refresh(self):
            self.refreshes += 1
        def account(self):
            return 10_000.0, {}
        def submit(self, o):
            self.submitted.append(o)
            return Fill(o.coin, True, o.qty, o.mid)

    v_rec = RecoveringVenue()
    ex_rec = Executioner(v_rec, band=0.0, min_notional=1.0, slice_usd=100.0, pause=lambda _: None, max_mid_age_s=60.0)
    # BTC takes 3 slices (k=0 no refresh, k=1 refresh#1 OK -> refreshed_once=True, k=2 refresh#2 raises -> cur_mids={}),
    # then ETH (k=0, age < 60s) MUST retry refresh#3 because (refreshed_once and not cur_mids) and succeed!
    out_rec = ex_rec.execute(RiskDecision(True, {"BTC": 0.03, "ETH": 0.005}, cycle_id="c_rec"), 10_000.0, {}, {"BTC": 100.0, "ETH": 50.0})
    assert [o.coin for o in v_rec.submitted] == ["BTC", "BTC", "ETH"]
    assert v_rec.refreshes == 3 and out_rec["venue_skipped"] == 1

    # 4. ratelimit.py: huge int OverflowError & max_wait=NaN never spin
    monkeypatch.setattr(rl, "DIR", tmp_path)
    monkeypatch.delenv("APEX_RATELIMIT", raising=False)
    slept = []
    assert rl.acquire(10 ** 400, priority="research", bucket="b_ovf", sleep=slept.append) is False
    assert rl.acquire(10 ** 400, priority="trade", bucket="b_ovf", sleep=slept.append) is True
    rl.charge(10 ** 400, bucket="b_ovf")
    # Drain tokens below reserve, then verify max_wait=NaN returns False immediately without sleeping
    assert rl.acquire(rl.CAPACITY, priority="trade", bucket="b_nan", sleep=slept.append) is True
    assert rl.acquire(50.0, priority="research", bucket="b_nan", block=True, max_wait=float("nan"), sleep=slept.append) is False
    assert slept == []

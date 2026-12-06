"""The mainnet pilot's real path end to end: the REAL stack_exec.run on the REAL MainnetVenue (and the real one_pass, make_exchange and
signer), with only ccxt and the exchange's HTTP answers faked. No network. From the auditor's harnesses of 2026-11-18 (lane B: e2e.py,
e2e_fixed.py, e2e_repeat.py, e2e_flat.py, ctl2.py) and the review's findings C1, H1-H4, M1-M4 and the low ones. Each test here failed on
foundry/integration2 at fa6d97d."""
from __future__ import annotations

import contextlib
import json
import threading
from pathlib import Path

import pandas as pd
import pytest

from apex.desk.execution import NOT_OPENABLE, Executioner, Order
from apex.desk.risk import RiskDecision
from apex.live import dynamic
from apex.live import exch_stops as xs
from apex.live import hl_core_exec as hx
from apex.live import mainnet as M
from apex.live import stack_exec as se

ADDR = "0x" + "a" * 40
HOST = "e2e-host"
NOW = pd.Timestamp("2026-11-18 13:30")                  # a Wednesday: no weekend fade
AGENT_KEY = "0x" + "11" * 32                            # a throwaway test key: the API wallet's
OWN_KEY = "0x" + "22" * 32                              # stands for the account's own key
OTHER_KEY = "0x" + "33" * 32


def address_of(key: str) -> str:
    from eth_account import Account
    return str(Account.from_key(key).address)


AGENT = address_of(AGENT_KEY)


class Resp:
    def __init__(self, j):
        self.j = j

    def raise_for_status(self):
        pass

    def json(self):
        return self.j


class World:
    """The exchange as the loop sees it: the account (equity, positions), prices, approved agents, fills, and a ccxt stand-in that fills
    market orders by moving the positions (or half of them, with half=True). Its post answers Hyperliquid's /info bodies."""

    def __init__(self, coins=("BTC", "ETH", "HYPE", "SOL")):
        self.equity, self.pos = 5000.0, {}
        self.mids = {"BTC": "100000", "ETH": "3000", "HYPE": "40", "SOL": "150"}
        self.agents = [{"address": AGENT.lower(), "name": "apex"}]
        self.subs = None                                # the account's subAccounts answer (R-047)
        self.fills, self.sent, self.half = [], [], False
        self.account_value = None                       # None: equity; "missing": no accountValue in the answer
        self.markets = {f"{c}/USDC:USDC": {"base": c, "swap": True, "quote": "USDC"} for c in coins}
        self.urls = {"api": {"public": M.MAINNET_API, "private": M.MAINNET_API}}
        self.options = {}
        self.actions = []
        self.open_orders = []                           # the account's open orders as frontendOpenOrders lists them

    # ---- /info
    def post(self, url, json=None, timeout=None):
        assert url == M.MAINNET_API + "/info" or url == hx.HL_MAINNET_INFO, url
        t = json["type"]
        if t == "clearinghouseState" and json.get("dex"):
            return Resp({"marginSummary": {"accountValue": "0", "totalMarginUsed": "0"}, "assetPositions": []})
        if t == "allMids" and json.get("dex"):
            return Resp({})
        if t == "clearinghouseState":
            ms = {"accountValue": str(self.equity), "totalMarginUsed": "0"}
            if self.account_value == "missing":
                ms.pop("accountValue")
            return Resp({"marginSummary": ms, "assetPositions": [{"position": {"coin": c, "szi": str(q)}} for c, q in self.pos.items()]})
        if t == "userAbstraction":
            return Resp("default")
        if t == "spotClearinghouseState":
            return Resp({"balances": []})
        if t == "extraAgents":
            return Resp(self.agents)
        if t == "subAccounts":                          # R-047: null is the venue's answer for no sub-account; an Exception is raised
            if isinstance(self.subs, Exception):
                raise self.subs
            return Resp(self.subs)
        if t == "allMids":
            return Resp(self.mids)
        if t == "metaAndAssetCtxs":
            names = [] if json.get("dex") else list(self.mids)
            return Resp([{"universe": [{"name": c} for c in names]}, [{"funding": "0.00001"} for _ in names]])
        if t == "userFillsByTime":
            return Resp(list(self.fills))
        if t == "frontendOpenOrders":
            return Resp([] if json.get("dex") else list(self.open_orders))
        raise AssertionError(t)

    # ---- ccxt
    def load_markets(self):
        return self.markets

    def amount_to_precision(self, sym, q):
        return q

    def price_to_precision(self, sym, p):
        return p

    def privatePostExchange(self, request, *a, **k):
        self.actions.append(request)
        return {"status": "ok"}

    def create_order(self, sym, typ, side, amt, px, params):
        self.sent.append({"sym": sym, "side": side, "amt": amt, "reduce": params.get("reduceOnly"), "cloid": params.get("clientOrderId")})
        c = sym.split("/")[0]
        moved = amt / 2 if self.half else amt
        self.pos[c] = self.pos.get(c, 0.0) + (moved if side == "buy" else -moved)
        if abs(self.pos[c]) < 1e-12:
            del self.pos[c]
        return {"filled": amt, "average": float(self.mids[c])}


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APEX_HOST_ID", HOST)
    w = World()
    Path("state/fund/hl_shadow").mkdir(parents=True, exist_ok=True)
    targets(NOW)
    monkeypatch.setattr(dynamic, "mainnet_shares", lambda *a, **k: {"sleeves": {}, "carry": 1.0, "proposals": []})
    monkeypatch.setattr(dynamic, "throttle", lambda *a, **k: 1.0)
    monkeypatch.setattr(M, "mainnet_extras", lambda now: ({}, []))
    monkeypatch.setattr(se, "margin_modes", lambda *a, **k: {})
    monkeypatch.setattr(se, "usdc_rates", lambda *a, **k: {})
    monkeypatch.setattr(se, "weekend_of", lambda now: (now.floor("D"), False, False))
    monkeypatch.setattr(hx, "CONFIRM_S", 0)
    w.said = []
    monkeypatch.setattr(M, "_alert", w.said.append)
    M._save(M.ARMED, {"at": "now", "host": HOST})
    M.BOOK.mkdir(parents=True, exist_ok=True)
    return w


def targets(now):
    Path("state/fund/hl_shadow/stack_n_targets.json").write_text(json.dumps({"as_of": str((now - pd.Timedelta(days=1)).date()),
        "binance_sleeve_perps": {"BTC": 0.10, "ETH": -0.10, "SOL": 0.05}, "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0}}))


def run(w, now, **k):
    """The real stack_exec.run on a fresh real MainnetVenue, as one_pass calls it."""
    v = M.MainnetVenue(w, ADDR, 5000.0, w.post)
    return se.run(state=M.BOOK, now=now, built=(v, M.NoSpot(M.BOOK)), **M.run_kwargs(M.config()), **k)


# ------------------------------------------------------------------------------------------------ C1: the full pass completes
def test_c1_a_full_mainnet_pass_finishes_writes_last_run_and_the_next_pass_only_watches(world):
    """e2e.py / e2e_fixed.py: stack_exec.run read venue.s and venue.rates_fn, which MainnetVenue lacked: every full pass raised AFTER its
    orders had gone, last_run.json was never written, and every 5-minute pass traded the book again."""
    v = M.MainnetVenue(world, ADDR, 5000.0, world.post)
    assert isinstance(v.s, dict) and v.rates_fn() == {"BTC": 0.00001, "ETH": 0.00001, "HYPE": 0.00001, "SOL": 0.00001}   # mainnet's rates
    out = run(world, NOW, force=True)
    assert out["status"] == "traded" and len(world.sent) == 3 and set(world.pos) == {"BTC", "ETH", "SOL"}
    last = json.loads((M.BOOK / "last_run.json").read_text())
    assert last["status"] == "traded" and last["last_traded"] == NOW.isoformat() and last["funding_paid"] == 0.0
    assert json.loads((M.BOOK / "funding_stop.json").read_text())["ran"] == NOW.isoformat()
    world.mids.update({"BTC": "103000", "SOL": "145"})
    for k in (5, 10):                                    # e2e_repeat.py: the 5-minute passes after it
        out = run(world, NOW + pd.Timedelta(minutes=k))
        assert out["status"] == "watched"
        out = run(world, NOW + pd.Timedelta(minutes=k), limits_only=True)
        assert out["status"] == "watched"
    assert len(world.sent) == 3                          # nothing traded again
    prints = json.loads((M.BOOK / "funding_stop.json").read_text())["prints"]
    assert set(prints) == {"BTC", "ETH", "SOL"}          # the funding stop reads mainnet's rates for every held leg
    cl = [s["cloid"] for s in world.sent]
    assert len(cl) == len(set(cl)) and all(c.startswith(M.ORDER_PREFIX + xs.host_tag(HOST)) and len(c) == 34 for c in cl)


def test_c1_every_venue_attribute_stack_exec_and_hl_core_exec_read_exists_on_the_mainnet_venue(world):
    """The audit behind C1: the attributes the shared runner code reads of a venue, directly or through getattr with no default."""
    v = M.MainnetVenue(world, ADDR, 5000.0, world.post)
    for a in ("account", "mids", "tradable", "submit", "submit_many", "batches", "refresh", "name", "min_order_usd", "limit_equity", "s", "rates_fn", "openable"):
        assert hasattr(v, a), a
    v.mids()
    world.mids["BTC"] = "90000"
    v.refresh()                                          # the second look before a limit trips is a new read, not the pass's kept prices
    assert v.mids()["BTC"] == 90000.0


def test_c1_the_armed_loop_pass_runs_end_to_end_through_one_pass_and_the_real_signer(world, monkeypatch):
    """The whole of one_pass: readiness on the (fake) exchange's answers, the key checked (H1), the real make_exchange and its signer, the
    real runner on the real venue. First pass trades and records; the next passes watch."""
    ready(world, monkeypatch)
    built = []
    real = M.make_exchange
    monkeypatch.setattr(M, "make_exchange", lambda a, k: built.append(a) or real(a, k, factory=lambda cfg: world))
    env = {"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": AGENT_KEY, "APEX_HOST_ID": HOST}
    out = M.one_pass(env=env, post=world.post)
    assert out["status"] == "traded" and out["full"] is True and len(world.sent) == 3 and built == [ADDR]
    assert (M.BOOK / "last_run.json").exists() and M.armed()
    assert M.one_pass(env=env, post=world.post, limits_only=True)["status"] == "watched"
    assert M.one_pass(env=env, post=world.post)["status"] == "watched" and len(world.sent) == 3
    assert world.said == []


def ready(w, monkeypatch, agent=AGENT):
    M.set_config({"address": ADDR, "agent_address": agent})
    M._save(M.CONFIG, {**M.config(), "allow_non_unified_mode": True})     # the fake account is standard mode (W62 I-4 override)
    M.LAUNCHER.write_text("owner's", encoding="utf-8")
    monkeypatch.setattr(M, "testnet_health", lambda now, runner: (True, "ok"))
    targets(pd.Timestamp.now(tz="UTC").tz_localize(None))


# ------------------------------------------------------------------------------------------------ H1: the key is the approved API wallet's
@pytest.mark.parametrize("key,why", [(OWN_KEY, "ACCOUNT'S OWN key"), (OTHER_KEY, "not the API wallet"), ("0x1234", "not a private key")])
def test_h1_a_key_that_is_not_the_approved_api_wallets_holds_before_any_exchange_is_built(world, monkeypatch, key, why, capsys):
    ready(world, monkeypatch)
    if key == OWN_KEY:                                   # the account's own key: its address is the account the app names
        M._save(M.CONFIG, {**M.config(), "address": address_of(OWN_KEY).lower()})
        world.agents = [{"address": AGENT.lower()}]
    addr = M.config()["address"]
    monkeypatch.setattr(M, "make_exchange", lambda *a, **k: pytest.fail("an exchange was built with a key that is not the API wallet's"))
    env = {"HL_MAINNET_ADDRESS": addr, "HL_MAINNET_AGENT_KEY": key, "APEX_HOST_ID": HOST}
    for _ in range(3):
        out = M.one_pass(env=env, post=world.post)
        assert out["status"] == "held" and why in out["reason"] and M.armed()
    assert len(world.said) == 1 and why in world.said[0]                 # told once
    text = json.dumps(out) + " ".join(world.said) + capsys.readouterr().out + "".join(p.read_text(errors="ignore") for p in Path("state").rglob("*") if p.is_file())
    assert key not in text and key[2:] not in text                       # nothing of the key anywhere
    assert world.sent == []


# ------------------------------------------------------------------------------------------------ H2: retries within the hour get new ids
def test_h2_a_flatten_retried_within_the_hour_goes_out_under_new_ids(world):
    """e2e_flat.py: a flatten that filled half was retried 5 and 10 minutes later under the SAME client ids, which the exchange refuses as
    repeats: the positions stayed open for the rest of the hour."""
    run(world, NOW, force=True)
    start = dict(world.pos)
    world.half = True
    M.FLATTEN.write_text("x")
    seen = []
    for k in (5, 10, 15):
        n = len(world.sent)
        out = run(world, NOW.floor("h") + pd.Timedelta(minutes=30 + k), limits_only=True)
        assert out["status"] in ("flattened", "flatten_incomplete")
        seen.append({s["cloid"] for s in world.sent[n:]})
        assert all(s["reduce"] for s in world.sent[n:])
    assert all(seen) and not (seen[0] & seen[1]) and not (seen[1] & seen[2]) and not (seen[0] & seen[2])
    assert all(abs(q) <= abs(start[c]) / 8 * (1 + 1e-9) for c, q in world.pos.items())     # each retry took half again: an eighth left


def test_h2_the_hourly_pass_keeps_one_id_per_hour_so_a_restart_dedupes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    class V:
        name, s = "paper", {}

        def __init__(self):
            self.sent = []

        def mids(self):
            return {"HYPE": 40.0, "BTC": 100000.0}

        def account(self):
            return 1000.0, {}

        def tradable(self):
            return {"HYPE", "BTC"}

        def submit(self, o):
            from apex.desk.execution import Fill
            self.sent.append(o.cloid)
            return Fill(o.coin, True, o.qty, o.mid)

        def submit_many(self, orders):
            return [self.submit(o) for o in orders]

        def batches(self):
            return False

        def refresh(self):
            pass

    t = {"as_of": "2026-11-17", "binance_sleeve_perps": {"BTC": 0.5}, "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0}}
    ids = []
    for minute in (25, 40):
        v = V()
        st = Path(f"state/h2_{minute}")
        hx.cycle(v, hx.PaperSpot(st), t, st, NOW.floor("h") + pd.Timedelta(minutes=minute))
        ids.append(v.sent)
    assert ids[0] and ids[0] == ids[1]                   # the same hour's pass: the same ids, as designed
    lim = []
    for minute in (30, 35):
        v = V()
        st = Path(f"state/h2l_{minute}")
        r = hx.cycle(v, hx.PaperSpot(st), t, st, NOW.floor("h") + pd.Timedelta(minutes=minute), tag="-limit")
        lim.append(v.sent)
        assert r["cycle"].endswith(f"-limit-{minute}")
    assert lim[0] and not set(lim[0]) & set(lim[1])


# ------------------------------------------------------------------------------------------------ H3: one name per machine
def test_h3_the_old_shared_host_name_or_none_may_not_arm_or_run(world, monkeypatch):
    ready(world, monkeypatch)
    for bad in ("apex-server", " APEX-SERVER "):
        assert M.host_problem({"APEX_HOST_ID": bad})
        monkeypatch.setenv("APEX_HOST_ID", bad)
        item = {i["key"]: i for i in M.readiness(post=world.post, save=False)["items"]}["host"]
        assert not item["ok"] and "APEX_HOST_ID" in item["detail"]
        with pytest.raises(ValueError, match="not ready"):
            M.arm(M.arm_phrase(), post=world.post)
        M._save(M.ARMED, {"at": "now", "host": bad.strip()})
        out = M.one_pass(env={"APEX_HOST_ID": bad, "HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": AGENT_KEY}, post=lambda *a, **k: pytest.fail("read"))
        assert out["status"] == "off" and "APEX_HOST_ID" in out["reason"]
    assert len(world.said) == 2 and all("NOT RUNNING" in t for t in world.said)       # once for each name, not at every pass
    M.one_pass(env={"APEX_HOST_ID": "apex-server"}, post=lambda *a, **k: pytest.fail("read"))
    M.one_pass(env={"APEX_HOST_ID": "apex-server"}, post=lambda *a, **k: pytest.fail("read"))
    assert len(world.said) == 3
    assert M.host_problem({"APEX_HOST_ID": "tokyo-1"}) is None
    compose = (Path(__file__).resolve().parents[1] / "deploy" / "compose.yml").read_text()
    live = [l.split("#")[0] for l in compose.splitlines() if "APEX_HOST_ID:" in l.split("#")[0]]
    assert live and all("apex-server" not in l and ("${APEX_HOST_ID:?" in l or "${APEX_HOST_ID:-}" in l) for l in live)   # no shared default
    import importlib.util
    spec = importlib.util.spec_from_file_location("mainnet_start_h3", Path(__file__).resolve().parents[1] / "deploy" / "mainnet_start.py")
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    assert "APEX_HOST_ID" in guard.step({}, "apex-server", pd.Timestamp("2026-11-18", tz="UTC"))[0]


def test_h3_stops_carry_the_machine_and_a_sync_or_cancel_touches_only_this_machines_and_legacy_ones(world):
    mine, theirs = xs.stop_cloid("BTC", -1, 0.01, 80000.0), xs.stop_cloid("BTC", -1, 0.01, 80000.0, host="other-box")
    legacy = xs.LEGACY_PREFIX + "0123456789abcdef"
    assert mine != theirs and all(xs.is_stop_cloid(c) for c in (mine, theirs, legacy)) and all(len(c) == 34 for c in (mine, theirs, legacy))
    assert xs.is_own_stop(mine) and xs.is_own_stop(legacy) and not xs.is_own_stop(theirs) and mine.startswith(xs.stop_prefix(HOST))

    class Ex:
        def __init__(self):
            self.open = [{"coin": "BTC", "cloid": c, "side": "A", "sz": "0.01", "triggerPx": "80000"} for c in (mine, theirs, legacy)]
            self.cancelled = []

        def fetch_open_orders(self, s=None, since=None, limit=None, params=None):
            return [] if (params or {}).get("dex") else [{"clientOrderId": r["cloid"], "info": dict(r)} for r in self.open]

        def cancel_orders(self, ids, symbol, params):
            self.cancelled += params["clientOrderId"]
            self.open = [r for r in self.open if r["cloid"] not in params["clientOrderId"]]

        def coin_to_market_id(self, coin):
            return f"{coin}/USDC:USDC"

    from types import SimpleNamespace
    ex = Ex()
    rest, other = xs.resting(ex)
    assert {r["cloid"] for r in rest["BTC"]} == {mine, legacy} and other == 1
    out = xs.cancel_all(SimpleNamespace(ex=ex), state=M.STATE)
    assert set(ex.cancelled) == {mine, legacy} and [r["cloid"] for r in ex.open] == [theirs]       # the other machine's stop stays


def test_h3_a_fill_under_another_machines_id_halts_the_loop_and_tells_the_owner_once(world, monkeypatch):
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    env = {"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": AGENT_KEY, "APEX_HOST_ID": HOST}
    out = M.one_pass(env=env, post=world.post)
    assert out["status"] == "traded" and not M.HALT.exists() and world.said == []
    world.fills = [{"coin": "BTC", "cloid": s["cloid"], "tid": i} for i, s in enumerate(world.sent)] + [{"coin": "SOL", "tid": 9}]   # its own, and one by hand
    M.one_pass(env=env, post=world.post)
    assert not M.HALT.exists() and world.said == []
    n = len(world.sent)
    other = M.order_cloid("0x" + "6" * 32, host="the-pc")
    world.fills.append({"coin": "BTC", "cloid": other, "tid": 4})
    out = M.one_pass(env=env, post=world.post)
    assert M.HALT.exists() and "another machine" in out["halt"] and len(world.said) == 1 and "ANOTHER machine" in world.said[0]
    assert all(s["reduce"] for s in world.sent[n:])      # nothing opened after it
    M.HALT.unlink()                                      # the owner lifts it: the same fill does not halt again
    M.one_pass(env=env, post=world.post)
    assert not M.HALT.exists() and len(world.said) == 1
    world.fills.append({"coin": "BTC", "cloid": xs.stop_cloid("BTC", -1, 1.0, 1.0, host="the-pc"), "tid": 5})     # another machine's stop fired
    M.one_pass(env=env, post=world.post)
    assert M.HALT.exists() and len(world.said) == 2


# ------------------------------------------------------------------------------------------------ H4: the app's mainnet HALT and FLATTEN
def test_h4_the_apps_mainnet_halt_and_flatten_set_and_lift_their_files(tmp_path, monkeypatch):
    """ctl2.py: controls.execute("mainnet.halt") raised ValueError (a relative path into relative_to(D.ROOT)) and was not audited."""
    from apex.app import controls as C
    from apex.app import data as D
    root = tmp_path / "checkout"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(parents=True)
    monkeypatch.chdir(elsewhere)                          # the app's working folder need not be the checkout
    monkeypatch.setattr(D, "ROOT", root)
    monkeypatch.setattr(D, "APP", root / "state" / "app")
    monkeypatch.setattr(C, "AUDIT", root / "state" / "app" / "audit.jsonl")
    r = C.execute("mainnet.halt", {"value": True}, client="test")
    assert r["ok"] and (root / "state/mainnet/HALT").exists() and r["result"]["file"].replace("\\", "/") == "state/mainnet/HALT"
    assert C.execute("mainnet.halt", {"value": False}, client="test")["ok"] and not (root / "state/mainnet/HALT").exists()
    r = C.execute("mainnet.flatten", {"value": True, "confirm": "FLATTEN MAINNET"}, client="test")
    assert r["ok"] and (root / "state/mainnet/book/FLATTEN").exists()
    assert C.execute("mainnet.flatten", {"value": False}, client="test")["ok"] and not (root / "state/mainnet/book/FLATTEN").exists()
    assert len(C.AUDIT.read_text().splitlines()) == 4 and not (elsewhere / "state").exists()


# ------------------------------------------------------------------------------------------------ M1: HALT keeps the limits running
def test_m1_under_halt_a_limit_trip_still_flattens_and_nothing_opens(world, monkeypatch):
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    env = {"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": AGENT_KEY, "APEX_HOST_ID": HOST}
    M.one_pass(env=env, post=world.post)
    assert len(world.pos) == 3
    M.HALT.write_text("x")
    n = len(world.sent)
    out = M.one_pass(env=env, post=world.post)            # a full pass asked for: under HALT only the limits run
    assert out["full"] is False and "HALT" in out["halt"] and world.sent[n:] == []
    world.equity = 4400.0                                 # a 12 % fall while halted
    out = M.one_pass(env=env, post=world.post, limits_only=True)
    assert out["status"] == "flattened" and world.pos == {} and all(s["reduce"] for s in world.sent[n:]) and len(world.sent) > n
    v = M.MainnetVenue(world, ADDR, 5000.0, world.post)
    f = v.submit(Order("BTC", 1, 0.001, False, 100000.0, "0x9"))
    assert not f.ok and "HALT" in f.error                 # an opening order is refused under HALT
    world.pos["BTC"] = 0.01
    assert v.submit(Order("BTC", -1, 0.01, True, 100000.0, "0xa")).ok      # a reduction goes


def test_m1_flatten_goes_before_halt(world, monkeypatch):
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    env = {"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": AGENT_KEY, "APEX_HOST_ID": HOST}
    M.one_pass(env=env, post=world.post)
    M.HALT.write_text("x")
    M.FLATTEN.write_text("x")
    out = M.one_pass(env=env, post=world.post, limits_only=True)
    assert out["status"] == "flattened" and world.pos == {}


# ------------------------------------------------------------------------------------------------ M2: passing faults hold, never disarm
@pytest.mark.parametrize("fault", ["no_account_value", "zero_equity_with_positions", "no_agents", "shares_raise"])
def test_m2_an_unreadable_answer_holds_and_alerts_after_15_minutes_instead_of_disarming(world, monkeypatch, fault):
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    env = {"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": AGENT_KEY, "APEX_HOST_ID": HOST}
    M.one_pass(env=env, post=world.post)
    assert len(world.pos) == 3
    if fault == "no_account_value":
        world.account_value = "missing"
    elif fault == "zero_equity_with_positions":
        world.equity = 0.0
    elif fault == "no_agents":
        world.agents = []
    else:
        monkeypatch.setattr(dynamic, "mainnet_shares", lambda *a, **k: (_ for _ in ()).throw(OSError("approved.json locked")))
    for _ in range(2):
        out = M.one_pass(env=env, post=world.post)
        assert M.armed() and out["status"] in ("held", "watched") and world.said == []
    h = M._load(M.HELD)
    M._save(M.HELD, {**h, "since": str(pd.Timestamp(h["since"]) - pd.Timedelta(minutes=20))})
    M.one_pass(env=env, post=world.post)
    assert M.armed() and len(world.said) == 1 and "holding" in world.said[0]
    world.agents = [{"address": "0x" + "9" * 40}]          # a list that names other wallets is a real answer: that does disarm
    world.account_value, world.equity = None, 5000.0
    monkeypatch.setattr(dynamic, "mainnet_shares", lambda *a, **k: {"sleeves": {}, "carry": 1.0, "proposals": []})
    assert M.one_pass(env=env, post=world.post)["status"] == "disarmed"


def test_m2_a_readiness_line_warns_when_the_api_wallet_expires_within_14_days(world, monkeypatch):
    ready(world, monkeypatch)
    now = pd.Timestamp("2026-11-18 12:00")
    line = lambda: {i["key"]: i for i in M.readiness(now, world.post, save=False)["items"]}["agent_expiry"]
    assert line()["ok"] and "did not say" in line()["detail"]
    world.agents = [{"address": AGENT.lower(), "validUntil": int((now + pd.Timedelta(days=60)).timestamp() * 1000)}]
    assert line()["ok"] and "WARNING" not in line()["detail"]
    world.agents = [{"address": AGENT.lower(), "validUntil": int((now + pd.Timedelta(days=9)).timestamp() * 1000)}]
    assert line()["ok"] and "WARNING" in line()["detail"] and "9.0 days" in line()["detail"]
    world.agents = [{"address": AGENT.lower(), "validUntil": int((now - pd.Timedelta(days=1)).timestamp() * 1000)}]
    assert "EXPIRED" in line()["detail"]


# ------------------------------------------------------------------------------------------------ M3: its own lock, a late full pass
@contextlib.contextmanager
def held_lock(path):
    """A real se.state_lock on path, held by another thread for the block. Writing the token file no longer fakes a held lock once the
    lock is the OS's (<lock>.os.lock, lane A fd17cce); a thread's own open of the lock file conflicts as another process's would."""
    import threading
    got, done = threading.Event(), threading.Event()

    def hold():
        with se.state_lock(wait_s=5.0, path=path):
            got.set()
            done.wait(30)
    t = threading.Thread(target=hold, daemon=True)
    t.start()
    assert got.wait(10), "the lock could not be taken for the test"
    try:
        yield
    finally:
        done.set()
        t.join(10)


def test_m3_the_mainnet_pass_does_not_wait_on_the_testnet_runners_lock(world, monkeypatch):
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    monkeypatch.setattr(se, "LOCK_WAIT_S", 0.0)
    se.LOCK.parent.mkdir(parents=True, exist_ok=True)
    env = {"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": AGENT_KEY, "APEX_HOST_ID": HOST}
    with held_lock(se.LOCK):                             # the testnet runners' lock is held
        assert M.one_pass(env=env, post=world.post)["status"] == "traded"
    monkeypatch.setattr(M, "LOCK_WAIT_S", 0.0)
    with held_lock(M.LOCK):                              # another mainnet pass holds the mainnet book's own
        with pytest.raises(se.Locked):
            M.one_pass(env=env, post=world.post)


def test_m3_the_full_pass_is_the_first_look_at_or_after_25_with_none_yet_that_hour(world, monkeypatch):
    t = pd.Timestamp("2026-11-18 13:00", tz="UTC")
    assert not M.full_due(t + pd.Timedelta(minutes=24))
    assert M.full_due(t + pd.Timedelta(minutes=31))      # the :25 look ran late: until 2026-11-18 the hour had no full pass
    M.mark_full(t + pd.Timedelta(minutes=31))
    assert not M.full_due(t + pd.Timedelta(minutes=35)) and not M.full_due(t + pd.Timedelta(minutes=55))
    assert M.full_due(t + pd.Timedelta(minutes=85))
    seen = []
    monkeypatch.setattr(M, "full_due", lambda now: True)
    monkeypatch.setattr(M, "one_pass", lambda **k: seen.append(k["limits_only"]) or {"status": "off", "full": True})
    from apex import singleton
    monkeypatch.setattr(singleton, "ROOT", Path.cwd())
    M.FULL_PASS.unlink()
    results = iter([{"status": "held"}, {"status": "watched", "full": False}, {"status": "off", "full": True}])     # held, then limits only, then full
    monkeypatch.setattr(M, "one_pass", lambda **k: seen.append(k["limits_only"]) or next(results))
    marks = []
    real_mark = M.mark_full
    monkeypatch.setattr(M, "mark_full", lambda now: marks.append(len(seen)) or real_mark(now))
    monkeypatch.setattr(M.time, "sleep", lambda s: None)
    assert M.main(["--loop"]) == 1 and seen == [False, False, False] and marks == [3] and M.FULL_PASS.exists()      # counted only once it ran


# ------------------------------------------------------------------------------------------------ M4: what may open
def test_m4_isolated_only_and_delisted_markets_never_open_and_what_is_held_can_always_be_reduced(world, monkeypatch):
    world.markets["ISO/USDC:USDC"] = {"base": "ISO", "swap": True, "quote": "USDC", "info": {"onlyIsolated": True}}
    world.markets["OLD/USDC:USDC"] = {"base": "OLD", "swap": True, "quote": "USDC", "active": False}
    world.markets["NOX/USDC:USDC"] = {"base": "NOX", "swap": True, "quote": "USDC"}
    world.mids.update({"ISO": "10", "OLD": "5", "NOX": "2"})
    modes = {"NOX": {"mode": "noCross", "lev": 3, "delisted": False}, "BTC": {"mode": "cross", "lev": 40, "delisted": False}}
    v = M.MainnetVenue(world, ADDR, 5000.0, world.post, modes=modes)
    assert v.openable() == {"BTC", "ETH", "HYPE", "SOL"}
    world.pos = {"OLD": 100.0, "ISO": 50.0}
    v.account()
    assert {"OLD", "ISO"} <= v.tradable() and "NOX" not in v.tradable()
    d = RiskDecision(True, {"OLD": 0.0, "ISO": 0.2, "NOX": 0.1, "BTC": 0.1}, cycle_id="m4")
    res = Executioner(v, band=0.003, min_notional=10.0).execute(d, 5000.0, v.account()[1], v.mids())
    sent = {(o["coin"], o["reduce_only"]) for o in res["orders"]}
    assert ("OLD", True) in sent and ("BTC", False) in sent and not any(c in ("ISO", "NOX") for c, _ in sent)
    assert res["skipped"]["ISO"].startswith(NOT_OPENABLE) and res["failed"] == 0
    M._save(M.ARMED, {"at": "now", "host": HOST})
    assert not v.submit(Order("NOX", 1, 10.0, False, 2.0, "0x1")).ok      # and the venue itself refuses one
    world.pos["ISO"] = 50.0
    d = RiskDecision(True, {"ISO": -0.1}, cycle_id="m4b")                  # a flip: closed, not opened the other way
    res = Executioner(v, band=0.003, min_notional=10.0).execute(d, 5000.0, {"ISO": 50.0}, v.mids())
    assert [(o["coin"], o["reduce_only"]) for o in res["orders"]] == [("ISO", True)]


def test_m4_the_margin_in_use_is_the_whole_accounts_not_cross_only():
    def post(url, json=None, timeout=None):
        t = json["type"]
        if t == "clearinghouseState":
            return Resp({"marginSummary": {"accountValue": "1000", "totalMarginUsed": "400"}, "crossMarginSummary": {"accountValue": "800", "totalMarginUsed": "100"},
                         "assetPositions": [{"position": {"coin": "BTC", "szi": "0.01"}}]})
        return Resp({"userAbstraction": "default", "spotClearinghouseState": {"balances": []}, "extraAgents": []}[t])
    assert M.account_read(ADDR, post)["margin_used"] == 800.0         # 400 on Hyperliquid's own perps, 400 on the builder dex (same fake)


# ------------------------------------------------------------------------------------------------ the low ones
def test_low_readiness_written_by_two_writers_at_once_never_fails(world):
    errs = []

    def writer(k):
        for i in range(150):
            try:
                M._save(M.READY, {"by": k, "i": i, "pad": "x" * 2000})
            except Exception as e:                       # the shared .tmp name: one writer moved the other's file away
                errs.append(type(e).__name__)
    ts = [threading.Thread(target=writer, args=(k,)) for k in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert errs == [] and json.loads(M.READY.read_text())["i"] == 149 and not list(M.STATE.glob("*.tmp"))


def test_low_the_evidence_backup_never_copies_a_launcher_an_env_file_or_a_key_whatever_it_is_called():
    import importlib.util
    spec = importlib.util.spec_from_file_location("evidence_backup_low", Path(__file__).resolve().parents[1] / "scripts" / "evidence_backup.py")
    eb = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(eb)
    for bad in ("mainnet/run.ps1", "mainnet/run.ps1.bak", "mainnet/old_run.ps1.txt", "mainnet/mainnet.env.old", "x/.env.local", "x/prod.env.bak",
                "x/server.key", "x/cert.pem", "x/agent.KEY"):
        assert not eb.wanted(Path(bad)), bad
    for good in ("mainnet/book/journal.jsonl", "fund/hl_shadow/stack_n_targets.json", "mainnet/readiness.json"):
        assert eb.wanted(Path(good)), good


# ================================================================================================ the independent review of 3ddc1b8
def env_ok():
    return {"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": AGENT_KEY, "APEX_HOST_ID": HOST}


def armed_at(when: pd.Timestamp):
    M._save(M.ARMED, {"at": when.tz_localize("UTC").isoformat(), "host": HOST})


def ms(t: pd.Timestamp) -> int:
    return int(t.tz_localize("UTC").timestamp() * 1000)


def test_r1_fills_from_before_this_machine_was_armed_never_halt_it(world, monkeypatch):
    """A move: the PC traded the account an hour ago, then the server armed. Its fills are history, not another loop."""
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    armed_at(now - pd.Timedelta(minutes=10))
    world.fills = [{"cloid": M.order_cloid("0xpc", host="DESKTOP-PC"), "coin": "BTC", "time": ms(now - pd.Timedelta(hours=1)), "tid": 1},
                   {"cloid": "0x" + "8" * 32, "coin": "ETH", "time": ms(now - pd.Timedelta(minutes=30)), "tid": 2}]
    out = M.one_pass(env=env_ok(), post=world.post)
    assert out["full"] is True and not M.HALT.exists() and world.said == []
    world.fills.append({"cloid": M.order_cloid("0xpc2", host="DESKTOP-PC"), "coin": "BTC", "time": ms(now + pd.Timedelta(seconds=1)), "tid": 3})
    M.one_pass(env=env_ok(), post=world.post)                                     # but the PC trading AFTER the server armed does halt it
    assert M.HALT.exists() and len(world.said) == 1


def test_r2_another_machines_stops_resting_block_arming_and_the_armed_loop_tells_the_owner(world, monkeypatch):
    ready(world, monkeypatch)
    item = lambda: {i["key"]: i for i in M.readiness(post=world.post, save=False)["items"]}["foreign_stops"]
    assert item()["ok"]
    world.open_orders = [{"coin": "BTC", "cloid": xs.stop_cloid("BTC", -1, 0.01, 80000.0, host="DESKTOP-PC")},
                         {"coin": "ETH", "cloid": xs.stop_cloid("ETH", 1, 1.0, 3600.0)}]           # the second is this machine's own
    it = item()
    assert not it["ok"] and not it.get("soft") and "BTC" in it["detail"] and "ETH" not in it["detail"]
    with pytest.raises(ValueError, match="not ready.*other machine"):
        M.arm(M.arm_phrase(), post=world.post)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    for _ in range(2):
        out = M.one_pass(env=env_ok(), post=world.post)                          # armed already: it runs, and says so once
        assert out["status"] == "traded" or out["status"] == "watched"
    assert M.armed() and len(world.said) == 1 and "another machine" in world.said[0]
    world.open_orders = None                                                      # unreadable: not green either, but soft
    world.post_orig = world.post
    monkeypatch.setattr(world, "post", lambda url, json=None, timeout=None: (_ for _ in ()).throw(OSError("x")) if json["type"] == "frontendOpenOrders" else world.post_orig(url, json, timeout))
    items = {i["key"]: i for i in M.readiness(post=world.post, save=False)["items"]}
    it = items["open_orders"]                                                     # its own line and to-do, not "another machine's stops"
    assert "foreign_stops" not in items and not it["ok"] and it.get("soft") and "check again" in it["label"] and "check again" in it["todo"].lower()


def test_r3_a_loop_on_the_old_code_is_seen_by_ids_this_machine_never_sent(world, monkeypatch):
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    from apex.desk.execution import _cloid
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    armed_at(now - pd.Timedelta(hours=2))
    old = _cloid("hlcore-2026-11-17-2026111813", "BTC", "add")                   # untagged, as the old code sends
    world.fills = [{"cloid": old, "coin": "BTC", "time": ms(now - pd.Timedelta(hours=1)), "tid": 1}]
    M.one_pass(env=env_ok(), post=world.post)                                     # the record begins now: what filled before it is history
    assert not M.HALT.exists() and M.SENT.exists() and len(M.sent_record()[0]) == 3
    later = ms(pd.Timestamp.now(tz="UTC").tz_localize(None)) + 1000
    world.fills = ([{"cloid": s["cloid"], "coin": "BTC", "time": later, "tid": 10 + i} for i, s in enumerate(world.sent)]       # its own
                   + [{"coin": "SOL", "time": later, "tid": 20}])                                                             # by hand
    M.one_pass(env=env_ok(), post=world.post)
    assert not M.HALT.exists() and world.said == []
    world.fills.append({"cloid": xs.LEGACY_PREFIX + "0" * 16, "coin": "ETH", "time": later, "tid": 30})        # an old loop's stop fired
    M.one_pass(env=env_ok(), post=world.post)
    assert M.HALT.exists() and len(world.said) == 1 and "did not send" in world.said[0]
    M.HALT.unlink()
    world.fills.append({"cloid": old, "coin": "BTC", "time": later, "tid": 31})                                  # an old loop's order
    M.one_pass(env=env_ok(), post=world.post)
    assert M.HALT.exists() and len(world.said) == 2


def test_r3_an_order_that_cannot_be_recorded_is_not_sent(world, monkeypatch):
    v = M.MainnetVenue(world, ADDR, 5000.0, world.post)
    monkeypatch.setattr(M, "record_sent", lambda cid: (_ for _ in ()).throw(OSError("disk full")))
    f = v.submit(Order("BTC", 1, 0.001, False, 100000.0, "0x9"))
    assert not f.ok and world.sent == []


def test_r4_an_unnamed_container_may_not_run(world, monkeypatch, tmp_path):
    marker = tmp_path / "dockerenv"
    monkeypatch.setattr(M, "DOCKERENV", marker)
    assert M.host_problem({}) is None                                             # the PC: its hostname is its name
    marker.write_text("")
    for env in ({}, {"APEX_HOST_ID": "  "}):
        assert "set APEX_HOST_ID" in M.host_problem(env)
    assert M.host_problem({"APEX_HOST_ID": "tokyo-1"}) is None
    import importlib.util
    spec = importlib.util.spec_from_file_location("mainnet_start_r4", Path(__file__).resolve().parents[1] / "deploy" / "mainnet_start.py")
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    assert "set APEX_HOST_ID" in guard.step({}, "a1b2c3d4e5f6", pd.Timestamp("2026-11-18", tz="UTC"))[0]
    out = M.one_pass(env={"HL_MAINNET_ADDRESS": ADDR}, post=lambda *a, **k: pytest.fail("read"))
    assert out["status"] == "off" and "set APEX_HOST_ID" in out["reason"]


def test_r5_the_loop_takes_over_a_lock_left_by_a_killed_pass_releases_it_on_sigterm_and_alerts_once_when_locked(world, monkeypatch):
    import signal
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    monkeypatch.setattr(M, "LOCK_WAIT_S", 0.0)
    with held_lock(M.LOCK):                                                       # held while two passes look
        for _ in range(2):
            with pytest.raises(se.Locked):
                M.one_pass(env=env_ok(), post=world.post)
    assert len(world.said) == 1 and ".lock" in world.said[0]                      # told, once
    M.LOCK.write_text("7 1.0")                                                    # a pass killed mid-way: its finally never ran
    handlers = {}
    monkeypatch.setattr(signal, "signal", lambda sig, fn: handlers.__setitem__(sig, fn))
    from apex import singleton
    monkeypatch.setattr(singleton, "ROOT", Path.cwd())
    monkeypatch.setattr(M, "one_pass", lambda **k: (M.LOCK.exists() and pytest.fail("the stale lock was not taken over")) or {"status": "off"})
    assert M.main(["--loop"]) == 1
    assert signal.SIGTERM in handlers
    M.LOCK.write_text("mine")
    with pytest.raises(SystemExit):
        handlers[signal.SIGTERM](signal.SIGTERM, None)
    assert not M.LOCK.exists()
    monkeypatch.undo()


def test_r6_under_halt_openings_are_planned_out_not_sent_and_refused(world):
    M.HALT.write_text("x")
    v = M.MainnetVenue(world, ADDR, 5000.0, world.post)
    assert v.openable() == set() and {"BTC", "ETH"} <= v.tradable() | {"BTC", "ETH"}
    world.pos = {"ETH": -1.0}
    v.account()
    d = RiskDecision(True, {"BTC": 0.1, "ETH": 0.0}, cycle_id="r6")
    res = Executioner(v, band=0.003, min_notional=10.0).execute(d, 5000.0, v.account()[1], v.mids())
    assert [(o["coin"], o["reduce_only"]) for o in res["orders"]] == [("ETH", True)] and res["failed"] == 0
    assert res["skipped"]["BTC"].startswith(NOT_OPENABLE)


def test_r7_under_halt_with_a_flatten_the_stops_come_off_before_and_are_synced_after(world, monkeypatch):
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    M.set_config({"exch_stops": True, "flatten_keeps_stops": False})      # the switch off (on by default since R-017)
    events = []
    world.open = []

    def fetch_open_orders(symbol=None, since=None, limit=None, params=None):
        return [] if (params or {}).get("dex") else [{"clientOrderId": r["cloid"], "info": dict(r)} for r in world.open]

    def cancel_orders(ids, symbol, params):
        events.append("cancel")
        world.open = [r for r in world.open if r["cloid"] not in params["clientOrderId"]]
    real_create = world.create_order

    def create_order(sym, typ, side, amt, px, params):
        if "stopLossPrice" in params:
            events.append("stop")
            world.open.append({"coin": sym.split("/")[0], "cloid": params["clientOrderId"], "side": "B" if side == "buy" else "A", "sz": str(amt), "triggerPx": str(px)})
            return {"status": "waitingForTrigger"}
        events.append("order")
        return real_create(sym, typ, side, amt, px, params)
    world.fetch_open_orders, world.cancel_orders, world.create_order = fetch_open_orders, cancel_orders, create_order
    M.one_pass(env=env_ok(), post=world.post)
    assert len(world.open) == 3
    M.HALT.write_text("x")
    del events[:]
    M.one_pass(env=env_ok(), post=world.post, limits_only=True)                  # HALT alone: what rests stays
    assert events == [] and len(world.open) == 3
    M.FLATTEN.write_text("x")
    out = M.one_pass(env=env_ok(), post=world.post, limits_only=True)
    assert out["status"] == "flattened" and world.pos == {} and world.open == [] and events.index("cancel") < events.index("order")
    assert "stop" not in events


def test_r8_an_expired_api_wallet_is_red_and_holds_the_loop_one_about_to_expire_is_amber(world, monkeypatch):
    ready(world, monkeypatch)
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    item = lambda: {i["key"]: i for i in M.readiness(post=world.post, save=False)["items"]}["agent_expiry"]
    world.agents = [{"address": AGENT.lower(), "validUntil": ms(now + pd.Timedelta(days=5))}]
    assert item()["ok"] and item().get("warn") is True
    world.agents = [{"address": AGENT.lower(), "validUntil": ms(now - pd.Timedelta(hours=1))}]
    assert not item()["ok"] and item()["soft"] and "EXPIRED" in item()["detail"]
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    out = M.one_pass(env=env_ok(), post=world.post)
    assert M.armed() and out["full"] is False and "EXPIRED" in out["held"] and world.sent == []


def test_r9_the_runners_shared_files_are_written_through_their_own_temporary_names(tmp_path):
    p = tmp_path / "margin_modes.json"
    errs = []

    def writer(k):
        for i in range(150):
            try:
                hx._save(p, {"by": k, "i": i, "pad": "x" * 2000})
            except Exception as e:
                errs.append(type(e).__name__)
    ts = [threading.Thread(target=writer, args=(k,)) for k in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert errs == [] and json.loads(p.read_text())["i"] == 149 and not list(tmp_path.glob("*.tmp"))


def test_r10_a_builder_market_must_also_pass_the_isolated_and_delisted_checks(world):
    world.markets["XYZ-CL/USDC:USDC"] = {"base": "XYZ-CL", "swap": True, "quote": "USDC", "info": {"name": "xyz:CL"}}
    world.markets["XYZ-OLD/USDC:USDC"] = {"base": "XYZ-OLD", "swap": True, "quote": "USDC", "info": {"name": "xyz:OLD", "isDelisted": True}}
    world.markets["XYZ-ISO/USDC:USDC"] = {"base": "XYZ-ISO", "swap": True, "quote": "USDC", "info": {"name": "xyz:ISO"}}
    world.coin_to_market_id = lambda c: f"XYZ-{c.split(':')[1]}/USDC:USDC" if ":" in c else f"{c}/USDC:USDC"
    v = M.MainnetVenue(world, ADDR, 5000.0, world.post, builder={"xyz:CL", "xyz:OLD", "xyz:ISO"},
                       modes={"xyz:ISO": {"mode": "strictIsolated", "lev": 10, "delisted": False}})
    assert v.openable() >= {"xyz:CL"} and not v.openable() & {"xyz:OLD", "xyz:ISO", "XYZ-CL"}
    plain = M.MainnetVenue(world, ADDR, 5000.0, world.post, modes={})
    assert not {c for c in plain.openable() if "xyz" in c.lower()}               # a builder market opens only when allowed


def test_r11_k_prefixed_coins_use_hyperliquids_own_names(world):
    world.markets["KPEPE/USDC:USDC"] = {"base": "KPEPE", "swap": True, "quote": "USDC", "info": {"name": "kPEPE"}}
    world.mids["kPEPE"] = "0.01"
    v = M.MainnetVenue(world, ADDR, 5000.0, world.post, modes={})
    assert "kPEPE" in v.openable() and "KPEPE" not in v.openable()


def test_e1_the_owner_hears_of_a_pass_that_stopped_or_held_on_a_fault_once(world):
    said = world.said
    M._tell_owner({"status": "error", "notes": ["cycle stopped part way: KeyError: 'x'. Retried next hour"]})
    M._tell_owner({"status": "error", "notes": ["cycle stopped part way: KeyError: 'x'. Retried next hour"]})
    assert len(said) == 1 and "did not complete" in said[0] and "KeyError" in said[0]
    M._tell_owner({"status": "exited", "fault": "TARGETS NOT BUILT, held with reductions only (none due): added sleeves: OSError"})
    assert len(said) == 2 and "TARGETS NOT BUILT" in said[1]
    M._tell_owner({"status": "watched"})
    M._tell_owner({"status": "error"})
    assert len(said) == 3


def test_e2_the_mainnet_carry_takes_the_passs_equity_for_its_own_book_only(world, monkeypatch):
    seen = []
    monkeypatch.setattr(dynamic, "mainnet_shares", lambda *a, **k: {"sleeves": {}, "carry": 1.0, "proposals": []})

    def throttle(state=None, equity=None):
        seen.append(equity)
        return 0.5 if equity is not None else 1.0
    monkeypatch.setattr(dynamic, "throttle", throttle)
    assert M.mainnet_carry(NOW, equity=4000.0, book=M.BOOK)[0] == 0.5 and seen[-1] == 4000.0
    assert M.mainnet_carry(NOW, equity=4000.0, book=Path("state/other"))[0] == 1.0 and seen[-1] is None
    assert M.mainnet_carry(NOW)[0] == 1.0
    monkeypatch.setattr(dynamic, "throttle", lambda state=None: 0.8)              # a throttle from before it took the equity
    assert M.mainnet_carry(NOW, equity=4000.0, book=M.BOOK)[0] == 0.8
    import inspect
    ps = inspect.signature(M.mainnet_carry).parameters                            # what the engine lane's _carry_kw looks for
    assert {"equity", "book", "state"} <= set(ps) and ps["state"].default == M.BOOK

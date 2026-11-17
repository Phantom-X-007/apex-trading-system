"""The mainnet copy (HL_EDGE section 78): disarmed by default, arming only when ready, a signer that can only order, a capped book."""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from apex.desk.execution import Order
from apex.live import mainnet as M

ADDR = "0x" + "a" * 40
AGENT = "0x" + "b" * 40
NOW = pd.Timestamp("2026-11-16 09:00")


@pytest.fixture(autouse=True)
def here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)                      # every state path is relative: each test gets its own state/
    return tmp_path


class Resp:
    def __init__(self, j):
        self.j = j

    def raise_for_status(self):
        pass

    def json(self):
        return self.j


def fake_post(equity=1000.0, positions=None, mode="default", agents=(AGENT,), mids=None, builder=None, spot=None, builder_mids=None):
    def post(url, json=None, timeout=None):
        t = json["type"]
        if t == "clearinghouseState" and json.get("dex"):          # the builder dex: its own positions, nothing else of meaning
            assert json["dex"] == "xyz"
            return Resp({"marginSummary": {"accountValue": "0", "totalMarginUsed": "0"},
                         "assetPositions": [{"position": {"coin": c, "szi": str(q)}} for c, q in (builder or {}).items()]})
        if t == "allMids" and json.get("dex"):
            return Resp(builder_mids or {})
        if t == "spotClearinghouseState" and spot is not None:
            return Resp({"balances": [{"coin": "USDC", "total": str(spot), "hold": "0"}]})
        if t == "clearinghouseState":
            return Resp({"marginSummary": {"accountValue": str(equity), "totalMarginUsed": "0"},
                         "assetPositions": [{"position": {"coin": c, "szi": str(q)}} for c, q in (positions or {}).items()]})
        if t == "userAbstraction":
            return Resp(mode)
        if t == "spotClearinghouseState":
            return Resp({"balances": []})
        if t == "extraAgents":
            return Resp([{"address": a, "name": "apex"} for a in agents])
        if t == "allMids":
            return Resp(mids or {"BTC": "100000"})
        raise AssertionError(t)
    return post


def test_config_takes_only_addresses_and_a_cap_within_the_hard_cap():
    c = M.set_config({"address": ADDR, "agent_address": AGENT, "cap_usd": 2500})
    assert c["cap_usd"] == 2500 and c["max_dd"] == 0.10 and c["max_day"] == 0.03 and c["hedge"] is False
    with pytest.raises(ValueError):
        M.set_config({"cap_usd": 6000})
    with pytest.raises(ValueError):
        M.set_config({"max_dd": 0.5})
    with pytest.raises(ValueError):
        M.set_config({"agent_address": ADDR})         # the account's own key can withdraw
    with pytest.raises(ValueError):
        M.set_config({"address": "0x123"})


def ready_cfg():
    M.set_config({"address": ADDR, "agent_address": AGENT})
    M.LAUNCHER.parent.mkdir(parents=True, exist_ok=True)
    M.LAUNCHER.write_text("owner's", encoding="utf-8")


def test_readiness_reads_the_account_publicly_and_names_each_gap(monkeypatch):
    ready_cfg()
    r = M.readiness(NOW, fake_post(positions={"ETH": 1.0}, agents=()), save=False)
    items = {i["key"]: i for i in r["items"]}
    assert items["account"]["ok"] and items["mode"]["ok"] and items["funds"]["ok"]
    assert not items["agent_approved"]["ok"] and not items["flat_start"]["ok"] and not items["testnet"]["ok"] and not items["armed"]["ok"]
    assert not r["ready"]
    assert items["within_cap"]["ok"]
    over = {i["key"]: i for i in M.readiness(NOW, fake_post(equity=6000.0), save=False)["items"]}["within_cap"]
    assert not over["ok"] and "stops" in over["detail"]                             # money above the cap is outside the stops
    r = M.readiness(NOW, fake_post(mode="portfolioMargin"), save=False)             # a mode nobody has measured: not accepted
    assert not {i["key"]: i for i in r["items"]}["mode"]["ok"]
    r = M.readiness(NOW, fake_post(mode="unifiedAccount"), save=False)              # unified with no spot dollars behind the perp value: unread
    items = {i["key"]: i for i in r["items"]}
    assert not items["account"]["ok"] and "mode" not in items


def test_arming_needs_the_exact_phrase_and_everything_else_green():
    ready_cfg()
    green = lambda now=None, post=None, cfg=None: {"items": [{"key": "armed", "ok": False, "label": "x"}, {"key": "limits", "ok": True, "label": "y"}]}
    red = lambda now=None, post=None, cfg=None: {"items": [{"key": "testnet", "ok": False, "label": "testnet copy"}]}
    with pytest.raises(ValueError, match="type ARM MAINNET"):
        M.arm("ARM MAINNET", check=green)
    with pytest.raises(ValueError, match="not ready"):
        M.arm(M.arm_phrase(), check=red)
    assert M.armed() is None
    rec = M.arm(M.arm_phrase(), now=NOW, check=green)
    assert M.armed()["cap_usd"] == 5000.0 and rec["runner"] == "stack_combo"
    M.set_config({"cap_usd": 1000})                  # a new cap disarms: the owner arms again at the new figure
    assert M.armed() is None and list(Path("state/mainnet").glob("ARMED.disarmed_*"))


class FakeEx:
    def __init__(self, url=M.MAINNET_API, sandbox=False, resp=None):
        self.urls = {"api": {"public": url, "private": url}}
        self.options = {"sandboxMode": sandbox}
        self.sent, self.resp = [], resp or {"filled": 1.0, "average": 100000.0}
        self.markets = {"BTC/USDC:USDC": {}}

    def privatePostExchange(self, request, *a, **k):
        self.sent.append(request)
        return {"status": "ok"}

    def load_markets(self):
        return self.markets

    def amount_to_precision(self, sym, q):
        return q

    def price_to_precision(self, sym, p):
        return p

    def create_order(self, *a, **k):
        self.sent.append(a)
        return self.resp


def test_the_signer_sends_only_orders_and_cancels_and_only_when_armed():
    ex = M.make_exchange(ADDR, "key", factory=lambda cfg: FakeEx())
    with pytest.raises(RuntimeError, match="not armed"):
        ex.privatePostExchange({"action": {"type": "order"}})
    M._save(M.ARMED, {"at": "now"})
    ex.privatePostExchange({"action": {"type": "order"}})
    ex.privatePostExchange({"action": {"type": "cancelByCloid"}})
    for kind in ("withdraw3", "usdClassTransfer", "usdSend", "approveAgent", "spotSend"):
        with pytest.raises(RuntimeError, match="refusing"):
            ex.privatePostExchange({"action": {"type": kind}})
    with pytest.raises(RuntimeError, match="mainnet"):
        M.make_exchange(ADDR, "key", factory=lambda cfg: FakeEx(url="https://api.hyperliquid-testnet.xyz"))
    with pytest.raises(RuntimeError, match="sandbox"):
        M.make_exchange(ADDR, "key", factory=lambda cfg: FakeEx(sandbox=True))


def test_the_book_is_sized_on_the_cap_and_orders_need_arming_and_margin_room(monkeypatch):
    v = M.MainnetVenue(FakeEx(), ADDR, 5000.0, fake_post(equity=12000.0))
    assert v.account()[0] == 5000.0
    v2 = M.MainnetVenue(FakeEx(), ADDR, 5000.0, fake_post(equity=800.0))
    assert v2.account()[0] == 800.0
    o = Order("BTC", 1, 0.001, False, 100000.0, "0x1")
    assert not v.submit(o).ok                        # not armed
    M._save(M.ARMED, {"at": "now"})
    monkeypatch.setattr(M, "sent_price", lambda ex, sym, mid, side, slippage=None: mid)
    monkeypatch.setattr(M, "MARGIN_TTL_S", 0.0)      # every order reads the account, as before the readings were shared (next test)
    assert v.submit(o).ok
    monkeypatch.setattr(v, "real_account", lambda: (1000.0, {}, 0.95))
    f = v.submit(o)
    assert not f.ok and "margin" in f.error
    assert v.submit(Order("BTC", -1, 0.001, True, 100000.0, "0x2")).ok      # a reduction goes regardless
    bad = M.MainnetVenue(FakeEx(resp={"filled": None, "average": None}), ADDR, 5000.0, fake_post())
    monkeypatch.setattr(bad, "real_account", lambda: (1000.0, {}, 0.1))
    f = bad.submit(o)
    assert not f.ok and "unconfirmed" in f.error
    M.HALT.write_text("x")
    assert not v.submit(o).ok


def test_the_margin_reading_is_shared_for_a_few_seconds_and_can_only_run_high(monkeypatch):
    """Six reads before every opening order made a 70-order first pass take minutes. One reading now serves MARGIN_TTL_S, and each
    opening order sent since is added at its full value, so the 80 % ceiling is reached early or on time, never late."""
    M._save(M.ARMED, {"at": "now"})
    monkeypatch.setattr(M, "sent_price", lambda ex, sym, mid, side, slippage=None: mid)
    clock = [100.0]
    monkeypatch.setattr(M.time, "monotonic", lambda: clock[0])
    v = M.MainnetVenue(FakeEx(), ADDR, 5000.0, fake_post(equity=1000.0))
    reads = []
    monkeypatch.setattr(v, "real_account", lambda: reads.append(1) or (1000.0, {}, 0.30))
    o = Order("BTC", 1, 0.002, False, 100000.0, "0x1")               # $200 on $1,000: counted as 20 % of equity until the next reading
    assert v.submit(o).ok and len(reads) == 1 and v._use == pytest.approx(0.50)
    assert v.submit(o).ok and len(reads) == 1 and v._use == pytest.approx(0.70)       # no second read inside the window
    assert v.submit(Order("BTC", -1, 0.001, True, 100000.0, "0x2")).ok and v._use == pytest.approx(0.70)   # a reduction adds nothing
    assert v.submit(o).ok and v._use == pytest.approx(0.90)
    f = v.submit(o)
    assert not f.ok and "margin" in f.error and len(reads) == 1      # the running figure passed 80 %: refused without waiting for a read
    clock[0] += M.MARGIN_TTL_S                                        # the window over: the exchange's own figure again
    assert v.submit(o).ok and len(reads) == 2 and v._use == pytest.approx(0.50)
    monkeypatch.setattr(v, "real_account", lambda: (1000.0, {}, float("nan")))
    clock[0] += M.MARGIN_TTL_S
    assert not v.submit(o).ok                                         # an unreadable figure refuses, as before


def test_a_pass_does_nothing_unarmed_and_disarms_itself_when_readiness_fails(monkeypatch):
    assert M.one_pass(env={})["status"] == "off"
    ready_cfg()
    M._save(M.ARMED, {"at": "now"})
    said = []
    monkeypatch.setattr(M, "_alert", said.append)
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {"items": [{"key": "agent_approved", "ok": False, "label": "API wallet approved on the account"}]})
    r = M.one_pass(env={"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": "k"})
    assert r["status"] == "disarmed" and M.armed() is None
    assert len(said) == 1 and "DISARMED" in said[0]              # the owner hears of it: nothing manages the account after this


def test_a_passing_fault_holds_with_the_stops_running_and_does_not_disarm(monkeypatch):
    """Disarming on an unanswered read or a late testnet twin ended the loop and left open real positions with no stop running."""
    ready_cfg()
    M._save(M.ARMED, {"at": "now"})
    said, runs = [], []
    monkeypatch.setattr(M, "_alert", said.append)
    monkeypatch.setattr(M, "MainnetVenue", lambda ex, addr, cap, post, builder=None: object())
    from apex.live import stack_exec as se
    monkeypatch.setattr(se, "run", lambda **k: runs.append(k["limits_only"]) or {"status": "watched"})
    env = {"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": "k"}
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {"items": [{"key": "testnet", "ok": False, "label": "stack_dyn healthy on the testnet", "detail": "testnet copy fallback_paper 2.4 h ago"}]})
    r = M.one_pass(env=env, exchange=object())
    assert r["status"] == "watched" and "testnet" in r["held"] and runs == [True] and M.armed()       # a full pass became a stops-only pass
    assert M.HELD.exists() and said == []
    h = M._load(M.HELD)
    M._save(M.HELD, {**h, "since": str(pd.Timestamp(h["since"]) - pd.Timedelta(minutes=20))})
    M.one_pass(env=env, exchange=object())
    M.one_pass(env=env, exchange=object())
    assert len(said) == 1 and "holding" in said[0]                # told once, after 15 minutes
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {"items": [{"key": "account", "ok": False, "label": "Mainnet account readable", "detail": "ConnectionError"}]})
    r = M.one_pass(env=env, exchange=object())
    assert r["status"] == "held" and M.armed() and len(runs) == 3  # nothing can be read or sent: wait, armed, and try again
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {"items": []})
    assert M.one_pass(env=env, exchange=object())["status"] == "watched" and runs[-1] is False and not M.HELD.exists()


def test_a_unified_account_is_read_by_its_spot_dollars():
    """Measured on the testnet account 2026-11-17: under the unified account the perp accountValue is only the margin posted."""
    def post(url, json=None, timeout=None):
        t = json["type"]
        if t == "clearinghouseState" and json.get("dex"):
            return Resp({"marginSummary": {"accountValue": "0", "totalMarginUsed": "0"}, "assetPositions": []})
        if t == "clearinghouseState":
            return Resp({"marginSummary": {"accountValue": "380.0", "totalMarginUsed": "375.0"}, "assetPositions": []})
        if t == "userAbstraction":
            return Resp("unifiedAccount")
        if t == "spotClearinghouseState":
            return Resp({"balances": [{"coin": "USDC", "total": "5003.12", "hold": "379.5"}, {"coin": "HYPE", "total": "3"}]})
        if t == "extraAgents":
            return Resp([])
        raise AssertionError(t)
    a = M.account_read(ADDR, post)
    assert a["equity"] == pytest.approx(5003.12) and a["mode"] == "unifiedAccount" and a["margin_used"] == 379.5   # what the exchange holds from the one balance
    v = M.MainnetVenue(FakeEx(), ADDR, 5000.0, post)
    eq, _, use = v.real_account()
    assert v.account()[0] == 5000.0 and use == pytest.approx(379.5 / 5003.12)
    def short(url, json=None, timeout=None):
        return Resp({"balances": [{"coin": "USDC", "total": "100"}]}) if json["type"] == "spotClearinghouseState" else post(url, json, timeout)
    with pytest.raises(RuntimeError, match="unified account"):
        M.account_read(ADDR, short)
    assert "portfolioMargin" not in M.MODES_OK and "unifiedAccount" in M.MODES_OK


MODES = {"BTC": {"mode": "cross", "lev": 40, "delisted": False}, "xyz:CL": {"mode": "cross", "lev": 20, "delisted": False},
         "xyz:SP500": {"mode": "cross", "lev": 50, "delisted": False}, "xyz:EUR": {"mode": "noCross", "lev": 50, "delisted": False},
         "xyz:OLD": {"mode": "cross", "lev": 20, "delisted": True}}


class BuilderEx(FakeEx):
    def __init__(self, fail=False, **k):
        super().__init__(**k)
        self.markets = {"BTC/USDC:USDC": {"swap": True, "quote": "USDC", "base": "BTC"}, "XYZ-CL/USDC:USDC": {"swap": True, "quote": "USDC", "base": "XYZ-CL"},
                        "XYZ-EUR/USDC:USDC": {"swap": True, "quote": "USDC", "base": "XYZ-EUR"}}
        self.fail = fail

    def coin_to_market_id(self, coin):
        return f"XYZ-{coin.split(':')[1]}/USDC:USDC" if ":" in coin else f"{coin}/USDC:USDC"

    def create_order(self, sym, *a, **k):
        if self.fail and sym.startswith("XYZ-"):
            raise ValueError("Insufficient margin on this dex")
        self.sent.append((sym,) + a)
        return self.resp


def test_builder_markets_open_only_under_a_unified_account_in_cross_margin_and_stop_at_a_failed_order(monkeypatch):
    """Commodities, indices and FX (owner, 2026-11-17: "should be in the pilot if it checks out"). A standard account keeps a separate
    balance on the builder dex, an isolated-only market's margin under a unified account is unmeasured, and the testnet cannot rehearse it."""
    cfg = M.config()
    assert M.builder_markets("unifiedAccount", cfg, MODES) == {"xyz:CL", "xyz:SP500"}      # cross only: EUR is isolated-only, OLD delisted
    assert M.builder_markets("default", cfg, MODES) == set() and M.builder_markets(None, cfg, MODES) == set()
    assert M.builder_markets("unifiedAccount", {**cfg, "builder": False}, MODES) == set()
    post = fake_post(mode="unifiedAccount", spot=5000.0, mids={"BTC": "100000"}, builder_mids={"xyz:CL": "60", "xyz:SP500": "6000", "xyz:EUR": "1.1"})
    v = M.MainnetVenue(BuilderEx(), ADDR, 5000.0, post, M.builder_markets("unifiedAccount", cfg, MODES))
    assert v.builder == {"xyz:CL"}                                         # SP500 is not in this ccxt's markets: not offered
    assert v.tradable() >= {"BTC", "xyz:CL"} and "xyz:EUR" not in v.tradable() and "xyz:SP500" not in v.tradable()
    assert v.mids() == {"BTC": 100000.0, "xyz:CL": 60.0}                   # only the builder prices it may use
    plain = M.MainnetVenue(BuilderEx(), ADDR, 5000.0, fake_post(mids={"BTC": "100000"}))
    assert "xyz:CL" not in plain.tradable() and "xyz:CL" not in plain.mids()   # the pilot as it was
    M._save(M.ARMED, {"at": "now"})
    monkeypatch.setattr(M, "sent_price", lambda ex, sym, mid, side, slippage=None: mid)
    said = []
    monkeypatch.setattr(M, "_alert", said.append)
    assert v.submit(Order("xyz:CL", 1, 2.0, False, 60.0, "0x1")).ok and v.ex.sent[-1][0] == "XYZ-CL/USDC:USDC"
    assert not M.BUILDER_OFF.exists()
    bad = M.MainnetVenue(BuilderEx(fail=True), ADDR, 5000.0, post, {"xyz:CL"})
    f = bad.submit(Order("xyz:CL", 1, 2.0, False, 60.0, "0x2"))
    assert not f.ok and M.BUILDER_OFF.exists() and len(said) == 1 and "xyz:CL" in said[0]
    assert M.builder_markets("unifiedAccount", cfg, MODES) == set()        # nothing new opens until the owner removes the file
    assert bad.submit(Order("BTC", 1, 0.001, False, 100000.0, "0x3")).ok   # and the rest of the book trades as before


def test_a_builder_position_is_always_seen_priced_and_closable(monkeypatch):
    """Whatever the account's mode or the switch: a position on the builder dex is in the book's positions and in the flat-start check."""
    post = fake_post(mode="default", positions={"BTC": 0.01}, builder={"xyz:CL": 3.0}, mids={"BTC": "100000"}, builder_mids={"xyz:CL": "60", "xyz:EUR": "1.1"})
    a = M.account_read(ADDR, post)
    assert a["positions"] == {"BTC": 0.01, "xyz:CL": 3.0}
    v = M.MainnetVenue(BuilderEx(), ADDR, 5000.0, post)                    # builder markets not allowed to open
    assert v.builder == set() and "xyz:CL" not in v.tradable()
    v.account()
    assert "xyz:CL" in v.tradable() and v.mids()["xyz:CL"] == 60.0 and "xyz:EUR" not in v.mids()
    M._save(M.ARMED, {"at": "now"})
    monkeypatch.setattr(M, "sent_price", lambda ex, sym, mid, side, slippage=None: mid)
    assert v.submit(Order("xyz:CL", -1, 3.0, True, 60.0, "0x1")).ok       # the close goes
    M.set_config({"address": ADDR, "agent_address": AGENT})
    items = {i["key"]: i for i in M.readiness(NOW, post, save=False)["items"]}
    assert not items["flat_start"]["ok"] and "xyz:CL" in items["flat_start"]["detail"]


def test_a_pass_refuses_a_key_for_another_account(monkeypatch):
    ready_cfg()
    M._save(M.ARMED, {"at": "now"})
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {"items": []})
    r = M.one_pass(env={"HL_MAINNET_ADDRESS": "0x" + "c" * 40, "HL_MAINNET_AGENT_KEY": "k"})
    assert r["status"] == "off" and "launcher" in r["reason"]


def test_testnet_health_needs_a_recent_clean_copy():
    t = Path("state/hl_core_exec/stack_dyn/testnet")
    t.mkdir(parents=True)
    assert not M.testnet_health(NOW, "stack_dyn")[0]
    (t / "testnet_status.json").write_text(json.dumps({"ran": "2026-11-16T08:20:00", "status": "ok"}))
    (t / "journal.jsonl").write_text(json.dumps({"ran": "2026-11-16T08:20:00", "failed": 0}) + "\n")
    assert M.testnet_health(NOW, "stack_dyn")[0]
    (t / "journal.jsonl").write_text(json.dumps({"ran": "2026-11-16T07:20:00", "failed": 2}) + "\n")
    ok, why = M.testnet_health(NOW, "stack_dyn")
    assert not ok and "2 failed" in why
    # an order that found nobody on a thin testnet book is not a system failure; a rejected one still is (owner, 2026-11-17)
    thin = {"coin": "GRASS", "ok": False, "error": 'InvalidOrder: {"error":"Order could not immediately match against any resting orders. asset=126"}'}
    (t / "journal.jsonl").write_text(json.dumps({"ran": "2026-11-16T07:20:00", "failed": 2, "fills": [thin, thin, {"coin": "ETH", "ok": True}]}) + "\n")
    assert M.testnet_health(NOW, "stack_dyn")[0]
    tier = {"coin": "AVAX", "ok": False, "error": 'ExchangeError: {"error":"Order would exceed maximum position size for current leverage. Reduce leverage"}'}
    (t / "journal.jsonl").write_text(json.dumps({"ran": "2026-11-16T07:20:00", "failed": 2, "fills": [thin, tier]}) + "\n")
    assert M.testnet_health(NOW, "stack_dyn")[0]                 # the testnet's small position tiers: not mainnet's at this size
    bad = {"coin": "SOL", "ok": False, "error": "InsufficientFunds: margin"}
    (t / "journal.jsonl").write_text(json.dumps({"ran": "2026-11-16T07:20:00", "failed": 2, "fills": [thin, bad]}) + "\n")
    ok, why = M.testnet_health(NOW, "stack_dyn")
    assert not ok and "1 failed" in why


def test_the_mainnet_pass_carries_the_owners_hard_limits():
    """The 10 % drawdown and 3 % day stops and the 2x / 25 % / 4x limits reach the runner on every pass (HL_EDGE 85 audit)."""
    kw = M.run_kwargs(M.config())
    assert kw["max_dd"] <= 0.10 and kw["max_day"] <= 0.03
    lim = kw["limits"]
    assert lim.max_gross <= 2.0 and lim.max_coin <= 0.25 and lim.max_turnover <= 4.0
    assert kw["hedge"] is False and M.HARD_CAP_USD == 5_000.0 and M.MARGIN_MAX <= 0.80
    assert M.ALLOWED_ACTIONS == ("order", "cancelByCloid")

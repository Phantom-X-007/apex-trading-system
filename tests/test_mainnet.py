"""The mainnet copy (HL_EDGE section 78): disarmed by default, arming only when ready, a signer that can only order, a capped book."""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from apex.desk.execution import Order
from apex.live import mainnet as M
from apex.live import oms_switches as sw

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
        if t == "subAccounts":                         # R-047: none
            return Resp(None)
        if t == "allMids":
            return Resp(mids or {"BTC": "100000"})
        if t in ("userFillsByTime", "frontendOpenOrders"):         # no fills, no open orders: read each pass since the foreign-fill check
            return Resp([])
        raise AssertionError(t)
    return post


def test_config_takes_only_addresses_and_a_cap_within_the_hard_cap():
    c = M.set_config({"address": ADDR, "agent_address": AGENT, "cap_usd": 2500})
    assert c["cap_usd"] == 2500 and c["max_dd"] == 0.10 and c["max_day"] == 0.03 and c["hedge"] is False
    with pytest.raises(ValueError):
        M.set_config({"cap_usd": M.HARD_CAP_USD + 1})
    with pytest.raises(ValueError):
        M.set_config({"max_dd": 0.5})
    with pytest.raises(ValueError):
        M.set_config({"agent_address": ADDR})         # the account's own key can withdraw
    with pytest.raises(ValueError):
        M.set_config({"address": "0x123"})


def ready_cfg():
    M.set_config({"address": ADDR, "agent_address": AGENT})
    M._save(M.CONFIG, {**M.config(), "allow_non_unified_mode": True})     # fake_post answers standard mode (W62 I-4 override)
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
    assert not over["ok"] and "transfer_adjust_usd" in over["detail"] and "reads as a loss" not in over["detail"]   # CEIL: TRANSFER_ADJUST
    r = M.readiness(NOW, fake_post(mode="portfolioMargin"), save=False)             # a mode nobody has measured: not accepted
    assert not {i["key"]: i for i in r["items"]}["mode"]["ok"]
    r = M.readiness(NOW, fake_post(mode="unifiedAccount"), save=False)              # unified with no spot dollars behind the perp value: unread
    items = {i["key"]: i for i in r["items"]}
    assert not items["account"]["ok"] and "mode" not in items


def test_arming_needs_the_exact_phrase_and_everything_else_green(monkeypatch):
    ready_cfg()
    green = lambda now=None, post=None, cfg=None: {"items": [{"key": "armed", "ok": False, "label": "x"}, {"key": "limits", "ok": True, "label": "y"}]}
    red = lambda now=None, post=None, cfg=None: {"items": [{"key": "approved", "ok": False, "label": "Owner-approved shares"}]}
    red_testnet = lambda now=None, post=None, cfg=None: {"items": [{"key": "testnet", "ok": False, "label": "testnet copy"}]}
    with pytest.raises(ValueError, match="type ARM MAINNET"):
        M.arm("ARM MAINNET", check=green)
    with pytest.raises(ValueError, match="not ready"):
        M.arm(M.arm_phrase(), check=red)
    monkeypatch.setenv(M.REQUIRE_TESTNET_ENV, "1")
    with pytest.raises(ValueError, match="not ready"):
        M.arm(M.arm_phrase(), check=red_testnet)
    monkeypatch.delenv(M.REQUIRE_TESTNET_ENV, raising=False)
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
        self.markets = {"BTC/USDC:USDC": {"swap": True, "quote": "USDC", "base": "BTC"}}     # a listed perp: the venue opens only in those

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


@pytest.mark.parametrize("include_order", [False, True])        # OMS M2 (MARGIN_INCLUDE_ORDER): on since the owner's 2026-12-01 sign-off
def test_the_book_is_sized_on_the_cap_and_orders_need_arming_and_margin_room(monkeypatch, include_order):
    monkeypatch.setattr(sw, "MARGIN_INCLUDE_ORDER", include_order)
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
    f = v.submit(Order("BTC", 1, 0.001, False, 100000.0, "0x4"))      # a new id: 0x1 went above, and a resend is refused as a duplicate
    assert not f.ok and "margin" in f.error
    assert v.submit(Order("BTC", -1, 0.001, True, 100000.0, "0x2")).ok      # a reduction goes regardless
    bad = M.MainnetVenue(FakeEx(resp={"filled": None, "average": None}), ADDR, 5000.0, fake_post())
    monkeypatch.setattr(bad, "real_account", lambda: (1000.0, {}, 0.1))
    f = bad.submit(Order("BTC", 1, 0.001, False, 100000.0, "0x3"))       # a new id: 0x1 went above and is never sent again
    assert not f.ok and "unconfirmed" in f.error
    M.HALT.write_text("x")
    assert not v.submit(o).ok


@pytest.mark.parametrize("include_order", [False, True])
def test_the_margin_reading_is_shared_for_a_few_seconds_and_can_only_run_high(monkeypatch, include_order):
    """Six reads before every opening order made a 70-order first pass take minutes. One reading now serves MARGIN_TTL_S, and each
    opening order sent since is added at its full value, so the 80 % ceiling is reached early or on time, never late. With OMS M2
    (MARGIN_INCLUDE_ORDER, on since the owner's 2026-12-01 sign-off) the order's own margin counts before it goes: one order earlier."""
    monkeypatch.setattr(sw, "MARGIN_INCLUDE_ORDER", include_order)
    M._save(M.ARMED, {"at": "now"})
    monkeypatch.setattr(M, "sent_price", lambda ex, sym, mid, side, slippage=None: mid)
    clock = [100.0]
    monkeypatch.setattr(M.time, "monotonic", lambda: clock[0])
    v = M.MainnetVenue(FakeEx(), ADDR, 5000.0, fake_post(equity=1000.0))
    reads = []
    monkeypatch.setattr(v, "real_account", lambda: reads.append(1) or (1000.0, {}, 0.30))
    ids = iter(range(100, 200))

    def o():                                                          # $200 on $1,000: counted as 20 % of equity until the next reading;
        return Order("BTC", 1, 0.002, False, 100000.0, f"0x{next(ids)}")     # a new id each, as an id is only ever sent once
    assert v.submit(o()).ok and len(reads) == 1 and v._use == pytest.approx(0.50)
    assert v.submit(o()).ok and len(reads) == 1 and v._use == pytest.approx(0.70)       # no second read inside the window
    assert v.submit(Order("BTC", -1, 0.001, True, 100000.0, "0x2")).ok and v._use == pytest.approx(0.70)   # a reduction adds nothing
    f = v.submit(o())
    if include_order:                                                 # 70 % + this order's 20 % passes 80 %: refused before it goes
        assert not f.ok and "margin" in f.error and len(reads) == 1 and v._use == pytest.approx(0.70)
    else:                                                             # 70 % is under 80 %: it goes, and counts
        assert f.ok and v._use == pytest.approx(0.90)
    f = v.submit(o())
    assert not f.ok and "margin" in f.error and len(reads) == 1      # the running figure passed 80 %: refused without waiting for a read
    clock[0] += M.MARGIN_TTL_S                                        # the window over: the exchange's own figure again
    assert v.submit(o()).ok and len(reads) == 2 and v._use == pytest.approx(0.50)
    monkeypatch.setattr(v, "real_account", lambda: (1000.0, {}, float("nan")))
    clock[0] += M.MARGIN_TTL_S
    assert not v.submit(o()).ok                                         # an unreadable figure refuses, as before


def test_a_pass_does_nothing_unarmed_and_disarms_itself_when_readiness_fails(monkeypatch):
    assert M.one_pass(env={})["status"] == "off"
    ready_cfg()
    M._save(M.ARMED, {"at": "now"})
    said = []
    monkeypatch.setattr(M, "_alert", said.append)
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {"items": [{"key": "agent_approved", "ok": False, "label": "API wallet approved on the account"}],
                                                                "account": {"mode": "default", "positions": {}}})      # read as flat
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
    env = {"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": "k", M.REQUIRE_TESTNET_ENV: "1"}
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
        if t == "subAccounts":
            return Resp(None)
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
            import ccxt
            raise (self.fail if isinstance(self.fail, Exception) else ccxt.InsufficientFunds("Insufficient margin on this dex"))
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
    M.BUILDER_OFF.unlink()                                                 # review of 2026-11-18: only the exchange's own refusal turns them off
    import ccxt
    for passing in (ccxt.RateLimitExceeded("429 Too Many Requests"), ccxt.RequestTimeout("timed out"), ccxt.NetworkError("connection reset"),
                    ccxt.ExchangeError("HTTP 502 Bad Gateway"), ValueError("bad precision"), OSError("socket")):
        flaky = M.MainnetVenue(BuilderEx(fail=passing), ADDR, 5000.0, post, {"xyz:CL"})
        cid = f"0x5{type(passing).__name__}"
        assert not flaky.submit(Order("xyz:CL", 1, 2.0, False, 60.0, cid)).ok and not M.BUILDER_OFF.exists(), passing
        reconciled(cid)                              # its record stays open; the next opening in xyz:CL waits for reconcile's answer
    assert len(said) == 1
    bad.submit(Order("xyz:CL", 1, 2.0, False, 60.0, "0x6"))
    assert M.BUILDER_OFF.exists()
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
    traded = {"coin": "BTC", "ok": True}                         # an active copy: at least one trade in the last 24 h (Track 2 P1)
    (t / "journal.jsonl").write_text(json.dumps({"ran": "2026-11-16T08:20:00", "failed": 0, "fills": [traded]}) + "\n")
    assert M.testnet_health(NOW, "stack_dyn")[0]
    (t / "journal.jsonl").write_text(json.dumps({"ran": "2026-11-16T07:20:00", "failed": 2}) + "\n")
    ok, why = M.testnet_health(NOW, "stack_dyn")
    assert not ok and "2 failed" in why
    # an order that found nobody on a thin testnet book is not a system failure; a rejected one still is (owner, 2026-11-17)
    thin = {"coin": "GRASS", "ok": False, "error": 'InvalidOrder: {"error":"Order could not immediately match against any resting orders. asset=126"}'}
    (t / "journal.jsonl").write_text(json.dumps({"ran": "2026-11-16T07:20:00", "failed": 2, "fills": [thin, thin, {"coin": "ETH", "ok": True}]}) + "\n")
    assert M.testnet_health(NOW, "stack_dyn")[0]
    tier = {"coin": "AVAX", "ok": False, "error": 'ExchangeError: {"error":"Order would exceed maximum position size for current leverage. Reduce leverage"}'}
    (t / "journal.jsonl").write_text(json.dumps({"ran": "2026-11-16T07:20:00", "failed": 2, "fills": [thin, tier, traded]}) + "\n")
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
    assert kw["hedge"] is False and M.HARD_CAP_USD == 250_000.0 and M.DEFAULTS["cap_usd"] == 5_000.0 and M.MARGIN_MAX <= 0.80
    assert M.ALLOWED_ACTIONS == ("order", "cancelByCloid")


# ------------------------------------------------------------------------------------------------ stops resting on the exchange (exch_stops)
from apex.live import exch_stops as xs  # noqa: E402

STOP_ID = xs.stop_cloid("BTC", -1, 0.01, 80000.0)


def stop_action(**change):
    o = {"a": 3, "b": False, "p": "72000", "s": "0.01", "r": True, "t": {"trigger": {"isMarket": True, "triggerPx": "80000", "tpsl": "sl"}}, "c": STOP_ID}
    return {"type": "order", "grouping": "na", "orders": [{**o, **change}]}


def test_the_signer_passes_a_trigger_order_only_as_this_loops_reduce_only_stop_and_only_with_the_switch_on():
    """The shape is what ccxt 4.5.45 really builds (tests/test_exch_stops.py takes it from ccxt itself). Until 2026-11-17 any "order"
    action passed the signer, a trigger order included."""
    fake = FakeEx()
    ex = M.make_exchange(ADDR, "key", factory=lambda cfg: fake)
    M._save(M.ARMED, {"at": "now"})
    plain = {"type": "order", "grouping": "na", "orders": [{"a": 3, "b": True, "p": "100500", "s": "0.001", "r": False, "t": {"limit": {"tif": "Ioc"}}, "c": M.order_cloid("0x" + "1" * 32)}]}
    ex.privatePostExchange({"action": plain})                         # the loop's own order (this machine's id, audit E07): as before
    with pytest.raises(RuntimeError, match="refusing.*exch_stops is off"):
        ex.privatePostExchange({"action": stop_action()})             # the default config: not even a well-formed stop is signed
    assert len(fake.sent) == 1
    M.set_config({"exch_stops": True})
    ex.privatePostExchange({"action": stop_action()})
    assert len(fake.sent) == 2
    refused = [stop_action(r=False),                                                                       # could open or add
               stop_action(t={"trigger": {"isMarket": True, "triggerPx": "120000", "tpsl": "tp"}}),         # a take-profit
               stop_action(c="0x" + "1" * 32),                                                             # somebody else's id
               stop_action(c=None),
               stop_action(t={"trigger": {"isMarket": False, "triggerPx": "80000", "tpsl": "sl"}}),        # a stop-limit
               {**stop_action(), "grouping": "normalTpsl"}, {**stop_action(), "grouping": "positionTpsl"},
               {"type": "order", "grouping": "na", "orders": plain["orders"] + stop_action(r=False)["orders"]},   # one bad entry refuses the action
               {"type": "order", "grouping": "na", "orders": [{"a": 3, "b": True, "p": "1", "s": "1", "r": False}]}]   # no order type at all
    for act in refused:
        with pytest.raises(RuntimeError, match="refusing"):
            ex.privatePostExchange({"action": act})
    for kind in ("withdraw3", "usdClassTransfer", "usdSend", "approveAgent", "spotSend", "updateLeverage", "cancel", "modify", "batchModify", "twapOrder", "scheduleCancel", None):
        with pytest.raises(RuntimeError, match="refusing"):
            ex.privatePostExchange({"action": {"type": kind, "orders": stop_action()["orders"]}})
    assert len(fake.sent) == 2
    ex.privatePostExchange({"action": {"type": "order", "grouping": "na", "orders": plain["orders"] + stop_action()["orders"]}})
    ex.privatePostExchange({"action": {"type": "cancelByCloid", "cancels": [{"asset": 3, "cloid": STOP_ID}]}})
    assert len(fake.sent) == 4
    M.disarm("test")
    with pytest.raises(RuntimeError, match="not armed"):
        ex.privatePostExchange({"action": stop_action()})
    with pytest.raises(RuntimeError, match="not armed"):
        ex.privatePostExchange({"action": {"type": "cancelByCloid", "cancels": [{"asset": 3, "cloid": STOP_ID}]}})
    assert len(fake.sent) == 4


class StopEx(FakeEx):
    """FakeEx with the exchange's open-order list, for the stops that rest on it. Every call it gets is in events, in order."""

    def __init__(self, events=None, **k):
        super().__init__(**k)
        self.open, self.events = [], events if events is not None else []

    def fetch_open_orders(self, symbol=None, since=None, limit=None, params=None):
        self.events.append("read")
        return [{"clientOrderId": r["cloid"], "info": dict(r)} for r in self.open] if not (params or {}).get("dex") else []

    def create_order(self, sym, type_, side, amount, price, params):
        if "stopLossPrice" not in params:
            self.events.append("order")
            return super().create_order(sym, type_, side, amount, price, params)
        assert params["reduceOnly"] is True and xs.is_stop_cloid(params["clientOrderId"])
        self.events.append("stop")
        self.open.append({"coin": sym.split("/")[0], "cloid": params["clientOrderId"], "side": "B" if side == "buy" else "A", "sz": str(amount), "triggerPx": str(price)})
        return {"status": "waitingForTrigger"}

    def cancel_orders(self, ids, symbol, params):
        self.events.append("cancel")
        self.open = [r for r in self.open if r["cloid"] not in params["clientOrderId"]]
        return [{"status": "success"}]


ENV = {"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": "k"}


def armed_pass(monkeypatch, positions, events=None, run=None):
    """An armed pass on a real MainnetVenue over StopEx, the runner replaced by a stand-in that only says it ran."""
    ready_cfg()
    M._save(M.ARMED, {"at": "now"})
    events = events if events is not None else []
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {"items": [], "account": {"mode": "default"}})
    from apex.live import stack_exec as se
    monkeypatch.setattr(se, "run", run or (lambda **k: events.append("run") or {"status": "watched"}))
    said = []
    monkeypatch.setattr(M, "_alert", said.append)
    ex = StopEx(events)
    post = fake_post(positions=positions, mids={"BTC": "100000", "ETH": "3000"})
    return ex, post, events, said


def test_with_the_default_config_a_pass_sends_and_reads_nothing_new(monkeypatch):
    """exch_stops is off unless set: no open-order read, no stop, no cancel, no record, and the pass's result says so."""
    assert M.config()["exch_stops"] is False and M.config()["exch_stop_pct"] == 0.20
    ex, post, events, said = armed_pass(monkeypatch, {"BTC": 0.01, "ETH": -1.0})
    r = M.one_pass(env=ENV, post=post, exchange=ex)
    assert r["status"] == "watched" and r["exch_stops"] == {"on": False} and "stops_s" not in r["timing"]
    assert events == ["run"] and ex.sent == [] and ex.open == [] and said == []
    assert not (M.STATE / xs.STATUS).exists()
    M.FLATTEN.parent.mkdir(parents=True, exist_ok=True)
    M.FLATTEN.write_text("x")                                           # nor before a flatten
    M.one_pass(env=ENV, post=post, exchange=ex)
    assert events == ["run", "run"] and not (M.STATE / xs.STATUS).exists()


def test_switched_on_a_pass_leaves_one_stop_for_every_position_it_holds_afterwards(monkeypatch):
    ex, post, events, said = armed_pass(monkeypatch, {"BTC": 0.01, "ETH": -1.0})
    M.set_config({"exch_stops": True})
    r = M.one_pass(env=ENV, post=post, exchange=ex)
    assert events[0] == "run" and events.count("stop") == 2 and "order" not in events            # after the pass, and no ordinary order from it
    assert r["exch_stops"]["placed"] == ["BTC", "ETH"] and M.armed() and said == []
    assert sorted((o["coin"], o["side"], float(o["sz"]), float(o["triggerPx"])) for o in ex.open) == [("BTC", "A", 0.01, 80000.0), ("ETH", "B", 1.0, 3600.0)]
    n = len(events)
    r = M.one_pass(env=ENV, post=post, exchange=ex, limits_only=True)   # the five-minute watch: reads, sends nothing
    assert r["exch_stops"]["kept"] == ["BTC", "ETH"] and "stop" not in events[n:] and "cancel" not in events[n:]
    gone = fake_post(positions={"ETH": -1.0}, mids={"BTC": "100000", "ETH": "3000"})
    r = M.one_pass(env=ENV, post=gone, exchange=ex)                     # BTC was closed: its stop goes in the same pass
    assert r["exch_stops"]["cancelled"] == ["BTC"] and [o["coin"] for o in ex.open] == ["ETH"]
    M.HALT.write_text("x")                                              # HALT: the limits still run (review, 2026-11-18); no stop is touched
    n = len(events)
    r = M.one_pass(env=ENV, post=post, exchange=ex)
    assert r["status"] == "watched" and "HALT" in r["halt"] and r["full"] is False and events[n:] == ["run"] and len(ex.open) == 1
    M.HALT.unlink()
    M.set_config({"exch_stops": False})                                 # switched off again: the next pass takes them down, then nothing
    r = M.one_pass(env=ENV, post=gone, exchange=ex)
    assert r["exch_stops"]["cancelled"] == ["ETH"] and ex.open == []
    n = len(events)
    assert M.one_pass(env=ENV, post=gone, exchange=ex)["exch_stops"] == {"on": False} and events[n:] == ["run"]


def test_a_flatten_cancels_the_stops_before_it_closes_anything(monkeypatch):
    ex, post, events, said = armed_pass(monkeypatch, {"BTC": 0.01})
    M.set_config({"exch_stops": True, "flatten_keeps_stops": False})      # the switch off (on by default since R-017)
    M.one_pass(env=ENV, post=post, exchange=ex)
    assert len(ex.open) == 1
    M.FLATTEN.parent.mkdir(parents=True, exist_ok=True)
    M.FLATTEN.write_text("x")
    del events[:]
    flat = fake_post(positions={}, mids={"BTC": "100000"})
    M.one_pass(env=ENV, post=flat, exchange=ex)
    assert events.index("cancel") < events.index("run") and ex.open == [] and "stop" not in events
    M.FLATTEN.unlink()
    M.one_pass(env=ENV, post=post, exchange=ex)                         # a limit that tripped holds the book flat the same way
    M._save(M.BOOK / "risk.json", {"tripped": "drawdown 10.2%"})
    del events[:]
    M.one_pass(env=ENV, post=flat, exchange=ex)
    assert events.index("cancel") < events.index("run") and ex.open == []


def test_the_loop_cancels_its_stops_before_it_disarms_itself_and_says_what_may_be_left(monkeypatch):
    ex, post, events, said = armed_pass(monkeypatch, {"BTC": 0.01})
    M.set_config({"exch_stops": True})
    M.one_pass(env=ENV, post=post, exchange=ex)
    assert len(ex.open) == 1
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {"items": [{"key": "agent_approved", "ok": False, "label": "API wallet approved on the account"}],
                                                                "account": {"mode": "default", "positions": {}}})      # read as flat
    armed_at_cancel = []
    real = ex.cancel_orders
    ex.cancel_orders = lambda *a, **k: armed_at_cancel.append(bool(M.armed())) or real(*a, **k)
    r = M.one_pass(env=ENV, post=post, exchange=ex)
    assert r["status"] == "disarmed" and M.armed() is None and ex.open == [] and armed_at_cancel == [True]
    assert len(said) == 1 and "DISARMED" in said[0] and "stop order" not in said[0]              # none left: nothing more to say
    # the cancel fails (the agent was revoked): the owner is told what rests
    M._save(M.ARMED, {"at": "now"})
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {"items": [], "account": {"mode": "default"}})
    M.one_pass(env=ENV, post=post, exchange=ex)
    assert len(ex.open) == 1
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {"items": [{"key": "agent_approved", "ok": False, "label": "API wallet approved on the account"}],
                                                                "account": {"mode": "default", "positions": {}}})      # read as flat
    ex.cancel_orders = lambda *a, **k: (_ for _ in ()).throw(ValueError("User or API Wallet does not exist"))
    r = M.one_pass(env=ENV, post=post, exchange=ex)
    assert r["status"] == "disarmed" and M.armed() is None and len(ex.open) == 1
    assert "1 protective stop order" in said[-1] and "BTC" in said[-1] and "reduce-only" in said[-1]
    # disarmed from outside the loop (the app): the key is only in the loop and the signer sends nothing unarmed, so the owner is told, once
    n = len(said)
    assert M.one_pass(env=ENV, post=post, exchange=ex)["status"] == "off"
    assert M.one_pass(env=ENV, post=post, exchange=ex)["status"] == "off"
    assert len(said) == n + 1 and "disarmed" in said[-1] and "1 protective stop order" in said[-1] and len(ex.open) == 1


def test_a_stop_that_cannot_be_placed_never_fails_the_pass_and_the_owner_hears_once(monkeypatch):
    ex, post, events, said = armed_pass(monkeypatch, {"BTC": 0.01})
    M.set_config({"exch_stops": True})
    ex.fetch_open_orders = lambda *a, **k: (_ for _ in ()).throw(ConnectionError("no answer"))
    r = M.one_pass(env=ENV, post=post, exchange=ex)
    assert r["status"] == "watched" and "nothing sent" in r["exch_stops"]["error"] and ex.open == []
    M.one_pass(env=ENV, post=post, exchange=ex)
    assert len(said) == 1 and "protective stop" in said[0] and M.armed()
    del ex.fetch_open_orders                                            # the exchange answers again
    r = M.one_pass(env=ENV, post=post, exchange=ex)
    assert r["exch_stops"]["placed"] == ["BTC"] and len(said) == 1
    def no_account():
        raise RuntimeError("unified account: spot USDC below the perp value")
    monkeypatch.setattr(M.MainnetVenue, "real_account", lambda self: no_account())
    r = M.one_pass(env=ENV, post=post, exchange=ex)                     # the positions cannot be read: nothing is guessed
    assert r["status"] == "watched" and "unified account" in r["exch_stops"]["error"] and len(ex.open) == 1 and len(said) == 2


def test_the_stop_switch_and_distance_are_settable_and_bounded():
    c = M.set_config({"exch_stops": True, "exch_stop_pct": 0.25})
    assert c["exch_stops"] is True and c["exch_stop_pct"] == 0.25 and M.config()["exch_stop_pct"] == 0.25
    for bad in ({"exch_stop_pct": 0.03}, {"exch_stop_pct": 0.9}, {"exch_stop_pct": "x"}, {"exch_stops": "yes"}, {"exch_stops": 1}):
        with pytest.raises(ValueError):
            M.set_config(bad)
    assert M.config()["exch_stop_pct"] == 0.25
    M._save(M.ARMED, {"at": "now"})
    M.set_config({"exch_stops": False})                                 # only ever takes risk off: it does not disarm
    assert M.armed() and M.config()["exch_stops"] is False


def test_the_readiness_line_for_the_stops_informs_and_never_blocks():
    ready_cfg()
    line = lambda: {i["key"]: i for i in M.readiness(NOW, fake_post(), save=False)["items"]}["exch_stops"]
    assert not line()["ok"] and line()["detail"].startswith("off")
    check_stops = lambda now=None, post=None, cfg=None: {"items": [i for i in M.readiness(NOW, fake_post(), save=False)["items"] if i["key"] in ("limits", "exch_stops")]}
    with pytest.raises(ValueError, match="not ready"):
        M.arm(M.arm_phrase(), now=NOW, check=check_stops)               # exch_stops=False blocks arming
    M.set_config({"exch_stops": True})
    assert line()["ok"] and "20%" in line()["detail"] and "none placed yet" in line()["detail"]
    xs.remember(M.STATE, ran="2026-11-17T12:25:00", resting={"BTC": {}, "ETH": {}}, failed={"SOL": "InvalidOrder"}, error="")
    assert line()["ok"] and "2 resting" in line()["detail"] and "SOL" in line()["detail"]
    M._save(M.CONFIG, {**M.config(), "exch_stop_pct": 0.01})            # a hand-edited config out of range: fails closed at arming
    assert not line()["ok"] and "outside" in line()["detail"]
    M.set_config({"exch_stops": False, "exch_stop_pct": 0.20})
    assert not line()["ok"] and "2 still recorded as resting" in line()["detail"]
    M.set_config({"exch_stops": True})
    assert M.arm(M.arm_phrase(), now=NOW, check=check_stops)            # arming succeeds once exch_stops is on and valid


def test_the_dry_run_lists_the_stops_it_would_place(monkeypatch):
    """Through the live venue (lane G): the dry run's run gets a MainnetVenue subclass whose exchange records and sends nothing."""
    from apex.live import dynamic
    from apex.live import stack_exec as se
    monkeypatch.setattr(dynamic, "mainnet_shares", lambda *a, **k: {"sleeves": {"x": 0.5}, "carry": 1.0, "proposals": []})
    monkeypatch.setattr(M, "builder_markets", lambda *a, **k: set())
    monkeypatch.setattr(M, "run_kwargs", lambda cfg, preview=False: {})

    def run(state, now, force, built):
        v = built[0]
        assert isinstance(v, M.MainnetVenue) and v.dry
        for o in (Order("BTC", 1, 0.01, False, 100000.0, "0xa"), Order("ETH", -1, 1.0, False, 3000.0, "0xb")):
            assert v.submit(o).ok
        return {"status": "traded", "orders": [{"coin": "BTC", "side": 1, "qty": 0.01, "mid": 100000.0}, {"coin": "ETH", "side": -1, "qty": 1.0, "mid": 3000.0}]}
    monkeypatch.setattr(se, "run", run)
    monkeypatch.setattr(M, "sent_price", lambda ex, sym, mid, side, slippage=None: mid)
    def two():
        ex = FakeEx()
        ex.markets["ETH/USDC:USDC"] = {"swap": True, "quote": "USDC", "base": "ETH"}
        return ex
    d = M.dry_run(NOW, exchange=two(), post=fake_post(mids={"BTC": "100000", "ETH": "3000"}))
    assert d["ok"] and d["sent"] == 2 and d["exch_stops"]["on"] is False and d["exch_stops"]["pct"] == 0.20
    assert d["exch_stops"]["stops"] == [{"coin": "BTC", "side": -1, "qty": 0.01, "trigger": pytest.approx(80000.0), "usd": 1000.0},
                                        {"coin": "ETH", "side": 1, "qty": 1.0, "trigger": pytest.approx(3600.0), "usd": 3000.0}]
    assert M._load(M.DRY)["exch_stops"]["stops"][0]["coin"] == "BTC" and not M.SENT.exists() and not M.ARMED.exists()
    M._save(M.CONFIG, {**M.config(), "exch_stops": True, "exch_stop_pct": 0.9})
    d = M.dry_run(NOW, exchange=two(), post=fake_post(mids={"BTC": "100000", "ETH": "3000"}))
    assert d["ok"] and d["exch_stops"]["on"] is True and "outside" in d["exch_stops"]["error"] and d["exch_stops"]["stops"] == []


# ------------------------------------------------------------------------------------------------ the loop's start
def test_the_loop_takes_its_lock_and_reaches_its_first_pass(here, monkeypatch, capsys):
    """Until 2026-11-17 `--loop` raised ValueError("unknown loop 'mainnet'") at singleton.hold_or_exit, before any pass: the name was
    missing from singleton.NAMES and nothing ran the loop's start. Unarmed, the first pass answers "off" and the loop ends with 1."""
    from apex import singleton
    monkeypatch.setattr(singleton, "ROOT", here)
    seen = []

    def one_pass(**k):
        seen.append((k["limits_only"], singleton.held("mainnet")))
        return {"status": "off", "reason": "mainnet is not armed"}
    monkeypatch.setattr(M, "one_pass", one_pass)
    monkeypatch.setattr(M.time, "sleep", lambda s: (_ for _ in ()).throw(AssertionError("slept: the loop did not end on 'off'")))
    assert M.main(["--loop"]) == 1
    assert len(seen) == 1 and seen[0][1] is True                 # one pass, made while this process held the mainnet lock
    assert '"status": "off"' in capsys.readouterr().out
    assert (here / "state" / "locks" / "mainnet.lock").exists()


# ------------------------------------------------------------------------------------------------ which machine armed, and a server's key
def test_arming_records_this_machine_and_a_pass_on_another_machine_is_off_before_anything_is_read(monkeypatch):
    """ARMED travels with a copy of state/. A loop started on the copy would trade the account a second time (2026-11-17)."""
    ready_cfg()
    green = lambda now=None, post=None, cfg=None: {"items": []}
    monkeypatch.setenv("APEX_HOST_ID", "tokyo-1")
    rec = M.arm(M.arm_phrase(), check=green)
    assert rec["host"] == "tokyo-1" == M.armed()["host"] and M.host_id() == "tokyo-1" and M.armed_elsewhere() is None
    monkeypatch.delenv("APEX_HOST_ID")
    assert M.host_id() == __import__("socket").gethostname() and M.host_id({"APEX_HOST_ID": " pc "}) == "pc"
    real_readiness = M.readiness
    monkeypatch.setattr(M, "readiness", lambda *a, **k: pytest.fail("the account was read on a machine that did not arm"))
    monkeypatch.setattr(M, "make_exchange", lambda *a, **k: pytest.fail("an exchange was built on a machine that did not arm"))
    monkeypatch.setattr(M, "disarm", lambda *a, **k: pytest.fail("another machine's ARMED was disarmed from here"))
    env = {"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": "k"}
    told = []
    monkeypatch.setattr(M, "_alert", told.append)
    for e in (env, {**env, "APEX_HOST_ID": "pc"}):
        r = M.one_pass(env=e, post=lambda *a, **k: pytest.fail("a read went out"))
        assert r["status"] == "off" and "'tokyo-1'" in r["reason"] and "does not run" in r["reason"]
    assert M.armed()["host"] == "tokyo-1"                        # left as it was: the other machine's loop may be running on it
    # Review, 2026-11-18. The loop ends on "off", so if THIS was the trading machine (its name changed) real positions were left with no
    # limit check and the owner heard nothing; and the "armed" item stayed green. He is told once for each ARMED and machine name, not
    # at every start of the launcher, and the item is red with the reason.
    assert len(told) == 2 and all("NOT RUNNING HERE" in t and "'tokyo-1'" in t and "NOTHING is watching" in t for t in told) and "'pc'" in told[1]
    for _ in range(3):
        M.one_pass(env={**env, "APEX_HOST_ID": "pc"}, post=lambda *a, **k: pytest.fail("a read went out"))
    assert len(told) == 2
    r = {i["key"]: i for i in real_readiness(NOW, fake_post(), save=False)["items"]}["armed"]
    assert not r["ok"] and "on tokyo-1" in r["detail"] and "not this machine" in r["detail"]


def test_an_armed_file_from_before_hosts_were_recorded_and_one_from_this_machine_both_run(monkeypatch):
    ready_cfg()
    seen = []
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: seen.append(1) or {"items": [{"key": "account", "ok": False, "label": "Mainnet account readable"}]})
    M._save(M.ARMED, {"at": "2026-11-16T09:00:00+00:00", "by": "owner"})          # armed before 2026-11-17: no host in it
    assert M.armed_elsewhere() is None and M.one_pass(env={})["status"] == "held"
    M._save(M.ARMED, {"at": "2026-11-17T09:00:00+00:00", "by": "owner", "host": M.host_id()})
    assert M.armed_elsewhere() is None and M.one_pass(env={})["status"] == "held"
    assert M.one_pass(env={"APEX_HOST_ID": "tokyo-1"})["status"] == "off" and len(seen) == 2
    M._save(M.ARMED, {"at": "2026-11-17T09:00:00+00:00", "host": "  "})
    assert M.armed_elsewhere() is None                           # an empty host is no host


def test_the_signer_sends_nothing_under_an_armed_file_from_another_machine():
    fake = FakeEx()
    ex = M.make_exchange(ADDR, "key", factory=lambda cfg: fake)
    plain = {"type": "order", "grouping": "na", "orders": [{"a": 3, "b": True, "p": "100500", "s": "0.001", "r": False, "t": {"limit": {"tif": "Ioc"}}, "c": M.order_cloid("0x" + "1" * 32)}]}
    cancel = {"type": "cancelByCloid", "cancels": [{"asset": 3, "cloid": "0x" + "1" * 32}]}
    M._save(M.ARMED, {"at": "now", "host": M.host_id()})
    ex.privatePostExchange({"action": plain})
    M._save(M.ARMED, {"at": "now", "host": "some-other-machine"})
    for act in (plain, cancel):
        with pytest.raises(RuntimeError, match="armed on another machine"):
            ex.privatePostExchange({"action": act})
    assert len(fake.sent) == 1
    M._save(M.ARMED, {"at": "now"})                              # no host: as before
    ex.privatePostExchange({"action": cancel})
    assert len(fake.sent) == 2


def test_the_key_step_is_the_pcs_launcher_or_a_servers_checked_env_file_for_this_wallet_and_this_machine(monkeypatch):
    """A server has no run.ps1: deploy/mainnet_start.py records that the env file's key is the API wallet the app names. Without this the
    armed loop on a server disarmed itself at its first pass ("Key launcher in place")."""
    M.set_config({"address": ADDR, "agent_address": AGENT})
    item = lambda: {i["key"]: i for i in M.readiness(NOW, fake_post(), save=False)["items"]}["launcher"]
    assert not item()["ok"] and "env file" in item()["detail"]
    monkeypatch.setenv("APEX_HOST_ID", "tokyo-1")
    M._save(M.SERVER_KEY, {"ok": True, "host": "tokyo-1", "agent_address": AGENT.lower(), "checked": "2026-11-17T10:00:00+00:00"})
    assert item()["ok"] and "checked 2026-11-17T10:00:00" in item()["detail"] and M.key_in_place() == (True, item()["detail"])
    M._save(M.SERVER_KEY, {"ok": True, "host": "tokyo-1", "agent_address": "0x" + "c" * 40})
    assert not item()["ok"] and "another API wallet" in item()["detail"]            # the app's wallet changed since the check
    M._save(M.SERVER_KEY, {"ok": True, "host": "tokyo-0", "agent_address": AGENT.lower()})
    assert not item()["ok"] and "'tokyo-0'" in item()["detail"]                     # copied with another machine's state
    for bad in ({"ok": "yes", "host": "tokyo-1", "agent_address": AGENT.lower()}, {"ok": False, "host": "tokyo-1", "agent_address": AGENT.lower()}, {}):
        M._save(M.SERVER_KEY, bad)
        assert not item()["ok"]
    M.LAUNCHER.write_text("owner's", encoding="utf-8")                              # the PC: the launcher file, as before
    assert item()["ok"] and item()["detail"].startswith("state/mainnet/run.ps1")


def test_the_servers_start_guard_writes_the_record_the_readiness_list_accepts(monkeypatch):
    """The two must agree: what deploy/mainnet_start.mark_key writes is what key_in_place reads."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("mainnet_start_for_readiness", Path(__file__).resolve().parents[1] / "deploy" / "mainnet_start.py")
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    assert guard.KEY_OK == M.SERVER_KEY and guard.host_id({"APEX_HOST_ID": " tokyo-1 "}) == M.host_id({"APEX_HOST_ID": " tokyo-1 "}) == "tokyo-1"
    assert guard.host_id({}) == M.host_id({})
    cfg = M.set_config({"address": ADDR, "agent_address": AGENT})
    monkeypatch.setenv("APEX_HOST_ID", "tokyo-1")
    guard.mark_key(None, cfg, guard.host_id({"APEX_HOST_ID": "tokyo-1"}), pd.Timestamp("2026-11-17 10:00", tz="UTC"))
    assert M.key_in_place(cfg)[0]
    guard.mark_key("the key is wrong", cfg, "tokyo-1", pd.Timestamp("2026-11-17 10:01", tz="UTC"))
    assert not M.key_in_place(cfg)[0] and not M.SERVER_KEY.exists()


# ------------------------------------------------------------------------------------------------ review fixes, 2026-11-18
def test_the_signer_refuses_an_order_action_whose_orders_are_not_a_list():
    """Security review, 2026-11-18: the trigger check looked at `orders` only when it was a list, and a tuple is hashed, signed and
    sent exactly as a list is. A take-profit inside a tuple passed with the stops switched off."""
    fake = FakeEx()
    ex = M.make_exchange(ADDR, "key", factory=lambda cfg: fake)
    M._save(M.ARMED, {"at": "now"})
    take_profit = stop_action(r=False, t={"trigger": {"isMarket": True, "triggerPx": "120000", "tpsl": "tp"}})["orders"]
    for on in (False, True):
        M.set_config({"exch_stops": on})
        for orders in (tuple(take_profit), tuple(stop_action()["orders"]), {"0": take_profit[0]}, "orders", 7, None):
            with pytest.raises(RuntimeError, match="refusing.*not a list"):
                ex.privatePostExchange({"action": {"type": "order", "grouping": "na", "orders": orders}})
    assert fake.sent == []
    ex.privatePostExchange({"action": {"type": "order"}})             # no orders key at all: nothing in it to be an order, as before


@pytest.mark.parametrize("typed", ["false", "true", "False", 1, 0.5, "on", [True], {"on": True}])
def test_the_stops_switch_is_on_only_as_the_json_value_true(typed):
    """Review, 2026-11-18: the switch was read by truthiness and is set by hand in a file. "exch_stops": "false" turned the stops on
    and opened the signer to trigger orders."""
    from apex.live import exch_stops as xs
    M._save(M.CONFIG, {**M.config(), "exch_stops": typed})
    cfg = M.config()
    assert cfg["exch_stops"] == typed and not xs.switched_on(cfg)
    fake = FakeEx()
    ex = M.make_exchange(ADDR, "key", factory=lambda c: fake)
    M._save(M.ARMED, {"at": "now"})
    with pytest.raises(RuntimeError, match="refusing.*exch_stops is off"):
        ex.privatePostExchange({"action": stop_action()})
    assert fake.sent == [] and M.stops_line(cfg).startswith("off")
    assert xs.sync(None, {"BTC": 0.01}, {"BTC": 100000.0}, cfg, state=M.STATE) == {"on": False}     # nothing read, nothing sent: the venue is never touched
    assert xs.switched_on({"exch_stops": True}) and not xs.switched_on({}) and not xs.switched_on(None)


def test_only_hyperliquids_own_mainnet_host_is_mainnet():
    """Security review, 2026-11-18: a prefix test let https://api.hyperliquid.xyz.example.com through."""
    for good in (M.MAINNET_API, M.MAINNET_API + "/", M.MAINNET_API + "/exchange", "https://api.hyperliquid.xyz:443/info"):
        assert M.is_mainnet_url(good), good
    for bad in ("https://api.hyperliquid.xyz.example.com", "https://api.hyperliquid.xyz.example.com/exchange", "http://api.hyperliquid.xyz",
                "https://api.hyperliquid.xyz@example.com/", "https://user@api.hyperliquid.xyz/", "https://api.hyperliquid.xyz:8443",
                "https://api.hyperliquid-testnet.xyz", "https://example.com/https://api.hyperliquid.xyz", "api.hyperliquid.xyz", "", None, "https://[bad"):
        assert not M.is_mainnet_url(bad), bad
    with pytest.raises(RuntimeError, match="mainnet"):
        M.make_exchange(ADDR, "key", factory=lambda cfg: FakeEx(url="https://api.hyperliquid.xyz.example.com"))


def test_a_stop_that_cannot_be_cancelled_before_a_flatten_is_reported_before_the_flatten_runs(monkeypatch):
    """Review, 2026-11-18. The cancel before a flatten returned without the report. The owner was still told, by the sync at the end
    of the same pass, so nothing was hidden; but that is after the runner has closed the book, and not at all if the runner raises.
    Now he is told before the runner is called, and once."""
    ex, post, events, said = armed_pass(monkeypatch, {"BTC": 0.01})
    monkeypatch.setattr(M, "_alert", lambda msg: (said.append(msg), events.append("told")))
    M.set_config({"exch_stops": True, "flatten_keeps_stops": False})      # the switch off (on by default since R-017)
    M.one_pass(env=ENV, post=post, exchange=ex)
    assert len(ex.open) == 1 and said == []
    ex.cancel_orders = lambda *a, **k: (_ for _ in ()).throw(ValueError("exchange said no"))
    M.FLATTEN.parent.mkdir(parents=True, exist_ok=True)
    M.FLATTEN.write_text("x")
    flat = fake_post(positions={}, mids={"BTC": "100000"})
    del events[:]
    r = M.one_pass(env=ENV, post=flat, exchange=ex)
    assert isinstance(r, dict) and len(ex.open) == 1                     # the pass itself went on: the backstop never fails it
    assert len(said) == 1 and "could not be placed or cancelled" in said[0]
    assert events.index("told") < events.index("run")                    # before the book is closed, not after
    M.one_pass(env=ENV, post=flat, exchange=ex)
    assert len(said) == 1                                                # the same state of affairs is not reported again


# ------------------------------------------------------------------------------------------------ who acts on a red check (owner's phone)
def _emitted_keys():
    import inspect
    import re
    return set(re.findall(r'_item\("([a-z_]+)"', inspect.getsource(M.readiness)))


def test_every_readiness_item_says_who_acts_and_what_to_do():
    """Each item carries who ("owner" or "system") and a plain todo, saved with the check. Labels, details and ok are as before."""
    ready_cfg()
    for post in (fake_post(positions={"ETH": 1.0}, agents=()), fake_post(equity=6000.0), fake_post(mode="unifiedAccount")):
        r = M.readiness(NOW, post, save=False)
        for i in r["items"]:
            assert set(i) >= {"key", "ok", "label", "detail", "who", "todo"}, i["key"]
            assert i["who"] in ("owner", "system") and i["todo"].strip() and "{" not in i["todo"], i["key"]
            assert (i["who"], i["todo"]) == (M.ready_who(i["key"])["who"], M.ready_who(i["key"])["todo"])
    items = {i["key"]: i for i in M.readiness(NOW, fake_post(), save=True)["items"]}
    assert {i["key"] for i in json.loads(M.READY.read_text(encoding="utf-8"))["items"] if i.get("who") and i.get("todo")} == set(items)   # the saved file carries them
    assert items["funds"]["todo"] == "Send between $100 and $5,000 in USDC to the mainnet account."
    arm = items["armed"]
    assert arm["who"] == "owner" and M.arm_phrase() in arm["todo"] and "never arms itself" in arm["todo"]
    assert not M.ARMED.exists()                                          # wording only: nothing armed by building it
    assert {k for k, v in M.READY_WHO.items() if v["who"] == "system"} == {"account", "account_partial", "testnet", "exch_stops", "open_orders", "liquidation"}
    M.set_config({"cap_usd": 2500})
    assert "$2,500" in M.ready_who("funds")["todo"] and "ARM MAINNET $2,500" in M.ready_who("armed")["todo"]
    assert M.ready_who("no_such_check") == {}


def test_every_key_readiness_can_emit_has_an_entry():
    keys = _emitted_keys()
    assert {"limits", "address", "agent", "launcher", "account", "mode", "agent_approved", "funds", "within_cap", "flat_start", "testnet",
            "approved", "dry_run", "armed", "halt", "exch_stops"} <= keys                # the reader of the source still finds them all
    assert keys <= set(M.READY_WHO), keys - set(M.READY_WHO)
    assert set(M.READY_WHO) <= keys, set(M.READY_WHO) - keys                          # and no stale entries
    ready_cfg()
    assert {i["key"] for i in M.readiness(NOW, fake_post(), save=False)["items"]} <= set(M.READY_WHO)


def test_the_limits_also_read_the_accounts_own_value_above_the_cap():
    """Review of 2026-11-18: the book reads min(equity, cap), so with $12,000 in the account a fall to $7,000 read as no loss at all.
    limit_equity is the account's own value, which hl_core_exec._account_halt checks the same limits on."""
    from apex.live import hl_core_exec as hx
    v = M.MainnetVenue(FakeEx(), ADDR, 5000.0, fake_post(equity=12000.0))
    assert v.account()[0] == 5000.0 and v.limit_equity() == 12000.0
    st = {}
    assert hx.confirmed_halt(v, M.NoSpot(M.BOOK), 100000.0, st, "2026-11-16", pause=lambda s: None, max_dd=0.10, max_day=0.03) is None
    assert st["real"]["peak"] == 12000.0 and st["peak"] == 5000.0
    v._post = fake_post(equity=7000.0)                                # $5,000 gone from the account; the capped book still reads 5,000
    why = hx.confirmed_halt(v, M.NoSpot(M.BOOK), 100000.0, st, "2026-11-16", pause=lambda s: None, max_dd=0.10, max_day=0.03)
    assert why == "real account drawdown 41.7%" and st["tripped"] == why


@pytest.mark.parametrize("adjust", [True, False])
def test_the_readiness_list_says_what_a_withdrawal_does_to_the_limits(monkeypatch, adjust):
    """CEIL (audit 2026-12-05): with TRANSFER_ADJUST on a withdrawal moves the baselines and is not a loss; the reset by hand only without it."""
    monkeypatch.setattr(sw, "TRANSFER_ADJUST", adjust)
    ready_cfg()
    item = next(i for i in M.readiness(NOW, fake_post(), save=False)["items"] if i["key"] == "limits")
    assert "withdrawal" in item["detail"] and ("risk.json" in item["detail"]) is (not adjust)


def test_the_loop_tells_the_owner_of_a_trip_a_failed_order_an_unfinished_flatten_and_a_stuck_exit_once_each(monkeypatch):
    """Review of 2026-11-18: on mainnet none of these reached the owner."""
    outs = []
    ex, post, events, said = armed_pass(monkeypatch, {"BTC": 0.01}, run=lambda **k: outs.pop(0))

    def run(out, risk=None):
        if risk is not None:
            M._save(M.BOOK / "risk.json", risk)
        outs.append(out)
        del said[:]
        M.one_pass(env=ENV, post=post, exchange=ex)
        return list(said)
    assert run({"status": "watched"}) == []
    assert run({"status": "traded", "failed": 0}) == []
    got = run({"status": "traded", "failed": 2, "fills": [{"coin": "BTC", "ok": False, "error": "venue refused: x"}]})
    assert len(got) == 1 and "2 failed" in got[0] and "BTC" in got[0]
    assert run({"status": "traded", "failed": 2, "fills": [{"coin": "BTC", "ok": False, "error": "venue refused: x"}]}) == []     # once
    got = run({"status": "flatten_incomplete", "unclosed": 1, "flatten_left": ["ETH"]}, risk={"tripped": "drawdown 10.4%"})
    assert any("drawdown 10.4%" in g for g in got) and any("ETH" in g and "still open" in g for g in got)
    assert run({"status": "flatten_incomplete", "unclosed": 1, "flatten_left": ["ETH"]}) == []                                    # once
    M._save(M.BOOK / "last_run.json", {"exits_due": {"SOL": 2}})
    got = run({"status": "exited"})
    assert len(got) == 1 and "SOL" in got[0]


def test_the_stack_runner_trades_the_core_alone_on_mainnet():
    """HL_EDGE 108: runner "stack" gives hl_core's carry targets and no added sleeve, whatever sleeves were approved; the limits stay."""
    from apex.live import hl_core_exec as hx
    cfg = {**M.config(), "runner": "stack"}
    kw = M.run_kwargs(cfg)
    assert kw["targets_path"] == hx.TARGETS and kw["extras"](NOW) == ({}, [])
    assert kw["carry_scale"] is M.mainnet_carry and kw["hedge"] is False
    assert kw["max_dd"] <= 0.10 and kw["max_day"] <= 0.03 and kw["limits"].max_gross <= 2.0
    assert M.run_kwargs(cfg, preview=True)["extras"](NOW) == ({}, [])
    assert M.run_kwargs({**cfg, "runner": "stack_combo"})["extras"] is M.mainnet_extras


def test_the_stack_core_runner_on_mainnet_keeps_the_pilot_limits():
    """HL_EDGE 109: carry at 3x throttled on the mainnet book's own drawdown, bayes_band at 0.25, the pilot's 2x / 25 % / 4x and stops."""
    from apex.live import hl_core_exec as hx, stack_exec as se
    kw = M.run_kwargs({**M.config(), "runner": "stack_core"})
    assert kw["targets_path"] == hx.TARGETS and kw["extras"] is se._core_extras and kw["hedge"] is False
    assert kw["limits"].max_gross <= 2.0 and kw["max_dd"] <= 0.10 and kw["max_day"] <= 0.03
    assert M.MAINNET_CORE_CARRY_MULT == 3.0


def test_an_unknown_mainnet_runner_is_refused_and_the_stack_runners_never_hedge_even_if_the_config_says_so():
    """2026-11-20 review: any other runner name fell through to the combo path, and hedge: true would have opened a naked HYPE short."""
    with pytest.raises(ValueError):
        M.run_kwargs({**M.config(), "runner": "stack_max"})
    for r in ("stack", "stack_core"):
        assert M.run_kwargs({**M.config(), "runner": r, "hedge": True})["hedge"] is False


def test_liquidation_distance_is_read_from_the_exchange_and_a_near_leg_is_named(tmp_path, monkeypatch):
    """2026-11-20 audit: mainnet did not watch the distance to liquidation. Alert only: nothing trades on it."""
    out = {}
    M._liq_of({"coin": "ETH", "szi": "-2", "positionValue": "4000", "liquidationPx": "2300"}, out)     # mark 2000, liquidation 15 % up
    M._liq_of({"coin": "BTC", "szi": "0.1", "positionValue": "6000", "liquidationPx": "30000"}, out)  # mark 60000, 50 % down
    M._liq_of({"coin": "SOL", "szi": "1", "positionValue": "70", "liquidationPx": None}, out)         # cross margin far away: none
    assert set(out) == {"ETH", "BTC"} and out["ETH"]["dist"] == pytest.approx(0.15)
    assert M.liq_near(out) == ["ETH 15%"]
    from apex import hl_status as H
    import json as _j
    import pandas as _pd
    (tmp_path / "liq_watch.json").write_text(_j.dumps({"at": "2026-11-20T10:00:00+00:00", "near": ["ETH 15%"]}))
    _, bad = H.mainnet_lines(_pd.Timestamp("2026-11-20 10:30"), folder=tmp_path)
    assert any("near liquidation" in b and "ETH 15%" in b for b in bad)


def test_readiness_shows_the_clock_and_the_distance_to_liquidation_and_neither_holds_a_running_loop(tmp_path, monkeypatch):
    import json as _j
    h = tmp_path / "health.json"
    h.write_text(_j.dumps({"clock": {"skew_s": 45.0, "prev_skew_s": 40.0, "at": str(NOW)}}))
    monkeypatch.setattr(M, "CLOCK_HEALTH", h)
    ready_cfg()
    items = {i["key"]: i for i in M.readiness(NOW, fake_post(), save=False)["items"]}
    assert items["clock"]["ok"] is False and items["clock"]["soft"]
    assert items["liquidation"]["ok"] is True
    import inspect
    src = inspect.getsource(M)
    assert '"open_orders", "clock")]' in src                              # the armed loop's blocking list leaves the clock out


def test_owner_authorized_250k_hard_cap_and_30k_active_cap():
    """2026-11-24 owner authorization: HARD_CAP_USD ceiling raised to $250k while default stays $5k and cap edits disarm."""
    assert M.HARD_CAP_USD == 250_000.0
    assert M.DEFAULTS["cap_usd"] == 5_000.0
    ready_cfg()
    green = lambda now=None, post=None, cfg=None: {"items": [{"key": "armed", "ok": False, "label": "x"}, {"key": "limits", "ok": True, "label": "y"}]}
    M.arm(M.arm_phrase(), now=NOW, check=green)
    assert M.armed() is not None

    # Raising cap_usd to $30,000 succeeds, auto-disarms, updates arm phrase, and enforces within_cap at $30k
    cfg = M.set_config({"cap_usd": 30_000.0})
    assert cfg["cap_usd"] == 30_000.0
    assert M.armed() is None
    assert M.arm_phrase(cfg) == "ARM MAINNET $30,000"
    ok_items = {i["key"]: i for i in M.readiness(NOW, fake_post(equity=30_000.0), save=False)["items"]}
    assert ok_items["limits"]["ok"] and ok_items["within_cap"]["ok"]
    over_items = {i["key"]: i for i in M.readiness(NOW, fake_post(equity=31_000.0), save=False)["items"]}
    assert not over_items["within_cap"]["ok"]

    # Code ceiling $250,000 accepted; anything above $250,000 rejected fail-closed
    assert M.set_config({"cap_usd": 250_000.0})["cap_usd"] == 250_000.0
    with pytest.raises(ValueError, match="250,000"):
        M.set_config({"cap_usd": 250_001.0})


def test_arm_and_one_pass_bind_execution_cap_against_concurrent_cap_save(monkeypatch):
    """Codex Round-1 Finding 1: cap save racing with arm() fails closed; one_pass disarms on cap_usd mismatch."""
    ready_cfg()

    def racing_check(now=None, post=None, cfg=None):
        # Simulate concurrent cap raise to $30,000 while arm('ARM MAINNET $5,000') runs readiness
        M.set_config({"cap_usd": 30_000.0})
        return {"items": [{"key": "armed", "ok": False, "label": "x"}, {"key": "limits", "ok": True, "label": "y"}]}

    with pytest.raises(ValueError, match="config changed while arming"):
        M.arm("ARM MAINNET $5,000", now=NOW, check=racing_check)
    assert M.armed() is None

    # Even if config.json is altered out-of-band after arming at $5,000, one_pass disarms before building MainnetVenue
    M.set_config({"cap_usd": 5_000.0})
    green = lambda now=None, post=None, cfg=None: {"items": [{"key": "armed", "ok": False, "label": "x"}, {"key": "limits", "ok": True, "label": "y"}]}
    M.arm("ARM MAINNET $5,000", now=NOW, check=green)
    assert M.armed()["cap_usd"] == 5_000.0
    M._save(M.CONFIG, {**M.config(), "cap_usd": 30_000.0})
    constructed = []
    monkeypatch.setattr(M, "MainnetVenue", lambda *a, **k: constructed.append(a))
    monkeypatch.setattr(M, "_alert", lambda *a, **k: None)
    out = M.one_pass(env={"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": "0x" + "1" * 64}, post=fake_post(equity=30_000.0))
    assert out["status"] == "disarmed"
    assert "does not match armed cap" in out["reason"]
    assert M.armed() is None
    assert constructed == []


def test_readiness_requires_fresh_dry_run_at_current_cap():
    """Codex Round-1 Finding 2: a passing $5,000 dry run must not clear readiness once cap_usd is $30,000."""
    ready_cfg()
    M._save(M.DRY, {"ran": NOW.isoformat(timespec="seconds"), "ok": True, "preview": False, "equity": 5_000.0, "orders": 20, "gross": 1.2})
    items_5k = {i["key"]: i for i in M.readiness(NOW, fake_post(equity=5_000.0), save=False)["items"]}
    assert items_5k["dry_run"]["ok"] is True

    M.set_config({"cap_usd": 30_000.0})
    items_30k = {i["key"]: i for i in M.readiness(NOW, fake_post(equity=30_000.0), save=False)["items"]}
    assert items_30k["dry_run"]["ok"] is False
    assert "ran at $5,000" in items_30k["dry_run"]["detail"]

    M._save(M.DRY, {"ran": NOW.isoformat(timespec="seconds"), "ok": True, "preview": False, "equity": 30_000.0, "cap_usd": 30_000.0, "orders": 20, "gross": 1.2})
    items_30k_fresh = {i["key"]: i for i in M.readiness(NOW, fake_post(equity=30_000.0), save=False)["items"]}
    assert items_30k_fresh["dry_run"]["ok"] is True


def test_codex_r2_superseded_arm_cannot_execute_old_cap_and_signer_rejects_mid_pass_rearm(monkeypatch):
    """Codex Round-2 Finding 1: lowering cap and re-arming during readiness blocks superseded $30k venue and signer."""
    ready_cfg()
    M.set_config({"cap_usd": 30_000.0})
    green = lambda now=None, post=None, cfg=None: {"items": [{"key": "armed", "ok": False, "label": "x"}, {"key": "limits", "ok": True, "label": "y"}]}
    arm_30k = M.arm("ARM MAINNET $30,000", now=NOW, check=green)

    # 1. Signer bound to arm_30k refuses signing once owner re-arms at $5,000
    fake = FakeEx()
    ex = M.make_exchange(ADDR, "key", factory=lambda cfg: fake, expected_arm=arm_30k)
    plain = {"type": "order", "grouping": "na", "orders": [{"a": 3, "b": True, "p": "100500", "s": "0.001", "r": False, "t": {"limit": {"tif": "Ioc"}}, "c": M.order_cloid("0x" + "2" * 32)}]}
    ex.privatePostExchange({"action": plain})
    assert len(fake.sent) == 1

    # 2. Simulate owner lowering cap to $5,000 and re-arming during one_pass() readiness
    def rearm_mid_readiness(now, post, cfg):
        M.set_config({"cap_usd": 5_000.0})
        M.arm("ARM MAINNET $5,000", now=NOW, check=green)
        return {"items": [{"key": "limits", "ok": True, "label": "ok"}], "account": {"equity": 5_000.0, "positions": {}, "mode": "default"}}

    constructed = []
    monkeypatch.setattr(M, "readiness", rearm_mid_readiness)
    monkeypatch.setattr(M, "key_refusal", lambda *a, **k: None)
    monkeypatch.setattr(M, "MainnetVenue", lambda *a, **k: constructed.append(a))
    res = M.one_pass(env={"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": "0x" + "1" * 64}, post=fake_post(equity=5_000.0))
    assert res["status"] == "held"
    assert "arm record changed" in res["reason"]
    assert constructed == []
    assert M.armed()["cap_usd"] == 5_000.0  # owner's new $5k arm stays intact

    # Bound signer from the superseded $30k pass must refuse to sign under the new $5k arm!
    with pytest.raises(RuntimeError, match="arm record changed mid-pass"):
        ex.privatePostExchange({"action": plain})


def test_codex_r2_cap_mismatch_never_blocks_pending_flatten_and_reports_resting_stops(monkeypatch):
    """Codex Round-2 Finding 2: cap mismatch runs pending FLATTEN first, then disarms and reports resting stops."""
    from apex.live import stack_exec as se
    ready_cfg()
    M.set_config({"cap_usd": 5_000.0, "exch_stops": True, "flatten_keeps_stops": True})
    green = lambda now=None, post=None, cfg=None: {"items": [{"key": "armed", "ok": False, "label": "x"}, {"key": "limits", "ok": True, "label": "y"}]}
    M.arm("ARM MAINNET $5,000", now=NOW, check=green)
    # Out-of-band cap drift to $30,000 while a protective stop rests and FLATTEN is pending
    M._save(M.CONFIG, {**M.config(), "cap_usd": 30_000.0})
    M._save(M.STATE / "exch_stops.json", {"ran": NOW.isoformat(), "resting": {"ETH": {"cloid": "0x" + "a" * 32, "trigger": 2500.0}}})
    M.FLATTEN.parent.mkdir(parents=True, exist_ok=True)
    M.FLATTEN.write_text("owner flatten\n", encoding="utf-8")

    live_pos = {"ETH": 1.0}
    alerts = []
    ran_caps = []
    monkeypatch.setattr(M, "_alert", lambda msg: alerts.append(msg))
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {"items": [{"key": "limits", "ok": True, "label": "ok"}], "account": {"equity": 5_000.0, "positions": dict(live_pos), "mode": "default"}})
    monkeypatch.setattr(M, "key_refusal", lambda *a, **k: None)
    monkeypatch.setattr(M, "ccxt_refusal", lambda *a, **k: None)
    monkeypatch.setattr(M, "_foreign_fills_checked", lambda *a, **k: ([], True))
    monkeypatch.setattr(M, "_exch_stops", lambda *a, **k: {"on": True, "ran": NOW.isoformat(), "resting": {"ETH": {"trigger": 2500.0}}})

    def dynamic_post(url, json=None, timeout=None):
        return fake_post(positions=dict(live_pos))(url, json=json, timeout=timeout)

    def fake_se_run(**kwargs):
        ran_caps.append(kwargs["built"][0].cap)
        assert kwargs["limits_only"] is True   # cap-drift pass stays strictly close-only (hx.watch still flattens when FLATTEN exists; never opens if FLATTEN lifts mid-pass)
        assert kwargs["built"][0].close_only is True
        live_pos.clear()
        return {"status": "flattened", "orders": [{"coin": "ETH", "side": -1, "qty": 1.0}]}

    monkeypatch.setattr(se, "run", fake_se_run)
    res = M.one_pass(env={"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": "0x" + "1" * 64}, exchange=FakeEx(), post=dynamic_post)
    assert res["status"] == "flattened"
    assert ran_caps == [5_000.0]  # capped strictly at lower armed $5k cap during FLATTEN
    assert "disarmed_after_flatten" in res
    assert M.armed() is None
    assert any("DISARMED after FLATTEN" in m and "ETH" in m for m in alerts)


def test_codex_r3_stale_pass_hard_failure_never_disarms_newer_arm(monkeypatch):
    """Codex Round-3 Finding 1: a $30k pass hitting a hard readiness failure after owner re-armed at $5k must NOT disarm the $5k arm."""
    ready_cfg()
    M.set_config({"cap_usd": 30_000.0})
    green = lambda now=None, post=None, cfg=None: {"items": [{"key": "armed", "ok": False, "label": "x"}, {"key": "limits", "ok": True, "label": "y"}]}
    M.arm("ARM MAINNET $30,000", now=NOW, check=green)

    def hard_fail_after_rearm(now, post, cfg):
        # Owner lowers cap to $5k and re-arms while old $30k pass's readiness fails hard!
        M.set_config({"cap_usd": 5_000.0})
        M.arm("ARM MAINNET $5,000", now=NOW, check=green)
        return {"items": [{"key": "agent_approved", "ok": False, "label": "API wallet removed"}], "account": {"equity": 5_000.0, "positions": {}, "mode": "default"}}

    alerts = []
    monkeypatch.setattr(M, "_alert", lambda msg: alerts.append(msg))
    monkeypatch.setattr(M, "readiness", hard_fail_after_rearm)
    res = M.one_pass(env={"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": "0x" + "1" * 64}, post=fake_post(equity=5_000.0))
    assert res["status"] == "held"
    assert "arm record changed" in res["reason"]
    assert M.armed() is not None and M.armed()["cap_usd"] == 5_000.0
    assert alerts == []


def test_codex_r3_lifting_flatten_mid_cap_drift_pass_never_sends_opening_orders(monkeypatch):
    """Codex Round-3 Finding 2: lifting FLATTEN after one_pass() reads it cannot let cap-drift pass open positions."""
    from apex.desk.execution import Order
    from apex.live import stack_exec as se
    ready_cfg()
    M.set_config({"cap_usd": 5_000.0})
    green = lambda now=None, post=None, cfg=None: {"items": [{"key": "armed", "ok": False, "label": "x"}, {"key": "limits", "ok": True, "label": "y"}]}
    M.arm("ARM MAINNET $5,000", now=NOW, check=green)
    M._save(M.CONFIG, {**M.config(), "cap_usd": 30_000.0})
    M.FLATTEN.parent.mkdir(parents=True, exist_ok=True)
    M.FLATTEN.write_text("owner flatten\n", encoding="utf-8")

    alerts = []
    monkeypatch.setattr(M, "_alert", lambda msg: alerts.append(msg))
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {"items": [{"key": "limits", "ok": True, "label": "ok"}], "account": {"equity": 5_000.0, "positions": {}, "mode": "default"}})
    monkeypatch.setattr(M, "key_refusal", lambda *a, **k: None)
    monkeypatch.setattr(M, "ccxt_refusal", lambda *a, **k: None)
    monkeypatch.setattr(M, "_foreign_fills_checked", lambda *a, **k: ([], True))
    monkeypatch.setattr(M, "_exch_stops", lambda *a, **k: {"on": False})

    # Lift FLATTEN right as se.run starts and attempt an opening order directly through the venue + signer!
    fake = FakeEx()
    ex = M.make_exchange(ADDR, "key", factory=lambda cfg: fake)
    open_results = []

    def se_run_after_flatten_lifted(**kwargs):
        M.FLATTEN.unlink(missing_ok=True)
        venue = kwargs["built"][0]
        assert kwargs["limits_only"] is True
        assert venue.openable() == set()
        fill = venue.submit(Order(coin="BTC", side=1, qty=0.01, reduce_only=False, mid=100_000.0, cloid="0x" + "3" * 32))
        open_results.append(fill)
        # Even direct signer attempt for an opening order must refuse under _apex_close_only
        plain_open = {"type": "order", "grouping": "na", "orders": [{"a": 3, "b": True, "p": "100500", "s": "0.001", "r": False, "t": {"limit": {"tif": "Ioc"}}, "c": M.order_cloid("0x" + "3" * 32)}]}
        with pytest.raises(RuntimeError, match="close-only"):
            ex.privatePostExchange({"action": plain_open})
        return {"status": "watched", "orders": []}

    monkeypatch.setattr(se, "run", se_run_after_flatten_lifted)
    res = M.one_pass(env={"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": "0x" + "1" * 64}, exchange=ex, post=fake_post(equity=5_000.0))
    assert len(open_results) == 1 and not open_results[0].ok and "close_only" in str(open_results[0].error)
    assert fake.sent == []
    assert M.armed() is None
    assert any("no openings allowed" in m for m in alerts)


def test_codex_r4_stale_pass_stop_cleanup_never_cancels_newer_arm_stop_or_mutates_bookkeeping(monkeypatch):
    """Codex Round-4 Finding 1: re-arming during stop lookup blocks cancellation AND leaves exch_stops.json untouched."""
    ready_cfg()
    M.set_config({"cap_usd": 30_000.0, "exch_stops": True})
    green = lambda now=None, post=None, cfg=None: {"items": [{"key": "armed", "ok": False, "label": "x"}, {"key": "limits", "ok": True, "label": "y"}]}
    arm_30k = M.arm("ARM MAINNET $30,000", now=NOW, check=green)
    M.set_config({"flatten_keeps_stops": False})          # off after arming: arm() refuses while it is off (R-017)

    orig_book = {"ran": NOW.isoformat(), "resting": {"ETH": {"cloid": xs.stop_cloid("ETH", -1, 1.0, 2500.0), "trigger": 2500.0}}, "told": ""}
    M._save(M.STATE / "exch_stops.json", orig_book)

    cancelled = []

    class CancelFakeEx(FakeEx):
        def cancel_orders(self, ids, symbol, params):
            cancelled.append((symbol, params))
            return self.privatePostExchange({"action": {"type": "cancelByCloid", "cancels": []}})

    fake = CancelFakeEx()
    ex = M.make_exchange(ADDR, "key", factory=lambda cfg: fake)

    # Simulate owner lowering cap to $5k and re-arming RIGHT DURING xs.resting() stop lookup!
    def resting_during_rearm(ex_in, dexes):
        M.set_config({"cap_usd": 5_000.0, "flatten_keeps_stops": True})
        M.arm("ARM MAINNET $5,000", now=NOW, check=green)
        return ({"ETH": [{"cloid": xs.stop_cloid("ETH", -1, 1.0, 2500.0), "trigger": 2500.0}]}, 0)

    monkeypatch.setattr(xs, "resting", resting_during_rearm)
    left = M._stops_before_disarm({"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": "0x" + "1" * 64}, M.config(), NOW, exchange=ex, expected_arm=arm_30k)
    assert left == ""
    assert cancelled == []
    assert fake.sent == []
    assert M.armed() is not None and M.armed()["cap_usd"] == 5_000.0
    assert xs.status(M.STATE) == orig_book


def test_codex_r4_rejected_flatten_close_stays_armed_close_only_until_flat(monkeypatch):
    """Codex Round-4 Finding 2: flatten_incomplete under cap drift must NOT disarm; next pass retries close-only until flat."""
    from apex.live import stack_exec as se
    ready_cfg()
    M.set_config({"cap_usd": 5_000.0, "exch_stops": True, "flatten_keeps_stops": True})
    green = lambda now=None, post=None, cfg=None: {"items": [{"key": "armed", "ok": False, "label": "x"}, {"key": "limits", "ok": True, "label": "y"}]}
    M.arm("ARM MAINNET $5,000", now=NOW, check=green)
    M._save(M.CONFIG, {**M.config(), "cap_usd": 30_000.0})
    M.FLATTEN.parent.mkdir(parents=True, exist_ok=True)
    M.FLATTEN.write_text("owner flatten\n", encoding="utf-8")

    live_pos = {"ETH": 1.0}
    alerts = []
    monkeypatch.setattr(M, "_alert", lambda msg: alerts.append(msg))
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {"items": [{"key": "limits", "ok": True, "label": "ok"}], "account": {"equity": 5_000.0, "positions": dict(live_pos), "mode": "default"}})
    monkeypatch.setattr(M, "key_refusal", lambda *a, **k: None)
    monkeypatch.setattr(M, "ccxt_refusal", lambda *a, **k: None)
    monkeypatch.setattr(M, "_foreign_fills_checked", lambda *a, **k: ([], True))
    monkeypatch.setattr(M, "_exch_stops", lambda *a, **k: {"on": True, "ran": NOW.isoformat(), "resting": {}})

    def dynamic_post(url, json=None, timeout=None):
        return fake_post(positions=dict(live_pos))(url, json=json, timeout=timeout)

    attempts = [0]

    def se_run_reject_then_close(**kwargs):
        attempts[0] += 1
        assert kwargs["limits_only"] is True
        assert kwargs["built"][0].close_only is True
        if attempts[0] == 1:
            return {"status": "flatten_incomplete", "orders": [], "failed": 1}
        live_pos.clear()
        return {"status": "flattened", "orders": [{"coin": "ETH", "side": -1, "qty": 1.0}], "failed": 0}

    monkeypatch.setattr(se, "run", se_run_reject_then_close)

    # Pass 1: close rejected -> must STAY armed in close-only retry mode!
    r1 = M.one_pass(env={"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": "0x" + "1" * 64}, exchange=FakeEx(), post=dynamic_post)
    assert r1["status"] == "flatten_incomplete"
    assert "close_only_retry" in r1
    assert M.armed() is not None and M.armed()["cap_usd"] == 5_000.0

    # Pass 2: retry runs (not 'off'), closes ETH flat, and THEN disarms cleanly!
    r2 = M.one_pass(env={"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": "0x" + "1" * 64}, exchange=FakeEx(), post=dynamic_post)
    assert r2["status"] == "flattened"
    assert "disarmed_after_flatten" in r2
    assert M.armed() is None
    assert attempts[0] == 2


def test_opus_r5_partial_account_read_unread_builder_dex_keeps_close_only_retry_armed(monkeypatch):
    """Opus 5.5 Round-5 Finding: unread builder_dex under PARTIAL_ACCOUNT_READ cannot disarm while xyz positions may still be open."""
    from apex.live import oms_switches as sw, stack_exec as se
    ready_cfg()
    M.set_config({"cap_usd": 5_000.0, "exch_stops": True, "flatten_keeps_stops": True})
    green = lambda now=None, post=None, cfg=None: {"items": [{"key": "armed", "ok": False, "label": "x"}, {"key": "limits", "ok": True, "label": "y"}]}
    M.arm("ARM MAINNET $5,000", now=NOW, check=green)
    M._save(M.CONFIG, {**M.config(), "cap_usd": 30_000.0})
    M.FLATTEN.parent.mkdir(parents=True, exist_ok=True)
    M.FLATTEN.write_text("owner flatten\n", encoding="utf-8")

    monkeypatch.setattr(sw, "PARTIAL_ACCOUNT_READ", True)
    monkeypatch.setattr(M, "_alert", lambda *a, **k: None)
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {
        "items": [{"key": "limits", "ok": True, "label": "ok"}],
        "account": {"equity": 5_000.0, "positions": {}, "mode": "unifiedAccount", "unread": ["builder_dex"]},
    })
    monkeypatch.setattr(M, "key_refusal", lambda *a, **k: None)
    monkeypatch.setattr(M, "ccxt_refusal", lambda *a, **k: None)
    monkeypatch.setattr(M, "_foreign_fills_checked", lambda *a, **k: ([], True))
    monkeypatch.setattr(M, "_exch_stops", lambda *a, **k: {"on": True, "held": "builder_dex unread"})
    monkeypatch.setattr(M, "builder_markets", lambda *a, **k: set())

    def se_run_main_flat(**kwargs):
        kwargs["built"][0].unread = ["builder_dex"]
        return {"status": "flattened", "orders": [], "failed": 0}

    monkeypatch.setattr(se, "run", se_run_main_flat)
    res = M.one_pass(env={"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": "0x" + "1" * 64}, exchange=FakeEx(), post=fake_post(positions={}))
    assert "close_only_retry" in res
    assert "disarmed_after_flatten" not in res
    assert M.armed() is not None and M.armed()["cap_usd"] == 5_000.0


# ------------------------------------------------------------------------------------------------ lookup first, never blindly resend
class TwoEx(FakeEx):
    """BTC and ETH perps. timeout: coins whose orders time out after the exchange may have taken them (nothing established)."""

    def __init__(self, **k):
        super().__init__(**k)
        self.markets = {f"{c}/USDC:USDC": {"swap": True, "quote": "USDC", "base": c} for c in ("BTC", "ETH")}
        self.timeout = set()

    def create_order(self, sym, *a, **k):
        self.sent.append((sym,) + a)
        if sym.split("/")[0] in self.timeout:
            raise TimeoutError("reply lost after acceptance")
        return self.resp


def reconciled(*ids, outcome="fill"):
    """What reconcile.mainnet_readiness leaves once the venue has answered for in-flight records: their outcome in reconcile.json's
    "resolved", beside SENT (it never writes SENT itself)."""
    p = M.SENT.parent / "reconcile.json"
    d = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    d.setdefault("resolved", {}).update({M.order_cloid(c).lower(): {"outcome": outcome, "t": 0} for c in ids})
    p.write_text(json.dumps(d), encoding="utf-8")


def lookup_venue(monkeypatch):
    M._save(M.ARMED, {"at": "now"})
    monkeypatch.setattr(M, "sent_price", lambda ex, sym, mid, side, slippage=None: mid)
    monkeypatch.setattr(M, "MARGIN_TTL_S", 0.0)
    v = M.MainnetVenue(TwoEx(), ADDR, 5000.0, fake_post(mids={"BTC": "100000", "ETH": "4000"}))
    monkeypatch.setattr(v, "real_account", lambda: (1000.0, {}, 0.1))
    return v


def btc(cid, side=1, reduce=False):
    return Order("BTC", side, 0.001, reduce, 100000.0, cid)


def eth(cid, side=1, reduce=False):
    return Order("ETH", side, 0.01, reduce, 4000.0, cid)


def sent_ids():
    from apex.live.reconcile import sent_ids as ids
    return ids(M.SENT)


def test_lookup_first_an_opening_that_timed_out_holds_new_openings_in_its_coin_until_reconciled(monkeypatch):
    """Audit P1 (go-live, 2026-11-27): a timed-out opening left its record open, and the next pass (an hour later, a limit pass, a
    CYCLE_ID_SUFFIX id) sent a second opening in the same coin under a new id while the first was still unknown."""
    v = lookup_venue(monkeypatch)
    v.ex.timeout.add("BTC")
    f = v.submit(btc("0xa1"))
    assert not f.ok and "TimeoutError" in f.error and len(v.ex.sent) == 1
    assert [r["c"] for r in M.inflight.pending(M.SENT)] == [M.order_cloid("0xa1").lower()]     # the timeout left it open
    v.ex.timeout.clear()
    for cid in ("0xa2", "0xa3"):
        f = v.submit(btc(cid))
        assert not f.ok and f.error.startswith("unresolved order on BTC: reconcile before retry"), f.error
        assert M.order_cloid(cid).lower() not in sent_ids()                 # refused before its record: never counted as sent
    assert len(v.ex.sent) == 1
    reconciled("0xa1", outcome="fill")                                     # the next readiness found its fill
    assert v.submit(btc("0xa4")).ok and len(v.ex.sent) == 2
    assert v.submit(btc("0xa2")).ok and len(v.ex.sent) == 3                # an id refused at lookup was never sent: it may go now


def test_lookup_first_never_holds_a_reduction_over_an_unresolved_opening(monkeypatch):
    """AGENTS.md: risk reductions are never blocked. A close, a trip's or a FLATTEN's under HALT, goes in a coin with an unknown opening."""
    v = lookup_venue(monkeypatch)
    v.ex.timeout.add("BTC")
    assert not v.submit(btc("0xb1")).ok
    v.ex.timeout.clear()
    assert v.submit(btc("0xb2", side=-1, reduce=True)).ok
    M.HALT.write_text("x")
    v.exit_slippage = "0.05"                                               # a FLATTEN's closes (stack_exec.flatten_now)
    assert v.submit(btc("0xb3", side=-1, reduce=True)).ok
    assert not v.submit(btc("0xb4")).ok                                    # HALT still refuses an opening
    assert [(s[2], s[5]["reduceOnly"]) for s in v.ex.sent] == [("buy", False), ("sell", True), ("sell", True)]


def test_lookup_first_a_sent_that_is_not_a_file_refuses_openings_and_lets_closes_go(monkeypatch):
    """Review of #244: sent_ids and inflight.read return nothing on an OSError, so a SENT that could not be read let openings go."""
    v = lookup_venue(monkeypatch)
    M.SENT.mkdir(parents=True)                                             # a folder where the file should be: a real OSError
    f = v.submit(btc("0xc1"))
    assert not f.ok and f.error.startswith("unresolved order on BTC: reconcile before retry (SENT unreadable:"), f.error
    assert v.submit(btc("0xc2", side=-1, reduce=True)).ok                  # its record cannot be written either: a close still goes
    assert [(s[2], s[5]["reduceOnly"]) for s in v.ex.sent] == [("sell", True)]


def test_lookup_first_a_locked_sent_refuses_openings_and_lets_closes_go(monkeypatch):
    v = lookup_venue(monkeypatch)
    assert v.submit(btc("0xc3")).ok
    read = Path.open

    def locked(self, mode="r", *a, **k):                                   # another program holds the file (Windows sharing): any read of
        if Path(self) == M.SENT and "r" in mode:                           # it fails at the open, whole read or the kept index's tail read
            raise PermissionError(13, "The process cannot access the file because it is being used by another process")
        return read(self, mode, *a, **k)
    monkeypatch.setattr(Path, "open", locked)
    f = v.submit(eth("0xc4"))
    assert not f.ok and "SENT unreadable: PermissionError" in f.error and f.error.startswith("unresolved order on ETH")
    assert v.submit(btc("0xc5", side=-1, reduce=True)).ok
    assert [s[2] for s in v.ex.sent] == ["buy", "sell"]


@pytest.mark.parametrize("damage", [
    b'{"c": "0xdead", "t": 1, "ev": "open", "coin": "BT',                 # torn by a power cut mid-append
    b"\x00" * 64,                                                          # a block the disk left zeroed
    b"\xff\xfe\xfd not utf-8",                                             # bytes that are not text
    b'{"c": "0xbeef", "t": 1, "ev": "open"}',                              # an open record with no coin
    b'{"t": 1, "ev": "open", "coin": "ETH"}',                              # and one with no id
    b'["c", "0xfeed"]',                                                    # JSON that is not a record
], ids=["torn", "nul", "not-utf8", "open-no-coin", "open-no-id", "not-a-record"])
def test_lookup_first_a_damaged_line_in_sent_refuses_every_opening_and_lets_closes_go(monkeypatch, damage):
    """Review of #244: sent_ids and inflight.read skip a line they cannot parse, so a damaged open record hid its coin's hold."""
    v = lookup_venue(monkeypatch)
    assert v.submit(btc("0xc6")).ok
    with open(M.SENT, "ab") as fh:
        fh.write(damage)                                                   # no line end: the next append adds one first
    assert v.submit(btc("0xc7", side=-1, reduce=True)).ok                  # a close goes, and appends after the damage
    for o in (btc("0xc8"), eth("0xc9")):
        f = v.submit(o)
        assert not f.ok and f.error == f"unresolved order on {o.coin}: reconcile before retry (SENT corrupt)", f.error
    assert v.submit(btc("0xc6")).error == M.DUPLICATE_SKIP                 # the intact lines still catch a repeat, opening
    assert v.submit(btc("0xc7", side=-1, reduce=True)).error == M.DUPLICATE_SKIP      # or close
    assert [s[5]["clientOrderId"] for s in v.ex.sent] == [M.order_cloid("0xc6"), M.order_cloid("0xc7")]


def test_lookup_first_a_resting_order_is_not_an_outcome_that_clears_the_hold(monkeypatch):
    """Review of #244: REST (open, triggered, waiting for its trigger) is in inflight.OUTCOMES, but the order is still on the book."""
    v = lookup_venue(monkeypatch)
    v.ex.resp = {"status": "open", "filled": 0, "average": None}           # the venue says it rests
    f = v.submit(btc("0xr1"))
    assert not f.ok and "unconfirmed" in f.error
    assert M.inflight.read(M.SENT)[M.order_cloid("0xr1").lower()]["outcome"] == M.inflight.REST     # closed as REST in SENT
    v.ex.resp = {"filled": 1.0, "average": 100000.0}
    assert v.submit(btc("0xr2")).error.startswith("unresolved order on BTC: reconcile before retry (in flight:")
    reconciled("0xr1", outcome="rest")                                     # reconcile finds it still resting
    assert not v.submit(btc("0xr2")).ok
    reconciled("0xr1", outcome="cancel")                                   # then cancelled
    assert v.submit(btc("0xr2")).ok
    v.ex.timeout.add("ETH")
    assert not v.submit(eth("0xr3")).ok                                    # no answer at all, then reconcile says it rests
    v.ex.timeout.clear()
    reconciled("0xr3", outcome="rest")
    assert not v.submit(eth("0xr4")).ok
    assert M.inflight.record_close(M.SENT, M.order_cloid("0xr3"), M.inflight.FILL)    # a terminal close in SENT clears it too
    assert v.submit(eth("0xr4")).ok
    assert v.submit(btc("0xr5", side=-1, reduce=True)).ok                  # a close never waited on any of it
    assert [s[5]["clientOrderId"] for s in v.ex.sent] == [M.order_cloid(c) for c in ("0xr1", "0xr2", "0xr3", "0xr4", "0xr5")]


def test_lookup_first_legacy_id_lines_catch_repeats_and_are_not_damage(monkeypatch):
    """SENT's plain {"c", "t"} lines from before 2026-11-20, and its {"since"} start line, have no event or coin: still ids, not damage."""
    v = lookup_venue(monkeypatch)
    M.record_sent(M.order_cloid("0xl1"))                                   # the old plain line, as record_sent writes it with no order
    M.inflight.append_lines(M.SENT, [{"c": M.order_cloid("0xl2").upper(), "t": 1}])
    assert v.submit(btc("0xl1")).error == M.DUPLICATE_SKIP
    assert v.submit(btc("0xl2", side=-1, reduce=True)).error == M.DUPLICATE_SKIP
    assert v.submit(btc("0xl3")).ok and v.submit(eth("0xl4")).ok           # no false "SENT corrupt"
    assert json.loads(M.SENT.read_text(encoding="utf-8").splitlines()[0]).keys() == {"since"}


def test_lookup_first_perp_coin_names_compare_without_case_or_suffix_and_spot_stays_apart(monkeypatch):
    v = lookup_venue(monkeypatch)
    now = 1
    M.inflight.append_lines(M.SENT, [M.inflight.open_line(M.order_cloid("0xn1"), "btc/USDC:USDC", 1, 0.1, "p", now),
                                      M.inflight.open_line(M.order_cloid("0xn2"), "HYPE/USDC", 1, 1.0, "p", now)])
    assert v.submit(btc("0xn3")).error.startswith("unresolved order on BTC")
    assert M.lookup_first("HYPE", M.order_cloid("0xn4"), False) == ""      # a spot buy with no answer does not hold the perp's short
    assert M.lookup_first("HYPE/USDC", M.order_cloid("0xn4"), False).startswith("unresolved order on HYPE/USDC")


@pytest.mark.parametrize("outcome", ["fill", "cancel", "reject", "absent"])
def test_lookup_first_an_outcome_from_reconcile_or_a_close_in_sent_lets_the_coin_open_again(monkeypatch, outcome):
    v = lookup_venue(monkeypatch)
    v.ex.timeout.add("BTC")
    assert not v.submit(btc("0xd1")).ok and not v.submit(btc("0xd2")).ok
    v.ex.timeout.clear()
    p = M.SENT.parent / "reconcile.json"
    p.write_text('{"resolved": {', encoding="utf-8")                       # torn: nothing counts as resolved by it
    assert not v.submit(btc("0xd3")).ok
    p.write_text(json.dumps({"resolved": {M.order_cloid("0xd1").lower(): {"outcome": "recent"}}}), encoding="utf-8")
    assert not v.submit(btc("0xd3")).ok                                    # not an outcome: still unknown
    reconciled("0xd1", outcome=outcome)
    assert v.submit(btc("0xd3")).ok and len(v.ex.sent) == 2
    v.ex.timeout.add("BTC")
    assert not v.submit(btc("0xd4")).ok
    assert M.inflight.record_close(M.SENT, M.order_cloid("0xd4"), outcome)  # closed in SENT itself (the answer, a later close)
    v.ex.timeout.clear()
    assert v.submit(btc("0xd5")).ok and len(v.ex.sent) == 4


def test_lookup_first_the_same_id_goes_to_the_exchange_once_opening_or_close(monkeypatch):
    v = lookup_venue(monkeypatch)
    assert v.submit(btc("0xe1")).ok
    f = v.submit(btc("0xe1"))
    assert not f.ok and f.error == M.DUPLICATE_SKIP
    assert v.submit(btc("0xe2", side=-1, reduce=True)).ok
    assert v.submit(btc("0xe2", side=-1, reduce=True)).error == M.DUPLICATE_SKIP
    v.ex.timeout.add("BTC")
    assert not v.submit(btc("0xe3", side=-1, reduce=True)).ok              # a close with no answer: its id is not sent again either
    assert v.submit(btc("0xe3", side=-1, reduce=True)).error == M.DUPLICATE_SKIP
    v.ex.timeout.clear()
    again = lookup_venue(monkeypatch)                                       # the 5-minute retry or a restart reads the same SENT
    assert again.submit(btc("0xe1")).error == M.DUPLICATE_SKIP and again.ex.sent == []
    upper = M.order_cloid("0xe4").upper()                                  # a line written in capitals: the same id
    M.inflight.append_lines(M.SENT, [{"c": upper, "t": 1}])
    assert v.submit(btc("0xe4")).error == M.DUPLICATE_SKIP
    assert [s[5]["clientOrderId"] for s in v.ex.sent] == [M.order_cloid(c) for c in ("0xe1", "0xe2", "0xe3")]


def test_lookup_first_holds_only_the_coin_with_the_unresolved_order(monkeypatch):
    v = lookup_venue(monkeypatch)
    v.ex.timeout |= {"BTC", "ETH"}
    assert not v.submit(btc("0xf1")).ok and not v.submit(eth("0xf2")).ok
    v.ex.timeout.clear()
    reconciled("0xf1", outcome="fill")                                     # BTC answered for, ETH not yet
    assert v.submit(btc("0xf3")).ok
    f = v.submit(eth("0xf4"))
    assert not f.ok and f.error.startswith("unresolved order on ETH: reconcile before retry")
    assert v.submit(eth("0xf5", side=-1, reduce=True)).ok                  # its close still goes
    assert [s[0].split("/")[0] for s in v.ex.sent] == ["BTC", "ETH", "BTC", "ETH"]


def test_lookup_first_the_readiness_reconcile_is_what_clears_the_hold(monkeypatch):
    """End to end on the real reader: the next readiness asks the venue about the open record by its id and keeps the answer in
    reconcile.json; the opening it held then goes."""
    from apex.live import reconcile as rc
    v = lookup_venue(monkeypatch)
    v.ex.timeout.add("BTC")
    assert not v.submit(btc("0x01")).ok
    v.ex.timeout.clear()
    cid = M.order_cloid("0x01").lower()
    t = int(M.inflight.pending(M.SENT)[0]["t"])
    asked = []

    def post(url, json=None, timeout=None):
        kind = json["type"]
        if kind == "orderStatus":
            asked.append(json["oid"])
            return Resp({"status": "order", "order": {"status": "filled", "order": {"oid": 7, "cloid": cid}}})
        if kind in ("userFillsByTime", "frontendOpenOrders"):
            return Resp([])
        if kind == "meta":
            return Resp({"universe": []})
        raise AssertionError(kind)
    rc.mainnet_readiness(ADDR, post, {"BTC": 0.001}, now_ms=t + int(1000 * (rc.GRACE_S + 60)))
    rep = json.loads((M.STATE / rc.FILE).read_text(encoding="utf-8"))
    assert asked == [cid] and rep["resolved"][cid]["outcome"] == "fill", rep.get("findings")
    assert not v.submit(btc("0x01")).ok                                    # its own id still never goes again
    assert v.submit(btc("0x02")).ok and len(v.ex.sent) == 2
    assert M.inflight.pending(M.SENT)[0]["c"] == cid                         # SENT is the loop's alone: reconcile never wrote it

"""Wave 53-1 (Lane B): strict mainnet HTTPS client + read-only spec probe, and the all-7-rail mainnet wiring with the micro-canary.

Offline only. Every venue is a fake injected into the REAL transport classes (HLUniversalTransport, BinanceSignedTransport behind
CexRoutingTransport, DeribitV2SignedTransport, Mt5BridgeTransport on a tmp_path bridge folder, KalshiRestTransport,
EvmPrivateRelayTransport, SolanaJitoBundleTransport), and an autouse guard makes any real socket use fail the test. Credentials are
throwaway strings built here; no secret file is read.
"""
from __future__ import annotations

import ast
import base64
import hashlib
import io
import json
import os
import pickle
import socket
import ssl
import stat
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import pytest
from eth_account import Account

from apex.live import cex_signed_transports as C
from apex.live import deribit_mt5_pred_transports as T
from apex.live import hl_universal_transport as H
from apex.live import mainnet_fleet_wiring as W
from apex.live import mainnet_http_and_probe as P
from apex.live import onchain_relay_transports as R
from apex.live import universal_fleet_launcher as F
from tests.test_live_reachability import compute_live_reachable
from tests.pred_counsel_fixture import counsel_env

ROOT = Path(__file__).resolve().parents[1]
NEW_MODULES = ("apex/live/mainnet_http_and_probe.py", "apex/live/mainnet_fleet_wiring.py")
D = Decimal
NOW_MS = 1_800_000_000_000


def CLOCK():
    return datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)


ADDR = "0x" + "12" * 20
RELAY_KEY = "0x" + "12" * 32                                         # test-only key: I11 recovers the relay bundle signer
RELAY_ADDR = Account.from_key(RELAY_KEY).address.lower()


EVM_TARGET = "0xaAaAaAaaAaAaAaaAaAAAAAAAAaaaAaAaAaaAaaAa"
REPAY_SELECTOR = "0x573ade81"
REDUCTION_TARGETS = {"pools": [EVM_TARGET]}                             # W62 C1 (relay I9): reductions proven from the signed bytes


def signed_evm_tx(nonce: int, *, reduction: bool = False) -> str:
    repay = [int("c3" * 20, 16), 1, 2, int(RELAY_ADDR, 16)]                # repay(asset, 1, rateMode 2, onBehalfOf = us)
    data = bytes.fromhex(REPAY_SELECTOR[2:]) + b"".join(v.to_bytes(32, "big") for v in repay) if reduction else b""
    tx = {"type": 2, "chainId": 1, "nonce": nonce, "gas": 200_000, "to": EVM_TARGET, "value": 0,
          "data": data, "maxFeePerGas": 30 * 10 ** 9, "maxPriorityFeePerGas": 10 ** 9}
    return "0x" + Account.sign_transaction(tx, RELAY_KEY).raw_transaction.hex().removeprefix("0x")
CEX_KEY = "w53-dry-run-key-0001"
CEX_SECRET = "w53-dry-run-secret-not-a-credential"
DRB_ID = "drb-client-id-" + "w53-test"
DRB_SECRET = "drb-client-secret-" + "w53-not-real"
DRB_TOKEN = "drb-access-token-" + "w53-not-real"
KALSHI_KEY = "kalshi-key-id-" + "w53-not-real"
FLASHBOTS = "https://relay.flashbots.net"
EVM_RPC_HOST = "rpc.evm-provider.example"
EVM_RPC = f"https://{EVM_RPC_HOST}/v1"
FB_SIG = "0x" + "34" * 20 + ":0x" + "56" * 65
JITO_FRA = "https://frankfurt.mainnet.block-engine.jito.wtf/api/v1/bundles"
SOL_RPC_HOST = "jito-rpc.solana-provider.example"
SOL_RPC = f"https://{SOL_RPC_HOST}/"
OWNER_HOSTS = (EVM_RPC_HOST, SOL_RPC_HOST)

HL, CEX, DRB, MT5, PRED, DEFI, MEV = ("HL_UNIVERSAL_PERP_HIP3", "CEX_MULTI_VENUE_PERP_SPOT", "DERIBIT_OPTIONS_VOL_SURFACE",
                                      "MT5_GOLD_FX_BRIDGE", "PREDICTION_MARKETS_WEATHER", "DEFI_YIELD_ACTIVE_CLMM_LP",
                                      "ZERO_CAP_MEV_FLASHLOAN_11BOTS")
TAG = {HL: "hl", CEX: "cex", DRB: "drb", MT5: "mt5", PRED: "pred", DEFI: "defi", MEV: "mev"}
SYMS = {HL: "xyz:TSLA", CEX: "BTCUSDT", DRB: "BTC-26MAR27-90000-P", MT5: "XAUUSD", PRED: "KXHIGHNY-26DEC03-B45.5",
        DEFI: "UNIV3-ETH-USDC", MEV: "FLASH-ARB"}
TRANSPORT_FLAGS = {"APEX_HL_UNIVERSAL_LIVE_ARMED": "1", "APEX_CEX_MULTI_VENUE_LIVE_ARMED": "1", "APEX_DERIBIT_TRANSPORT_ARMED": "1",
                   "APEX_MT5_BRIDGE_ARMED": "1", "APEX_KALSHI_TRANSPORT_ARMED": "1", "APEX_EVM_PRIVATE_RELAY_LIVE_ARMED": "1",
                   "APEX_SOLANA_JITO_LIVE_ARMED": "1", **counsel_env("kalshi")}
ALL_FLAGS = (W.MAINNET_MODE_ENV, F.MASTER_ARM_ENV, "APEX_POLYMARKET_TRANSPORT_ARMED", "APEX_SUI_PTB_LIVE_ARMED", *TRANSPORT_FLAGS,
             *(F.venue_arm_env(r) for r in F.VENUE_RAILS))


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*_a, **_k):
        raise AssertionError("network use in an offline wave-53 test")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    for flag in ALL_FLAGS:
        monkeypatch.delenv(flag, raising=False)


def live_env(mode=W.MODE_LIVE_MAINNET_CANARY, rails=F.VENUE_RAILS, *, master=True, transports=True):
    env = {W.MAINNET_MODE_ENV: mode} if mode else {}
    if master:
        env[F.MASTER_ARM_ENV] = "1"
    env.update({F.venue_arm_env(r): "1" for r in rails})
    if transports:
        env.update(TRANSPORT_FLAGS)
    return env


def intent(rail, k=0, *, notional="20", side="BUY", reduce_only=False, proof=True, max_slip="50", iid=None):
    return F.StrategyIntent(intent_id=iid or f"w53-{TAG[rail]}-{k}", rail_id=rail, strategy_id="s53", symbol=SYMS[rail], side=side,
                            notional_usd=notional, proof_gate_passed=proof, reduce_only=reduce_only, expected_slippage_bps="5",
                            max_slippage_bps=max_slip)


def one_per_rail(k=0, rails=F.VENUE_RAILS):
    return [intent(r, k) for r in rails]


# ===================================================================================================== venue fakes
HL_MARKETS = [H.HLMarket("BTC", 0, 5), H.HLMarket("xyz:TSLA", H.hip3_asset_id(1, 3), 3)]


def hl_ok(st):
    return {"status": "ok", "response": {"type": "order", "data": {"statuses": [st]}}}


HL_FILLED = hl_ok({"filled": {"totalSz": "0.08", "avgPx": "250", "oid": 7}})


class FakeHL:
    def __init__(self, answers=()):
        self.answers, self.posts, self.cancels = list(answers), [], []

    def __call__(self, url, headers, body):
        u = urlsplit(url)
        assert u.hostname == "api.hyperliquid.xyz" and u.path == "/exchange"
        doc = json.loads(body, parse_float=D)
        if doc["action"].get("type") != "order":                         # cancelByCloid from flatten
            self.cancels.append(doc["action"])
            return 200, json.dumps({"status": "ok", "response": {"type": "cancel", "data": {"statuses": ["success"]}}})
        self.posts.append(doc)
        ans = self.answers.pop(0) if self.answers else HL_FILLED
        if isinstance(ans, Exception):
            raise ans
        return ans if isinstance(ans, tuple) else (200, json.dumps(ans))

    def orders(self):
        return [p["action"]["orders"][0] for p in self.posts]


def hl_signer(action, nonce, vault_address):
    return {"r": "0x" + "ab" * 32, "s": "0x" + "cd" * 32, "v": 27}


def hl_builder(qty=D("0.08"), price=D("250"), flip_reduce=False):
    def build(o):
        return {"kind": "order", "venue": "hyperliquid", "symbol": "xyz:TSLA", "market_type": "perp", "side": o["side"].lower(),
                "qty": qty, "price": price, "cloid": o["venue_cloid"], "reduce_only": False if flip_reduce else o["reduce_only"],
                "tif": "Ioc"}
    return build


class FakeCex:
    def __init__(self, routes):
        self.routes, self.calls = dict(routes), []

    def __call__(self, method, url, headers, body):
        u = urlsplit(url)
        call = SimpleNamespace(method=method, host=u.hostname, path=u.path, params=dict(parse_qsl(u.query, keep_blank_values=True)),
                               headers=dict(headers))
        self.calls.append(call)
        ans = self.routes[(method, u.path)]
        ans = ans(call) if callable(ans) else ans
        status, obj = ans if isinstance(ans, tuple) else (200, ans)
        return status, json.dumps(obj)

    def to(self, path, method=None):
        return [c for c in self.calls if c.path == path and (method is None or c.method == method)]


BIN_SPOT = [C.CexInstrument("binance", "BTCUSDT", "spot", D("0.01"), D("0.00001"), D("0.00001"), D("5"))]


def bin_fake():
    return FakeCex({("GET", "/api/v3/time"): {"serverTime": NOW_MS},
                    ("DELETE", "/api/v3/order"): (400, {"code": -2011, "msg": "Unknown order sent."}),
                    ("POST", "/api/v3/order"): lambda c: {"status": "FILLED", "executedQty": c.params["quantity"],
                                                          "clientOrderId": c.params["newClientOrderId"]}})


def cex_builder(o):
    return {"kind": "order", "venue": "binance", "symbol": "BTCUSDT", "market_type": "spot", "side": o["side"].lower(),
            "qty": D("0.0002"), "price": D("97000"), "cloid": o["venue_cloid"], "reduce_only": o["reduce_only"], "tif": "Ioc"}


class DeribitVenue:
    def __init__(self):
        self.orders, self.methods = [], []

    def __call__(self, req):
        assert isinstance(req, T.HttpRequest) and req.url.startswith("https://www.deribit.com/api/v2/")
        doc = json.loads(req.body.decode("utf-8"), parse_float=D)
        rid, method, params = doc["id"], doc["method"], doc["params"]
        self.methods.append(method)
        if method == "public/auth":
            return 200, T.dumps_exact({"jsonrpc": "2.0", "id": rid, "result": {"access_token": DRB_TOKEN, "expires_in": 900}})
        assert req.headers["Authorization"] == "Bearer " + DRB_TOKEN
        if method == "private/cancel_by_label":
            return 200, T.dumps_exact({"jsonrpc": "2.0", "id": rid, "result": 0})
        assert method in ("private/buy", "private/sell")
        order = {"order_id": f"BTC-{len(self.orders) + 1}", "label": params["label"], "instrument_name": params["instrument_name"],
                 "direction": "buy" if method == "private/buy" else "sell", "order_state": "open", "amount": params["amount"],
                 "filled_amount": D("0"), "price": params.get("price", "market_price"), "reduce_only": params["reduce_only"],
                 "post_only": False}
        self.orders.append(order)
        return 200, T.dumps_exact({"jsonrpc": "2.0", "id": rid, "result": {"order": order, "trades": []}})


def drb_builder(price=D("0.0022")):
    def build(o):
        buy = o["side"] == "BUY"
        return {"venue": "deribit", "method": "private/buy" if buy else "private/sell", "instrument_name": SYMS[DRB], "side": o["side"],
                "amount": D("0.1"), "type": "limit", "price": price, "label": o["venue_cloid"], "cloid": o["venue_cloid"],
                "reduce_only": o["reduce_only"]}
    return build


def drb_notional_usd(p):                       # owner estimator: premium in BTC x a fixed test index price
    return p["amount"] * p["price"] * D("90000")


def write_heartbeat(bridge, trade_mode="REAL", margin_mode="HEDGING", mtime_ms=NOW_MS - 1_000):
    bridge.mkdir(parents=True, exist_ok=True)
    p = bridge / "heartbeat.json"
    p.write_text(json.dumps({"trade_mode": trade_mode, "margin_mode": margin_mode}), encoding="utf-8")
    os.utime(p, ns=(mtime_ms * 1_000_000, mtime_ms * 1_000_000))
    return p


def mt5_builder(o):
    red = o["reduce_only"]
    return {"venue": "icmarkets_mt5", "action": "DEAL", "order_type": "MARKET", "symbol": "XAUUSD", "side": o["side"], "volume": D("0.01"),
            "sl": None if red else D("2340.00"), "tp": None, "magic": 53, "comment": o["venue_cloid"], "cloid": o["venue_cloid"],
            "reduce_only": red, "position_ticket": 777 if red else None}


def mt5_risk_to_stop_usd(p):                   # owner estimator: loss at the stop, (2350 - sl) x lots x 100 oz
    return (D("2350") - p["sl"]) * p["volume"] * D("100")


def mt5_full_notional_usd(p):                  # 0.01 lot of gold is ~1 oz: ~$2,350 of notional, far above any micro-canary
    return D("2350") * p["volume"] * D("100")


class KalshiVenue:
    def __init__(self, fail_first=0):
        self.orders, self.requests, self.fail = [], [], fail_first

    def __call__(self, req):
        assert req.url.startswith("https://api.elections.kalshi.com/trade-api/v2/")
        self.requests.append((req.method, req.path))
        if self.fail:
            self.fail -= 1
            raise TimeoutError("timed out talking to the venue")
        if req.method == "GET":
            return 200, json.dumps({"orders": self.orders, "cursor": ""})
        if req.method == "DELETE":
            mine = next(o for o in self.orders if o["order_id"] == req.path.rsplit("/", 1)[1])
            mine["status"] = "canceled"
            return 200, json.dumps({"order": mine})
        assert req.method == "POST"
        b = json.loads(req.body.decode("utf-8"))
        if any(o["client_order_id"] == b["client_order_id"] for o in self.orders):
            return 409, '{"error":{"code":"order_already_exists"}}'
        o = {"order_id": f"o-{len(self.orders) + 1}", "client_order_id": b["client_order_id"], "ticker": b["ticker"],
             "status": "resting", "side": b["side"], "action": b["action"], "fill_count": 0, "reduce_only": b["reduce_only"]}
        self.orders.append(o)
        return 201, json.dumps({"order": o})


def ks_signer(msg):
    return base64.b64encode(hashlib.sha256(b"k" + msg).digest()).decode()


def ks_builder(o):
    return {"venue": "kalshi", "market_id": SYMS[PRED], "outcome": "YES", "side": o["side"], "size": D("10"), "price": D("0.56"),
            "cloid": o["venue_cloid"], "client_order_id": o["venue_cloid"], "reduce_only": o["reduce_only"], "count": 10,
            "price_cents": 56}


class FakeRelay:
    def __init__(self, answers):
        self.answers, self.calls = dict(answers), []

    def __call__(self, url, body, headers):
        req = json.loads(body.decode())
        self.calls.append((url, req["method"]))
        ans = self.answers[req["method"]]
        return 200, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": ans}).encode()

    def methods(self):
        return [m for _u, m in self.calls]


EVM_OK = {"eth_callBundle": {"results": [{"txHash": "0x" + "01" * 32, "gasUsed": 21000}], "totalGasUsed": 21000,
                             "gasFees": "1000000000000000"},
          "eth_getBalance": hex(10 ** 18), "eth_sendBundle": {"bundleHash": "0x" + "ef" * 32}, "eth_cancelBundle": None}
JITO_OK = {"simulateBundle": {"context": {"slot": 1}, "value": {"summary": "succeeded", "transactionResults": [{}]}},
           "getBalance": {"context": {"slot": 1}, "value": 10 ** 9}, "sendBundle": "ab" * 32}
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58encode(data: bytes) -> str:
    n = int.from_bytes(data, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return "1" * (len(data) - len(data.lstrip(b"\x00"))) + out


FEE_PAYER = b58encode(bytes(range(1, 33)))


def sol_b64(tag):
    sig = bytes((tag + i) % 255 + 1 for i in range(64))
    # keys [fee payer, program]: I11 reads the fee payer as a required signer
    return base64.b64encode(b"\x01" + sig + b"\x01\x00\x01\x02" + bytes(range(1, 33)) + bytes([tag]) * 72).decode()


def _tag(o):
    return int(hashlib.sha256(o["intent_id"].encode()).hexdigest()[:6], 16)


def evm_builder(t):
    def build(o):
        n = _tag(o)
        return t.build_bundle([signed_evm_tx(n, reduction=o["reduce_only"])], target_block=100 + n % 1000, min_timestamp=0,
                              max_timestamp=60).bundle_id
    return build


def jito_builder(t):
    def build(o):
        return t.build_bundle([sol_b64(_tag(o) % 200 + 1)], tip_lamports=10_000).bundle_id
    return build


def wire(tmp_path, env, *, mode=W.MODE_LIVE_MAINNET_CANARY, unwind=True, policy=None, caps=None, hl_answers=(), ks_fail=0,
         hl_qty=D("0.08"), drb_price=D("0.0022"), mt5_trade_mode="REAL", mt5_estimator=mt5_risk_to_stop_usd, drb_estimator=True,
         hl_flip=False, rails=F.VENUE_RAILS, unwind_override=None, defi_notional=D("20"), mev_notional=D("1")):
    fx = SimpleNamespace(env=env, unwind_calls=[])
    fx.hl = FakeHL(hl_answers)
    fx.hl_t = H.HLUniversalTransport(HL_MARKETS, user_address=ADDR, sign_action=hl_signer, http_post=fx.hl, allow_network=True, env=env,
                                     clock_ms=lambda: NOW_MS)
    fx.cex = bin_fake()
    fx.bin_t = C.BinanceSignedTransport(BIN_SPOT, creds=C.CexCredentials("binance", CEX_KEY, CEX_SECRET), http_request=fx.cex,
                                        allow_network=True, env=env, clock_ms=lambda: NOW_MS, sleep_ms=lambda ms: None)
    fx.cex_t = C.CexRoutingTransport([fx.bin_t])
    fx.drb = DeribitVenue()
    fx.drb_t = T.DeribitV2SignedTransport(client_id=DRB_ID, client_secret=DRB_SECRET, http=fx.drb, allow_network=True, env=env)
    fx.bridge = tmp_path / "bridge"
    write_heartbeat(fx.bridge, mt5_trade_mode)
    fx.mt5_t = T.Mt5BridgeTransport(bridge_dir=fx.bridge, allow_network=True, env=env, clock_ms=lambda: NOW_MS, require_real_account=True)
    fx.ks = KalshiVenue(ks_fail)
    fx.ks_t = T.KalshiRestTransport(key_id=KALSHI_KEY, signer=ks_signer, http=fx.ks, allow_network=True, env=env, clock_ms=lambda: NOW_MS)
    fx.evm = FakeRelay(EVM_OK)
    fx.evm_t = R.EvmPrivateRelayTransport(chain="ethereum", relay_url=FLASHBOTS, balance_rpc_url=EVM_RPC, sender_address=RELAY_ADDR,
                                          min_gas_balance_wei=10 ** 17, balance_rpc_allowed_hosts=[EVM_RPC_HOST],
                                          auth_signer=lambda body: FB_SIG, env=env, allow_network=True, poster=fx.evm,
                                          reduction_targets=REDUCTION_TARGETS)
    fx.jito = FakeRelay(JITO_OK)
    fx.jito_t = R.SolanaJitoBundleTransport(block_engine_url=JITO_FRA, simulation_rpc_url=SOL_RPC, simulation_allowed_hosts=[SOL_RPC_HOST],
                                            fee_payer=FEE_PAYER, max_tip_lamports=100_000, min_balance_lamports=5_000_000, env=env,
                                            allow_network=True, poster=fx.jito)

    def unwinder(rail):
        if unwind_override is not None:
            return unwind_override
        if not unwind:
            return None

        def provide(reason):
            fx.unwind_calls.append((rail, reason))
            return [{"intent_id": f"unwind-{TAG[rail]}-{len(fx.unwind_calls)}", "symbol": SYMS[rail], "side": "SELL", "reduce_only": True}]
        return provide

    bindings = {
        HL: W.RailBinding(HL, fx.hl_t, hl_builder(hl_qty, flip_reduce=hl_flip), unwind_orders=unwinder(HL)),
        CEX: W.RailBinding(CEX, fx.cex_t, cex_builder, unwind_orders=unwinder(CEX)),
        DRB: W.RailBinding(DRB, fx.drb_t, drb_builder(drb_price), payload_notional_usd=drb_notional_usd if drb_estimator else None,
                           unwind_orders=unwinder(DRB)),
        MT5: W.RailBinding(MT5, fx.mt5_t, mt5_builder, payload_notional_usd=mt5_estimator, unwind_orders=unwinder(MT5)),
        PRED: W.RailBinding(PRED, fx.ks_t, ks_builder, unwind_orders=unwinder(PRED)),
        DEFI: W.RailBinding(DEFI, fx.evm_t, evm_builder(fx.evm_t), payload_notional_usd=lambda bid: defi_notional,
                            unwind_orders=unwinder(DEFI)),
        MEV: W.RailBinding(MEV, fx.jito_t, jito_builder(fx.jito_t), payload_notional_usd=lambda bid: mev_notional),
    }
    full = mode == W.MODE_LIVE_MAINNET_FULL and bool(caps)          # R-049: FULL needs a budget and a day-loss limit per capped rail
    fx.rt = W.MainnetFleetRuntime(tmp_path / "state", mode=mode, bindings=[bindings[r] for r in rails], canary_policy=policy,
                                  owner_caps_usd=caps, env=env, clock=CLOCK, extra_mainnet_hosts=OWNER_HOSTS,
                                  owner_open_budgets_usd={r: "100000" for r in caps} if full else None,
                                  owner_day_loss_limits_usd={r: "1000" for r in caps} if full else None)
    for r in (caps if full else ()):
        assert fx.rt.launcher.update_day_pnl(r, "0", "0", CLOCK())["ok"]
    return fx


def by_rail(rep):
    out = {}
    for d in rep["decisions"]:
        out.setdefault(d["rail_id"], []).append(d)
    return out


def journal_kinds(tmp_path):
    raw = (tmp_path / "state" / F.JOURNAL_NAME).read_text(encoding="ascii").splitlines()
    return [json.loads(line)["kind"] for line in raw]


def nothing_sent(fx):
    return (fx.hl.posts == [] and fx.cex.to("/api/v3/order") == [] and fx.drb.orders == [] and not (fx.bridge / "inbox").exists()
            and fx.ks.requests == [] and fx.evm.calls == [] and fx.jito.calls == [])


# ===================================================================================================== posture
def test_new_modules_are_not_live_reachable_and_declare_not_capable():
    reachable = compute_live_reachable(ROOT)
    for rel in NEW_MODULES:
        assert rel not in reachable, f"{rel} must stay outside the live import graph"
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        consts = {t.id: s.value.value for s in tree.body if isinstance(s, ast.Assign) and isinstance(s.value, ast.Constant)
                  for t in s.targets if isinstance(t, ast.Name)}
        assert consts["LIVE_ORDER_CAPABLE"] is False and consts["STRICT_MAINNET_ONLY"] is True and consts["TESTNET_ALLOWED"] is False
    for mod in (W, P):
        assert mod.LIVE_ORDER_CAPABLE is False and mod.STRICT_MAINNET_ONLY is True and mod.TESTNET_ALLOWED is False
    assert F.TESTNET_ALLOWED is False and F.LIVE_LOCKED_RAILS == {} and F.LIVE_ORDER_CAPABLE is False
    assert T.OWNER_MT5_POLICY_DISARMED_DEFAULT is True and T.STRICT_MAINNET_ONLY_DEFAULT is True
    assert W.RUNTIME_MODES == ("PAPER_SHADOW", "LIVE_MAINNET_CANARY", "LIVE_MAINNET_FULL")
    assert not any("TEST" in m for m in W.RUNTIME_MODES) and W.MODE_TIERS[W.MODE_PAPER_SHADOW] == "PAPER"
    for src in NEW_MODULES:                                            # stdlib-only network path; no third-party HTTP stack
        text = (ROOT / src).read_text(encoding="utf-8")
        assert "import requests" not in text and "urllib3" not in text and "httpx" not in text and "aiohttp" not in text


def test_every_rail_has_a_style_a_transport_type_and_a_deterministic_venue_cloid():
    assert set(W.RAIL_STYLES) == set(F.VENUE_RAILS) == set(W.RAIL_TRANSPORT_TYPES)
    cid = intent(HL).client_id
    assert W.venue_cloid(HL, cid) == cid == W.venue_cloid(DRB, cid) == W.venue_cloid(PRED, cid)
    cex = W.venue_cloid(CEX, cid)
    assert C.ROUTER_CLOID.fullmatch(cex) and cex == "ax" + cid[2:32]
    mt5 = W.venue_cloid(MT5, cid)
    assert len(mt5) == 24 and T.mt5_comment(mt5) == mt5 and mt5 == "apx" + cid[2:23]
    assert W.venue_cloid(CEX, intent(CEX).client_id) == W.venue_cloid(CEX, intent(CEX).client_id)
    for bad in ("0X" + "a" * 32, "0x" + "A" * 32, "0x" + "a" * 31, None, 7):
        with pytest.raises(W.MainnetWiringError):
            W.venue_cloid(HL, bad)


# ===================================================================================================== PAPER_SHADOW
def test_paper_shadow_is_the_default_and_never_sends_even_fully_armed(tmp_path):
    env = live_env(W.MODE_LIVE_MAINNET_FULL)
    fx = wire(tmp_path, env, mode=W.MODE_PAPER_SHADOW)
    rt = W.MainnetFleetRuntime(tmp_path / "default", env=env)
    assert rt.mode == W.MODE_PAPER_SHADOW and rt.tier == "PAPER"
    rep = fx.rt.run_cycle(one_per_rail())
    assert rep["mode"] == "PAPER_SHADOW" and rep["live_capital_at_risk_usd"] == "0" and rep["live_order_capable"] is False
    assert all(d["status"] == "SHADOW_EVALUATED" for d in rep["decisions"]) and len(rep["decisions"]) == 7
    assert all(rep["spec_checks"][it.intent_id]["ok"] for it in one_per_rail()), rep["spec_checks"]
    assert rep["spec_checks"][intent(HL).intent_id]["payload_notional_usd"] == "20.00"
    assert nothing_sent(fx)
    with pytest.raises(W.PaperModeNeverSends):
        fx.rt.handlers[HL].submit({"rail_id": HL})
    with pytest.raises(W.PaperModeNeverSends):
        fx.rt.handlers[HL].reduce({"rail_id": HL})
    assert F.verify_fleet_journal(tmp_path / "state" / F.JOURNAL_NAME)["ok"]


def test_paper_spec_checks_run_the_real_venue_rules(tmp_path):
    fx = wire(tmp_path, {}, mode=W.MODE_PAPER_SHADOW, drb_price=D("0.00555"), drb_estimator=False)
    rep = fx.rt.run_cycle(one_per_rail())
    drb = rep["spec_checks"][intent(DRB).intent_id]
    assert drb["ok"] is False and drb["reasons"] == ["VENUE_SPEC_REFUSED:PRICE_OFF_TICK"]
    assert nothing_sent(fx)
    fx2 = wire(tmp_path / "b", {}, mode=W.MODE_PAPER_SHADOW, drb_estimator=False)
    assert fx2.rt.run_cycle(one_per_rail())["spec_checks"][intent(DRB).intent_id]["reasons"] == ["PAYLOAD_NOTIONAL_UNVERIFIABLE"]


# ===================================================================================================== LIVE canary, all 7 rails
def test_live_canary_dispatches_all_seven_rails_through_their_real_transports(tmp_path):
    fx = wire(tmp_path, live_env())
    rep = fx.rt.run_cycle(one_per_rail())
    rows = {d["rail_id"]: d for d in rep["decisions"]}
    assert all(rows[r]["status"] == "DISPATCHED" and rows[r]["rail_outcome"] == "VENUE_ACCEPTED" for r in F.VENUE_RAILS), \
        {r: (d["status"], d.get("live_block_reasons"), d.get("rail_detail")) for r, d in rows.items()}
    assert rep["tier"] == "LIVE_MAINNET" and rep["mode"] == "LIVE_MAINNET_CANARY" and rep["live_capital_at_risk_usd"] == "140"
    (hl_order,) = fx.hl.orders()
    assert hl_order["c"] == intent(HL).client_id and hl_order["r"] is False and hl_order["s"] == "0.08"
    (bin_post,) = fx.cex.to("/api/v3/order", "POST")
    assert bin_post.host == "api.binance.com" and bin_post.params["newClientOrderId"] == "ax" + intent(CEX).client_id[2:32]
    assert [o["label"] for o in fx.drb.orders] == [intent(DRB).client_id] and fx.drb.orders[0]["direction"] == "buy"
    comment = "apx" + intent(MT5).client_id[2:23]
    cmd = T.parse_json_exact((fx.bridge / "inbox" / f"{comment}.json").read_bytes())
    assert cmd["comment"] == comment and cmd["reduce_only"] is False and cmd["sl"] == "2340"
    assert [o["client_order_id"] for o in fx.ks.orders] == [intent(PRED).client_id]
    assert fx.evm.methods() == ["eth_callBundle", "eth_getBalance", "eth_sendBundle"]
    assert fx.jito.methods() == ["simulateBundle", "getBalance", "sendBundle"]
    assert [fx.rt.handlers[r].orders_sent for r in F.VENUE_RAILS] == [1] * 7
    assert fx.rt.handlers[HL].session_notional_usd == D("20")
    assert F.verify_fleet_journal(tmp_path / "state" / F.JOURNAL_NAME)["ok"]
    kinds = journal_kinds(tmp_path)
    assert kinds.count("LIVE_DISPATCH_INTENT") == 7 and "MAINNET_RUNTIME_CYCLE" in kinds
    again = fx.rt.run_cycle(one_per_rail())                              # the same ids are never sent twice
    assert all("DUPLICATE_INTENT_ID_ALREADY_DISPATCHED" in d["live_block_reasons"] for d in again["decisions"])
    assert len(fx.hl.posts) == 1 and len(fx.ks.orders) == 1


def test_live_full_needs_mode_env_master_rail_flag_and_transport_flag(tmp_path):
    env = live_env(W.MODE_LIVE_MAINNET_FULL)
    fx = wire(tmp_path, env, mode=W.MODE_LIVE_MAINNET_FULL, caps={r: "1000" for r in F.VENUE_RAILS})
    env[W.MAINNET_MODE_ENV] = W.MODE_LIVE_MAINNET_CANARY                 # a canary environment never runs a FULL runtime
    rep = fx.rt.run_cycle(one_per_rail(1))
    assert all("MAINNET_MODE_ENV_MISMATCH" in d["live_block_reasons"] for d in rep["decisions"])
    env[W.MAINNET_MODE_ENV] = W.MODE_LIVE_MAINNET_FULL
    del env[F.MASTER_ARM_ENV]
    rep = fx.rt.run_cycle(one_per_rail(2))
    assert all("MASTER_NOT_ARMED" in d["live_block_reasons"] for d in rep["decisions"])
    env[F.MASTER_ARM_ENV] = "1"
    del env[F.venue_arm_env(HL)]
    del env["APEX_KALSHI_TRANSPORT_ARMED"]
    rep = by_rail(fx.rt.run_cycle(one_per_rail(3)))
    assert "VENUE_NOT_ARMED" in rep[HL][0]["live_block_reasons"] and "TRANSPORT_NOT_ARMED" in rep[PRED][0]["live_block_reasons"]
    assert all(rep[r][0]["rail_outcome"] == "VENUE_ACCEPTED" for r in F.VENUE_RAILS if r not in (HL, PRED))
    assert fx.hl.posts == [] and fx.ks.requests == []
    env[F.venue_arm_env(HL)] = "1"
    env["APEX_KALSHI_TRANSPORT_ARMED"] = "1"
    rep = fx.rt.run_cycle([intent(HL, 4, notional="400"), intent(PRED, 4)])   # FULL: no $25 canary cap, owner caps instead
    assert [d["rail_outcome"] for d in rep["decisions"]] == ["VENUE_ACCEPTED", "VENUE_ACCEPTED"]
    nocap = wire(tmp_path / "nocap", live_env(W.MODE_LIVE_MAINNET_FULL), mode=W.MODE_LIVE_MAINNET_FULL)
    assert all("VENUE_CAP_NOT_SET" in d["live_block_reasons"] for d in nocap.rt.run_cycle(one_per_rail())["decisions"])


def test_full_mode_rejection_does_not_halt_but_an_unconfirmed_send_latches_the_rail(tmp_path):
    rejected = hl_ok({"error": "Order could not immediately match against any resting orders."})
    fx = wire(tmp_path, live_env(W.MODE_LIVE_MAINNET_FULL), mode=W.MODE_LIVE_MAINNET_FULL, caps={r: "1000" for r in F.VENUE_RAILS},
              hl_answers=[rejected, HL_FILLED, TimeoutError("venue timeout")])
    assert fx.rt.run_cycle([intent(HL, 0)])["decisions"][0]["rail_outcome"] == "VENUE_REJECTED"
    assert not fx.rt.handlers[HL].halted
    assert fx.rt.run_cycle([intent(HL, 1)])["decisions"][0]["rail_outcome"] == "VENUE_ACCEPTED"
    rep = fx.rt.run_cycle([intent(HL, 2)])
    assert rep["decisions"][0]["rail_outcome"] == "SEND_UNCONFIRMED" and fx.rt.handlers[HL].halted
    assert fx.unwind_calls == []                                          # FULL: the owner decides on a flatten
    assert "RAIL_HALTED" in fx.rt.run_cycle([intent(HL, 3)])["decisions"][0]["live_block_reasons"][0]


def test_full_runtime_open_budget_counts_openings_and_only_a_venue_reported_fill_frees_it(tmp_path):
    fx = wire(tmp_path, live_env(W.MODE_LIVE_MAINNET_FULL), mode=W.MODE_LIVE_MAINNET_FULL, caps={HL: "1000"},
              hl_answers=[HL_FILLED, HL_FILLED, HL_FILLED], rails=(HL,))
    budget = tmp_path / "state" / F.FULL_RISK_SUBDIR / f"{HL}.json"
    assert fx.rt.run_cycle([intent(HL, 0)])["decisions"][0]["rail_outcome"] == "VENUE_ACCEPTED"
    doc = json.loads(budget.read_text("ascii"))                  # the slippage upper bound: 20 x (1 + 50 bps) (review P2-5)
    assert doc["open_notional_usd"] == "20.100" and doc["open_by_symbol"] == {"xyz:TSLA": "20.100"}
    red = fx.rt.run_cycle([intent(HL, 1, side="SELL", reduce_only=True)])["decisions"][0]
    assert red["path"] == "REDUCE_ONLY" and red["rail_outcome"] == "VENUE_ACCEPTED"
    assert red["filled_notional_usd"] is None and "open_budget" not in red   # the transport reports no fill price: nothing freed
    assert json.loads(budget.read_text("ascii"))["open_notional_usd"] == "20.100"
    real = fx.hl_t.submit                                         # a venue that reports its fill price frees exactly that fill
    fx.hl_t.submit = lambda payload: {**real(payload), "avg_px": "250"}
    red = fx.rt.run_cycle([intent(HL, 2, side="SELL", reduce_only=True)])["decisions"][0]
    assert red["filled_notional_usd"] == "20.00" and red["open_budget"] == {"ok": True, "code": None}
    assert json.loads(budget.read_text("ascii"))["open_by_symbol"] == {"xyz:TSLA": "0.100"}
    assert fx.rt.launcher.sync_venue_open_notional(HL, {"xyz:TSLA": "0"})["open_notional_usd"] == "0"


def test_full_runtime_frees_budget_only_after_every_reduction_is_sent(tmp_path):
    fx = wire(tmp_path, live_env(W.MODE_LIVE_MAINNET_FULL), mode=W.MODE_LIVE_MAINNET_FULL, caps={HL: "1000"}, rails=(HL,))
    events = []
    real_submit, real_record = fx.hl_t.submit, fx.rt.launcher.record_reduction

    def submit(payload):
        events.append("send")
        return {**real_submit(payload), "avg_px": "250"}

    def record(*a):
        events.append("free")
        return real_record(*a)

    fx.hl_t.submit, fx.rt.launcher.record_reduction = submit, record
    fx.rt.launcher.sync_venue_open_notional(HL, {"xyz:TSLA": "100"})
    fx.rt.run_cycle([intent(HL, k, side="SELL", reduce_only=True) for k in range(3)])
    assert events == ["send"] * 3 + ["free"] * 3                   # review P2-2: no reduction waits on the budget lock
    assert json.loads((tmp_path / "state" / F.FULL_RISK_SUBDIR / f"{HL}.json").read_text("ascii"))["open_notional_usd"] == "40.00"


# ===================================================================================================== micro-canary policy
def test_canary_policy_defaults_and_hard_ceiling():
    p = W.MicroCanaryPolicy()
    assert (p.max_order_notional_usd, p.max_session_notional_usd, p.max_orders_per_rail, p.auto_halt_on_first_mismatch) == \
        (D("25"), D("100"), 2, True)
    assert W.HARD_MAX_CANARY_ORDER_USD == D("50") and W.MicroCanaryPolicy(max_order_notional_usd=D("50")).max_order_notional_usd == 50
    for bad in (D("50.01"), D("0"), D("-1"), 25, 25.0, True, "25", D("NaN"), D("Infinity"), D("sNaN")):
        with pytest.raises(W.MainnetWiringError):
            W.MicroCanaryPolicy(max_order_notional_usd=bad)
    for kw in ({"max_session_notional_usd": D("10")}, {"max_session_notional_usd": D("1000.01")}, {"max_orders_per_rail": 0},
               {"max_orders_per_rail": 21}, {"max_orders_per_rail": True}, {"auto_halt_on_first_mismatch": False},
               {"halt_on_partial_fill": 1}):
        with pytest.raises(W.MainnetWiringError):
            W.MicroCanaryPolicy(**kw)
    assert p.to_dict()["hard_max_order_usd"] == "50"


def test_canary_per_order_cap_on_the_intent_and_on_the_venue_payload(tmp_path):
    fx = wire(tmp_path, live_env())
    rep = fx.rt.run_cycle([intent(HL, 0, notional="30")])
    assert rep["decisions"][0]["live_block_reasons"] == ["CANARY_ORDER_NOTIONAL_ABOVE_CAP"] and fx.hl.posts == []
    big = wire(tmp_path / "big", live_env(), hl_qty=D("0.12"))                # payload 0.12 x 250 = $30
    d = big.rt.run_cycle([intent(HL, 0, notional="25", max_slip="5000")])["decisions"][0]
    assert d["rail_outcome"] == "BLOCKED_AT_HANDLER" and d["rail_detail"] == ["CANARY_PAYLOAD_NOTIONAL_ABOVE_CAP"]
    d = big.rt.run_cycle([intent(HL, 1, notional="20")])["decisions"][0]
    assert d["rail_detail"] == ["PAYLOAD_NOTIONAL_EXCEEDS_INTENT"] and big.hl.posts == []
    assert big.rt.handlers[HL].orders_sent == 0 and not big.rt.handlers[HL].halted
    blind = wire(tmp_path / "blind", live_env(), drb_estimator=False)
    d = blind.rt.run_cycle([intent(DRB)])["decisions"][0]
    assert d["rail_detail"] == ["PAYLOAD_NOTIONAL_UNVERIFIABLE"] and blind.drb.orders == []
    gold = wire(tmp_path / "gold", live_env(), mt5_estimator=mt5_full_notional_usd)
    d = gold.rt.run_cycle([intent(MT5)])["decisions"][0]
    assert d["rail_detail"] == ["PAYLOAD_NOTIONAL_EXCEEDS_INTENT"] and not (gold.bridge / "inbox").exists()


def test_canary_session_cap_and_order_count_hold_across_cycles(tmp_path):
    policy = W.MicroCanaryPolicy(max_order_notional_usd=D("25"), max_session_notional_usd=D("40"), max_orders_per_rail=2)
    fx = wire(tmp_path, live_env(), policy=policy)
    rows = fx.rt.run_cycle([intent(HL, k) for k in range(3)])["decisions"]
    sent = [d for d in rows if d.get("rail_outcome") == "VENUE_ACCEPTED"]
    blocked = [d for d in rows if d["path"] == "RUNTIME_GATE"]
    assert len(sent) == 2 and len(blocked) == 1
    assert set(blocked[0]["live_block_reasons"]) == {"CANARY_SESSION_CAP_EXCEEDED", "CANARY_ORDER_COUNT_EXCEEDED"}
    rep = fx.rt.run_cycle([intent(HL, 9, notional="1")])
    assert {"CANARY_SESSION_CAP_EXCEEDED", "CANARY_ORDER_COUNT_EXCEEDED"} <= set(rep["decisions"][0]["live_block_reasons"])
    assert len(fx.hl.posts) == 2 and fx.rt.handlers[HL].session_notional_usd == D("40")
    tight = wire(tmp_path / "tight", live_env(), policy=W.MicroCanaryPolicy(max_session_notional_usd=D("30"), max_orders_per_rail=5))
    rows = tight.rt.run_cycle([intent(HL, 0), intent(HL, 1)])["decisions"]
    assert [d.get("rail_outcome") for d in rows if d["path"] == "LAUNCHER"] == ["VENUE_ACCEPTED"]
    assert [d["live_block_reasons"] for d in rows if d["path"] == "RUNTIME_GATE"] == [["CANARY_SESSION_CAP_EXCEEDED"]]


# ===================================================================================================== auto-halt on first mismatch
def test_canary_venue_rejection_halts_the_rail_and_unwinds_reduce_only(tmp_path):
    rejected = hl_ok({"error": "Order could not immediately match against any resting orders."})
    fx = wire(tmp_path, live_env(), hl_answers=[rejected])
    rep = fx.rt.run_cycle([intent(HL, 0), intent(HL, 1), intent(CEX, 0)])
    rows = {d["intent_id"]: d for d in rep["decisions"]}
    assert rows["w53-hl-0"]["rail_outcome"] == "VENUE_REJECTED"
    assert rows["w53-hl-1"]["rail_outcome"] == "BLOCKED_AT_HANDLER" and rows["w53-hl-1"]["rail_detail"][0].startswith("RAIL_HALTED")
    assert rows["w53-cex-0"]["rail_outcome"] == "VENUE_ACCEPTED"           # one rail's surprise halts that rail only
    h = fx.rt.handlers[HL]
    assert h.halted and h.halt_reason.startswith("AUTO_HALT_FIRST_MISMATCH:VENUE_REJECTED") and h.orders_sent == 1
    assert fx.unwind_calls and fx.unwind_calls[0][0] == HL
    opening, unwind = fx.hl.orders()
    assert opening["r"] is False and unwind["r"] is True and unwind["b"] is False     # the unwind is a reduce-only sell
    assert h.last_flatten["unwind"][0]["rail_outcome"] == "VENUE_ACCEPTED" and fx.hl_t.owner_armed is False
    later = fx.rt.run_cycle([intent(HL, 2)])
    assert later["decisions"][0]["path"] == "RUNTIME_GATE" and later["decisions"][0]["live_block_reasons"][0].startswith("RAIL_HALTED")
    red = fx.rt.run_cycle([intent(HL, 3, side="SELL", reduce_only=True, notional="500")])["decisions"][0]
    assert red["path"] == "REDUCE_ONLY" and red["rail_outcome"] == "VENUE_ACCEPTED"   # halted rails still reduce
    assert len(fx.hl.posts) == 3 and rep["live_capital_at_risk_usd"] == "20"


def test_canary_partial_fill_is_a_mismatch(tmp_path):
    partial = hl_ok({"filled": {"totalSz": "0.04", "avgPx": "250", "oid": 8}})
    fx = wire(tmp_path, live_env(), hl_answers=[partial])
    d = fx.rt.run_cycle([intent(HL)])["decisions"][0]
    assert d["rail_outcome"] == "PARTIAL_FILL_ANOMALY" and fx.rt.handlers[HL].halted and fx.unwind_calls[0][0] == HL
    assert fx.rt.run_cycle([intent(HL, 1)])["live_capital_at_risk_usd"] == "0"


def test_canary_unconfirmed_send_is_capital_at_risk_halts_unwinds_and_is_never_resent(tmp_path):
    fx = wire(tmp_path, live_env(), ks_fail=1)
    rep = fx.rt.run_cycle([intent(PRED)])
    d = rep["decisions"][0]
    assert d["status"] == "DISPATCH_ERROR_UNCONFIRMED" and d["rail_outcome"] == "SEND_UNCONFIRMED"
    assert rep["live_capital_at_risk_usd"] == "20" and fx.rt.handlers[PRED].halted
    assert [(o["action"], o["reduce_only"]) for o in fx.ks.orders] == [("sell", True)]   # the unwind went after the timeout
    again = fx.rt.run_cycle([intent(PRED)])["decisions"][0]
    assert again["status"] == "BLOCKED" and [m for m, _p in fx.ks.requests].count("POST") == 2


# ===================================================================================================== reductions, HALT, FLATTEN
def test_reductions_bypass_caps_counts_arming_flags_and_halts(tmp_path):
    env = live_env()
    fx = wire(tmp_path, env, policy=W.MicroCanaryPolicy(max_orders_per_rail=1, max_session_notional_usd=D("25")))
    assert fx.rt.run_cycle([intent(HL)])["decisions"][0]["rail_outcome"] == "VENUE_ACCEPTED"
    fx.rt.launcher.emergency_global_halt("drill")                         # fleet latch + GLOBAL_HALT file
    env.clear()                                                           # every arming flag gone, HL transport disarmed
    rep = fx.rt.run_cycle([intent(HL, 1), intent(HL, 2, side="SELL", reduce_only=True, notional="5000")])
    rows = {d["intent_id"]: d for d in rep["decisions"]}
    assert rows["w53-hl-1"]["status"] == "BLOCKED"
    red = rows["w53-hl-2"]
    assert red["path"] == "REDUCE_ONLY" and red["status"] == "DISPATCHED" and red["rail_outcome"] == "VENUE_ACCEPTED"
    assert red["write_ahead"] == "OK" and fx.hl.orders()[-1]["r"] is True
    dup = fx.rt.run_cycle([intent(HL, 2, side="SELL", reduce_only=True)])["decisions"][0]
    hl_unwinds = sum(1 for rail, _ in fx.unwind_calls if rail == HL)
    assert dup["live_block_reasons"] == ["DUPLICATE_INTENT_ID_ALREADY_DISPATCHED"] and len(fx.hl.posts) == 2 + hl_unwinds == 3


def test_reductions_go_before_openings_in_the_same_cycle(tmp_path):
    fx = wire(tmp_path, live_env())
    rep = fx.rt.run_cycle([intent(HL, 0), intent(HL, 1, side="SELL", reduce_only=True)])
    assert [o["r"] for o in fx.hl.orders()] == [True, False]                  # risk comes down first
    assert sorted(d["path"] for d in rep["decisions"]) == ["LAUNCHER", "REDUCE_ONLY"]
    assert all(d["rail_outcome"] == "VENUE_ACCEPTED" for d in rep["decisions"]) and rep["live_capital_at_risk_usd"] == "20"


def test_a_payload_builder_can_never_turn_a_reduction_into_an_opening(tmp_path):
    fx = wire(tmp_path, live_env(), hl_flip=True)
    d = fx.rt.run_cycle([intent(HL, side="SELL", reduce_only=True)])["decisions"][0]
    assert d["status"] == "BLOCKED" and d["rail_detail"] == ["PAYLOAD_REDUCE_ONLY_MISMATCH"] and fx.hl.posts == []


def test_an_unwind_provider_can_only_send_reduce_only_orders(tmp_path):
    fx = wire(tmp_path, live_env(), unwind_override=lambda reason: [{"intent_id": "sneaky-1", "symbol": "xyz:TSLA", "side": "BUY",
                                                                     "reduce_only": False}])
    rep = fx.rt.handlers[HL].flatten("drill")
    assert rep["errors"] == ["UNWIND_ORDER_REFUSED:UNWIND_ORDER_NOT_REDUCE_ONLY"] and rep["unwind"] == [] and fx.hl.posts == []


def test_emergency_global_halt_fans_out_halt_and_flatten_to_all_seven_rails(tmp_path):
    fx = wire(tmp_path, live_env())
    assert all(d["rail_outcome"] == "VENUE_ACCEPTED" for d in fx.rt.run_cycle(one_per_rail())["decisions"])
    rep = fx.rt.emergency_global_halt("owner drill")
    assert rep["halt_latched"] is True and rep["global_halt_file"]["written"] is True
    assert (tmp_path / "state" / F.GLOBAL_HALT_NAME).is_file()
    assert set(rep["rails"]) == set(F.VENUE_RAILS) and rep["wired_rails"] == list(F.VENUE_RAILS) and rep["unwired_rails"] == []
    assert all(row == {"halt": "DISPATCHED", "flatten": "DISPATCHED"} for row in rep["rails"].values()), rep["rails"]
    assert all(fx.rt.handlers[r].halted for r in F.VENUE_RAILS)
    assert sorted(r for r, _ in fx.unwind_calls) == sorted(r for r in F.VENUE_RAILS if r != MEV)
    assert fx.hl.orders()[-1]["r"] is True and fx.cex.to("/api/v3/order", "POST")[-1].params["side"] == "SELL"
    assert fx.drb.orders[-1]["direction"] == "sell" and fx.ks.orders[-1]["action"] == "sell"
    (mt5_unwind,) = fx.rt.handlers[MT5].last_flatten["unwind"]
    assert mt5_unwind["rail_outcome"] == "VENUE_ACCEPTED" and mt5_unwind["path"] == "FLATTEN" and mt5_unwind["reduce_only"] is True
    cmd = T.parse_json_exact((fx.bridge / "inbox" / f"{mt5_unwind['venue_cloid']}.json").read_bytes())
    assert cmd["position_ticket"] == 777 and cmd["reduce_only"] is True and cmd["side"] == "SELL"
    assert fx.evm.methods().count("eth_sendBundle") == 2 and "eth_cancelBundle" in fx.evm.methods()
    assert not fx.evm_t.halted and fx.jito_t.halted                     # a position rail's relay stays usable for reductions
    assert fx.hl_t.owner_armed is False and fx.bin_t.owner_armed is False
    blocked = fx.rt.run_cycle(one_per_rail(1))
    assert all(d["status"] == "BLOCKED" for d in blocked["decisions"]) and blocked["live_capital_at_risk_usd"] == "0"
    assert "EMERGENCY_GLOBAL_HALT" in journal_kinds(tmp_path)


def test_emergency_halt_without_unwinders_still_halts_everything_and_says_so(tmp_path):
    fx = wire(tmp_path, live_env(), unwind=False, mode=W.MODE_PAPER_SHADOW)
    rep = fx.rt.emergency_global_halt("paper drill")                    # unconditional: the paper tier halts too
    assert all(rep["rails"][r]["halt"] == "DISPATCHED" for r in F.VENUE_RAILS)
    assert rep["rails"][MEV]["flatten"] == "DISPATCHED"                 # flash-loan bundles hold nothing to unwind
    assert all(rep["rails"][r]["flatten"] == "HANDLER_ERROR:FlattenUnwinderMissing" for r in F.VENUE_RAILS if r != MEV)
    assert rep["global_halt_file"]["written"] is True and nothing_sent(fx)


# ===================================================================================================== zero testnet
def test_non_mainnet_transports_are_refused_for_every_venue(tmp_path):
    env = live_env()

    def runtime(rail, transport, mode=W.MODE_PAPER_SHADOW, builder=lambda o: {}):
        return W.MainnetFleetRuntime(tmp_path / f"s{len(list(tmp_path.iterdir()))}", mode=mode, env=env,
                                     bindings=[W.RailBinding(rail, transport, builder)], extra_mainnet_hosts=OWNER_HOSTS)

    hl_test = H.HLUniversalTransport(HL_MARKETS, user_address=ADDR, base_url=H.HL_TESTNET_URL)
    bin_test = C.BinanceSignedTransport(BIN_SPOT, perp_base_url="https://testnet.binancefuture.com",
                                        spot_base_url="https://testnet.binance.vision")
    bybit_test = C.BybitV5SignedTransport([C.CexInstrument("bybit", "BTCUSDT", "perp", D("0.1"), D("0.001"), D("0.001"), D("5"))],
                                          base_url="https://api-testnet.bybit.com")
    bybit_demo = C.BybitV5SignedTransport([C.CexInstrument("bybit", "BTCUSDT", "perp", D("0.1"), D("0.001"), D("0.001"), D("5"))],
                                          base_url="https://api-demo.bybit.com")
    okx_sim = C.OkxV5SignedTransport([C.CexInstrument("okx", "BTC-USDT", "spot", D("0.1"), D("0.00000001"), D("0.00001"))],
                                     simulated=True)
    for rail, t in ((HL, hl_test), (CEX, C.CexRoutingTransport([bin_test])), (CEX, bybit_test), (CEX, bybit_demo), (CEX, okx_sim)):
        with pytest.raises(P.TestnetRejectedError):
            runtime(rail, t)
    with pytest.raises(T.TransportInputError) as e:
        T.DeribitV2SignedTransport(base_url=T.DERIBIT_TESTNET_URL)
    assert e.value.reason == "TESTNET_URL_REFUSED"
    for url in (T.KALSHI_DEMO_URL, "https://DEMO-API.kalshi.co"):
        with pytest.raises(T.TransportInputError):
            T.KalshiRestTransport(base_url=url)
    with pytest.raises(T.TransportInputError):
        T.PolymarketClobTransport(base_url="https://clob-staging.polymarket.com")
    with pytest.raises(T.TransportInputError):
        T.KalshiRestTransport(base_url=T.KALSHI_API_URL, strict_mainnet_only="yes")
    for rail, t in ((DRB, T.DeribitV2SignedTransport(base_url=T.DERIBIT_TESTNET_URL, strict_mainnet_only=False)),
                    (PRED, T.KalshiRestTransport(base_url=T.KALSHI_DEMO_URL, strict_mainnet_only=False))):
        with pytest.raises(P.TestnetRejectedError):                     # the wiring refuses what the owner let through
            runtime(rail, t)
    evm = R.EvmPrivateRelayTransport(chain="ethereum", relay_url=FLASHBOTS, balance_rpc_url=EVM_RPC, sender_address=RELAY_ADDR,
                                     min_gas_balance_wei=1, balance_rpc_allowed_hosts=[EVM_RPC_HOST], auth_signer=lambda b: FB_SIG)
    evm.chain_id = 11155111                                               # a Sepolia chain id smuggled in
    with pytest.raises(P.TestnetRejectedError) as e:
        runtime(DEFI, evm)
    assert e.value.code == "TESTNET_CHAIN_ID_REFUSED"
    sepolia_rpc = R.EvmPrivateRelayTransport(chain="ethereum", relay_url=FLASHBOTS, balance_rpc_url="https://rpc.sepolia.example/v1",
                                             sender_address=RELAY_ADDR, min_gas_balance_wei=1, balance_rpc_allowed_hosts=["rpc.sepolia.example"],
                                             auth_signer=lambda b: FB_SIG)
    devnet_sim = R.SolanaJitoBundleTransport(block_engine_url=JITO_FRA, simulation_rpc_url="https://jito.devnet.provider.example/",
                                             simulation_allowed_hosts=["jito.devnet.provider.example"], fee_payer=FEE_PAYER,
                                             max_tip_lamports=100_000, min_balance_lamports=1)
    for rail, t in ((DEFI, sepolia_rpc), (MEV, devnet_sim)):
        with pytest.raises(P.TestnetRejectedError):
            runtime(rail, t)
    unlisted = R.EvmPrivateRelayTransport(chain="ethereum", relay_url=FLASHBOTS, balance_rpc_url="https://rpc.other-provider.example/",
                                          sender_address=RELAY_ADDR, min_gas_balance_wei=1, balance_rpc_allowed_hosts=["rpc.other-provider.example"],
                                          auth_signer=lambda b: FB_SIG)
    with pytest.raises(P.MainnetUrlRefused) as e:
        runtime(DEFI, unlisted)
    assert e.value.code == "HOST_NOT_ON_MAINNET_ALLOWLIST"
    with pytest.raises(W.MainnetWiringError):
        runtime(HL, T.KalshiRestTransport())                              # a transport wired to the wrong rail
    with pytest.raises(W.MainnetWiringError):
        W.MainnetFleetRuntime(tmp_path / "x", mode="TESTNET")


def test_mt5_practice_and_contest_accounts_refused_in_live_real_required(tmp_path):
    demo = wire(tmp_path / "practice", live_env(), mt5_trade_mode="DEMO", rails=(MT5,))
    d = demo.rt.run_cycle([intent(MT5)])["decisions"][0]
    assert "MT5_DEMO_ACCOUNT_REFUSED_IN_LIVE" in d["live_block_reasons"] and not (demo.bridge / "inbox").exists()
    contest = wire(tmp_path / "contest", live_env(), mt5_trade_mode="CONTEST", rails=(MT5,))
    assert "MT5_CONTEST_ACCOUNT_REFUSED" in contest.rt.run_cycle([intent(MT5)])["decisions"][0]["live_block_reasons"]
    real = wire(tmp_path / "real", live_env(), rails=(MT5,))
    assert real.rt.run_cycle([intent(MT5)])["decisions"][0]["rail_outcome"] == "VENUE_ACCEPTED"
    loose = T.Mt5BridgeTransport(bridge_dir=tmp_path / "loose", allow_network=True, require_real_account=False)
    for mode in W.LIVE_MODES:
        with pytest.raises(W.MainnetWiringError) as e:
            W.MainnetFleetRuntime(tmp_path / "loose-state", mode=mode, bindings=[W.RailBinding(MT5, loose, mt5_builder)])
        assert e.value.code == "MT5_LIVE_REQUIRES_REAL_ACCOUNT_POLICY"
    paper = W.MainnetFleetRuntime(tmp_path / "paper-state", bindings=[W.RailBinding(MT5, loose, mt5_builder)])
    assert paper.mode == W.MODE_PAPER_SHADOW                               # paper may hold any policy: it never sends


def test_mt5_transport_real_money_unlocked_but_disarmed_by_default(tmp_path):
    bridge = tmp_path / "bridge"
    write_heartbeat(bridge, "REAL")
    plain = T.Mt5BridgeTransport(bridge_dir=bridge)
    assert plain.require_demo_account is False and plain.require_real_account is True and plain.allow_network is False
    assert plain.send(mt5_builder({"side": "BUY", "reduce_only": False, "venue_cloid": "apx" + "1" * 21}))["status"] == "NETWORK_NOT_ALLOWED"
    unarmed = T.Mt5BridgeTransport(bridge_dir=bridge, allow_network=True, env={}, clock_ms=lambda: NOW_MS, require_real_account=True)
    assert unarmed.send(mt5_builder({"side": "BUY", "reduce_only": False, "venue_cloid": "apx" + "2" * 21}))["status"] == "TRANSPORT_DISARMED"
    armed = T.Mt5BridgeTransport(bridge_dir=bridge, allow_network=True, env={"APEX_MT5_BRIDGE_ARMED": "1"}, clock_ms=lambda: NOW_MS,
                                 require_real_account=True)
    assert armed.send(mt5_builder({"side": "BUY", "reduce_only": False, "venue_cloid": "apx" + "3" * 21}))["accepted"] is True
    for mode, code in (("DEMO", "MT5_REAL_ACCOUNT_REQUIRED"), ("CONTEST", "MT5_CONTEST_ACCOUNT_REFUSED"),
                       ("SIM", "MT5_TRADE_MODE_UNKNOWN")):
        write_heartbeat(bridge, mode)
        assert armed.send(mt5_builder({"side": "BUY", "reduce_only": False, "venue_cloid": "apx" + "4" * 21}))["status"] == code
    reduce = mt5_builder({"side": "SELL", "reduce_only": True, "venue_cloid": "apx" + "5" * 21})
    assert armed.send(reduce)["accepted"] is True                          # a reduction ignores the account gate
    with pytest.raises(T.TransportInputError) as e:
        T.Mt5BridgeTransport(require_demo_account=True, require_real_account=True)
    assert e.value.reason == "MT5_ACCOUNT_POLICY_CONFLICT"
    with pytest.raises(T.TransportInputError):
        T.Mt5BridgeTransport(require_real_account="yes")


def test_launcher_refuses_non_mainnet_intents_state_dirs_and_handlers(tmp_path):
    for kw in ({"symbol": "BTC-TESTNET"}, {"strategy_id": "sepolia-arb"}, {"intent_id": "devnet-1"}):
        base = dict(intent_id="i1", rail_id=HL, strategy_id="s1", symbol="BTC", side="BUY", notional_usd="10", proof_gate_passed=True)
        base.update(kw)
        with pytest.raises(ValueError):
            F.StrategyIntent(**base)
    F.StrategyIntent(intent_id="i2", rail_id=PRED, strategy_id="weather", symbol="KXHIGHMUMBAI-DEMOCRAT", side="BUY",
                     notional_usd="10", proof_gate_passed=True)                 # real tickers may say "demo" or a city name
    with pytest.raises(ValueError):
        F.UniversalFleetLauncher(tmp_path / "state" / "testnet")
    fl = F.UniversalFleetLauncher(tmp_path / "ok")

    class Handler:
        endpoints = ()

        def submit(self, o):
            return {}

        def halt(self, r):
            pass

        def flatten(self, r):
            pass

    fl.register_rail(HL, Handler())
    for attrs in ({"targets_testnet": True}, {"endpoints": ("https://api.hyperliquid-testnet.xyz",)},
                  {"endpoints": ("https://test.deribit.com/api/v2",)}, {"endpoints": "https://api.hyperliquid.xyz"}):
        h = Handler()
        for k, v in attrs.items():
            setattr(h, k, v)
        with pytest.raises(ValueError):
            fl.register_rail(HL, h)


# ===================================================================================================== StrictMainnetHttpClient
class _Resp:
    def __init__(self, status, body, headers):
        self.status, self._body, self._headers = status, body, headers

    def read(self, n):
        return self._body[:n]

    def getheaders(self):
        return list(self._headers)


class ConnLog:
    """A connection factory: records (host, pinned ip, timeout) and the request; answers per ip."""

    def __init__(self, *, status=200, body=b'{"ok": true, "px": 1.25}', headers=(("Content-Type", "application/json"),),
                 refuse=(), fail_request=None):
        self.status, self.body, self.headers, self.refuse, self.fail_request = status, body, headers, set(refuse), fail_request
        self.made, self.requests, self.closed = [], [], 0

    def __call__(self, host, ip, *, timeout, context):
        log = self
        self.made.append((host, ip, timeout))

        class Conn:
            def connect(self):
                if ip in log.refuse:
                    raise ConnectionRefusedError("refused")

            def request(self, method, target, body=None, headers=None):
                if log.fail_request is not None:
                    raise log.fail_request
                log.requests.append((method, target, body, dict(headers or {})))

            def getresponse(self):
                return _Resp(log.status, log.body, log.headers)

            def close(self):
                log.closed += 1
        return Conn()


def resolver(*answers, log=None):
    def resolve(host, port):
        if log is not None:
            log.append((host, port))
        return list(answers)
    return resolve


def test_client_is_off_by_default_and_checks_the_url_before_anything(tmp_path):
    calls = []
    c = P.StrictMainnetHttpClient(resolver=resolver("1.1.1.1", log=calls), connection_factory=ConnLog())
    assert c.allow_network is False and c.trust_env is False and c.follow_redirects is False
    with pytest.raises(P.MainnetNetworkBlocked) as e:
        c.request("GET", "https://api.binance.com/api/v3/time")
    assert e.value.code == "MAINNET_NETWORK_BLOCKED" and calls == []
    with pytest.raises(P.TestnetRejectedError):                            # the URL is judged first, even with the network off
        c.request("GET", "https://testnet.binancefuture.com/fapi/v1/time")
    for bad in (1, "yes", None):
        with pytest.raises(P.MainnetHttpError):
            P.StrictMainnetHttpClient(allow_network=bad)
    for bad in (0, 61, True, 2.5):
        with pytest.raises(P.MainnetHttpError):
            P.StrictMainnetHttpClient(timeout_s=bad)
    with pytest.raises(TypeError):
        pickle.dumps(P.StrictMainnetHttpClient())


@pytest.mark.parametrize("url", [
    "https://api.hyperliquid-testnet.xyz/info", "HTTPS://API.HYPERLIQUID-TESTNET.XYZ/info", "https://testnet.binancefuture.com/fapi/v1/time",
    "https://testnet.binance.vision/api/v3/time", "https://api-testnet.bybit.com/v5/market/time", "https://api-demo.bybit.com/v5/market/time",
    "https://www.okx.com/api/v5/public/time?env=sandbox", "https://test.deribit.com/api/v2/public/get_time",
    "https://demo-api.kalshi.co/trade-api/v2/markets", "https://clob-staging.polymarket.com/tick-size",
    "https://relay-sepolia.flashbots.net", "https://dallas.testnet.block-engine.jito.wtf/api/v1/bundles",
    "https://rpc.goerli.example/", "https://api.devnet.solana.com", "https://api.avax-fuji.network/ext/bc/C/rpc",
    "https://polygon-amoy.example/", "https://rpc-mumbai.example/", "https://ethereum-holesky.example/",
])
def test_every_testnet_or_demo_url_is_refused(url):
    with pytest.raises(P.TestnetRejectedError):
        P.check_mainnet_url(url)
    assert P.is_testnet_url(url)


@pytest.mark.parametrize("url,code", [
    ("http://api.binance.com/api/v3/time", "URL_NOT_HTTPS"), ("https://api.binance.com:8443/x", "URL_PORT_REFUSED"),
    ("https://user:pw@api.binance.com/x", "URL_USERINFO_REFUSED"), ("https://api.binance.com/x#frag", "URL_FRAGMENT_REFUSED"),
    ("https://127.0.0.1/x", "SSRF_IP_LITERAL_REFUSED"), ("https://[::1]/x", "SSRF_IP_LITERAL_REFUSED"),
    ("https://0x7f.1/x", "SSRF_NONCANONICAL_IP_LITERAL"), ("https://localhost/x", "SSRF_LOCAL_HOSTNAME_REFUSED"),
    ("https://metadata.internal/x", "SSRF_LOCAL_HOSTNAME_REFUSED"), ("https://evil.example/x", "HOST_NOT_ON_MAINNET_ALLOWLIST"),
    ("https://api.binance.com.evil.example/x", "HOST_NOT_ON_MAINNET_ALLOWLIST"), ("https://api.binance.com /x", "URL_INVALID"),
    ("public_mempool", "PUBLIC_MEMPOOL_FORBIDDEN"),
])
def test_ssrf_and_allowlist_refusals(url, code):
    with pytest.raises(P.MainnetUrlRefused) as e:
        P.check_mainnet_url(url)
    assert e.value.code == code
    assert P.check_mainnet_url("https://rpc.evm-provider.example/v1", extra_hosts={EVM_RPC_HOST})[1] == EVM_RPC_HOST
    for bad in ("rpc.testnet.example", "10.0.0.1", "localhost", "a.internal", "UPPER CASE", "", "x"):
        with pytest.raises(P.MainnetHttpError):
            P.validate_owner_mainnet_host(bad)


@pytest.mark.parametrize("answers,code", [
    (["10.0.0.7"], "SSRF_DNS_PRIVATE_ADDRESS"), (["1.1.1.1", "192.168.1.9"], "SSRF_DNS_PRIVATE_ADDRESS"),
    (["127.0.0.1"], "SSRF_DNS_PRIVATE_ADDRESS"), (["169.254.169.254"], "SSRF_DNS_PRIVATE_ADDRESS"),
    (["::ffff:10.0.0.1"], "SSRF_DNS_PRIVATE_ADDRESS"), (["fec0::1"], "SSRF_DNS_PRIVATE_ADDRESS"), (["0.0.0.0"], "SSRF_DNS_PRIVATE_ADDRESS"),
    (["224.0.0.1"], "SSRF_DNS_PRIVATE_ADDRESS"), (["not-an-ip"], "SSRF_DNS_UNPARSEABLE"), ([], "DNS_EMPTY"),
])
def test_every_dns_answer_is_checked_before_any_connect(answers, code):
    conns = ConnLog()
    c = P.StrictMainnetHttpClient(allow_network=True, resolver=resolver(*answers), connection_factory=conns)
    with pytest.raises(P.MainnetHttpError) as e:
        c.request("GET", "https://api.binance.com/api/v3/time")
    assert e.value.code == code and conns.made == []


def test_connection_is_pinned_ipv4_first_without_retry_after_write():
    conns = ConnLog(refuse={"1.1.1.1"})
    c = P.StrictMainnetHttpClient(allow_network=True, timeout_s=7, resolver=resolver("2606:4700::1111", "1.1.1.1", "8.8.8.8"),
                                  connection_factory=conns)
    res = c.request("GET", "https://fapi.binance.com/fapi/v1/time?x=1")
    assert [m[1] for m in conns.made] == ["1.1.1.1", "8.8.8.8"] and all(m[0] == "fapi.binance.com" and m[2] == 7 for m in conns.made)
    assert res.status == 200 and res.pinned_ip == "8.8.8.8" and res.host == "fapi.binance.com"
    method, target, body, headers = conns.requests[0]
    assert (method, target, body) == ("GET", "/fapi/v1/time?x=1", None)
    assert headers["host"] == "fapi.binance.com" and headers["accept-encoding"] == "identity" and headers["connection"] == "close"
    broken = ConnLog(fail_request=ConnectionResetError("reset"))
    c2 = P.StrictMainnetHttpClient(allow_network=True, resolver=resolver("1.1.1.1", "8.8.8.8"), connection_factory=broken)
    with pytest.raises(P.MainnetResponseError) as e:
        c2.request("POST", "https://api.hyperliquid.xyz/info", body=b"{}")
    assert e.value.code == "REQUEST_FAILED_AFTER_CONNECT" and len(broken.made) == 1 and broken.closed == 1
    dead = ConnLog(refuse={"1.1.1.1"})
    with pytest.raises(P.MainnetHttpError) as e:
        P.StrictMainnetHttpClient(allow_network=True, resolver=resolver("1.1.1.1"), connection_factory=dead).request(
            "GET", "https://api.bybit.com/v5/market/time")
    assert e.value.code == "CONNECT_FAILED"


class _FakeSock:
    def __init__(self, addr, response):
        self.addr, self.response, self.sent, self.closed, self.server_hostname = addr, response, b"", False, None

    def sendall(self, data):
        self.sent += bytes(data)

    def makefile(self, mode, *a, **k):
        return io.BytesIO(self.response)

    def settimeout(self, value):
        pass

    def close(self):
        self.closed = True


def test_real_pinned_connection_uses_sni_and_never_a_proxy(monkeypatch):
    socks, ctxs = [], []
    response = b"HTTP/1.1 302 Found\r\nLocation: https://evil.example/\r\nContent-Length: 2\r\n\r\n{}"

    def fake_connect(addr, timeout=None, *a, **k):
        s = _FakeSock(addr[0], response)
        socks.append((addr, timeout, s))
        return s

    class Ctx:
        minimum_version = None

        def wrap_socket(self, sock, server_hostname=None):
            sock.server_hostname = server_hostname
            return sock

    monkeypatch.setattr(socket, "create_connection", fake_connect)
    monkeypatch.setattr(ssl, "create_default_context", lambda *a, **k: ctxs.append(Ctx()) or ctxs[-1])
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.evil.example:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.evil.example:3128")
    c = P.StrictMainnetHttpClient(allow_network=True, timeout_s=5, resolver=resolver("104.16.1.1"))
    res = c.request("GET", "https://www.deribit.com/api/v2/public/get_time")
    (addr, timeout, sock), = socks
    assert addr == ("104.16.1.1", 443) and timeout == 5 and sock.server_hostname == "www.deribit.com" and sock.closed
    assert res.status == 302 and len(socks) == 1                         # a redirect comes back as its status: never followed
    assert b"host: www.deribit.com" in sock.sent.lower() and b"proxy" not in sock.sent.lower()
    assert ctxs[0].minimum_version == ssl.TLSVersion.TLSv1_2
    with pytest.raises(P.MainnetResponseError) as e:
        c.get_json("https://www.deribit.com/api/v2/public/get_time")
    assert e.value.code == "REDIRECT_REFUSED" and len(socks) == 2


def test_strict_decimal_json_and_bounded_replies():
    def client(**kw):
        return P.StrictMainnetHttpClient(allow_network=True, resolver=resolver("1.1.1.1"), connection_factory=ConnLog(**kw))
    doc = client().get_json("https://api.binance.com/api/v3/time")
    assert doc == {"ok": True, "px": D("1.25")} and type(doc["px"]) is D
    for body, code in ((b'{"px": NaN}', "RESPONSE_NOT_FINITE"), (b'{"px": Infinity}', "RESPONSE_NOT_FINITE"),
                       (b'{"a": 1, "a": 2}', "RESPONSE_DUPLICATE_KEY"), (b"not json", "RESPONSE_NOT_JSON"),
                       (b"\xff\xfe", "RESPONSE_NOT_UTF8")):
        with pytest.raises(P.MainnetResponseError) as e:
            client(body=body).get_json("https://api.binance.com/api/v3/time")
        assert e.value.code == code
    with pytest.raises(P.MainnetResponseError) as e:
        client(status=503).get_json("https://api.binance.com/api/v3/time")
    assert e.value.code == "HTTP_503"
    with pytest.raises(P.MainnetResponseError) as e:
        client(headers=(("Content-Encoding", "gzip"),)).get_json("https://api.binance.com/api/v3/time")
    assert e.value.code == "CONTENT_ENCODING_REFUSED"
    small = P.StrictMainnetHttpClient(allow_network=True, resolver=resolver("1.1.1.1"), connection_factory=ConnLog(body=b"x" * 64),
                                      max_response_bytes=10)
    with pytest.raises(P.MainnetResponseError) as e:
        small.request("GET", "https://api.binance.com/api/v3/time")
    assert e.value.code == "REPLY_TOO_LARGE"
    with pytest.raises(P.MainnetHttpError) as e:
        client().post_json("https://api.hyperliquid.xyz/info", {"px": 1.5})
    assert e.value.code == "FLOAT_REFUSED"
    log = ConnLog()
    P.StrictMainnetHttpClient(allow_network=True, resolver=resolver("1.1.1.1"), connection_factory=log).post_json(
        "https://api.hyperliquid.xyz/info", {"type": "meta", "px": D("0.10")})
    assert log.requests[0][2] == b'{"px":"0.10","type":"meta"}'


def test_secrets_never_reach_an_error_and_bad_headers_are_refused():
    secret = "w53-secret-api-key-value"
    log = ConnLog(fail_request=OSError(f"boom {secret} https://api.binance.com/x?signature=abc"))
    c = P.StrictMainnetHttpClient(allow_network=True, resolver=resolver("1.1.1.1"), connection_factory=log, secret_values=[secret])
    with pytest.raises(P.MainnetResponseError) as e:
        c.request("GET", "https://api.binance.com/api/v3/account?signature=deadbeef", headers={"X-MBX-APIKEY": secret})
    assert secret not in str(e.value) and "deadbeef" not in str(e.value) and "signature" not in str(e.value)
    assert P.scrub_text(f"Bearer abcdef123456 {secret} sig=1&signature=zz 0x{'ab' * 32}", [secret]) == "*** *** sig=1&*** ***"
    for headers in ({"Host": "evil.example"}, {"Proxy-Authorization": "x"}, {"X-A": "a\r\nInjected: 1"}, {"Bad Name": "x"},
                    {"Content-Length": "9"}, {"Transfer-Encoding": "chunked"}):
        with pytest.raises(P.MainnetHttpError):
            c.request("GET", "https://api.binance.com/api/v3/time", headers=headers)
    assert "w53" not in repr(c) and "trust_env=False" in repr(c)


# ===================================================================================================== MainnetSpecProbe
def _ok(obj):
    return 200, json.dumps(obj).encode()


DERIBIT_BTC = {"kind": "option", "base_currency": "BTC", "min_trade_amount": 0.1, "tick_size": 0.0001,
               "tick_size_steps": [{"above_price": 0.005, "tick_size": 0.0005}], "instrument_name": "BTC-26MAR27-90000-P"}
DERIBIT_ETH = {"kind": "option", "base_currency": "ETH", "min_trade_amount": 1, "tick_size": 0.0001,
               "tick_size_steps": [{"above_price": 0.005, "tick_size": 0.0005}], "instrument_name": "ETH-26MAR27-3000-C"}


class ProbeVenue:
    """Answers every public endpoint the probe reads; overrides[(host, path)] replaces one answer."""

    def __init__(self, overrides=None):
        self.over, self.calls = dict(overrides or {}), []

    def __call__(self, method, url, headers, body):
        u = urlsplit(url)
        q = dict(parse_qsl(u.query))
        self.calls.append((method, u.hostname, u.path, q))
        assert P.MAINNET_HOSTS.get(u.hostname) or u.hostname in OWNER_HOSTS
        key = (u.hostname, u.path)
        if key in self.over:
            ans = self.over[key]
            return ans(q, body) if callable(ans) else ans
        b = json.loads(body) if body else None
        host, path = key
        if host == "api.hyperliquid.xyz":
            if b == {"type": "meta"}:
                return _ok({"universe": [{"name": "BTC", "szDecimals": 5}, {"name": "ETH", "szDecimals": 4}]})
            if b == {"type": "perpDexs"}:
                return _ok([None, {"name": "xyz", "fullName": "XYZ"}])
            if b == {"type": "meta", "dex": "xyz"}:
                return _ok({"universe": [{"name": "xyz:TSLA", "szDecimals": 3}, {"name": "xyz:GOLD", "szDecimals": 2}]})
        if path == "/fapi/v1/exchangeInfo":
            return _ok({"symbols": [{"symbol": s, "status": "TRADING", "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.10"}, {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                {"filterType": "MIN_NOTIONAL", "notional": "100"}]} for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT")]})
        if path == "/api/v3/exchangeInfo":
            assert json.loads(q["symbols"]) == ["BTCUSDT", "ETHUSDT"]
            return _ok({"symbols": [{"symbol": s, "status": "TRADING", "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.01000000"},
                {"filterType": "LOT_SIZE", "stepSize": "0.00001000", "minQty": "0.00001000"},
                {"filterType": "NOTIONAL", "minNotional": "5.00000000"}]} for s in ("BTCUSDT", "ETHUSDT")]})
        if path == "/fapi/v1/time":
            return _ok({"serverTime": NOW_MS + 40})
        if path == "/v5/market/instruments-info":
            lot = ({"qtyStep": "0.001", "minOrderQty": "0.001", "minNotionalValue": "5"} if q["category"] == "linear"
                   else {"basePrecision": "0.000001", "minOrderQty": "0.000048", "minOrderAmt": "1"})
            return _ok({"retCode": 0, "retMsg": "OK", "result": {"category": q["category"], "list": [
                {"symbol": q["symbol"], "status": "Trading", "priceFilter": {"tickSize": "0.10"}, "lotSizeFilter": lot}]}})
        if path == "/v5/market/time":
            return _ok({"retCode": 0, "result": {"timeSecond": str(NOW_MS // 1000), "timeNano": str((NOW_MS - 25) * 1_000_000)}})
        if path == "/api/v5/public/instruments":
            swap = q["instType"] == "SWAP"
            return _ok({"code": "0", "msg": "", "data": [{"instId": q["instId"], "ctVal": "0.01" if swap else "", "ctValCcy": "BTC",
                                                          "lotSz": "0.01" if swap else "0.00000001", "minSz": "0.01", "tickSz": "0.1",
                                                          "state": "live"}]})
        if path == "/api/v5/public/time":
            return _ok({"code": "0", "data": [{"ts": str(NOW_MS + 10)}]})
        if path == "/api/v2/public/get_instruments":
            return _ok({"jsonrpc": "2.0", "result": [DERIBIT_BTC if q["currency"] == "BTC" else DERIBIT_ETH] * 3, "testnet": False})
        if path == "/api/v2/public/get_time":
            return _ok({"jsonrpc": "2.0", "result": NOW_MS - 5, "testnet": False})
        if path == "/tick-size":
            return _ok({"minimum_tick_size": 0.01})
        if path == "/neg-risk":
            return _ok({"neg_risk": False})
        if path == "/fee-rate":
            return _ok({"base_fee": 0})
        if path == "/trade-api/v2/markets":
            assert q == {"limit": "20", "status": "open"}
            return _ok({"markets": [{"ticker": "KXHIGHNY-26DEC03-B45.5", "status": "active", "tick_size": 1}], "cursor": ""})
        if host.endswith("block-engine.jito.wtf"):
            assert b["method"] == "getTipAccounts"
            return _ok({"jsonrpc": "2.0", "id": 1, "result": ["96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5"]})
        if host == "relay.flashbots.net":
            return 403, b'{"error":"missing signature"}'
        if host in OWNER_HOSTS:
            return _ok({"jsonrpc": "2.0", "id": 1, "result": "0x1"})
        raise AssertionError(url)


def probe(venue, **kw):
    kw.setdefault("polymarket_token_ids", ("71321045679252212594626385532706912750332728571942532289631379312455583992563",))
    return P.MainnetSpecProbe(venue, clock_ms=lambda: NOW_MS, **kw)


def test_probe_reads_all_seven_venue_groups_decimal_clean_and_hash_stamped():
    venue = ProbeVenue()
    rep = probe(venue).probe_all()
    assert rep.ok, {k: v.errors for k, v in rep.venues.items()}
    assert tuple(rep.venues) == P.VENUE_GROUPS and len(P.VENUE_GROUPS) == 7
    v = rep.venues
    assert v["hyperliquid"].specs["hip3_dex_index"] == {"xyz": 1} and v["hyperliquid"].specs["hip3_perp"]["xyz:GOLD"]["asset"] == 110_001
    assert v["binance"].specs["usdm_perp"]["BTCUSDT"]["tick_size"] == "0.10" and v["binance"].specs["spot"]["ETHUSDT"]["min_notional"] == "5.00000000"
    assert (v["binance"].clock_skew_ms, v["bybit"].clock_skew_ms, v["okx"].clock_skew_ms, v["deribit"].clock_skew_ms) == (40, -25, 10, -5)
    assert v["okx"].specs["swap"]["BTC-USDT-SWAP"]["ct_val"] == "0.01" and v["okx"].specs["spot"]["BTC-USDT"]["ct_val"] is None
    assert v["deribit"].specs["BTC"]["matches_transport_table"] is True and v["deribit"].specs["ETH"]["min_amount"] == "1"
    tid = next(iter(v["prediction_markets"].specs["polymarket"]))
    assert v["prediction_markets"].specs["polymarket"][tid] == {"tick_size": "0.01", "tick_supported_by_transport": True,
                                                                "neg_risk": False, "fee_rate_bps": 0}
    assert v["onchain_relays"].specs["relay.flashbots.net"]["http_status"] == 403
    assert {s["kind"] for s in v["onchain_relays"].specs.values()} == {"flashbots_relay", "jito_block_engine"}
    assert "PUBLIC_MEMPOOL_REFUSED" in v["onchain_relays"].notes
    text = json.dumps(rep.to_dict())
    assert "e-" not in text.lower().replace("type", "") and rep.to_dict()["testnet_allowed"] is False
    assert all(m in ("GET", "POST") for m, *_ in venue.calls)
    assert probe(ProbeVenue()).probe_all().sha256 == rep.sha256                    # deterministic
    changed = probe(ProbeVenue({("fapi.binance.com", "/fapi/v1/time"): _ok({"serverTime": NOW_MS + 41})})).probe_all()
    assert changed.sha256 != rep.sha256 and changed.venues["hyperliquid"].sha256 == rep.venues["hyperliquid"].sha256


def test_probe_default_client_is_offline_and_every_group_fails_closed():
    rep = P.MainnetSpecProbe(polymarket_token_ids=("1",)).probe_all()
    assert rep.ok is False and rep.network_allowed is False
    for name, res in rep.venues.items():
        assert res.ok is False and res.errors and all("MAINNET_NETWORK_BLOCKED" in e for e in res.errors), (name, res.errors)
    assert "POLYMARKET_TOKEN_IDS_REQUIRED" in P.MainnetSpecProbe(ProbeVenue()).probe_prediction_markets().errors


def test_probe_refuses_testnet_answers_mismatched_tables_redirects_and_public_mempool():
    testnet = {("www.deribit.com", "/api/v2/public/get_time"): _ok({"jsonrpc": "2.0", "result": NOW_MS, "testnet": True})}
    assert "DERIBIT_TIME:DERIBIT_ANSWER_SAYS_TESTNET" in probe(ProbeVenue(testnet)).probe_deribit().errors
    odd = dict(DERIBIT_BTC, min_trade_amount=1)
    table = {("www.deribit.com", "/api/v2/public/get_instruments"):
             lambda q, b: _ok({"jsonrpc": "2.0", "result": [odd if q["currency"] == "BTC" else DERIBIT_ETH], "testnet": False})}
    assert "DERIBIT_TRANSPORT_TABLE_MISMATCH:BTC" in probe(ProbeVenue(table)).probe_deribit().errors
    mixed = {("www.deribit.com", "/api/v2/public/get_instruments"):
             lambda q, b: _ok({"jsonrpc": "2.0", "result": [DERIBIT_BTC, odd] if q["currency"] == "BTC" else [DERIBIT_ETH]})}
    assert "DERIBIT_BTC:DERIBIT_SPEC_NOT_UNIFORM" in probe(ProbeVenue(mixed)).probe_deribit().errors
    moved = {("api.bybit.com", "/v5/market/time"): (301, b"")}
    assert "BYBIT_TIME:REDIRECT_REFUSED" in probe(ProbeVenue(moved)).probe_bybit().errors
    floats = {("www.okx.com", "/api/v5/public/time"): (200, b'{"code":"0","data":[{"ts":NaN}]}')}
    assert "OKX_TIME:RESPONSE_NOT_FINITE" in probe(ProbeVenue(floats)).probe_okx().errors
    owner = probe(ProbeVenue({(EVM_RPC_HOST, "/v1"): _ok({"jsonrpc": "2.0", "id": 1, "result": hex(11155111)})}),
                  relay_urls=(EVM_RPC,), extra_mainnet_hosts=OWNER_HOSTS).probe_onchain_relays()
    assert owner.errors == (f"RELAY:{EVM_RPC_HOST}:TESTNET_CHAIN_ID_REFUSED",)
    mainnet_rpc = probe(ProbeVenue(), relay_urls=(EVM_RPC,), extra_mainnet_hosts=OWNER_HOSTS).probe_onchain_relays()
    assert mainnet_rpc.ok and mainnet_rpc.specs[EVM_RPC_HOST]["chain_id"] == 1
    for relays, err in (((" public_mempool",), P.MainnetUrlRefused), (("public_mempool",), P.MainnetUrlRefused),
                        (("https://api.binance.com/x",), P.MainnetUrlRefused), (("https://relay-sepolia.flashbots.net",),
                                                                                 P.TestnetRejectedError)):
        with pytest.raises(err):
            P.MainnetSpecProbe(ProbeVenue(), relay_urls=relays)
    hl_missing = {("api.hyperliquid.xyz", "/info"): lambda q, b: _ok([None] if json.loads(b) == {"type": "perpDexs"} else
                                                                     {"universe": [{"name": "BTC", "szDecimals": 5}]})}
    assert "HL_PERP_DEXS:HIP3_DEX_NOT_FOUND" in probe(ProbeVenue(hl_missing)).probe_hyperliquid().errors


# ===================================================================================================== CLI
def test_cli_defaults_to_paper_offline_status(tmp_path, capsys):
    assert W.main(["--state-dir", str(tmp_path / "cli")]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "PAPER_SHADOW" and out["allow_network"] is False
    st = out["status"]
    assert st["tier"] == "PAPER" and st["live_order_capable"] is False and st["testnet_allowed"] is False
    assert all(row["wired"] is False for row in st["rails"].values()) and st["launcher"]["live_locked_rails"] == {}
    assert W.main(["--status", "--mode", "live-canary", "--state-dir", str(tmp_path / "cli")]) == 0
    st = json.loads(capsys.readouterr().out)["status"]
    assert st["mode"] == "LIVE_MAINNET_CANARY" and st["mainnet_mode_env_matches"] is False


def test_cli_probe_is_offline_by_default_and_exits_nonzero(tmp_path, capsys):
    assert W.main(["--probe-mainnet-specs", "--state-dir", str(tmp_path / "cli")]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["probe"]["network_allowed"] is False and out["probe"]["ok"] is False
    assert all("MAINNET_NETWORK_BLOCKED" in e for v in out["probe"]["venues"].values() for e in v["errors"]
               if e != "POLYMARKET_TOKEN_IDS_REQUIRED")


def test_cli_emergency_halt_and_no_testnet_mode(tmp_path, capsys):
    assert W.main(["--emergency-halt", "cli drill", "--state-dir", str(tmp_path / "cli")]) == 2
    cap = capsys.readouterr()
    out = json.loads(cap.out)
    assert out["emergency_halt"]["halt_latched"] is True and (tmp_path / "cli" / F.GLOBAL_HALT_NAME).is_file()
    assert out["emergency_halt"]["unwired_rails"] == list(F.VENUE_RAILS)
    assert out["emergency_halt"]["positions_reduced"] is False and "NO RAIL FLATTENED" in out["emergency_halt"]["flatten_warning"]
    assert "NO RAIL FLATTENED" in cap.err
    for bad in (["--mode", "testnet"], ["--mode", "demo"]):
        with pytest.raises(SystemExit) as e:
            W.main(bad)
        assert e.value.code == 2
    capsys.readouterr()


def test_transport_testnet_markers_match_the_probe_list():
    assert set(P.TESTNET_MARKERS) <= set(T._TESTNET_URL_MARKERS)
    for marker in P.TESTNET_MARKERS:
        assert P.testnet_marker(f"https://x.{marker}example.com") == marker or P.testnet_marker(f"https://x.{marker}example.com")
    assert P.testnet_marker("https://api.hyperliquid.xyz/info") is None and not P.is_testnet_url("https://www.deribit.com/api/v2")


# ===================================================================================================== review of 67dee5f0 (5 P0, 6 P1, 3 P2)
# Every test below fails on 67dee5f0 and passes on the fix: each pins one finding of the external security review of PR #466.
class _Rail:
    endpoints = ()

    def submit(self, order):
        return {}

    def halt(self, reason):
        pass

    def flatten(self, reason):
        pass


def _evm(env=None, poster=None, allow_network=False, **kw):
    params = dict(chain="ethereum", relay_url=FLASHBOTS, balance_rpc_url=EVM_RPC, sender_address=RELAY_ADDR, min_gas_balance_wei=10 ** 17,
                  balance_rpc_allowed_hosts=[EVM_RPC_HOST], auth_signer=lambda body: FB_SIG, env={} if env is None else env,
                  allow_network=allow_network, poster=poster, reduction_targets=REDUCTION_TARGETS)
    params.update(kw)
    return R.EvmPrivateRelayTransport(**params)


def test_review_p0_1_canary_budget_and_rail_halt_survive_a_restart(tmp_path):
    policy = W.MicroCanaryPolicy(max_order_notional_usd=D("25"), max_session_notional_usd=D("40"), max_orders_per_rail=2)
    env = live_env()
    first = wire(tmp_path, env, policy=policy, rails=(HL,))
    assert [d["rail_outcome"] for d in first.rt.run_cycle([intent(HL, 0), intent(HL, 1)])["decisions"]] == ["VENUE_ACCEPTED"] * 2
    restarted = wire(tmp_path, env, policy=policy, rails=(HL,))         # a new process on the same state_dir
    d = restarted.rt.run_cycle([intent(HL, 2, notional="1")])["decisions"][0]
    assert {"CANARY_ORDER_COUNT_EXCEEDED", "CANARY_SESSION_CAP_EXCEEDED"} <= set(d["live_block_reasons"]) and restarted.hl.posts == []
    assert restarted.rt.handlers[HL].orders_sent == 2
    doc = json.loads((tmp_path / "state" / "mainnet_canary" / f"{HL}.json").read_text(encoding="ascii"))
    assert doc["schema"] == W.CANARY_STATE_SCHEMA and doc["orders_sent"] == 2 and D(doc["session_notional_usd"]) == D("40")
    rejected = hl_ok({"error": "Order could not immediately match against any resting orders."})
    other = tmp_path / "halt"
    crashed = wire(other, live_env(), hl_answers=[rejected], rails=(HL,))
    crashed.rt.run_cycle([intent(HL, 0)])
    marker = other / "state" / f"RAIL_HALT_{HL}"
    assert "VENUE_REJECTED" in json.loads(marker.read_text(encoding="ascii"))["reason"]
    again = wire(other, live_env(), rails=(HL,))
    h = again.rt.handlers[HL]
    assert h.halted and h.halt_reason.startswith("PERSISTED:AUTO_HALT_FIRST_MISMATCH")
    d = again.rt.run_cycle([intent(HL, 5)])["decisions"][0]
    assert d["live_block_reasons"][0].startswith("RAIL_HALTED:PERSISTED") and again.hl.posts == []
    red = again.rt.run_cycle([intent(HL, 6, side="SELL", reduce_only=True)])["decisions"][0]
    assert red["rail_outcome"] == "VENUE_ACCEPTED"                           # a persisted halt still lets reductions out


def test_review_p0_1_untrustworthy_canary_state_or_halt_marker_fails_closed(tmp_path, monkeypatch):
    fx = wire(tmp_path, live_env(), rails=(HL, CEX, PRED))
    base = tmp_path / "state"
    (base / "mainnet_canary").mkdir(parents=True, exist_ok=True)
    (base / "mainnet_canary" / f"{HL}.json").write_text('{"orders_sent": 0.0}', encoding="ascii")
    (base / f"RAIL_HALT_{CEX}").mkdir()                         # a folder where the marker file goes
    linked = base / "mainnet_canary" / f"{PRED}.json"
    linked.write_text("{}", encoding="ascii")
    real_lstat = F._os_lstat

    def fake_lstat(path):                                                 # a symlink without needing OS privileges
        if os.path.abspath(path) == os.path.abspath(linked):
            return os.stat_result((stat.S_IFLNK | 0o777,) + (0,) * 9)
        return real_lstat(path)

    monkeypatch.setattr(F, "_os_lstat", fake_lstat)
    rows = {d["rail_id"]: d for d in fx.rt.run_cycle([intent(HL), intent(CEX), intent(PRED)])["decisions"]}
    assert rows[HL]["live_block_reasons"] == ["CANARY_STATE_UNAVAILABLE:CANARY_STATE_MALFORMED"]
    assert rows[CEX]["live_block_reasons"][0] == "RAIL_HALTED:FAIL_CLOSED:RAIL_HALT_MARKER_NON_REGULAR_FLAG"
    assert rows[PRED]["live_block_reasons"] == ["CANARY_STATE_UNAVAILABLE:STATE_FILE_SYMLINK_FORBIDDEN"]
    assert fx.hl.posts == [] and fx.cex.to("/api/v3/order", "POST") == [] and fx.ks.orders == []


def test_review_p0_2_flatten_remote_cancels_sent_bundles_and_unwinds_after_disarm(tmp_path):
    env = live_env()
    fx = wire(tmp_path, env, rails=(DEFI,))
    assert fx.rt.run_cycle([intent(DEFI)])["decisions"][0]["rail_outcome"] == "VENUE_ACCEPTED"
    del env["APEX_EVM_PRIVATE_RELAY_LIVE_ARMED"]                          # the relay is disarmed before the emergency
    rep = fx.rt.emergency_global_halt("drill")
    assert rep["rails"][DEFI] == {"halt": "DISPATCHED", "flatten": "DISPATCHED"}
    flat = fx.rt.handlers[DEFI].last_flatten
    assert flat["cancelled_bundles"][0]["code"] == "CANCELLED_LOCAL_AND_REMOTE"
    assert fx.evm.methods() == ["eth_callBundle", "eth_getBalance", "eth_sendBundle", "eth_cancelBundle",
                                "eth_callBundle", "eth_getBalance", "eth_sendBundle"]
    assert flat["unwind"][0]["rail_outcome"] == "VENUE_ACCEPTED" and not fx.evm_t.halted
    retry = fx.rt.handlers[DEFI].flatten("retry")                         # never locked out: a second flatten still unwinds
    assert retry["unwind"][0]["rail_outcome"] == "VENUE_ACCEPTED"


def test_review_p0_2_relay_risk_reduction_needs_only_allow_network():
    relay = FakeRelay(EVM_OK)
    t = _evm(env={}, poster=relay, allow_network=True)                    # disarmed
    t.halt("drill")
    opening = t.build_bundle([signed_evm_tx(1)], target_block=100, min_timestamp=0, max_timestamp=60)
    assert t.simulate(opening.bundle_id).code == "HALTED" and relay.calls == []
    unwind = t.build_bundle([signed_evm_tx(2, reduction=True)], target_block=101, min_timestamp=0, max_timestamp=60)
    assert t.simulate(unwind.bundle_id, risk_reducing=True).status == "SIMULATED_OK"
    assert t.send(unwind.bundle_id, risk_reducing=True).status == "SENT"
    assert t.cancel(unwind.bundle_id, "drill").code == "CANCELLED_LOCAL_AND_REMOTE"      # remote cancel without arming
    assert relay.methods() == ["eth_callBundle", "eth_getBalance", "eth_sendBundle", "eth_cancelBundle"]
    offline = _evm(env={}, poster=FakeRelay(EVM_OK), allow_network=False)
    b = offline.build_bundle([signed_evm_tx(3, reduction=True)], target_block=102, min_timestamp=0, max_timestamp=60)
    assert offline.simulate(b.bundle_id, risk_reducing=True).code == "NETWORK_NOT_ALLOWED"
    with pytest.raises(R.TransportBlocked):
        t.simulate(unwind.bundle_id, risk_reducing="yes")


@pytest.mark.parametrize("cls,url", [
    (T.KalshiRestTransport, "https://evil.example"), (T.KalshiRestTransport, "https://api.elections.kalshi.com:8443"),
    (T.KalshiRestTransport, "https://api.elections.kalshi.com@evil.example"), (T.KalshiRestTransport, "https://uat.kalshi.com"),
    (T.DeribitV2SignedTransport, "https://www.deribit.com.evil.example/api/v2"), (T.DeribitV2SignedTransport, "https://qa.deribit.com/api/v2"),
    (T.DeribitV2SignedTransport, "https://1.2.3.4/api/v2"), (T.DeribitV2SignedTransport, "https://www.deribit.com/api/v2?x=1"),
    (T.PolymarketClobTransport, "https://stage.polymarket.com"), (T.PolymarketClobTransport, "https://clob.polymarket.com#frag"),
    (T.PolymarketClobTransport, "https://clob.polymarket.comé"),
])
def test_review_p0_3_url_tricks_never_reach_a_testnet_or_a_foreign_host(cls, url):
    with pytest.raises(T.TransportInputError):
        cls(base_url=url)


def test_review_p0_3_launcher_matches_testnet_words_in_paths_and_parses_endpoints(tmp_path):
    for sub in ("state-testnet-01", "Demo_Fleet", "sandbox.v2", "STAGING"):
        with pytest.raises(ValueError):
            F.UniversalFleetLauncher(tmp_path / sub)
    fl = F.UniversalFleetLauncher(tmp_path / "mainnet_fleet")
    for eps in (("https://user@test.deribit.com/api/v2",), ("https://qa.kalshi.com",), ("https://UAT.binance.com",), ("not a url ::",),
                ("https://api.hyperliquid.xyz:bad",)):
        h = _Rail()
        h.endpoints = eps
        with pytest.raises(ValueError):
            fl.register_rail(HL, h)
    ok = _Rail()
    ok.endpoints = ("https://api.hyperliquid.xyz",)
    fl.register_rail(HL, ok)


def test_review_p0_4_non_usd_quotes_need_an_owner_usd_estimator_and_zero_is_refused(tmp_path):
    env = live_env()
    fake = FakeCex({("GET", "/api/v3/time"): {"serverTime": NOW_MS},
                    ("POST", "/api/v3/order"): lambda c: {"status": "FILLED", "executedQty": c.params["quantity"]}})
    eth_btc = C.BinanceSignedTransport([C.CexInstrument("binance", "ETHBTC", "spot", D("0.00001"), D("0.0001"), D("0.0001"), D("0.0001"))],
                                       creds=C.CexCredentials("binance", CEX_KEY, CEX_SECRET), http_request=fake, allow_network=True,
                                       env=env, clock_ms=lambda: NOW_MS, sleep_ms=lambda ms: None)

    def build(o):                                                         # 0.5 ETH at 0.03 BTC: "0.015" is BTC, not dollars
        return {"kind": "order", "venue": "binance", "symbol": "ETHBTC", "market_type": "spot", "side": "buy", "qty": D("0.5"),
                "price": D("0.03"), "cloid": o["venue_cloid"], "reduce_only": False, "tif": "Ioc"}

    rt = W.MainnetFleetRuntime(tmp_path / "state", mode=W.MODE_LIVE_MAINNET_CANARY, env=env, clock=CLOCK,
                               bindings=[W.RailBinding(CEX, C.CexRoutingTransport([eth_btc]), build)])
    d = rt.run_cycle([intent(CEX)])["decisions"][0]
    assert d["status"] == "BLOCKED" and d["rail_detail"] == ["PAYLOAD_NOTIONAL_UNVERIFIABLE"] and fake.to("/api/v3/order", "POST") == []
    zero = wire(tmp_path / "zero", live_env(), rails=(DEFI,), defi_notional=D("0"))
    d = zero.rt.run_cycle([intent(DEFI)])["decisions"][0]
    assert d["rail_detail"] == ["PAYLOAD_NOTIONAL_UNREADABLE:PAYLOAD_NOTIONAL_NOT_POSITIVE_DECIMAL"] and zero.evm.calls == []
    ans = zero.rt.handlers[DEFI].submit({**W._order_of(intent(DEFI, 9)), "notional_usd": D("0")})
    assert ans["sent"] is False and ans["detail"] == ["OPENING_NOTIONAL_NOT_POSITIVE"] and zero.evm.calls == []


def test_review_p0_5_number_bombs_and_unbounded_decimals_are_refused(monkeypatch):
    for text in ('{"a": 1e999999999}', '{"a": 1e999999999999999999999}', '{"a": 1e-41}', '{"a": 1' + "0" * 70 + "}",
                 '{"a": 1.' + "5" * 70 + "}"):
        with pytest.raises(P.MainnetResponseError) as e:
            P.parse_json_strict(text)
        assert e.value.code == "RESPONSE_NUMBER_OUT_OF_RANGE", text[:24]
    assert P.parse_json_strict('{"a": 1e40, "b": 12345678901234567890}') == {"a": D("1E+40"), "b": 12345678901234567890}
    for bad in ("1E+60", "9" * 100, "1e999999999999999999999"):
        with pytest.raises(P.MainnetResponseError):
            P._dec(bad, "tickSize")
    with pytest.raises(P.MainnetHttpError) as e:
        P.canonical_json({"px": D("1E+60")})
    assert e.value.code == "NUMBER_OUT_OF_RANGE"
    monkeypatch.setattr(P, "MAX_RESPONSE_BYTES", 16)
    with pytest.raises(P.MainnetResponseError) as e:
        P.parse_json_strict('{"a": "' + "x" * 32 + '"}')                 # text is bounded like bytes
    assert e.value.code == "REPLY_TOO_LARGE"


def test_review_p1_1_dead_orders_that_filled_and_part_filled_opens_are_partial(tmp_path):
    fx = wire(tmp_path, live_env(), rails=(CEX,))
    fx.cex.routes[("POST", "/api/v3/order")] = lambda c: {"status": "EXPIRED", "executedQty": "0.00012"}
    rep = fx.rt.run_cycle([intent(CEX)])                                  # an IOC that EXPIRED after a part fill is capital at risk
    assert rep["decisions"][0]["rail_outcome"] == "PARTIAL_FILL_ANOMALY" and rep["live_capital_at_risk_usd"] == "20"
    assert fx.rt.handlers[CEX].halted
    cls = W._classify_ack
    assert cls({"status": "expired", "filled_qty": "0.00012"}, W.STYLE_SUBMIT, D("0.0002"))[0] == "PARTIAL_FILL_ANOMALY"
    assert cls({"accepted": True, "status": "canceled", "filled_amount": D("1")}, W.STYLE_SEND, D("10"))[0] == "PARTIAL_FILL_ANOMALY"
    assert cls({"accepted": True, "status": "open", "filled_amount": D("0.05")}, W.STYLE_SEND, D("0.1"))[0] == "PARTIAL_FILL_ANOMALY"
    assert cls({"status": "filled", "filled_qty": "2"}, W.STYLE_SUBMIT, D("1"))[0] == "PARTIAL_FILL_ANOMALY"        # an over-fill
    assert cls({"status": "resting", "filled_qty": None}, W.STYLE_SUBMIT, D("1"))[0] == "VENUE_ACCEPTED"
    assert cls({"status": "rejected", "filled_qty": "0"}, W.STYLE_SUBMIT, D("1"))[0] == "VENUE_REJECTED"
    assert cls({"status": "open", "filled_qty": 0.5}, W.STYLE_SUBMIT, D("1"))[0] == "SEND_UNCONFIRMED"              # a float fill


def test_review_p1_2_a_reduction_mismatch_halts_without_reflattening_and_keeps_the_first_reason(tmp_path):
    fx = wire(tmp_path, live_env(), hl_answers=[TimeoutError("venue timeout")], rails=(HL,))
    d = fx.rt.run_cycle([intent(HL, 0, side="SELL", reduce_only=True)])["decisions"][0]
    assert d["path"] == "REDUCE_ONLY" and d["rail_outcome"] == "SEND_UNCONFIRMED"
    h = fx.rt.handlers[HL]
    assert h.halted and fx.unwind_calls == [] and h.last_flatten is None
    first = h.halt_reason
    h.halt("a later, different reason")
    assert h.halt_reason == first
    assert json.loads((tmp_path / "state" / f"RAIL_HALT_{HL}").read_text(encoding="ascii"))["reason"] == first


def test_review_p1_2_flatten_cancels_tracked_openings_before_the_unwind(tmp_path):
    fx = wire(tmp_path, live_env(), rails=(HL, DRB, PRED))
    assert all(d["rail_outcome"] == "VENUE_ACCEPTED" for d in fx.rt.run_cycle([intent(HL), intent(DRB), intent(PRED)])["decisions"])
    fx.rt.emergency_global_halt("drill")
    m = fx.drb.methods
    assert "private/cancel_by_label" in m and max(i for i, x in enumerate(m) if x == "private/cancel_by_label") < m.index("private/sell")
    assert fx.ks.orders[0]["status"] == "canceled" and fx.ks.orders[-1]["action"] == "sell"
    assert [c["type"] for c in fx.hl.cancels] == ["cancelByCloid"] and fx.hl.orders()[-1]["r"] is True
    assert fx.rt.handlers[DRB].last_flatten["cancelled_orders"][0]["status"] == "cancel_requested"


def test_review_p1_3_handler_refusals_are_blocked_not_dispatched_and_reductions_go_first(tmp_path):
    big = wire(tmp_path, live_env(), hl_qty=D("0.12"), rails=(HL,))
    d = big.rt.run_cycle([intent(HL, 0, notional="20")])["decisions"][0]
    assert d["status"] == "BLOCKED" and d["live_block_reasons"][:2] == ["BLOCKED_AT_HANDLER", "PAYLOAD_NOTIONAL_EXCEEDS_INTENT"]
    rows = [json.loads(line) for line in (tmp_path / "state" / F.JOURNAL_NAME).read_text(encoding="ascii").splitlines()]
    assert [r["payload"]["status"] for r in rows if r["kind"] == "LIVE_DISPATCH_RESULT"] == ["BLOCKED_AT_HANDLER"]
    fl = F.UniversalFleetLauncher(tmp_path / "plain", mode=F.MODE_LIVE_OWNER_ARMED, env=live_env(rails=(HL,)),
                                  venue_caps_usd={HL: 1000}, clock=CLOCK)
    refuser = _Rail()
    refuser.submit = lambda order: {"sent": False, "detail": ["NOPE"]}
    fl.register_rail(HL, refuser)
    rep = fl.run_cycle([intent(HL, 1)])
    assert rep["decisions"][0]["status"] == "BLOCKED" and rep["live_capital_at_risk_usd"] == "0"
    fx = wire(tmp_path / "order", live_env(), hl_answers=[TimeoutError("venue timeout")], rails=(HL,))
    rows = {d["intent_id"]: d for d in fx.rt.run_cycle([intent(HL, 0), intent(HL, 1, side="SELL", reduce_only=True)])["decisions"]}
    assert rows["w53-hl-1"]["rail_outcome"] == "SEND_UNCONFIRMED"
    assert rows["w53-hl-0"]["path"] == "RUNTIME_GATE" and rows["w53-hl-0"]["live_block_reasons"][0].startswith("RAIL_HALTED")
    assert len(fx.hl.posts) == 1


def test_review_p1_4_mt5_defaults_to_real_and_checks_heartbeat_age_and_margin_mode(tmp_path):
    assert T.Mt5BridgeTransport().require_real_account is True
    stale = wire(tmp_path / "stale", live_env(), rails=(MT5,))
    write_heartbeat(stale.bridge, "REAL", mtime_ms=NOW_MS - 60_000)
    assert "MT5_HEARTBEAT_STALE" in stale.rt.run_cycle([intent(MT5)])["decisions"][0]["live_block_reasons"]
    netting = wire(tmp_path / "netting", live_env(), rails=(MT5,))
    write_heartbeat(netting.bridge, "REAL", margin_mode="NETTING")
    assert "MT5_MARGIN_MODE_MISMATCH" in netting.rt.run_cycle([intent(MT5)])["decisions"][0]["live_block_reasons"]
    assert not (stale.bridge / "inbox").exists() and not (netting.bridge / "inbox").exists()


def test_review_p1_5_errors_never_carry_the_url_path_and_more_tokens_are_scrubbed():
    key = "abcdef0123456789-provider-api-key"
    c = P.StrictMainnetHttpClient(allow_network=True, resolver=resolver("1.1.1.1"), connection_factory=ConnLog(fail_request=OSError("reset")),
                                  extra_mainnet_hosts=[EVM_RPC_HOST])
    with pytest.raises(P.MainnetResponseError) as e:
        c.request("POST", f"https://{EVM_RPC_HOST}/v2/{key}", body=b"{}")
    assert key not in str(e.value) and "/v2" not in str(e.value) and EVM_RPC_HOST in str(e.value)
    for text, secret in (("Authorization: Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA"),
                         ("client_secret=s3cr3t-value", "s3cr3t"),
                         ("token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.c2lnbmF0dXJl", "eyJzdWIiOiIxMjMifQ")):
        assert secret not in P.scrub_text(text), text


def test_review_p1_6_cli_emergency_halt_exits_nonzero_without_a_halt_file(tmp_path, capsys):
    state = tmp_path / "cli"
    (state / F.GLOBAL_HALT_NAME).mkdir(parents=True)                      # a folder where the halt file must go
    assert W.main(["--emergency-halt", "drill", "--state-dir", str(state)]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["emergency_halt"]["global_halt_file"]["written"] is False and out["emergency_halt"]["halt_latched"] is True


def test_review_p2_1_evm_chain_ids_are_allowlisted():
    for cid in (31337, 1337, 0, 3, 4, 42):
        evm = _evm()
        evm.chain_id = cid
        with pytest.raises(P.TestnetRejectedError) as e:
            W.assert_mainnet_transport(DEFI, evm, mode=W.MODE_PAPER_SHADOW, extra_hosts=OWNER_HOSTS)
        assert e.value.code == "CHAIN_ID_NOT_ON_MAINNET_ALLOWLIST", cid
    owner = probe(ProbeVenue({(EVM_RPC_HOST, "/v1"): _ok({"jsonrpc": "2.0", "id": 1, "result": hex(31337)})}),
                  relay_urls=(EVM_RPC,), extra_mainnet_hosts=OWNER_HOSTS).probe_onchain_relays()
    assert owner.errors == (f"RELAY:{EVM_RPC_HOST}:CHAIN_ID_NOT_ON_MAINNET_ALLOWLIST",)
    assert P.MAINNET_EVM_CHAIN_IDS == frozenset({1, 10, 56, 137, 8453, 42161, 43114, 999})


def test_review_p2_2_headers_zone_scoped_ips_and_owner_hosts_are_strict():
    log = ConnLog()
    c = P.StrictMainnetHttpClient(allow_network=True, resolver=resolver("1.1.1.1"), connection_factory=log)
    for headers, code in (({"X-Note": "café"}, "HEADER_VALUE_INVALID"), ({"Accept": "a", "accept": "b"}, "HEADER_DUPLICATE")):
        with pytest.raises(P.MainnetHttpError) as e:
            c.request("GET", "https://api.binance.com/api/v3/time", headers=headers)
        assert e.value.code == code
    c.request("GET", "https://api.binance.com/api/v3/time", headers={"accept": "text/plain", "USER-AGENT": "x"})
    sent = log.requests[-1][3]
    assert [k for k in sent if k.lower() == "accept"] == ["accept"] and sent["accept"] == "text/plain" and sent["user-agent"] == "x"
    zoned = ConnLog()
    with pytest.raises(P.MainnetUrlRefused) as e:
        P.StrictMainnetHttpClient(allow_network=True, resolver=resolver("2606:4700::1111%1"), connection_factory=zoned).request(
            "GET", "https://api.binance.com/api/v3/time")
    assert e.value.code == "SSRF_DNS_PRIVATE_ADDRESS" and zoned.made == []
    assert P.check_mainnet_url("https://rpc.provider.example/", extra_hosts={"RPC.Provider.Example"})[1] == "rpc.provider.example"
    with pytest.raises(P.TestnetRejectedError):
        P.check_mainnet_url("https://rpc.provider.example/", extra_hosts={"rpc.sandbox.example"})


def test_review_p2_3_probe_policy_scrub_and_at_risk_details_fail_closed(tmp_path):
    with pytest.raises(P.MainnetResponseError):
        P._ms("١٢٣", "ts")                                  # Arabic-Indic digits are not a venue clock
    tick = probe(ProbeVenue({("clob.polymarket.com", "/tick-size"): _ok({"minimum_tick_size": 0.0001})})).probe_prediction_markets()
    assert not tick.ok and any(e.startswith("POLYMARKET_TICK_NOT_SUPPORTED_BY_TRANSPORT") for e in tick.errors)
    on, off = ProbeVenue(), ProbeVenue()
    on.allow_network, off.allow_network = True, False
    assert probe(on).probe_all().sha256 != probe(off).probe_all().sha256
    with pytest.raises(W.MainnetWiringError):
        W.MicroCanaryPolicy(max_order_notional_usd=D("1E-50"))

    def leaky(o):
        return {**hl_builder()(o), "symbol": "token=supersecretvalue"}

    rt = W.MainnetFleetRuntime(tmp_path / "scrub", bindings=[W.RailBinding(HL, H.HLUniversalTransport(HL_MARKETS, user_address=ADDR), leaky)])
    reason = rt.run_cycle([intent(HL)])["spec_checks"][intent(HL).intent_id]["reasons"][0]
    assert reason.startswith("VENUE_SPEC_REFUSED:") and "supersecretvalue" not in reason
    full = wire(tmp_path / "full", live_env(W.MODE_LIVE_MAINNET_FULL), mode=W.MODE_LIVE_MAINNET_FULL, caps={HL: "1000"},
                hl_qty=D("0.12"), hl_answers=[hl_ok({"filled": {"totalSz": "0.12", "avgPx": "250", "oid": 9}})], rails=(HL,))
    rep = full.rt.run_cycle([intent(HL, 0, notional="20", max_slip="5000")])
    assert rep["decisions"][0]["rail_outcome"] == "VENUE_ACCEPTED" and rep["live_capital_at_risk_usd"] == "30.00"

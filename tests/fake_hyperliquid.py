"""A stateful fake Hyperliquid (mainnet + testnet) for tests, hooked at requests' HTTPAdapter.send, so the REAL code paths run (from lane
G's test-realism audit, 2026-11-18; tests install it with install(world, monkeypatch), which the test's teardown undoes):
ccxt.hyperliquid (markets, precision, request building, signing, the mainnet/testnet signer wrappers), requests.post defaults bound at
import, http_keepalive sessions. Only the network is fake.

State per network: perps (main dex + xyz builder dex), a HYPE spot market, accounts (perp USDC, spot balances, positions with entry,
fills with tid/time/cloid/oid/fee, funding, resting trigger orders, leverage per coin, mode). Books have finite depth, so IOC orders
part-fill or find nothing. Faults: fail_after (raise ConnectionError on every call after N exchange actions), ambiguous_after
(execute the order but drop the answer), info_down (every info read fails), and per-type failures.
"""
from __future__ import annotations

import json
import math
import random
import re
import threading
import time
from typing import Dict, List, Optional

import requests
from requests.adapters import HTTPAdapter

MAIN_HOST = "api.hyperliquid.xyz"
TEST_HOST = "api.hyperliquid-testnet.xyz"
FEE = 4.5e-4


class Mkt:
    def __init__(self, name, px, sz_dec=3, lev=20, iso=False, funding=0.0, depth_usd=50_000.0, levels=10, step_bp=2.0):
        self.name, self.px, self.sz_dec, self.lev, self.iso = name, float(px), sz_dec, lev, iso
        self.funding, self.depth_usd, self.levels, self.step_bp = funding, depth_usd, levels, step_bp

    def book(self):
        m = self.px
        bids = [(m * (1 - self.step_bp * 1e-4 * (k + 1)), self.depth_usd / m) for k in range(self.levels)]
        asks = [(m * (1 + self.step_bp * 1e-4 * (k + 1)), self.depth_usd / m) for k in range(self.levels)]
        return bids, asks


class Acct:
    def __init__(self, address, usdc=0.0, mode="default"):
        self.address = address.lower()
        self.usdc = float(usdc)                       # perp collateral (default mode) or the one pot (unified)
        self.spot: Dict[str, float] = {"USDC": 0.0, "HYPE": 0.0}
        self.pos: Dict[str, Dict[str, float]] = {}    # coin -> {szi, entry}
        self.fills: List[dict] = []
        self.funding: List[dict] = []
        self.open: List[dict] = []                    # resting trigger orders
        self.lev: Dict[str, int] = {}
        self.mode = mode
        self.agents: List[str] = []


class Net:
    def __init__(self, name, markets: Dict[str, Mkt], xyz: Dict[str, Mkt], hype_spot=True):
        self.name = name
        self.markets, self.xyz = markets, xyz
        self.hype_spot = hype_spot
        self.accounts: Dict[str, Acct] = {}
        self.oid = 1000
        self.tid = 5000
        self.lock = threading.RLock()

    # ---- helpers
    def perp_list(self):
        return list(self.markets.values())

    def mkt(self, coin) -> Optional[Mkt]:
        return self.xyz.get(coin) if coin.startswith("xyz:") else self.markets.get(coin)

    def acct(self, user) -> Acct:
        u = str(user).lower()
        if u not in self.accounts:
            self.accounts[u] = Acct(u)
        return self.accounts[u]

    def asset_index(self, a: int):
        if a >= 110000:
            j = a - 110000
            return list(self.xyz.values())[j]
        if a >= 10000:
            return "SPOT"
        return self.perp_list()[a]

    def upnl(self, ac: Acct, dex=""):
        s = 0.0
        for c, p in ac.pos.items():
            if (dex == "xyz") != c.startswith("xyz:"):
                continue
            m = self.mkt(c)
            s += p["szi"] * (m.px - p["entry"])
        return s

    def margin_used(self, ac: Acct, dex=""):
        s = 0.0
        for c, p in ac.pos.items():
            if (dex == "xyz") != c.startswith("xyz:"):
                continue
            m = self.mkt(c)
            s += abs(p["szi"]) * m.px / max(1, ac.lev.get(c, min(10, m.lev)))
        return s

    def account_value(self, ac: Acct, dex=""):
        if dex == "xyz":
            return self.upnl(ac, "xyz")               # builder collateral: P&L only in this fake (unified pot holds the dollars)
        return ac.usdc + self.upnl(ac, "")

    # ---- matching
    def execute(self, ac: Acct, coin: str, is_buy: bool, sz: float, limit_px: float, reduce_only: bool, cloid, trigger=None):
        m = self.mkt(coin)
        if m is None:
            return {"error": f"Unknown asset {coin}"}
        if trigger is not None:
            self.oid += 1
            ac.open.append({"coin": coin, "side": "B" if is_buy else "A", "limitPx": str(limit_px), "sz": str(sz), "origSz": str(sz),
                            "oid": self.oid, "timestamp": int(time.time() * 1000), "cloid": cloid, "reduceOnly": True,
                            "orderType": "Stop Market", "triggerPx": str(trigger["triggerPx"]), "isTrigger": True,
                            "triggerCondition": "below" if not is_buy else "above", "isPositionTpsl": False, "tif": None})
            return {"resting": {"oid": self.oid}}
        cur = ac.pos.get(coin, {}).get("szi", 0.0)
        d = 1 if is_buy else -1
        if reduce_only:
            if cur == 0 or (cur > 0) == is_buy:
                return {"error": f"Reduce only order would increase position. asset={coin}"}
            sz = min(sz, abs(cur))
        if not reduce_only and sz * m.px < 10.0:
            return {"error": f"Order must have minimum value of $10. asset={coin}"}
        bids, asks = m.book()
        side = asks if is_buy else bids
        got, cost = 0.0, 0.0
        for px, lv in side:
            if (is_buy and px > limit_px) or (not is_buy and px < limit_px):
                break
            take = min(lv, sz - got)
            got += take
            cost += take * px
            if got >= sz - 1e-12:
                break
        if got <= 0:
            return {"error": f"Order could not immediately match against any resting orders. asset={coin}"}
        avg = cost / got
        if not reduce_only:                           # margin check on the add
            av = self.account_value(ac) + (self.upnl(ac, "xyz") if coin.startswith("xyz:") else 0.0)
            need = self.margin_used(ac) + self.margin_used(ac, "xyz") + got * avg / max(1, ac.lev.get(coin, min(10, m.lev)))
            if need > max(av, 0.0) and (cur == 0 or (cur > 0) == is_buy):
                return {"error": f"Insufficient margin to place order. asset={coin}"}
        # position update with realized P&L
        p = ac.pos.setdefault(coin, {"szi": 0.0, "entry": avg})
        q0 = p["szi"]
        closed = 0.0
        if q0 and (q0 > 0) != is_buy:
            closed = min(abs(q0), got)
            ac.usdc += closed * (avg - p["entry"]) * (1 if q0 > 0 else -1)
        new = q0 + d * got
        if abs(new) < 1e-12:
            ac.pos.pop(coin, None)
        else:
            if q0 == 0 or (q0 > 0) == (new > 0) and abs(new) > abs(q0):
                p["entry"] = (abs(q0) * p["entry"] + (got - closed) * avg) / abs(new) if (q0 > 0) == (new > 0) or q0 == 0 else avg
            elif (q0 > 0) != (new > 0):
                p["entry"] = avg
            p["szi"] = new
        fee = got * avg * FEE
        ac.usdc -= fee
        self.oid += 1
        self.tid += 1
        ac.fills.append({"coin": coin, "px": str(avg), "sz": str(got), "side": "B" if is_buy else "A", "time": int(time.time() * 1000),
                         "startPosition": str(q0), "dir": "x", "closedPnl": "0", "hash": "0x0", "oid": self.oid, "crossed": True,
                         "fee": str(fee), "tid": self.tid, "cloid": cloid, "feeToken": "USDC"})
        return {"filled": {"totalSz": str(got), "avgPx": str(avg), "oid": self.oid}}

    def spot_trade(self, ac: Acct, is_buy: bool, sz: float, px_limit: float, cloid):
        m = self.markets.get("HYPE")
        px = m.px * (1.0003 if is_buy else 0.9997)
        if (is_buy and px > px_limit) or (not is_buy and px < px_limit):
            return {"error": "Order could not immediately match against any resting orders. asset=10107"}
        if not is_buy:
            sz = min(sz, ac.spot.get("HYPE", 0.0))
        pot = "usdc" if ac.mode == "unifiedAccount" else None
        d = 1 if is_buy else -1
        ac.spot["HYPE"] = ac.spot.get("HYPE", 0.0) + d * sz
        if pot:
            ac.usdc -= d * sz * px
        else:
            ac.spot["USDC"] -= d * sz * px
        self.oid += 1
        self.tid += 1
        ac.fills.append({"coin": "@107", "px": str(px), "sz": str(sz), "side": "B" if is_buy else "A", "time": int(time.time() * 1000),
                         "oid": self.oid, "fee": "0", "tid": self.tid, "cloid": cloid, "feeToken": "USDC"})
        return {"filled": {"totalSz": str(sz), "avgPx": str(px), "oid": self.oid}}

    def hour(self, ts_ms: Optional[int] = None):
        """One hour of funding at each market's rate, and resting stops checked."""
        for ac in self.accounts.values():
            for c, p in list(ac.pos.items()):
                m = self.mkt(c)
                pay = p["szi"] * m.px * m.funding
                ac.usdc -= pay
                ac.funding.append({"time": ts_ms or int(time.time() * 1000), "delta": {"coin": c, "usdc": str(-pay), "szi": str(p["szi"]),
                                                                                       "fundingRate": str(m.funding), "type": "funding"}})
        self.check_triggers()

    def check_triggers(self):
        for ac in self.accounts.values():
            for o in list(ac.open):
                m = self.mkt(o["coin"])
                trig = float(o["triggerPx"])
                hit = (o["side"] == "A" and m.px <= trig) or (o["side"] == "B" and m.px >= trig)
                if hit:
                    ac.open.remove(o)
                    is_buy = o["side"] == "B"
                    self.execute(ac, o["coin"], is_buy, float(o["sz"]), m.px * (1.1 if is_buy else 0.9), True, o["cloid"])


class World:
    def __init__(self, seed=7):
        self.rng = random.Random(seed)
        self.nets: Dict[str, Net] = {}
        self.calls: List[dict] = []
        self.unknown: List[str] = []
        self.actions = 0
        self.fail_after: Optional[int] = None         # every request fails once this many exchange actions have gone
        self.ambiguous_after: Optional[int] = None    # the order executes, then the connection drops
        self.info_down = False
        self.fail_types: set = set()
        self.log_actions: List[dict] = []

    def net(self, host) -> Net:
        return self.nets["main" if host == MAIN_HOST else "test"]

    def move(self, sigma=0.01, drift=0.0, only=None):
        for n in self.nets.values():
            pass
        base = {}
        for c in set(self.nets["main"].markets) | set(self.nets["main"].xyz):
            if only and c not in only:
                continue
            base[c] = math.exp(self.rng.gauss(drift, sigma))
        for n in self.nets.values():
            for c, k in base.items():
                m = n.mkt(c)
                if m:
                    m.px *= k
            n.check_triggers()

    # ---- the HTTP layer
    def handle(self, host: str, path: str, body: dict):
        n = self.net(host)
        with n.lock:
            if path.endswith("/info"):
                if self.info_down or (self.fail_after is not None and self.actions >= self.fail_after):
                    raise requests.ConnectionError("fake Hyperliquid: connection reset")
                t = body.get("type")
                if t in self.fail_types:
                    raise requests.ConnectionError(f"fake Hyperliquid: {t} down")
                self.calls.append({"net": n.name, "type": t, "dex": body.get("dex")})
                return self.info(n, body)
            if path.endswith("/exchange"):
                if self.fail_after is not None and self.actions >= self.fail_after:
                    raise requests.ConnectionError("fake Hyperliquid: connection reset")
                self.actions += 1
                out = self.exchange(n, body)
                if self.ambiguous_after is not None and self.actions > self.ambiguous_after:
                    raise requests.ConnectionError("fake Hyperliquid: reset after the action was taken")
                return out
        raise AssertionError(path)

    def _universe(self, mk: Dict[str, Mkt]):
        return [{"name": m.name, "szDecimals": m.sz_dec, "maxLeverage": m.lev, **({"onlyIsolated": True, "marginMode": "strictIsolated"} if m.iso else {})}
                for m in mk.values()]

    def _ctx(self, mk: Dict[str, Mkt]):
        return [{"funding": str(m.funding), "markPx": str(m.px), "midPx": str(m.px), "oraclePx": str(m.px), "openInterest": "1000",
                 "dayNtlVlm": "10000000", "prevDayPx": str(m.px), "premium": "0", "impactPxs": [str(m.px), str(m.px)], "dayBaseVlm": "1"}
                for m in mk.values()]

    def info(self, n: Net, b: dict):
        t, dex = b.get("type"), b.get("dex") or ""
        mk = n.xyz if dex == "xyz" else n.markets
        if t == "allMids":
            return {m.name: str(m.px) for m in mk.values()} | ({"@107": str(n.markets["HYPE"].px)} if not dex and "HYPE" in n.markets else {})
        if t == "meta":
            return {"universe": self._universe(mk)}
        if t == "metaAndAssetCtxs":
            meta = {"universe": self._universe(mk)}
            if dex:
                meta["collateralToken"] = 0
            return [meta, self._ctx(mk)]
        if t == "perpDexs":
            return [None, {"name": "xyz", "fullName": "XYZ", "deployer": "0x" + "8" * 40, "oracleUpdater": None, "feeRecipient": None,
                           "assetToStreamingOiCap": []}]
        if t in ("spotMeta", "spotMetaAndAssetCtxs"):
            tokens = [{"name": "USDC", "szDecimals": 8, "weiDecimals": 8, "index": 0, "tokenId": "0x" + "0" * 32, "isCanonical": True, "evmContract": None, "fullName": None},
                      {"name": "HYPE", "szDecimals": 2, "weiDecimals": 8, "index": 150, "tokenId": "0x" + "1" * 32, "isCanonical": True, "evmContract": None, "fullName": None}]
            uni = [{"name": "@107", "tokens": [150, 0], "index": 107, "isCanonical": False}] if n.hype_spot else []
            meta = {"tokens": tokens, "universe": uni}
            if t == "spotMeta":
                return meta
            px = n.markets["HYPE"].px if "HYPE" in n.markets else 1.0
            return [meta, [{"coin": "@107", "markPx": str(px), "midPx": str(px), "prevDayPx": str(px), "dayNtlVlm": "1", "circulatingSupply": "1", "dayBaseVlm": "1"}] if n.hype_spot else []]
        if t == "clearinghouseState":
            ac = n.acct(b["user"])
            av = n.account_value(ac, dex)
            used = n.margin_used(ac, dex)
            ap = []
            for c, p in sorted(ac.pos.items()):
                if (dex == "xyz") != c.startswith("xyz:"):
                    continue
                m = n.mkt(c)
                ap.append({"type": "oneWay", "position": {"coin": c, "szi": str(p["szi"]), "entryPx": str(p["entry"]),
                                                          "positionValue": str(abs(p["szi"]) * m.px), "unrealizedPnl": str(p["szi"] * (m.px - p["entry"])),
                                                          "leverage": {"type": "cross", "value": ac.lev.get(c, min(10, m.lev))},
                                                          "marginUsed": str(abs(p["szi"]) * m.px / ac.lev.get(c, min(10, m.lev))), "liquidationPx": None,
                                                          "maxLeverage": m.lev, "returnOnEquity": "0", "cumFunding": {"allTime": "0", "sinceOpen": "0", "sinceChange": "0"}}})
            if ac.mode == "unifiedAccount" and not dex:
                av = used + 0.0                       # the perp side shows only the margin posted
            ms = {"accountValue": str(av), "totalNtlPos": "0", "totalRawUsd": str(ac.usdc), "totalMarginUsed": str(used)}
            return {"marginSummary": ms, "crossMarginSummary": ms, "crossMaintenanceMarginUsed": str(used / 2), "withdrawable": str(max(av - used, 0.0)),
                    "assetPositions": ap, "time": int(time.time() * 1000)}
        if t == "spotClearinghouseState":
            ac = n.acct(b["user"])
            bal = []
            if ac.mode == "unifiedAccount":
                tot = ac.usdc + n.upnl(ac, "") + n.upnl(ac, "xyz")
                bal.append({"coin": "USDC", "token": 0, "total": str(tot), "hold": str(n.margin_used(ac) + n.margin_used(ac, "xyz")), "entryNtl": "0"})
            else:
                bal.append({"coin": "USDC", "token": 0, "total": str(ac.spot.get("USDC", 0.0)), "hold": "0", "entryNtl": "0"})
            if ac.spot.get("HYPE"):
                bal.append({"coin": "HYPE", "token": 150, "total": str(ac.spot["HYPE"]), "hold": "0", "entryNtl": "0"})
            return {"balances": bal}
        if t == "userAbstraction":
            return n.acct(b["user"]).mode
        if t == "extraAgents":
            return [{"address": a, "name": "apex", "validUntil": 9999999999999} for a in n.acct(b["user"]).agents]
        if t == "subAccounts":                         # R-047: null is Hyperliquid's answer for an account with no sub-account
            return None
        if t == "userFillsByTime":
            ac = n.acct(b["user"])
            st = int(b.get("startTime") or 0)
            return [f for f in ac.fills if f["time"] >= st][:2000]
        if t in ("userFills",):
            return list(n.acct(b["user"]).fills)[-2000:]
        if t == "userFunding":
            return list(n.acct(b["user"]).funding)
        if t == "userNonFundingLedgerUpdates":
            return []
        if t == "frontendOpenOrders" or t == "openOrders":
            ac = n.acct(b["user"])
            return [o for o in ac.open if (dex == "xyz") == o["coin"].startswith("xyz:")]
        if t == "l2Book":
            m = n.mkt(b["coin"])
            if m is None:
                return {"coin": b["coin"], "levels": [[], []], "time": 0}
            bids, asks = m.book()
            f = lambda lv: [{"px": f"{px:.8g}", "sz": f"{sz:.8g}", "n": 1} for px, sz in lv]
            return {"coin": b["coin"], "time": int(time.time() * 1000), "levels": [f(bids), f(asks)]}
        if t == "activeAssetData":
            ac = n.acct(b["user"])
            m = n.mkt(b["coin"])
            return {"user": ac.address, "coin": b["coin"], "leverage": {"type": "isolated" if m and m.iso else "cross", "value": ac.lev.get(b["coin"], 10)},
                    "maxTradeSzs": ["1e9", "1e9"], "availableToTrade": ["1e9", "1e9"]}
        if t == "borrowLendReserveState":
            return {"supplyYearlyRate": "0.05", "borrowYearlyRate": "0.08"}
        if t == "orderStatus":
            return {"status": "unknownOid"}
        if t == "fundingHistory":
            return []
        if t == "candleSnapshot":
            return []
        self.unknown.append(str(t))
        raise requests.HTTPError(f"fake Hyperliquid: unknown info type {t}")

    def exchange(self, n: Net, body: dict):
        a = body.get("action") or {}
        user = (body.get("vaultAddress") or getattr(self, "signer_" + n.name, "")).lower()
        ac = n.acct(user)
        self.log_actions.append({"net": n.name, "type": a.get("type"), "n": len(a.get("orders") or a.get("cancels") or [])})
        if a.get("type") == "order":
            sts = []
            for o in a["orders"]:
                asset = int(o["a"])
                mk = n.asset_index(asset)
                is_buy, sz, px, r, cl = bool(o["b"]), float(o["s"]), float(o["p"]), bool(o.get("r")), o.get("c")
                t = o.get("t") or {}
                if mk == "SPOT":
                    sts.append(n.spot_trade(ac, is_buy, sz, px, cl))
                    continue
                sts.append(n.execute(ac, mk.name, is_buy, sz, px, r, cl, trigger=t.get("trigger")))
            return {"status": "ok", "response": {"type": "order", "data": {"statuses": sts}}}
        if a.get("type") == "cancelByCloid":
            sts = []
            for c in a["cancels"]:
                before = len(ac.open)
                ac.open = [o for o in ac.open if str(o.get("cloid")).lower() != str(c["cloid"]).lower()]
                sts.append("success" if len(ac.open) < before else {"error": "Order was never placed, already canceled, or filled."})
            return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": sts}}}
        if a.get("type") == "updateLeverage":
            mk = n.asset_index(int(a["asset"]))
            ac.lev[mk.name] = int(a["leverage"])
            return {"status": "ok", "response": {"type": "default"}}
        return {"status": "err", "response": f"fake Hyperliquid: action {a.get('type')} not supported"}


WORLD: Optional[World] = None
_orig_send = HTTPAdapter.send


def _send(self, request, **kw):
    from urllib.parse import urlsplit
    u = urlsplit(request.url)
    if u.hostname not in (MAIN_HOST, TEST_HOST) or WORLD is None:
        raise requests.ConnectionError(f"fake Hyperliquid: no network to {u.hostname}")
    body = request.body
    if isinstance(body, bytes):
        body = body.decode()
    j = json.loads(body) if body else {}
    out = WORLD.handle(u.hostname, u.path, j)
    r = requests.Response()
    r.status_code = 200
    r._content = json.dumps(out).encode()
    r.headers["Content-Type"] = "application/json"
    r.url = request.url
    r.request = request
    r.encoding = "utf-8"
    return r


def install(world: World, monkeypatch=None):
    """Every request through requests (ccxt's included) goes to world; any other host fails as a ConnectionError, without a socket.
    With monkeypatch the hook is undone at the end of the test."""
    global WORLD
    WORLD = world
    if monkeypatch is not None:
        monkeypatch.setattr(HTTPAdapter, "send", _send)
    else:
        HTTPAdapter.send = _send


def standard_world(seed=7, testnet_addr="0x" + "1" * 40, main_addr="0x" + "a" * 40, agent="0x" + "b" * 40,
                   testnet_usdc=1000.0, main_usdc=5000.0, xyz_on_testnet=False) -> World:
    w = World(seed)
    spec = [("BTC", 100000.0, 5, 40), ("ETH", 3500.0, 4, 25), ("SOL", 180.0, 2, 20), ("HYPE", 40.0, 2, 10), ("DOGE", 0.2, 0, 10),
            ("AVAX", 30.0, 2, 10), ("LINK", 20.0, 1, 10), ("ARB", 0.8, 1, 10), ("OP", 1.8, 1, 10), ("SUI", 3.5, 1, 10),
            ("AAVE", 300.0, 2, 10), ("WIF", 2.0, 0, 10), ("PEPE", 0.00001, 0, 10), ("ZRO", 4.0, 1, 5), ("TIA", 5.0, 1, 10)]
    xyz = [("xyz:XYZ100", 20000.0, 4, 20), ("xyz:CL", 70.0, 2, 10), ("xyz:SILVER", 30.0, 2, 10), ("xyz:SP500", 6000.0, 3, 20)]
    for name, depth in (("main", 200_000.0), ("test", 3_000.0)):
        mk = {s: Mkt(s, px, d, lv, iso=(s == "ZRO"), funding=0.00001, depth_usd=depth) for s, px, d, lv in spec}
        if name == "main" or xyz_on_testnet:
            xm = {s: Mkt(s, px, d, lv, funding=0.00001, depth_usd=depth) for s, px, d, lv in xyz}
        else:
            xm = {}
        w.nets[name] = Net(name, mk, xm, hype_spot=True)
    t = w.nets["test"].acct(testnet_addr)
    t.usdc = testnet_usdc
    m = w.nets["main"].acct(main_addr)
    m.usdc = main_usdc
    m.agents = [agent.lower()]
    w.signer_main = main_addr.lower()
    w.signer_test = testnet_addr.lower()
    return w

"""One signed Hyperliquid TESTNET order, to prove the signing and order path end to end. Dry run unless --send.

What --send does, and nothing else:
  1. Points ccxt at the testnet and refuses to go on if any API URL is not the testnet's.
  2. Refuses if the account already holds a position or open orders in the coin, or is not a plain (non-unified) account.
  3. Builds ONE post-only (ALO) buy of about $12, priced 5 % under the mid, so it can only rest and never take.
  4. Checks the exact signed payload before sending it: one order, ALO, not more than MAX_NOTIONAL_USD, priced below the mid,
     and the signature recovers to the key's own address only under the TESTNET phantom-agent source ("b").
  5. Sends that payload, waits a moment, cancels it by its client id (always, in a finally block), and confirms no open order is left.
  6. If anything filled despite ALO, closes exactly that with one reduce-only order. Writes a record without keys to state/testnet_check.

The dry run does steps 1, 3 and 4 with a throwaway key made in memory and thrown away, reading only public testnet market data.
Keys come only from HL_TESTNET_ADDRESS (the main testnet account) and HL_TESTNET_KEY (a testnet API wallet), set for one command.
There is no mainnet option. ccxt's create_order is not used, its own setReferrer and builder-fee actions are switched off, and a
guard on the exchange object refuses to send any action but an order or a cancel by client id, and of trigger orders any but the
testnet copy's own reduce-only protective stop (trigger_refusal).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Callable, Mapping, Optional

from ..desk.execution import CCXT_QUIET, HL_TESTNET_API, MAX_SLIPPAGE, is_testnet_url
from . import exch_stops as xs

COIN = "BTC"
NOTIONAL_USD = 12.0          # Hyperliquid's minimum order is $10
MAX_NOTIONAL_USD = 25.0      # hard cap on the signed payload
OFFSET = 0.05                # 5 % below the mid: rests, never takes
REST_S = 3.0
STATE = Path("state/testnet_check")
ALLOWED_ACTIONS = ("order", "cancelByCloid")
# One more action, and only while the owner's switch file exists (the Control Center's "Lower leverage at a size limit"): a cut in one
# market's cross leverage on the testnet account. Hyperliquid refuses to grow a position past the size its leverage tier allows
# (about $10,000 at 10x on the testnet, 2026-11-17), and a lower leverage is the exchange's own remedy. Never on mainnet: mainnet.py has its own signer.
LEVERAGE_SWITCH = Path("state/testnet/LEVERAGE_AUTO")


def leverage_cut_allowed(action) -> bool:
    try:
        return (LEVERAGE_SWITCH.exists() and action.get("type") == "updateLeverage" and action.get("isCross") is True
                and isinstance(action.get("leverage"), int) and 1 <= action["leverage"] <= 20)
    except AttributeError:
        return False
# The owner's switch for the testnet rehearsal of the protective stops that rest on the exchange (exch_stops.py). The file is made
# by hand: the Control Center has no control for it yet. stack_testnet reads the same file, so the copy and its signer cannot disagree.
STOPS_SWITCH = Path("state/testnet/EXCH_STOPS")


def trigger_refusal(action) -> Optional[str]:
    """Why an order action must not be signed for what it carries besides plain orders, or None: the mainnet signer's rule
    (mainnet.trigger_refusal), with the testnet's switch file in place of the mainnet config key. Until 2026-11-17 this signer passed
    any "order" action, a trigger order of any kind included, though nothing here ever built one. Now an entry that is not a plain limit
    or market order passes only as the protective stop exch_stops places (reduce-only, a stop loss, a market trigger, under a stop id,
    ungrouped) and only while the switch file exists. Its cancel is a cancelByCloid, which always passed."""
    orders = action.get("orders") if isinstance(action, dict) else None
    if isinstance(action, dict) and "orders" in action and not isinstance(orders, list):      # as mainnet.trigger_refusal: a tuple goes out as a list does
        return "an order action whose orders are not a list"
    odd = [o for o in (orders or []) if not xs.plain_order(o)]
    if not odd:
        return None
    if not STOPS_SWITCH.exists():
        return f"a trigger order while {STOPS_SWITCH.as_posix()} is absent"
    if action.get("grouping", "na") != "na":
        return "a grouped trigger order"
    if not all(xs.is_stop_order(o) for o in odd):
        return "a trigger order that is not this copy's reduce-only stop"
    return None
TESTNET_SOURCE = "b"         # phantom-agent source: "a" is mainnet, "b" testnet


def symbol(coin: str) -> str:
    return f"{coin}/USDC:USDC"


def make_exchange(address: str, key: str, factory: Optional[Callable] = None):
    if factory is None:
        import ccxt
        factory = ccxt.hyperliquid
    ex = factory({"walletAddress": address, "privateKey": key, "options": dict(CCXT_QUIET)})
    ex.set_sandbox_mode(True)
    require_testnet(ex)
    raw = ex.privatePostExchange

    def check(request) -> None:
        action = (request.get("action") or {}) if isinstance(request, dict) else {}
        kind = action.get("type") if isinstance(action, dict) else None
        if kind not in ALLOWED_ACTIONS and not leverage_cut_allowed(action):
            raise RuntimeError(f"refusing to send a {kind!r} action")
        why = trigger_refusal(action) if kind == "order" else None
        if why:
            raise RuntimeError(f"refusing to send {why}")
        require_testnet(ex)

    def only_orders(request, *a, **k):                                # nothing but an order, cancel by client id, or owner-switched leverage cut leaves this script
        check(request)
        return raw(request, *a, **k)
    ex.privatePostExchange = only_orders
    if callable(getattr(ex, "private_post_exchange", None)):
        ex.private_post_exchange = only_orders                        # Audit M-04: parity with mainnet.py (snake-case alias guarded too)
    _guard_exchange_path(ex, check)
    return ex


def _guard_exchange_path(ex, check: Callable[[dict], None]) -> None:
    """ccxt's request() and fetch2() reach the exchange endpoint too (Audit M-04): a call for path 'exchange' is checked as privatePostExchange is."""
    for name in ("request", "fetch2"):
        raw = getattr(ex, name, None)
        if not callable(raw):
            continue

        def guarded(path, api="public", method="GET", params=None, *a, _raw=raw, **k):
            if str(path).split("?", 1)[0].strip("/").lower().endswith("exchange"):
                check(params if isinstance(params, dict) else {})
            return _raw(path, api, method, params if params is not None else {}, *a, **k)
        setattr(ex, name, guarded)


def require_testnet(ex) -> None:
    urls = ex.urls.get("api", {})
    vals = list(urls.values()) if isinstance(urls, dict) else [urls]
    if not vals or not all(is_testnet_url(u) for u in vals):
        raise RuntimeError("refusing: exchange is not pointed at the Hyperliquid testnet")
    if not ex.options.get("sandboxMode"):
        raise RuntimeError("refusing: ccxt sandbox mode is off, so the signature would be for mainnet")


def throwaway_key() -> tuple:
    from eth_account import Account
    acct = Account.create()
    return acct.address, "0x" + bytes(acct.key).hex()


def key_address(key: str) -> str:
    from eth_account import Account
    return Account.from_key(key).address


def recover_signer(ex, request: dict, source: str = TESTNET_SOURCE) -> str:
    """The address that signed this L1 action, assuming the given phantom-agent source. Only the testnet source gives back the key's address."""
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    h = ex.action_hash(request["action"], request.get("vaultAddress"), request["nonce"])
    msg = encode_typed_data(full_message={
        "types": {"EIP712Domain": [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                                   {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"}],
                  "Agent": [{"name": "source", "type": "string"}, {"name": "connectionId", "type": "bytes32"}]},
        "primaryType": "Agent",
        "domain": {"name": "Exchange", "version": "1", "chainId": 1337, "verifyingContract": "0x0000000000000000000000000000000000000000"},
        "message": {"source": source, "connectionId": h}})
    s = request["signature"]
    return Account.recover_message(msg, vrs=(int(s["v"]), int(s["r"], 16), int(s["s"], 16)))


def cloid(stamp: str) -> str:
    return "0x" + hashlib.sha256(f"apex-testnet-check|{stamp}".encode()).hexdigest()[:32]


def build_order(ex, coin: str, mid: float, cid: str, notional: float = NOTIONAL_USD) -> dict:
    sym = symbol(coin)
    px = float(ex.price_to_precision(sym, mid * (1 - OFFSET)))
    step = float(ex.markets[sym]["precision"]["amount"])
    qty = math.ceil(notional / px / step) * step                     # round up so it clears the $10 minimum
    amount = float(ex.amount_to_precision(sym, qty))
    return ex.create_orders_request([{"symbol": sym, "type": "limit", "side": "buy", "amount": amount, "price": px,
                                      "params": {"postOnly": True, "clientOrderId": cid}}])


def check_order(ex, request: dict, coin: str, mid: float, signer: str) -> dict:
    """Refuses anything but one small post-only buy below the mid, signed for the testnet by the expected key."""
    a = request["action"]
    if a.get("type") != "order" or len(a.get("orders", [])) != 1 or "builder" in a or request.get("vaultAddress"):
        raise RuntimeError(f"refusing: unexpected action {a}")
    o = a["orders"][0]
    px, sz = float(o["p"]), float(o["s"])
    want_asset = int(ex.markets[symbol(coin)]["baseId"])
    problems = []
    if o["a"] != want_asset:
        problems.append(f"asset {o['a']} is not {coin} ({want_asset})")
    if o["b"] is not True:
        problems.append("not a buy")
    if o["t"] != {"limit": {"tif": "Alo"}}:
        problems.append(f"not post-only: {o['t']}")
    if not px < mid:
        problems.append(f"price {px} is not below the mid {mid}")
    if px * sz > MAX_NOTIONAL_USD:
        problems.append(f"notional {px * sz:.2f} above {MAX_NOTIONAL_USD}")
    if px * sz < 10.0:
        problems.append(f"notional {px * sz:.2f} below Hyperliquid's $10 minimum")
    got = recover_signer(ex, request)
    if got.lower() != signer.lower():
        problems.append(f"signature recovers to {got}, not {signer}, under the testnet source")
    if recover_signer(ex, request, source="a").lower() == signer.lower():
        problems.append("signature is valid for MAINNET")
    if problems:
        raise RuntimeError("refusing: " + "; ".join(problems))
    return {"asset": o["a"], "px": px, "sz": sz, "notional": round(px * sz, 2), "tif": "Alo", "cloid": o.get("c"), "signer": got}


def public_mid(coin: str, post: Callable) -> float:
    r = post(HL_TESTNET_API + "/info", json={"type": "allMids"}, timeout=15)
    r.raise_for_status()
    return float(r.json()[coin])


def dry_run(coin: str = COIN, factory: Optional[Callable] = None, post: Optional[Callable] = None, out=print) -> dict:
    if post is None:
        import requests
        post = requests.post
    addr, key = throwaway_key()
    ex = make_exchange(addr, key, factory)
    sent = []
    ex.privatePostExchange = lambda *a, **k: sent.append(a) or (_ for _ in ()).throw(RuntimeError("dry run must not send"))
    ex.load_markets()                                                # public testnet market data only
    mid = public_mid(coin, post)
    req = build_order(ex, coin, mid, cloid(str(time.time())))
    info = check_order(ex, req, coin, mid, addr)
    cancel = ex.cancel_orders_request([], symbol(coin), {"clientOrderId": info["cloid"]})
    if recover_signer(ex, cancel).lower() != addr.lower() or cancel["action"]["type"] != "cancelByCloid":
        raise RuntimeError("refusing: cancel payload is not a testnet-signed cancel by client id")
    del key, ex                                                      # the throwaway key is never written anywhere
    assert not sent
    out(f"DRY RUN OK  {coin} mid {mid:g}: would rest a post-only buy {info['sz']:g} @ {info['px']:g} (${info['notional']:.2f}), "
        f"then cancel by {info['cloid']}. Signed with a throwaway key for the testnet only. Nothing sent.")
    return info


def _statuses(resp: dict) -> list:
    if not isinstance(resp, dict) or resp.get("status") != "ok":
        raise RuntimeError(f"exchange refused: {resp}")
    return resp.get("response", {}).get("data", {}).get("statuses", [])


def send(coin: str = COIN, env: Mapping[str, str] = os.environ, venue_factory: Optional[Callable] = None,
         pause: Callable = time.sleep, out=print, state: Path = STATE) -> dict:
    addr, key = env.get("HL_TESTNET_ADDRESS", "").strip(), env.get("HL_TESTNET_KEY", "").strip()
    if not addr or not key:
        raise RuntimeError("set HL_TESTNET_ADDRESS (testnet account) and HL_TESTNET_KEY (testnet API wallet key) for this command")
    signer = key_address(key)
    if venue_factory is None:
        from ..desk.execution import HyperliquidTestnetVenue
        venue_factory = lambda: HyperliquidTestnetVenue(exchange=make_exchange(addr, key))
    venue = venue_factory()                                          # re-checks testnet URL, refuses unified/portfolio accounts, loads markets
    ex, sym = venue.ex, symbol(coin)
    require_testnet(ex)
    _, pos = venue.account()
    if pos.get(coin):
        raise RuntimeError(f"refusing: the account already holds {pos[coin]:g} {coin}; run this on a flat account")
    if ex.fetch_open_orders(sym):
        raise RuntimeError(f"refusing: the account has open {coin} orders")
    mid = venue.mids()[coin]
    cid = cloid(f"{addr}|{time.time()}")
    req = build_order(ex, coin, mid, cid)
    info = check_order(ex, req, coin, mid, signer)
    out(f"account {addr}  api wallet {signer}  {coin} mid {mid:g}")
    out(f"placing post-only buy {info['sz']:g} @ {info['px']:g} (${info['notional']:.2f}) cloid {cid}")
    rec = {"t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "account": addr, "api_wallet": signer, "coin": coin, "mid": mid, **info}
    try:
        require_testnet(ex)
        st = _statuses(ex.privatePostExchange(req))
        rec["placed"] = st
        if not st or "error" in st[0]:
            raise RuntimeError(f"order rejected: {st}")
        out(f"placed: {st[0]}")
        pause(REST_S)
    finally:
        try:
            require_testnet(ex)
            creq = ex.cancel_orders_request([], sym, {"clientOrderId": cid})
            if recover_signer(ex, creq).lower() != signer.lower():
                raise RuntimeError("cancel is not signed for the testnet")
            rec["cancel"] = _statuses(ex.privatePostExchange(creq))
            out(f"cancel: {rec['cancel']}")
        except Exception as e:                                       # an order that never rested has nothing to cancel
            rec["cancel_error"] = f"{type(e).__name__}: {str(e)[:200]}"
            out(f"cancel: {rec['cancel_error']}")
        left = [o for o in ex.fetch_open_orders(sym) if str(o.get("clientOrderId") or "").lower() == cid.lower()]
        _, pos = venue.account()
        filled = pos.get(coin, 0.0)
        if filled:                                                   # ALO should make this impossible; undo exactly what filled
            r = ex.create_orders_request([{"symbol": sym, "type": "market", "side": "sell" if filled > 0 else "buy", "amount": abs(filled),
                                           "price": venue.mids()[coin], "params": {"reduceOnly": True, "slippage": MAX_SLIPPAGE}}])
            require_testnet(ex)
            rec["unwind"] = _statuses(ex.privatePostExchange(r))
            _, pos = venue.account()
        rec.update(open_left=len(left), position_after=pos.get(coin, 0.0), filled=filled)
        state.mkdir(parents=True, exist_ok=True)
        with open(state / "log.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, default=str) + "\n")
    ok = (rec.get("cancel") == ["success"] and not rec["open_left"] and not rec["position_after"] and not filled)
    out(("PASS  signed testnet order rested and was cancelled; no order or position left." if ok else
         f"FAIL  see {state / 'log.jsonl'}: cancel={rec.get('cancel') or rec.get('cancel_error')} open_left={rec['open_left']} "
         f"filled={filled} position_after={rec['position_after']}"))
    rec["ok"] = ok
    return rec


def main(argv=None) -> int:
    a = argparse.ArgumentParser(description="One signed Hyperliquid TESTNET order that rests and cancels itself. Dry run unless --send. No mainnet option.")
    a.add_argument("--send", action="store_true", help="really send to the testnet (needs HL_TESTNET_ADDRESS and HL_TESTNET_KEY)")
    a.add_argument("--coin", default=COIN)
    x = a.parse_args(argv)
    try:
        if not x.send:
            dry_run(x.coin)
            return 0
        return 0 if send(x.coin)["ok"] else 1
    except Exception as e:
        print(f"FAIL  {type(e).__name__}: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())

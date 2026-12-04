"""W62 G-1 (Lane B): apex/desk/execution.batch_request signs a Hyperliquid MAINNET batch once, with apex.live.live_signers'
HyperliquidL1Signer, instead of twice with ccxt (create_orders_request's throwaway signature, then again with expiresAfter).

Proved here, offline, on real ccxt objects with stub markets and throwaway keys (nothing reaches a network):
  - equivalence: for 2,000 random batches (fixed seed, 16 throwaway keys) the fast request is byte-for-byte the request ccxt's path
    builds (action, nonce, expiresAfter and signature; ccxt 4.5.x signs deterministically here), the action hash is the same under both
    encoders, and the signature recovers to the key's own address;
  - one signature per batch on the fast path (ccxt's signer is not called), two on the fallback path, as before;
  - fallbacks (testnet sandbox, a replaced sign_l1_action, no key, a bad key, a failed self-check) keep ccxt, say so once on stderr
    and never echo the key; the exchange object is never modified apart from the cached signer;
  - a fast-signer error is raised before anything is sent (send_batch: every leg LEG_UNSENT, via "unbuilt", nothing posted).
"""
import json
import random

import ccxt
import pytest
import requests
from eth_account import Account

from apex.desk import execution as E
from apex.desk.execution import LEG_UNSENT, BatchLeg, Order
from apex.live import live_signers as L

STEPS = {"BTC": (0, 5), "ETH": (1, 4), "SOL": (5, 2), "HYPE": (159, 2), "DOGE": (12, 0), "PUMP": (205, 0), "XRP": (25, 0), "AAVE": (28, 2)}
MIDS = {"BTC": 97_000.0, "ETH": 3_100.0, "SOL": 150.0, "HYPE": 31.5, "DOGE": 0.31, "PUMP": 0.0035, "XRP": 2.2, "AAVE": 280.0}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("a test tried to use the network")
    monkeypatch.setattr(ccxt.hyperliquid, "fetch", boom)
    monkeypatch.setattr(requests.Session, "request", boom)
    E.FAST_SIGNER_FALLBACKS.clear()


def market(name: str) -> dict:
    aid, sz = STEPS[name]
    return {"id": str(aid), "baseId": aid, "symbol": f"{name}/USDC:USDC", "base": name, "quote": "USDC", "settle": "USDC",
            "baseName": name, "type": "swap", "spot": False, "swap": True, "future": False, "option": False, "linear": True,
            "inverse": False, "contract": True, "contractSize": 1.0, "active": True,
            "precision": {"amount": 10.0 ** -sz, "price": 10.0 ** -(6 - sz)},
            "limits": {"cost": {"min": 10.0}, "amount": {}, "price": {}, "leverage": {"max": 20}},
            "info": {"szDecimals": sz, "name": name, "baseId": aid}}


def exchange(key: str, address: str, sandbox: bool = False, sent=None):
    ex = ccxt.hyperliquid({"walletAddress": address, "privateKey": key, "options": dict(E.CCXT_QUIET)})
    if sandbox:
        ex.set_sandbox_mode(True)
    ex.fetch_markets = lambda params={}: [market(n) for n in STEPS]
    ex.fetch_currencies = lambda params={}: {}
    ex.load_markets()
    if sent is not None:
        def post(request, *a, **k):
            sent.append(json.loads(json.dumps(request)))
            return {"status": "ok", "response": {"type": "order", "data": {"statuses": [{"filled": {"totalSz": "1", "avgPx": "1", "oid": 1}}]
                                                                                          * len(request["action"]["orders"])}}}
        ex.privatePostExchange = post
    return ex


def throwaway(rng: random.Random):
    acct = Account.from_key(bytes(rng.getrandbits(8) for _ in range(32)))
    return acct.key.hex(), acct.address


def random_legs(rng: random.Random, n: int):
    legs = []
    for i in range(n):
        coin = rng.choice(list(STEPS))
        sz = STEPS[coin][1]
        amount = round(rng.randint(1, 50_000) * 10.0 ** -sz, sz)
        mid = float(f"{MIDS[coin] * rng.uniform(0.8, 1.25):.5g}")
        side = rng.choice((1, -1))
        cloid = "0x" + f"{rng.getrandbits(128):032x}"
        legs.append(BatchLeg(Order(coin, side, amount, rng.random() < 0.3, mid, cloid), f"{coin}/USDC:USDC", amount, mid,
                             rng.choice(("0.005", "0.0070", "0.001", "0.003"))))
    if len({l.order.cloid for l in legs}) != len(legs):
        return random_legs(rng, n)
    return legs


def frozen(ex, nonce: int):
    ex.milliseconds = lambda: nonce
    return ex


def test_fast_request_is_byte_identical_to_ccxt_for_2000_random_batches():
    rng = random.Random(62_001)
    keys = [throwaway(rng) for _ in range(16)]
    pairs = []
    for key, addr in keys:
        fast_ex, slow_ex = exchange(key, addr), exchange(key, addr)
        slow_ex.__dict__[E._FAST_SIGNER_ATTR] = False                    # ccxt's path, exactly as before W62
        assert E._fast_hl_signer(fast_ex) is not None and E._fast_hl_signer(slow_ex) is None
        pairs.append((fast_ex, slow_ex, addr))
    checked = 0
    for i in range(2000):
        fast_ex, slow_ex, addr = pairs[i % len(pairs)]
        legs = random_legs(rng, rng.choice((1, 2, 3, 5, 8, 13, 21, 40)))
        nonce = 1_790_000_000_000 + rng.randint(0, 10 ** 10)
        offset = rng.choice((0, 0, 250, 60_000, 90_000))
        try:
            slow = E.batch_request(frozen(slow_ex, nonce), legs, clock_offset_ms=offset)
        except RuntimeError as e:                                          # the band refused this random draw; the fast path must too
            with pytest.raises(RuntimeError) as ei:
                E.batch_request(frozen(fast_ex, nonce), legs, clock_offset_ms=offset)
            assert str(ei.value) == str(e)
            continue
        fast = E.batch_request(frozen(fast_ex, nonce), legs, clock_offset_ms=offset)
        assert json.dumps(fast, sort_keys=True) == json.dumps(slow, sort_keys=True)
        a, n, x = fast["action"], fast["nonce"], fast["expiresAfter"]
        assert slow_ex.action_hash(a, None, n, x) == L.hl_action_hash(a, n, None, x)
        assert L.recover_hl_l1_signer(a, n, fast["signature"], None, x) == addr
        checked += 1
    assert checked >= 1900


def test_fast_path_signs_once_and_ccxt_path_twice(monkeypatch):
    key, addr = throwaway(random.Random(7))
    calls = []
    real = ccxt.hyperliquid.sign_l1_action

    def spy(self, *a, **k):
        calls.append(a)
        return real(self, *a, **k)
    fast_ex = exchange(key, addr)
    assert E._fast_hl_signer(fast_ex) is not None                          # built (and self-checked) before the spy
    monkeypatch.setattr(ccxt.hyperliquid, "sign_l1_action", spy)
    legs = random_legs(random.Random(8), 3)
    req = E.batch_request(fast_ex, legs)
    assert calls == [] and L.recover_hl_l1_signer(req["action"], req["nonce"], req["signature"], None, req["expiresAfter"]) == addr
    assert "sign_l1_action" not in fast_ex.__dict__ and "milliseconds" not in fast_ex.__dict__    # ex itself is never modified
    slow_ex = exchange(key, addr)
    slow_ex.__dict__[E._FAST_SIGNER_ATTR] = False
    E.batch_request(slow_ex, legs)
    assert len(calls) == 2 and calls[0][2] is None and calls[1][3] is not None   # create_orders_request's, then the one with expiry


def test_testnet_keeps_ccxt_and_its_source_b(capsys):
    key, addr = throwaway(random.Random(9))
    ex = exchange(key, addr, sandbox=True)
    req = E.batch_request(ex, random_legs(random.Random(10), 2))
    assert ex.__dict__[E._FAST_SIGNER_ATTR] is False and "sandbox" in E.FAST_SIGNER_FALLBACKS[0]
    with pytest.raises(L.SignerRefusal):                                   # the fast signer would never sign testnet
        L.hl_phantom_agent(b"\0" * 32, L.HL_SOURCE_TESTNET)
    # ccxt's testnet signature does NOT recover under the mainnet source: proof the fast (mainnet-only) signer was not used
    assert L.recover_hl_l1_signer(req["action"], req["nonce"], req["signature"], None, req["expiresAfter"]) != addr
    err = capsys.readouterr().err
    assert "APEX WARNING" in err and key[-64:] not in err


def test_replaced_signer_no_key_and_bad_key_fall_back_without_echoing_the_key(capsys):
    key, addr = throwaway(random.Random(11))
    sim = exchange(key, addr)
    sim.sign_l1_action = lambda action, nonce, vault=None, expires=None: {"r": "0x" + "1" * 64, "s": "0x" + "1" * 64, "v": 27}
    assert E.batch_request(sim, random_legs(random.Random(12), 2))["signature"]["r"] == "0x" + "1" * 64
    nokey = exchange(key, addr)
    nokey.privateKey = ""
    assert E._fast_hl_signer(nokey) is None
    bad = exchange(key, addr)
    bad.privateKey = "0x" + "zz" * 32
    assert E._fast_hl_signer(bad) is None
    assert E._fast_hl_signer(bad) is None                                  # cached: said once
    assert len(E.FAST_SIGNER_FALLBACKS) == 3
    assert "replaced" in E.FAST_SIGNER_FALLBACKS[0] and "no private key" in E.FAST_SIGNER_FALLBACKS[1]
    assert E.FAST_SIGNER_FALLBACKS[2].startswith("could not build the fast signer (")
    err = capsys.readouterr().err
    assert err.count("APEX WARNING") == 3 and key[-64:] not in err and "zz" * 32 not in err
    assert E._fast_hl_signer(object()) is None                             # not a ccxt exchange


def test_failed_self_check_falls_back(monkeypatch):
    key, addr = throwaway(random.Random(13))
    other, _ = throwaway(random.Random(14))
    real = ccxt.hyperliquid.sign_l1_action
    wrong = exchange(other, addr)
    monkeypatch.setattr(ccxt.hyperliquid, "sign_l1_action", lambda self, *a, **k: real(wrong, *a, **k))   # ccxt signs with another key
    ex = exchange(key, addr)
    assert E._fast_hl_signer(ex) is None and "self-check" in E.FAST_SIGNER_FALLBACKS[0]


def test_fast_signer_error_is_unbuilt_and_nothing_is_sent(monkeypatch):
    key, addr = throwaway(random.Random(15))
    sent = []
    ex = exchange(key, addr, sent=sent)
    assert E._fast_hl_signer(ex) is not None

    def broken(self, *a, **k):
        raise L.SignerError("HL_SIGN_FAILED", "x")
    monkeypatch.setattr(L.HyperliquidL1Signer, "sign_l1_action", broken)
    res = E.send_batch(ex, random_legs(random.Random(16), 3), lambda: None)
    assert sent == [] and all(r.state == LEG_UNSENT and r.via == "unbuilt" for r in res)


def test_fast_batch_goes_out_with_one_expiring_signature():
    key, addr = throwaway(random.Random(17))
    sent = []
    ex = exchange(key, addr, sent=sent)
    legs = random_legs(random.Random(18), 4)
    res = E.send_batch(ex, legs, lambda: None)
    assert len(sent) == 1 and len(res) == 4
    req = sent[0]
    assert req["expiresAfter"] == req["nonce"] + int(E.BATCH_EXPIRES_S * 1000) and "vaultAddress" not in req
    assert len(req["signature"]["r"]) == len(req["signature"]["s"]) == 66
    assert L.recover_hl_l1_signer(req["action"], req["nonce"], req["signature"], None, req["expiresAfter"]) == addr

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

# Asset ids on every msgpack width the action encodes: perps below 256 (uint8), spot at 10000 + index (uint16) and HIP-3 builder-dex
# perps at 100000 + 10000 * dex + index (uint32: 110000+ the first builder dex, 120000+ the second).
STEPS = {"BTC": (0, 5), "ETH": (1, 4), "SOL": (5, 2), "HYPE": (159, 2), "DOGE": (12, 0), "PUMP": (205, 0), "XRP": (25, 0), "AAVE": (28, 2),
         "PURR": (10000, 0), "UBTC": (10142, 5), "HFUN": (10001, 2), "USOL": (10254, 3),
         "XYZ-NVDA": (110000, 3), "XYZ-TSLA": (110007, 3), "XYZ-GOLD": (110031, 4), "FLX-SPX": (120000, 2), "FLX-OIL": (120013, 1)}
MIDS = {"BTC": 97_000.0, "ETH": 3_100.0, "SOL": 150.0, "HYPE": 31.5, "DOGE": 0.31, "PUMP": 0.0035, "XRP": 2.2, "AAVE": 280.0,
        "PURR": 0.21, "UBTC": 97_000.0, "HFUN": 18.4, "USOL": 150.0,
        "XYZ-NVDA": 182.5, "XYZ-TSLA": 341.0, "XYZ-GOLD": 2_650.0, "FLX-SPX": 6_050.0, "FLX-OIL": 71.3}


def is_spot(name: str) -> bool:
    return 10000 <= STEPS[name][0] < 100000


def symbol(name: str) -> str:
    return f"{name}/USDC" if is_spot(name) else f"{name}/USDC:USDC"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("a test tried to use the network")
    monkeypatch.setattr(ccxt.hyperliquid, "fetch", boom)
    monkeypatch.setattr(requests.Session, "request", boom)
    E.FAST_SIGNER_FALLBACKS.clear()


def market(name: str) -> dict:
    aid, sz = STEPS[name]
    spot = is_spot(name)
    return {"id": str(aid), "baseId": aid, "symbol": symbol(name), "base": name, "quote": "USDC", "settle": None if spot else "USDC",
            "baseName": name, "type": "spot" if spot else "swap", "spot": spot, "swap": not spot, "future": False, "option": False,
            "linear": None if spot else True, "inverse": None if spot else False, "contract": not spot,
            "contractSize": None if spot else 1.0, "active": True,
            "precision": {"amount": 10.0 ** -sz, "price": 10.0 ** -((8 if spot else 6) - sz)},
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
        legs.append(BatchLeg(Order(coin, side, amount, rng.random() < 0.3, mid, cloid), symbol(coin), amount, mid,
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
    checked, seen = 0, set()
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
        seen |= {o["a"] for o in a["orders"]}
        checked += 1
    assert checked >= 1900
    assert {x for x in seen if x < 256} and {x for x in seen if 10000 <= x < 100000}                 # perps and spot
    assert {x for x in seen if 110000 <= x < 120000} and {x for x in seen if x >= 120000}            # two HIP-3 builder dexes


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
    assert ex.__dict__[E._FAST_SIGNER_ATTR][0] is False and "sandbox" in E.FAST_SIGNER_FALLBACKS[0]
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


# ----------------------------------------------------------------------------------- F6: the cached signer follows the exchange's identity
def test_sandbox_switched_on_after_ready_falls_back_and_back_off_rebuilds():
    key, addr = throwaway(random.Random(21))
    ex = exchange(key, addr)
    assert E._fast_hl_signer(ex) is not None
    ex.set_sandbox_mode(True)                                               # the same object now points at testnet
    legs = random_legs(random.Random(22), 2)
    req = E.batch_request(ex, legs)
    assert ex.__dict__[E._FAST_SIGNER_ATTR][0] is False and "sandbox" in E.FAST_SIGNER_FALLBACKS[-1]
    # signed by ccxt under the testnet source: it does not recover under mainnet, so the mainnet fast signer was not used
    assert L.recover_hl_l1_signer(req["action"], req["nonce"], req["signature"], None, req["expiresAfter"]) != addr
    ex.set_sandbox_mode(False)
    assert E._fast_hl_signer(ex) is not None
    req = E.batch_request(ex, legs)
    assert L.recover_hl_l1_signer(req["action"], req["nonce"], req["signature"], None, req["expiresAfter"]) == addr


def test_changed_private_key_rebuilds_and_signs_with_the_new_key():
    key, addr = throwaway(random.Random(23))
    key2, addr2 = throwaway(random.Random(24))
    ex = exchange(key, addr)
    first = E._fast_hl_signer(ex)
    assert first is not None and first.address == addr
    ex.privateKey, ex.walletAddress = key2, addr2
    req = E.batch_request(ex, random_legs(random.Random(25), 3))
    assert E._fast_hl_signer(ex).address == addr2
    assert L.recover_hl_l1_signer(req["action"], req["nonce"], req["signature"], None, req["expiresAfter"]) == addr2


def test_key_set_after_a_fallback_rebuilds_and_wallet_change_is_seen():
    key, addr = throwaway(random.Random(26))
    ex = exchange(key, addr)
    ex.privateKey = ""
    assert E._fast_hl_signer(ex) is None and "no private key" in E.FAST_SIGNER_FALLBACKS[-1]
    ex.privateKey = key
    s1 = E._fast_hl_signer(ex)
    assert s1 is not None and s1.address == addr
    assert E._fast_hl_signer(ex) is s1                                      # unchanged identity: the cached signer, not a rebuild
    ex.walletAddress = "0x" + "12" * 20
    s2 = E._fast_hl_signer(ex)
    assert s2 is not None and s2 is not s1


def test_signer_replaced_after_ready_is_honoured():
    key, addr = throwaway(random.Random(27))
    ex = exchange(key, addr)
    assert E._fast_hl_signer(ex) is not None
    ex.sign_l1_action = lambda action, nonce, vault=None, expires=None: {"r": "0x" + "2" * 64, "s": "0x" + "2" * 64, "v": 28}
    assert E.batch_request(ex, random_legs(random.Random(28), 2))["signature"]["r"] == "0x" + "2" * 64
    assert "replaced" in E.FAST_SIGNER_FALLBACKS[-1]


def test_cached_identity_never_holds_the_key_and_a_hand_pinned_fallback_stays():
    key, addr = throwaway(random.Random(29))
    ex = exchange(key, addr)
    assert E._fast_hl_signer(ex) is not None
    ident = repr(ex.__dict__[E._FAST_SIGNER_ATTR][1])
    raw = key[2:] if key.startswith("0x") else key
    assert raw.lower() not in ident.lower() and raw[:16].lower() not in ident.lower()
    pinned = exchange(key, addr)
    pinned.__dict__[E._FAST_SIGNER_ATTR] = False                            # pinned to ccxt by hand (no identity): never rebuilt
    pinned.privateKey = throwaway(random.Random(30))[0]
    assert E._fast_hl_signer(pinned) is None and E.FAST_SIGNER_FALLBACKS == []


# ------------------------------------------------------------- #612 review: one atomic (signer, identity) cache entry; unreadable retries
def test_cache_is_one_tuple_in_one_attribute():
    key, addr = throwaway(random.Random(31))
    ex = exchange(key, addr)
    s = E._fast_hl_signer(ex)
    state = ex.__dict__[E._FAST_SIGNER_ATTR]
    assert isinstance(state, tuple) and len(state) == 2 and state[0] is s and state[1] == E._signer_identity(ex)
    assert not [k for k in ex.__dict__ if k.startswith("_apex_hl_fast_signer") and k != E._FAST_SIGNER_ATTR]


def test_identity_moving_during_the_build_is_neither_used_nor_cached(monkeypatch):
    key, addr = throwaway(random.Random(32))
    key2, addr2 = throwaway(random.Random(33))
    ex = exchange(key, addr)
    real_init = L.HyperliquidL1Signer.__init__
    moved = []

    def init_then_move(self, k, *a, **kw):
        real_init(self, k, *a, **kw)
        if not moved:                                                     # another thread swaps the key mid-build
            moved.append(1)
            ex.privateKey, ex.walletAddress = key2, addr2

    monkeypatch.setattr(L.HyperliquidL1Signer, "__init__", init_then_move)
    assert E._fast_hl_signer(ex) is None                                  # built for the old key: not used for this batch
    assert E._FAST_SIGNER_ATTR not in ex.__dict__ and E.FAST_SIGNER_FALLBACKS == []   # neither cached nor reported
    s2 = E._fast_hl_signer(ex)
    assert s2 is not None and s2.address == addr2
    assert ex.__dict__[E._FAST_SIGNER_ATTR] == (s2, E._signer_identity(ex))


def test_unreadable_identity_falls_back_for_that_batch_and_retries(monkeypatch, capsys):
    key, addr = throwaway(random.Random(34))
    ex = exchange(key, addr)
    real = E._signer_identity

    def boom(_ex):
        raise RuntimeError("options unreadable")

    monkeypatch.setattr(E, "_signer_identity", boom)
    assert E._fast_hl_signer(ex) is None and E._fast_hl_signer(ex) is None
    assert ex.__dict__[E._FAST_SIGNER_ATTR] == (False, None)              # not a bare False: never looks pinned by hand
    assert len(E.FAST_SIGNER_FALLBACKS) == 1 and "could not be read" in E.FAST_SIGNER_FALLBACKS[0]
    assert capsys.readouterr().err.count("APEX WARNING") == 1             # said once while it stays unreadable
    monkeypatch.setattr(E, "_signer_identity", real)
    s = E._fast_hl_signer(ex)                                             # readable again: the next batch rebuilds
    assert s is not None and s.address == addr
    req = E.batch_request(ex, random_legs(random.Random(35), 2))
    assert L.recover_hl_l1_signer(req["action"], req["nonce"], req["signature"], None, req["expiresAfter"]) == addr


def test_concurrent_key_swaps_never_cache_a_signer_under_another_identity():
    import threading
    keys = [throwaway(random.Random(40 + i)) for i in range(2)]
    ex = exchange(*keys[0])
    stop = threading.Event()
    bad = []

    def swapper():
        i = 0
        while not stop.is_set():
            i += 1
            ex.privateKey, ex.walletAddress = keys[i % 2]

    def caller():
        for _ in range(40):
            E._fast_hl_signer(ex)
            state = ex.__dict__.get(E._FAST_SIGNER_ATTR)
            if isinstance(state, tuple) and state[0]:
                k = next(k for k, a in keys if a == state[0].address)
                fp = E.hashlib.sha256(b"apex.desk.execution.hl_fast_signer.key:" + k.encode("utf-8")).hexdigest()[:32]
                if state[1][1] != fp:
                    bad.append(state[1])
    t = threading.Thread(target=swapper)
    callers = [threading.Thread(target=caller) for _ in range(3)]
    t.start()
    for c in callers:
        c.start()
    for c in callers:
        c.join()
    stop.set()
    t.join()
    assert bad == []

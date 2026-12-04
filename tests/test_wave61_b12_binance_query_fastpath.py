"""Wave 61 B12 / P13: binance_signed_query's no-quoting fast path must give byte-identical query strings and signatures, and the same
refusals, as the pre-B12 urlencode version for every input. The pre-B12 function is frozen below verbatim."""
from __future__ import annotations

import hashlib
import hmac
import random
import urllib.parse
from collections import namedtuple
from decimal import Decimal
from typing import Any, Sequence, Tuple
from urllib.parse import urlencode

from apex.live import cex_signed_transports as C
from apex.live.cex_signed_transports import RECV_WINDOW_MS, binance_sign


# ----------------------------------------------------------------------------------- frozen copy of the pre-B12 function (do not edit)
def _old_binance_signed_query(params: Sequence[Tuple[str, str]], secret: str, timestamp_ms: int,
                              recv_window_ms: int = RECV_WINDOW_MS) -> str:
    """params + recvWindow + timestamp, url-encoded in that order, then &signature= its HMAC."""
    q = urlencode(list(params) + [("recvWindow", str(recv_window_ms)), ("timestamp", str(timestamp_ms))])
    return f"{q}&signature={binance_sign(secret, q)}"


def _old_sign_independent(secret: str, query: str) -> str:
    return hmac.new(secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()


# ------------------------------------------------------------------------------------------------------------- adversarial inputs
class StrSub(str):
    pass


class LyingStr(str):
    def __str__(self) -> str:
        return "lie d=&"


Pair = namedtuple("Pair", "k v")

_SAFE = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-~"
_NASTY = " +=&%/?#:;,@$!*'()[]\"<>\\^`{|}\t\n\x00\x7fé€😀\ud800"


def _rand_text(rng: random.Random) -> str:
    n = rng.choice([0, 1, 3, 8, 20, 36])
    if rng.random() < 0.7:
        return "".join(rng.choice(_SAFE) for _ in range(n))
    return "".join(rng.choice(_SAFE + _NASTY) for _ in range(n))


def _rand_scalar(rng: random.Random) -> Any:
    r = rng.random()
    if r < 0.86:
        return _rand_text(rng)
    return rng.choice([b"raw", b"sp ace", bytearray(b"ba"), 7, -3, True, None, Decimal("0.0010"), 1.5, StrSub("sub"), StrSub("s p"),
                       LyingStr("ok"), ("nested",), object()])


def _rand_pair(rng: random.Random) -> Any:
    r = rng.random()
    if r < 0.9:
        return (_rand_scalar(rng), _rand_scalar(rng))
    return rng.choice([[_rand_text(rng), _rand_text(rng)], Pair(_rand_text(rng), _rand_text(rng)), ("only",), ("a", "b", "c"), "ab",
                       ("k", "v")])


def _outcome(fn: Any, *args: Any) -> tuple:
    try:
        return ("ok", fn(*args))
    except Exception as e:  # noqa: BLE001 - parity of any exception type and text
        return (type(e).__name__, str(e))


def test_fast_path_character_set_is_exactly_urllib_always_safe() -> None:
    assert frozenset(_SAFE.encode()) == urllib.parse._ALWAYS_SAFE


def test_binance_published_doc_vector_and_bench_vector() -> None:
    doc_secret = "NhqPtmdSJYdKjVHjA7PZj4Mge3R5YNiP1e3UZjInClVN65XAbvqqM6A7H5fATj0j"     # Binance API docs' own example, not a credential
    q = "symbol=LTCBTC&side=BUY&type=LIMIT&timeInForce=GTC&quantity=1&price=0.1&recvWindow=5000&timestamp=1499827319559"
    want = "c8db56825ae71d6d79447849e617115f4a920fa2acdcab2b053c4b2838bd6b71"
    params = [("symbol", "LTCBTC"), ("side", "BUY"), ("type", "LIMIT"), ("timeInForce", "GTC"), ("quantity", "1"), ("price", "0.1")]
    assert C.binance_signed_query(params, doc_secret, 1499827319559) == f"{q}&signature={want}"
    assert C._plain_query(params + [("recvWindow", "5000"), ("timestamp", "1499827319559")]) == q    # the fast path served it
    bench = [("symbol", "BTCUSDT"), ("side", "BUY"), ("type", "LIMIT"), ("timeInForce", "IOC"), ("quantity", "0.012"),
             ("price", "97000"), ("newClientOrderId", "ax" + "0" * 30), ("newOrderRespType", "RESULT")]
    got = C.binance_signed_query(bench, "apex-bench-secret-not-a-credential", 1_796_011_000_000)
    assert got == _old_binance_signed_query(bench, "apex-bench-secret-not-a-credential", 1_796_011_000_000)
    bq = got.rsplit("&signature=", 1)[0]
    assert got.endswith("&signature=" + _old_sign_independent("apex-bench-secret-not-a-credential", bq))


def test_randomized_differential_against_frozen_pre_b12_function() -> None:
    rng = random.Random(20261204)
    kinds = {"ok_fast": 0, "ok_quoted": 0, "refused": 0}
    for case in range(8000):
        params = [_rand_pair(rng) for _ in range(rng.choice([0, 1, 2, 5, 8, 12]))]
        secret = rng.choice(["apex-test-secret", "", "sëcret", "NhqPtmdSJYdKjVHjA7PZj4Mge3R5YNiP1e3UZjInClVN65XAbvqqM6A7H5fATj0j"])
        if case % 97 == 0:
            secret = rng.choice([b"bytes-secret", None, "\ud800"])          # refusal parity for a bad secret
        ts: Any = rng.choice([1_796_011_000_000, 0, -1, 1499827319559, "1796011000000", "17 96", Decimal("1.5")])
        rw: Any = rng.choice([RECV_WINDOW_MS, 5000, 60000, "5000", "5 000", 1.5])
        feed: Any = params if case % 11 else iter(params)                        # a one-shot iterable is consumed once
        feed_old: Any = params if case % 11 else iter(params)
        args = (secret, ts) if case % 3 else (secret, ts, rw)
        old, new = _outcome(_old_binance_signed_query, feed_old, *args), _outcome(C.binance_signed_query, feed, *args)
        assert new == old, (case, params, args, old, new)
        if old[0] != "ok":
            kinds["refused"] += 1
        elif all(type(p) is tuple and len(p) == 2 and all(type(x) is str and x and set(x) <= set(_SAFE) for x in p) for p in params):
            kinds["ok_fast"] += 1
        else:
            kinds["ok_quoted"] += 1
    assert kinds["ok_fast"] > 400 and kinds["ok_quoted"] > 1500 and kinds["refused"] > 500, kinds


def test_values_that_need_quoting_take_urlencode() -> None:
    for pairs in ([("a", "b=c")], [("a&b", "c")], [("a", "b c")], [("a", "é")], [("a", "+")], [("a", "%41")], [("a", "")],
                  [("", "")], [(StrSub("a"), "b")], [["a", "b"]], [Pair("a", "b")], [("a", 1)], [(b"a", "b")]):
        full = pairs + [("recvWindow", "5000"), ("timestamp", "1")]
        fast = C._plain_query(full)
        if fast is not None:
            assert fast == urlencode(full), pairs
        else:
            assert _outcome(C.binance_signed_query, pairs, "s", 1, 5000) == _outcome(_old_binance_signed_query, pairs, "s", 1, 5000)
    assert C._plain_query([("a", "b=c"), ("x", "y")]) is None
    assert C._plain_query([("a", ""), ("x", "y")]) == "a=&x=y" == urlencode([("a", ""), ("x", "y")])


def test_user_str_runs_the_same_number_of_times() -> None:
    calls = {"n": 0}

    class Counted:
        def __str__(self) -> str:
            calls["n"] += 1
            return "v"

    counts = []
    for fn in (_old_binance_signed_query, C.binance_signed_query):
        calls["n"] = 0
        out = fn([("a", Counted()), ("b", "c")], "s", Counted(), Counted())
        counts.append((calls["n"], out))
    assert counts[0] == counts[1] and counts[0][0] == 3

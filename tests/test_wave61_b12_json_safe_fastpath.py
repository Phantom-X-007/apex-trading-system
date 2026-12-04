"""Wave 61 B12 / P10: the exact-type fast path of onchain_relay_transports._assert_json_safe must accept and refuse exactly what the
pre-B12 walk did (same exception type, refusal code, path text), for every input. The pre-B12 function is frozen below verbatim."""
from __future__ import annotations

import enum
import math
import random
from collections import OrderedDict, namedtuple
from decimal import Decimal
from typing import Any

import pytest

from apex.live import onchain_relay_transports as R
from apex.live.onchain_relay_transports import MAX_JSON_DEPTH, TransportBlocked


# ----------------------------------------------------------------------------------- frozen copy of the pre-B12 function (do not edit)
def _old_assert_json_safe(obj: Any, path: str = "$", depth: int = 0) -> None:
    """Refuses floats (and non-JSON types, and nesting deeper than MAX_JSON_DEPTH) anywhere in an outgoing payload."""
    if depth > MAX_JSON_DEPTH:
        raise TransportBlocked("PAYLOAD_TOO_DEEP", path[:64])
    if obj is None or isinstance(obj, (bool, str)):
        return
    if isinstance(obj, float):
        raise TransportBlocked("FLOAT_IN_PAYLOAD", path)
    if isinstance(obj, int):
        return
    if isinstance(obj, (list, tuple)):
        for i, item in enumerate(obj):
            _old_assert_json_safe(item, f"{path}[{i}]", depth + 1)
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            if not isinstance(k, str):
                raise TransportBlocked("NON_STRING_KEY", path)
            _old_assert_json_safe(v, f"{path}.{k}", depth + 1)
        return
    raise TransportBlocked("NON_JSON_TYPE", f"{path}: {type(obj).__name__}")


# ------------------------------------------------------------------------------------------------------------- adversarial types
class FloatSub(float):
    pass


class IntSub(int):
    pass


class Color(enum.IntEnum):
    RED = 1


class StrSub(str):
    pass


class LoudStr(str):
    def __format__(self, spec: str) -> str:
        return "LOUD<" + str.__format__(self, spec) + ">"


class BadFormatStr(str):
    def __format__(self, spec: str) -> str:
        raise RuntimeError("format refused")


class ListSub(list):
    pass


class ReversedList(list):
    def __iter__(self):  # type: ignore[override]
        return iter(list(list.__iter__(self))[::-1])


class TupleSub(tuple):
    pass


class DictSub(dict):
    pass


class ItemsOverride(dict):
    def items(self):  # type: ignore[override]
        return [("swapped", 1.5)]


Pair = namedtuple("Pair", "a b")

_SCALARS_OK = [None, True, False, 0, 1, -1, 2 ** 256, -(2 ** 70), "", "x", "0x" + "ab" * 32, "ünï", "a.b[0]", "\x00\x7f", "\ud800"]
_SCALARS_BAD = [0.0, -0.0, 1.5, float("nan"), float("inf"), -math.inf, FloatSub(2.0), Decimal("1"), Decimal("NaN"), b"bytes",
                bytearray(b"x"), {1, 2}, frozenset(), 1j, object(), range(3), memoryview(b"m")]
_SCALARS_ODD_OK = [IntSub(5), Color.RED, StrSub("s"), LoudStr("loud"), BadFormatStr("bf")]
_KEYS_OK = ["a", "", "k.k", "[0]", "ü", "\ud800", "x" * 80]
_KEYS_BAD = [1, 0, True, None, 1.5, ("t",), b"b", Decimal("1"), frozenset()]
_KEYS_ODD = [StrSub("sk"), LoudStr("lk"), BadFormatStr("bk")]


def _outcome(fn: Any, obj: Any, *args: Any) -> tuple:
    try:
        fn(obj, *args)
    except TransportBlocked as e:
        return ("TransportBlocked", e.code, e.detail, str(e))
    except Exception as e:  # noqa: BLE001 - parity of any exception type and text
        return (type(e).__name__, str(e))
    return ("ok",)


def _gen(rng: random.Random, depth: int, budget: list) -> Any:
    budget[0] -= 1
    r = rng.random()
    if depth > 36 or budget[0] <= 0 or r < 0.35:
        pick = rng.random()
        if pick < 0.86:
            return rng.choice(_SCALARS_OK)
        if pick < 0.95:
            return rng.choice(_SCALARS_ODD_OK)
        return rng.choice(_SCALARS_BAD)
    n = rng.choice([0, 0, 1, 1, 2, 3, 5]) if depth > 4 else rng.randint(0, 6)
    kind = rng.random()
    if kind < 0.42:
        out: dict = {}
        for _ in range(n):
            kp = rng.random()
            k = rng.choice(_KEYS_OK) + str(rng.randint(0, 9)) if kp < 0.9 else (rng.choice(_KEYS_ODD) if kp < 0.95 else rng.choice(_KEYS_BAD))
            try:
                out[k] = _gen(rng, depth + 1, budget)
            except TypeError:
                pass
        wrap = rng.random()
        if wrap < 0.03:
            return OrderedDict(out)
        if wrap < 0.05:
            return DictSub(out)
        if wrap < 0.06:
            return ItemsOverride(out)
        return out
    items = [_gen(rng, depth + 1, budget) for _ in range(n)]
    wrap = rng.random()
    if kind < 0.75:
        if wrap < 0.03:
            return ListSub(items)
        if wrap < 0.05:
            return ReversedList(items)
        return items
    if wrap < 0.03:
        return TupleSub(items)
    if wrap < 0.05 and len(items) == 2:
        return Pair(*items)
    return tuple(items)


def _nest(depth: int, leaf: Any, kind: str) -> Any:
    obj = leaf
    for i in range(depth):
        obj = [obj] if kind == "list" else ({"d%d" % i: obj} if kind == "dict" else (obj,))
    return obj


def test_randomized_differential_against_frozen_pre_b12_walk() -> None:
    rng = random.Random(20261204)
    seen = {"ok": 0, "refused": 0, "other": 0}
    codes: set = set()
    for case in range(6000):
        obj = _gen(rng, 0, [rng.choice([4, 12, 40, 120])])
        if case % 5 == 0:
            obj = {"jsonrpc": "2.0", "id": case, "method": "sendBundle", "params": [obj]}
        args: tuple = () if case % 7 else (rng.choice(["$", "$.params", "root"]), rng.choice([0, 1, 30, 31, 32, 33]))
        old, new = _outcome(_old_assert_json_safe, obj, *args), _outcome(R._assert_json_safe, obj, *args)
        assert new == old, (case, old, new)
        if old == ("ok",):
            seen["ok"] += 1
        elif old[0] == "TransportBlocked":
            seen["refused"] += 1
            codes.add(old[1])
        else:
            seen["other"] += 1
    assert seen["ok"] > 1500 and seen["refused"] > 1500 and seen["other"] > 5, seen
    assert codes == {"FLOAT_IN_PAYLOAD", "NON_JSON_TYPE", "NON_STRING_KEY", "PAYLOAD_TOO_DEEP"}, codes


@pytest.mark.parametrize("kind", ["list", "dict", "tuple"])
@pytest.mark.parametrize("leaf", [1, "s", None, True, [], {}, (), [1], {"a": 1}, 1.0, IntSub(1), StrSub("s"), Decimal(0)])
def test_depth_boundary_parity(kind: str, leaf: Any) -> None:
    for depth in range(MAX_JSON_DEPTH - 3, MAX_JSON_DEPTH + 4):
        obj = _nest(depth, leaf, kind)
        for start in (0, 1, MAX_JSON_DEPTH, MAX_JSON_DEPTH + 1):
            assert _outcome(R._assert_json_safe, obj, "$", start) == _outcome(_old_assert_json_safe, obj, "$", start), (depth, start)


def test_cycles_and_refusal_paths_are_identical() -> None:
    cyc: list = []
    cyc.append(cyc)
    cyc_d: dict = {}
    cyc_d["self"] = cyc_d
    cases = [cyc, cyc_d, {"a": [1, 2, {"b": 1.5}]}, {"a": {1: 2}}, [[["x", b"y"]]], {"k.with.dots": {"[0]": Decimal("1")}},
             {LoudStr("lk"): 1.5}, {BadFormatStr("bk"): 1}, ReversedList([1, 2.5, 3.5]), ItemsOverride({"a": 1}),
             Pair(1, 2.0), {"x" * 200: [[[[1.0]]]]}]
    for obj in cases:
        old = _outcome(_old_assert_json_safe, obj)
        assert _outcome(R._assert_json_safe, obj) == old
        assert old != ("ok",)


def test_user_code_runs_the_same_number_of_times() -> None:
    calls = {"iter": 0, "items": 0, "fmt": 0}

    class CountingList(list):
        def __iter__(self):  # type: ignore[override]
            calls["iter"] += 1
            return list.__iter__(self)

    class CountingDict(dict):
        def items(self):  # type: ignore[override]
            calls["items"] += 1
            return dict.items(self)

    class CountingKey(str):
        def __format__(self, spec: str) -> str:
            calls["fmt"] += 1
            return str.__format__(self, spec)

    payload = {"a": [1, {"b": CountingList([1, 2, CountingDict({CountingKey("c"): "v"})])}], "z": [True, None]}
    counts = []
    for fn in (_old_assert_json_safe, R._assert_json_safe):
        for key in calls:
            calls[key] = 0
        fn(payload)
        counts.append(dict(calls))
    assert counts[0] == counts[1] == {"iter": 1, "items": 1, "fmt": 1}


def test_plain_payloads_take_the_fast_path_and_canonical_bytes_are_unchanged() -> None:
    plain = {"jsonrpc": "2.0", "id": 1, "method": "sendBundle", "params": [["AQID" * 40], {"encoding": "base64"}],
             "extra": (1, True, None, 2 ** 255)}
    R._plain_json_walk(plain, 0)  # returns: exact builtins only
    for bad in ({"a": 1.0}, {"a": IntSub(1)}, OrderedDict(a=1), {1: "x"}, _nest(MAX_JSON_DEPTH + 1, 1, "list")):
        with pytest.raises(R._NotPlainJson):
            R._plain_json_walk(bad, 0)
    assert R.canonical_json(plain) == (b'{"extra":[1,true,null,' + str(2 ** 255).encode() + b'],"id":1,"jsonrpc":"2.0",'
                                       b'"method":"sendBundle","params":[["' + b"AQID" * 40 + b'"],{"encoding":"base64"}]}')
    with pytest.raises(TransportBlocked) as ei:
        R.canonical_json({"params": [{"tip": 0.5}]})
    assert (ei.value.code, ei.value.detail) == ("FLOAT_IN_PAYLOAD", "$.params[0].tip")

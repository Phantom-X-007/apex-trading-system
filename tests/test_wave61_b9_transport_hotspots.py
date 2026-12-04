"""Wave 61 B9 (lane-b): P6-P9 hot-spot speedups in apex/live/deribit_mt5_pred_transports.py are output-identical.

Each new function is compared against a frozen copy of the code it replaced (kept below, verbatim apart from names), over a fixed-seed
randomized corpus (thousands of cases: adversarial text, control / DEL / C1 / non-ASCII / astral / surrogate characters, nested
structures, Decimal edge cases, subclasses) plus the exact refusal codes. Link refusal is checked on real symlinks and (Windows)
junctions; a case the OS cannot create here is skipped with the reason.
"""
from __future__ import annotations

import enum
import json
import os
import pickle
import random
import sys
import types
from collections import OrderedDict
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Mapping

import pytest

from apex.live import deribit_mt5_pred_transports as T

SEED = 61_009


# ============================================================================================ frozen copies of the replaced functions

def old_has_ctl(s: str) -> bool:
    return any(ord(c) < 0x20 or ord(c) == 0x7F for c in s)


def old_dumps_exact(obj: Any) -> str:
    if obj is None:
        return "null"
    if obj is True:
        return "true"
    if obj is False:
        return "false"
    if isinstance(obj, int):
        return str(obj)
    if isinstance(obj, Decimal):
        return T.plain(T.dec(obj))
    if isinstance(obj, str):
        return json.dumps(obj)
    if isinstance(obj, Mapping):
        parts = []
        for k, v in obj.items():
            if not isinstance(k, str):
                raise T.TransportInputError("JSON_KEY_NOT_TEXT")
            parts.append(f"{json.dumps(k)}:{old_dumps_exact(v)}")
        return "{" + ",".join(parts) + "}"
    if isinstance(obj, (list, tuple)):
        return "[" + ",".join(old_dumps_exact(v) for v in obj) + "]"
    raise T.TransportInputError("FLOAT_REFUSED" if isinstance(obj, float) else "JSON_VALUE_UNSUPPORTED")


def old_is_secret_key(key: Any) -> bool:
    k = T._KEY_NOISE_RE.sub("", str(key)).lower()
    return any(part in k for part in T._SECRET_KEY_PARTS)


def old_scrub(obj: Any, secret_values: Iterable[str] = ()) -> Any:
    import re
    values = sorted({s for s in secret_values if isinstance(s, str) and len(s) >= 4}, key=len, reverse=True)
    pattern = re.compile("|".join(re.escape(s) for s in values), re.IGNORECASE) if values else None

    def walk(o: Any) -> Any:
        if isinstance(o, Mapping):
            return {str(k): walk(v) for k, v in o.items() if not old_is_secret_key(k)}
        if isinstance(o, (list, tuple)):
            return [walk(v) for v in o]
        if isinstance(o, str):
            return pattern.sub(T.REDACTED, o) if pattern is not None else o
        if o is None or isinstance(o, (bool, int, Decimal)):
            return o
        return type(o).__name__
    return walk(obj)


def old_is_link(p: Path) -> bool:
    is_junction = getattr(p, "is_junction", None)
    return p.is_symlink() or bool(callable(is_junction) and is_junction())


def outcome(fn, *args) -> tuple:
    """("ok", value) or ("err", exception type, reason): a refusal must match in type and code, not only in being an error."""
    try:
        return ("ok", fn(*args))
    except Exception as e:                       # noqa: BLE001 - the type is part of what is compared
        return ("err", type(e).__name__, getattr(e, "reason", str(e)))


# ================================================================================================================ generators

class _Str(str):
    def __str__(self) -> str:                    # a subclass whose str() differs from its text: must never hit the key cache
        return "client_secret"


class _PlainStr(str):
    pass


class _Int(int):
    pass


class _Color(enum.IntEnum):
    RED = 1


class _Dict(dict):
    pass


_ALPHABET = (
    [chr(c) for c in range(0x00, 0x30)] + list("AZaz09\"\\/'`{}[]:,_- ~") + [chr(c) for c in range(0x7B, 0xA1)]
    + ["é", "­", " ", " ", "﻿", "�", "​", "́", "漢", "\U0001F600", "\U0010FFFF",
       "\ud800", "\udfff", "İ", "K", "ſ"]
)
_KEY_WORDS = ["secret", "SECRET", "Passw", "pass_phrase", "private", "api-key", "API_KEY", "access token", "accessKey", "refresh_token",
              "session-Token", "AUTH", "bearer", "x-signature", "Credential", "mnemonic", "seed", "cookie", "JWT", "owner", "price",
              "amount", "status", "order_id", "instrument_name", "pa ss", "own\ter", "sig\nnature", "İd", "Key"]


def rand_text(r: random.Random, max_len: int = 24) -> str:
    n = r.choice([0, 1, 2, 3, r.randint(0, max_len), r.randint(0, max_len)])
    return "".join(r.choice(_ALPHABET) for _ in range(n))


def rand_key(r: random.Random) -> str:
    roll = r.random()
    if roll < 0.35:
        return r.choice(_KEY_WORDS)
    if roll < 0.6:
        a, b = r.choice(_KEY_WORDS), r.choice(_KEY_WORDS)
        return a + r.choice(["", "_", "-", " ", "\t", "\n", "__", "x"]) + b
    return rand_text(r, 16)


_DEC_EDGES = ["0", "-0", "0.0", "0E-24", "0E+30", "1", "-1", "0.10", "1E+2", "1E+24", "9.99E+24", "1E+25", "1E-24", "1E-25",
              "1." + "0" * 33, "1." + "0" * 34, "9" * 34, "9" * 35, "0.0055", "-0.00010", "123456789.123456789", "NaN", "-NaN",
              "sNaN", "Infinity", "-Infinity", "5E-7", "-5.000E+3", "1E+23", "12345678901234567890123456789012.34"]


def rand_decimal(r: random.Random) -> Decimal:
    if r.random() < 0.5:
        return Decimal(r.choice(_DEC_EDGES))
    digits = "".join(r.choice("0123456789") for _ in range(r.randint(1, 38)))
    return Decimal(f"{r.choice(['', '-'])}{digits}E{r.randint(-30, 30)}")


def rand_scalar(r: random.Random) -> Any:
    roll = r.randrange(16)
    if roll == 0:
        return None
    if roll == 1:
        return r.choice([True, False])
    if roll == 2:
        return r.choice([0, -1, 1, 2 ** 63, -(2 ** 80), 10 ** 40, r.randint(-10 ** 6, 10 ** 6)])
    if roll in (3, 4):
        return rand_decimal(r)
    if roll in (5, 6, 7, 8):
        return rand_text(r)
    if roll == 9:
        return r.choice([1.5, 0.0, -0.0, float("nan"), float("inf")])          # refused: FLOAT_REFUSED
    if roll == 10:
        return r.choice([_PlainStr(rand_text(r)), _Str("v"), _Int(7), _Color.RED])
    if roll == 11:
        return r.choice([b"bytes", {1, 2}, object(), frozenset(), 1j, bytearray(b"x")])  # JSON_VALUE_UNSUPPORTED
    return r.randint(-1000, 1000)


def rand_tree(r: random.Random, depth: int = 0) -> Any:
    if depth >= 5 or r.random() < 0.3:
        return rand_scalar(r)
    roll = r.randrange(10)
    n = r.randint(0, 5)
    if roll < 4:
        d = {}
        for _ in range(n):
            k: Any = rand_key(r)
            if r.random() < 0.04:
                k = r.choice([1, None, (1, 2), _PlainStr("sub"), _Str("k"), Decimal("1"), True])
            d[k] = rand_tree(r, depth + 1)
        if r.random() < 0.1:
            return r.choice([OrderedDict(d), _Dict(d), types.MappingProxyType(d)])
        return d
    if roll < 7:
        return [rand_tree(r, depth + 1) for _ in range(n)]
    if roll < 9:
        return tuple(rand_tree(r, depth + 1) for _ in range(n))
    return rand_scalar(r)


def rand_secrets(r: random.Random) -> list:
    out: list = []
    for _ in range(r.randint(0, 4)):
        roll = r.random()
        if roll < 0.5:
            out.append(rand_text(r, 12))
        elif roll < 0.7:
            out.append(r.choice(["tok_abcdef", "TOK_ABCDEF", "abc", "abcd", "a.b*c+d", "(x|y)", "éééé", "s3cr3t"]))
        elif roll < 0.8:
            out.append(r.choice([None, 1234, b"bytes!", Decimal("12345")]))
        else:
            out.append("price")
    return out


# ================================================================================================================ P8 _has_ctl

def test_has_ctl_every_bmp_and_edge_character_matches_the_old_scan():
    codepoints = list(range(0x0, 0x3000)) + [0xD800, 0xDBFF, 0xDC00, 0xDFFF, 0xFEFF, 0xFFFD, 0xFFFF, 0x10000, 0x1F600, 0x10FFFF]
    for cp in codepoints:
        c = chr(cp)
        for s in (c, "a" + c, c + "z", "abc" * 50 + c):
            assert T._has_ctl(s) == old_has_ctl(s), hex(cp)
    assert T._has_ctl("\x7f") and T._has_ctl("\x00") and T._has_ctl("\x1f") and T._has_ctl("ok\n")
    assert not T._has_ctl("\x80") and not T._has_ctl("\x9f") and not T._has_ctl(" ") and not T._has_ctl(" ~")  # C1 not refused


def test_has_ctl_randomized_differential():
    r = random.Random(SEED)
    for _ in range(5000):
        s = rand_text(r, 400)
        assert T._has_ctl(s) == old_has_ctl(s), repr(s)
    assert T._has_ctl("A" * 343 + "\x1b") and not T._has_ctl("A" * 344)


def test_has_ctl_refusals_through_callers_are_unchanged():
    for bad in ("a\x00", "tok\x7f", "x\ny"):
        with pytest.raises(T.TransportInputError):
            T._Secret(bad, "API_KEY")
    assert T._Secret("ok\x80é", "API_KEY").present           # C1 / non-ASCII stay allowed as before


# ================================================================================================================ P9 dumps_exact

def test_dumps_exact_randomized_differential_and_refusal_parity():
    r = random.Random(SEED)
    kinds = {"ok": 0, "err": 0}
    reasons = set()
    for _ in range(6000):
        obj = rand_tree(r)
        new, old = outcome(T.dumps_exact, obj), outcome(old_dumps_exact, obj)
        assert new == old, repr(obj)
        kinds[new[0]] += 1
        if new[0] == "err":
            reasons.add(new[2])
    assert kinds["ok"] > 1000 and kinds["err"] > 500, kinds
    assert {"FLOAT_REFUSED", "JSON_KEY_NOT_TEXT", "JSON_VALUE_UNSUPPORTED", "NUMBER_NOT_FINITE", "NUMBER_OUT_OF_RANGE"} <= reasons


def test_dumps_exact_fixed_cases():
    cases = [None, True, False, 0, -5, 2 ** 80, Decimal("0.0055"), Decimal("1E+2"), Decimal("-0.10"), "", "plain", "q\"b\\s/",
             "ctl\x01\n\t\x7f\x80", "é漢\U0001F600\ud800", ["a", 1, None, [Decimal("2")]], ("t", 1), {"a": {"b": [1, {"c": "d"}]}},
             OrderedDict(z=1, a=2), _PlainStr("sub"), _Str("sub"), _Color.RED, _Int(3), {"k": _Str("v")}, {_PlainStr("k"): 1},
             {1: "int key"}, {"f": 1.5}, 1.5, {"x": object()}, {"a": 1, 2: 3}, [1, 2.0], {"d": Decimal("NaN")}, _Dict(a=1),
             types.MappingProxyType({"a": [True]}), {"": ""}, [[[[[]]]]], {"z": {}, "a": []}]
    for c in cases:
        assert outcome(T.dumps_exact, c) == outcome(old_dumps_exact, c), repr(c)
    assert T.dumps_exact({"b": 1, "a": [Decimal("1.50"), "é"]}) == '{"b":1,"a":[1.5,"\\u00e9"]}'


def test_dumps_exact_refusal_codes():
    for obj, code in [(1.5, "FLOAT_REFUSED"), ({"a": [0.1]}, "FLOAT_REFUSED"), ({1: 2}, "JSON_KEY_NOT_TEXT"),
                      ([{"a": {None: 1}}], "JSON_KEY_NOT_TEXT"), ({1, 2}, "JSON_VALUE_UNSUPPORTED"), (b"x", "JSON_VALUE_UNSUPPORTED"),
                      (Decimal("Infinity"), "NUMBER_NOT_FINITE"), (Decimal("1E+25"), "NUMBER_OUT_OF_RANGE")]:
        with pytest.raises(T.TransportInputError) as ei:
            T.dumps_exact(obj)
        assert ei.value.reason == code, (obj, code)


# ================================================================================================================ P6 is_secret_key / scrub

def test_is_secret_key_randomized_differential_including_non_str_keys():
    r = random.Random(SEED)
    keys: list = [rand_key(r) for _ in range(4000)]
    keys += [None, 1, 1.5, True, (1, "secret"), Decimal("1"), b"secret", _PlainStr("api_key"), _PlainStr("price"), _Str("price"),
             "x" * 300 + "secret", "x" * 300, "s" * 256, "secre" + "t" * 252]
    for k in keys + keys:                        # second pass: answered from the cache
        assert T.is_secret_key(k) == old_is_secret_key(k), repr(k)
    assert T.is_secret_key(_Str("price")) is True  # str() is "client_secret": the subclass is judged afresh, never from the text cache
    assert T._is_secret_text.cache_info().maxsize == 4096


def test_scrub_randomized_differential():
    r = random.Random(SEED + 1)
    for _ in range(3000):
        obj, secrets = rand_tree(r), rand_secrets(r)
        if r.random() < 0.3 and secrets:          # plant a secret (any letter case) inside text
            s = next((x for x in secrets if isinstance(x, str) and len(x) >= 4), None)
            if s is not None:
                obj = {"echo": "pre" + s.upper() + "post", "list": [s, s.lower()], "inner": obj}
        assert outcome(T.scrub, obj, secrets) == outcome(old_scrub, obj, secrets), repr((obj, secrets))


class _FakeTransport(T._GatedTransport):
    VENUE = "FAKE"
    FLAG_ENV = "APEX_FAKE_TRANSPORT_ARMED"

    def __init__(self) -> None:
        super().__init__(allow_network=False, env={})
        self.secrets: list = []

    def _secret_values(self):
        return tuple(self.secrets)


def test_transport_clean_caches_the_pattern_and_rebuilds_on_secret_change(monkeypatch):
    t = _FakeTransport()
    r = random.Random(SEED + 2)
    built = []
    real = T._secret_pattern

    def counting(values):
        built.append(values)
        return real(values)
    monkeypatch.setattr(T, "_secret_pattern", counting)
    for i in range(1500):
        if i % 100 == 0:                         # a token refresh: the new value is masked on the very next call
            t.secrets = rand_secrets(r) + [f"tok_{i:06d}_refresh"]
        obj = {"echo": f"has TOK_{i - i % 100:06d}_REFRESH inside", "tree": rand_tree(r), "api_key": "drop me"}
        assert t._clean(obj) == old_scrub(obj, t.secrets)
        assert f"{i - i % 100:06d}" not in t._clean(obj)["echo"]
    assert len(built) == 15                      # compiled once per secret set, not once per call
    assert repr(t._scrub_cache) == "***" and str(t._scrub_cache) == "***"
    with pytest.raises(TypeError):
        pickle.dumps(t._scrub_cache)


# ================================================================================================================ P7 _is_link

def _junction(target: Path, link: Path) -> None:
    import _winapi
    _winapi.CreateJunction(str(target), str(link))


def test_is_link_plain_paths_match_and_are_not_links(tmp_path):
    f = tmp_path / "f.json"
    f.write_text("{}")
    for p in [f, tmp_path, tmp_path / "missing.json", tmp_path / "missing" / "deeper.json", Path("bad\x00name"),
              Path(""), Path(".")]:
        assert T._is_link(p) == old_is_link(p), p
        assert T._is_link(p) is False, p


def test_symlinks_are_still_refused(tmp_path):
    f = tmp_path / "f.json"
    f.write_text('{"a": 1}')
    d = tmp_path / "dir"
    d.mkdir()
    try:
        os.symlink(f, tmp_path / "file_link.json")
        os.symlink(d, tmp_path / "dir_link", target_is_directory=True)
        os.symlink(tmp_path / "gone.json", tmp_path / "dangling.json")
    except (OSError, NotImplementedError) as e:
        pytest.skip(f"this account cannot create symlinks here ({type(e).__name__}); junction test still runs on Windows")
    links = [tmp_path / "file_link.json", tmp_path / "dir_link", tmp_path / "dangling.json"]
    for p in links:
        assert T._is_link(p) is True and old_is_link(p) is True, p
        with pytest.raises(T.TransportError) as ei:
            T._refuse_link(p)
        assert ei.value.reason == "SYMLINK_REFUSED"
    with pytest.raises(T.TransportError) as ei:
        T._read_json_file(tmp_path / "file_link.json")
    assert ei.value.reason == "SYMLINK_REFUSED"
    assert T._read_json_file(f) == {"a": 1}


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are a Windows reparse point; POSIX has none")
def test_windows_junctions_are_still_refused(tmp_path):
    target = tmp_path / "real"
    target.mkdir()
    (target / "x.json").write_text("{}")
    j = tmp_path / "junction"
    try:
        _junction(target, j)
    except (OSError, AttributeError) as e:
        pytest.skip(f"cannot create a junction here ({type(e).__name__})")
    assert T._is_link(j) is True and old_is_link(j) is True
    assert T._is_link(j / "x.json") is False     # the file inside is not itself a link (unchanged: only the named path is checked)
    with pytest.raises(T.TransportError) as ei:
        T._refuse_link(target, j)
    assert ei.value.reason == "SYMLINK_REFUSED"
    target2 = tmp_path / "gone"
    target2.mkdir()
    j2 = tmp_path / "dangling_junction"
    _junction(target2, j2)
    target2.rmdir()
    assert T._is_link(j2) is True and old_is_link(j2) is True


def test_is_link_is_never_cached(tmp_path):
    """A folder swapped for a link between two checks is refused on the second check."""
    d = tmp_path / "inbox"
    d.mkdir()
    assert T._is_link(d) is False
    d.rmdir()
    real = tmp_path / "elsewhere"
    real.mkdir()
    try:
        if sys.platform == "win32":
            _junction(real, d)
        else:
            os.symlink(real, d, target_is_directory=True)
    except (OSError, AttributeError, NotImplementedError) as e:
        pytest.skip(f"cannot create a link here ({type(e).__name__})")
    assert T._is_link(d) is True

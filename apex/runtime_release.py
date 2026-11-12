"""Record loaded function-code fingerprints at service startup. No secrets or broker calls."""
from __future__ import annotations

import hashlib
import inspect
import json
import os
import sys
import tempfile
import types
from datetime import datetime, timezone
from pathlib import Path


def _hash(code):
    def constant(v):
        if isinstance(v, types.CodeType):
            return ["code", structure(v)]
        if isinstance(v, tuple):
            return ["tuple", [constant(x) for x in v]]
        if isinstance(v, frozenset):
            return ["frozenset", sorted(repr(x) for x in v)]
        return [type(v).__name__, repr(v)]
    def structure(c):
        return [c.co_code.hex(), c.co_exceptiontable.hex(), c.co_argcount, c.co_posonlyargcount,
                c.co_kwonlyargcount, c.co_flags, c.co_names, c.co_varnames, c.co_freevars,
                c.co_cellvars, [constant(v) for v in c.co_consts]]
    return hashlib.sha256(json.dumps(structure(code), sort_keys=True).encode()).hexdigest()


def fingerprint(module):
    path = Path(module.__file__).resolve()
    source = path.read_bytes()
    expected = {}
    def walk(code):
        for c in code.co_consts:
            if isinstance(c, types.CodeType):
                expected[c.co_qualname] = _hash(c)
                walk(c)
    walk(compile(source, str(path), "exec", dont_inherit=True, optimize=sys.flags.optimize))
    loaded = {}
    def add(f):
        f = inspect.unwrap(f)
        # Decorator wrappers and generated dataclass methods are not source-defined functions.
        if Path(f.__code__.co_filename).resolve() == path:
            loaded[f.__qualname__] = _hash(f.__code__)
    for value in vars(module).values():
        if inspect.isfunction(value) and value.__module__ == module.__name__:
            add(value)
        elif inspect.isclass(value) and value.__module__ == module.__name__:
            for item in vars(value).values():
                if isinstance(item, (staticmethod, classmethod)):
                    item = item.__func__
                if inspect.isfunction(item):
                    add(item)
    mismatches = sorted(name for name, digest in loaded.items() if expected.get(name) != digest)
    return {"path": str(path), "source_sha256": hashlib.sha256(source).hexdigest(),
            "loaded_functions": loaded, "mismatched_functions": mismatches}


def record(service, modules, root=Path("state/runtime_releases")):
    if not service.replace("_", "").isalnum():
        raise ValueError("invalid service name")
    if not modules:
        raise ValueError("empty module inventory")
    records = {m.__name__: fingerprint(m) for m in modules}
    if any(r["mismatched_functions"] for r in records.values()):
        raise RuntimeError("loaded function code differs from source; start a fresh process")
    report = {"version": 1, "service": service, "pid": os.getpid(), "created": datetime.now(timezone.utc).isoformat(),
              "python": sys.version.split()[0], "modules": records,
              "scope": "Function code verified against source at startup. Not an external attestation of globals, configs or later mutations."}
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    target = root / f"{service}-{os.getpid()}.json"
    fd, name = tempfile.mkstemp(dir=root, suffix=".tmp")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(report, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return report

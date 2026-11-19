"""Refuse to sign with a ccxt that was not tested. For the mainnet signer (apex/live/mainnet.py make_exchange), which wraps
`ex.privatePostExchange` so that nothing but an order or a cancel can leave the process.

That wrapper holds only while every signed request of ccxt's Hyperliquid class goes through that one attribute. In ccxt 4.5.45 it does:
`private_post_exchange` is the same function object (an alias set by ccxt's generated API), and the class calls
`self.privatePostExchange(...)` and nothing else. A ccxt release that gave the snake-case name its own body, called it internally, or
built the request through `self.request("exchange", ...)` would send around the wrapper, and nothing would say so. So the version must be
one that was tested, and the shape is checked as well, since a version string proves nothing about a patched install.

    from apex.version_guard import assert_ccxt_ok
    assert_ccxt_ok()          # raises CcxtNotTested, or returns the version

Add a version to TESTED_CCXT only after the mainnet signer's tests (tests/test_mainnet*.py) pass with it, and requirements.lock moves with it.
"""
from __future__ import annotations

import inspect
import re
import sys
from typing import Optional

TESTED_CCXT = frozenset({"4.5.45"})
# A call that reaches the exchange endpoint without the attribute the signer wraps.
BYPASS = (re.compile(r"\bself\.private_post_exchange\s*\("),
          re.compile(r"""\bself\.(?:request|fetch2)\s*\(\s*['"]exchange['"]"""))


class CcxtNotTested(RuntimeError):
    """The installed ccxt is not one the mainnet signer was tested with, or its Hyperliquid class has another signing path."""


def bypasses(source: str) -> list[str]:
    """The lines of a ccxt exchange module that would sign around `privatePostExchange`."""
    return [line.strip() for line in source.splitlines() if any(p.search(line) for p in BYPASS)]


def assert_ccxt_ok(module=None, exchange: str = "hyperliquid", source: Optional[str] = None, tested=TESTED_CCXT) -> str:
    """The ccxt version when it is a tested one and its `exchange` class signs through `privatePostExchange` alone; else raises."""
    if module is None:
        import ccxt as module
    version = str(getattr(module, "__version__", "") or "")
    if version not in tested:
        raise CcxtNotTested(f"ccxt {version or 'of unknown version'} is installed; the mainnet signer was tested with {', '.join(sorted(tested))}. "
                            "Install the version in requirements.lock (APEX Install Packages.bat) before arming")
    cls = getattr(module, exchange, None)
    if cls is None:
        raise CcxtNotTested(f"ccxt {version} has no {exchange} exchange")
    camel = getattr(cls, "privatePostExchange", None)
    if not callable(camel):
        raise CcxtNotTested(f"ccxt {version}: {exchange}.privatePostExchange is missing, so the signer's wrapper would guard nothing")
    snake = getattr(cls, "private_post_exchange", None)
    if snake is not None and snake is not camel:
        raise CcxtNotTested(f"ccxt {version}: {exchange}.private_post_exchange is a separate method, a second way to sign that the wrapper does not cover")
    if source is None:
        mod = sys.modules.get(cls.__module__)
        try:
            source = inspect.getsource(mod) if mod is not None else ""
        except (OSError, TypeError):
            source = ""
        if not source:
            raise CcxtNotTested(f"ccxt {version}: the source of {exchange} could not be read, so its signing paths cannot be checked")
    found = bypasses(source)
    if found:
        raise CcxtNotTested(f"ccxt {version}: {exchange} signs around privatePostExchange ({len(found)} call(s), e.g. {found[0][:80]})")
    return version

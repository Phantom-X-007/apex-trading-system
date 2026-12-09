"""W70: no unused import in the nine files of the Hyperliquid order path, and the names removed on 2026-12-09 stay removed.

A name imported at the top of one of these files must be used in that file, or reached through the module by another file
(`hx.replace_retry` in stack_testnet.py is one). Read from the source only: nothing is imported or run."""
from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ORDER_PATH = ("apex/live/hl_core_exec.py", "apex/live/order_gate.py", "apex/live/inflight.py", "apex/live/reconcile.py",
              "apex/live/exch_stops.py", "apex/live/stack_exec.py", "apex/desk/execution.py", "apex/ratelimit.py", "apex/risk_guardrails.py")
REMOVED = {"apex/desk/execution.py": ("TESTNET_MARK",), "apex/live/order_gate.py": ("secrets",), "apex/live/hl_core_exec.py": ("asdict",)}


def _word(name: str) -> "re.Pattern[str]":
    return re.compile(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])")


def _others() -> str:
    """Every other tracked Python file's text, once (a name reached as an attribute of the module counts as used)."""
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "apex", "tests", "scripts"], capture_output=True, text=True, check=True).stdout
    return "\n".join((ROOT / f).read_text(encoding="utf-8", errors="replace") for f in out.splitlines() if f.endswith(".py") and (ROOT / f).is_file())


@pytest.fixture(scope="module")
def others() -> str:
    return _others()


@pytest.mark.parametrize("rel", ORDER_PATH)
def test_every_top_level_import_is_used(rel, others):
    src = (ROOT / rel).read_text(encoding="utf-8", errors="replace")
    unused = []
    for node in ast.parse(src).body:
        if not isinstance(node, (ast.Import, ast.ImportFrom)) or getattr(node, "module", None) == "__future__":
            continue
        for a in node.names:
            name = (a.asname or a.name).split(".")[0]
            if len(_word(name).findall(src)) > 1 or re.search(r"\." + re.escape(name) + r"(?![A-Za-z0-9_])", others.replace(src, "")):
                continue
            unused.append(f"{rel}:{node.lineno} {name}")
    assert not unused, unused


@pytest.mark.parametrize("rel", sorted(REMOVED))
def test_the_names_removed_stay_removed(rel):
    src = (ROOT / rel).read_text(encoding="utf-8", errors="replace")
    assert not [n for n in REMOVED[rel] if _word(n).search(src)]

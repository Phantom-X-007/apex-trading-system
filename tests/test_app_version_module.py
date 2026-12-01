"""apex/app/version.py is the one place the Control Center's UI version and PWA shell name live (Lane A).

server.py (Lane B) imports it once its own PR lands; until then the server keeps its own pins, and only the
static-asset half of the contract can be checked here.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from apex.app import server as S
from apex.app import version as V

STATIC = Path(__file__).resolve().parents[1] / "apex" / "app" / "static"


def test_the_shell_name_follows_the_version_and_the_assets_carry_it():
    parts = V.VERSION.split(".")
    maj, mn = parts[0], parts[1]
    patch = parts[2] if len(parts) > 2 else "0"
    expected_shell = f"apex-shell-v{maj}-{mn}" if patch == "0" else f"apex-shell-v{maj}-{mn}-{patch}"
    assert V.SHELL == expected_shell
    assert f'const SHELL = "{V.SHELL}";' in (STATIC / "sw.js").read_text(encoding="utf-8")
    assert f'version: "{V.VERSION}"' in (STATIC / "v2" / "frontier_viz.js").read_text(encoding="utf-8")


def test_the_server_serves_the_version_module():
    if "from .version import" not in Path(S.__file__).read_text(encoding="utf-8"):
        pytest.skip("server.py (Lane B) still pins VERSION/SHELL itself; its PR switches to apex/app/version.py")
    assert (S.VERSION, S.SHELL) == (V.VERSION, V.SHELL)

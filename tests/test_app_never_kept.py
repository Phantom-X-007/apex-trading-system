"""Owner-only answers are never written to the browser's localStorage (app.js NEVER_KEPT vs server.py OWNER_ONLY)."""
from __future__ import annotations

import re
from pathlib import Path

from apex.app import server as S

V2 = Path(__file__).resolve().parents[1] / "apex" / "app" / "static" / "v2"


# ------------------------------------------------------------------------------------------------ browser storage
def test_never_kept_covers_every_owner_only_route():
    m = re.search(r"const NEVER_KEPT = (/.+?/);", (V2 / "app.js").read_text(encoding="utf-8"))
    assert m
    rx = re.compile(m.group(1)[1:-1].replace("\\/", "/"))
    owner_only = list(S.OWNER_ONLY) + ["/api/phone"]
    for path in owner_only:
        assert rx.match(path), path
        assert rx.match(path + "?n=40"), path
    for path in ("/api/overview", "/api/desk", "/api/cockpit", "/api/mainnet", "/api/logo", "/api/docsearch", "/api/servicesx"):
        assert not rx.match(path), path

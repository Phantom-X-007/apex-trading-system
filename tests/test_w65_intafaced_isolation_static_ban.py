"""W65 R-101 / R-102: static ban that keeps APEX blind to Intafaced's builder attribution (Pure Lane A, offline).

Audit context (phantom-review 2026-12-05, ISO-2 / ISO-3): "APEX never reads individual customer orders" (AGENTS.md,
three-plane isolation) had no mechanism. Hyperliquid publishes every builder's daily fills with the user addresses
(`stats-data.hyperliquid.xyz/Mainnet/builder_fills/<builder>/<day>.csv.lz4`) and answers `approvedBuilders(user)`,
`maxBuilderFee(user, builder)` and `referral(user)` for any address, so one added call per address would single out
Intafaced's customers. Two planted breaches passed every isolation check and test:

  M1  a module that builds the builder-fill URL and lists customer addresses (apex/live/flow_intel.py);
  M2  `IntafacedHouseMM.ingest_flow(pending_orders)`, which leans house quotes ahead of other users' pending orders.

This file fails on both. It scans the code under apex/, scripts/ and deploy/ (comments and docstrings excluded) for:
  * builder-attribution / per-user builder endpoints: `approvedBuilders`, `maxBuilderFee`, `approveBuilderFee`, the HL
    info type `referral`, the `builder_fills` dump, and the Python SDK wrappers for them;
  * the Intafaced builder-fee address: any configured one (env APEX_INTAFACED_BUILDER_ADDRESS, or the main checkout's
    state/mainnet/config.json forbidden_addresses when present), and any 40-hex literal on a line naming Intafaced;
  * a new input surface on the house market maker (pinned public methods; no customer-flow parameter names).
It also pins the liquidation map (scripts/hl_liq_map.py) as aggregate-only: a snapshot built from a tape full of
addresses stores none of them.

The deliberately rejected alternative (audit ISO-3): calling `maxBuilderFee(user, intafaced_builder)` per cohort address
to EXCLUDE customers computes the customer list itself, so it is banned here too. APEX stays blind to builders.

One narrow exception: apex/live_funding_readiness_verifier.py may name `approvedBuilders` to read the APEX trading
master's OWN builder approvals at Stage 2 arm time (W65 R-103 linkage check). It may not read anyone else's.
No network, no secrets; any configured address is masked in failure messages.
"""
from __future__ import annotations

import ast
import gzip
import json
import os
import re
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCAN_DIRS: Tuple[str, ...] = ("apex", "scripts", "deploy")
PY_SUFFIXES = {".py"}
OTHER_CODE_SUFFIXES = {".js", ".mjs", ".cjs", ".ts", ".ps1", ".sh", ".psm1"}
SKIP_PARTS = {"__pycache__", "node_modules", ".git", "vendor", "dist", "build"}

#: Hyperliquid builder-attribution / per-user builder endpoints, matched as exact string literals.
BANNED_EXACT_LITERALS: frozenset = frozenset({"approvedBuilders", "maxBuilderFee", "approveBuilderFee", "referral"})
#: Matched as a substring of any string literal (the public per-builder daily fill dump).
BANNED_SUBSTRING_LITERALS: Tuple[str, ...] = ("builder_fills",)
#: hyperliquid-python-sdk and look-alike wrappers for the same endpoints, matched as identifiers.
BANNED_IDENTIFIERS: frozenset = frozenset({
    "query_referral_state", "approve_builder_fee", "max_builder_fee", "approved_builders", "builder_fills",
})
#: path -> tokens it may use. Only the Stage 2 arm-time linkage read of APEX's OWN master (W65 R-103).
ALLOWED: Dict[str, frozenset] = {
    "apex/live_funding_readiness_verifier.py": frozenset({"approvedBuilders"}),
}

_HEX40 = re.compile(r"0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")


def _mask(addr: str) -> str:
    a = addr.lower()
    a = a if a.startswith("0x") else "0x" + a
    return a[:6] + "..." + a[-4:]


def _iter_code_files(root: Path) -> Iterable[Path]:
    for top in SCAN_DIRS:
        base = root / top
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file() or any(part in SKIP_PARTS for part in path.parts):
                continue
            if path.suffix in PY_SUFFIXES or path.suffix in OTHER_CODE_SUFFIXES:
                yield path


def _docstring_ids(tree: ast.AST) -> Set[int]:
    ids: Set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None) or []
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                ids.add(id(body[0].value))
    return ids


def _py_tokens(text: str) -> Tuple[List[Tuple[int, str]], List[Tuple[int, str]]]:
    """(string literals, identifiers) as (line, value); docstrings and comments are not code and are skipped."""
    tree = ast.parse(text)
    skip = _docstring_ids(tree)
    strings: List[Tuple[int, str]] = []
    names: List[Tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            strings.append((getattr(node, "lineno", 0), node.value))
        elif isinstance(node, ast.Name):
            names.append((node.lineno, node.id))
        elif isinstance(node, ast.Attribute):
            names.append((node.lineno, node.attr))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append((node.lineno, node.name))
        elif isinstance(node, ast.arg):
            names.append((node.lineno, node.arg))
        elif isinstance(node, ast.keyword) and node.arg:
            names.append((getattr(node, "lineno", 0), node.arg))
        elif isinstance(node, ast.alias):
            names.append((getattr(node, "lineno", 0), (node.asname or node.name).split(".")[-1]))
    return strings, names


_COMMENT_LINE = re.compile(r"^\s*(#|//|/\*|\*|<#|REM\b)")
_QUOTED = re.compile(r"""(["'`])((?:\\.|(?!\1).){1,400})\1""")


def _other_tokens(text: str) -> Tuple[List[Tuple[int, str]], List[Tuple[int, str]]]:
    strings: List[Tuple[int, str]] = []
    names: List[Tuple[int, str]] = []
    for i, line in enumerate(text.splitlines(), 1):
        if _COMMENT_LINE.match(line):
            continue
        for m in _QUOTED.finditer(line):
            strings.append((i, m.group(2)))
        for m in re.finditer(r"[A-Za-z_][A-Za-z0-9_]*", line):
            names.append((i, m.group(0)))
    return strings, names


def scan_attribution(root: Path) -> List[str]:
    """Every builder-attribution / per-user builder endpoint reference under SCAN_DIRS, as 'path:line:token'."""
    hits: List[str] = []
    for path in _iter_code_files(root):
        rel = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if path.suffix in PY_SUFFIXES:
            try:
                strings, names = _py_tokens(text)
            except SyntaxError:
                hits.append(f"{rel}:0:UNPARSEABLE")
                continue
        else:
            strings, names = _other_tokens(text)
        allowed = ALLOWED.get(rel, frozenset())
        for line, value in strings:
            if value in BANNED_EXACT_LITERALS and value not in allowed:
                hits.append(f"{rel}:{line}:{value}")
            for sub in BANNED_SUBSTRING_LITERALS:
                if sub in value and sub not in allowed:
                    hits.append(f"{rel}:{line}:{sub}")
        for line, name in names:
            if name in BANNED_IDENTIFIERS and name not in allowed:
                hits.append(f"{rel}:{line}:{name}")
    return sorted(set(hits))


def configured_builder_addresses(root: Path, env: Optional[Dict[str, str]] = None) -> List[str]:
    """Intafaced builder / forbidden addresses that are configured on this machine, lower-case, 40 hex without 0x."""
    env = dict(os.environ) if env is None else env
    raw: List[str] = [a for a in re.split(r"[,\s;]+", env.get("APEX_INTAFACED_BUILDER_ADDRESS", "")) if a]
    for cfg in (root / "state" / "mainnet" / "config.json",):
        try:
            doc = json.loads(cfg.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for key in ("forbidden_addresses",):
            val = doc.get(key) if isinstance(doc, dict) else None
            if isinstance(val, list):
                raw.extend(str(v) for v in val)
        for key in ("intafaced_builder_address", "builder_address"):
            if isinstance(doc, dict) and isinstance(doc.get(key), str):
                raw.append(doc[key])
    out: List[str] = []
    for a in raw:
        a = a.strip().lower()
        a = a[2:] if a.startswith("0x") else a
        if re.fullmatch(r"[0-9a-f]{40}", a) and a not in out:
            out.append(a)
    return out


def scan_builder_address(root: Path, addresses: Sequence[str]) -> List[str]:
    """Code lines that carry a configured builder address, or a 40-hex literal next to the word Intafaced."""
    hits: List[str] = []
    for path in _iter_code_files(root):
        rel = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        low = text.lower()
        for a in addresses:
            if a in low:
                hits.append(f"{rel}:configured_builder_address:{_mask(a)}")
        for i, line in enumerate(text.splitlines(), 1):
            m = _HEX40.search(line)
            if m and "intafaced" in line.lower():
                hits.append(f"{rel}:{i}:intafaced_hex_literal:{_mask(m.group(0))}")
    return sorted(set(hits))


# --------------------------------------------------------------------------------------- house market maker input surface
#: The house MM's public methods. A new public method is a new input surface: review it for customer-derived input
#: (three-plane isolation) and then add it here in the same PR.
HOUSE_MM_PUBLIC_METHODS: frozenset = frozenset({
    "compute_quotes", "desk_snapshot", "external_hedge_plan", "own_inventory", "record_external_hedge", "record_fill",
    "set_health_state",
})
#: Parameter-name tokens (lower-case, alphanumerics only) that describe other users' order flow.
CUSTOMER_FLOW_PARAM_TOKENS: Tuple[str, ...] = (
    "pendingorder", "customer", "userorder", "traderorder", "retailorder", "builderuser", "orderflow", "pendingflow",
    "clientorders", "clientfill", "builderfill",
)
#: module -> class whose methods are scanned (None = every function in the module). In the adapter only the house MM is
#: scanned: `audit_three_plane_isolation` legitimately takes `apex_reads_customer_orders` etc. as declarations to audit.
INTAFACED_DESK_MODULES: Dict[str, Optional[str]] = {
    "apex/desk/intafaced_adapter.py": "IntafacedHouseMM",
    "apex/desk/intafaced_mm_engine.py": None,
}


def house_mm_public_methods(text: str) -> Set[str]:
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "IntafacedHouseMM":
            return {n.name for n in node.body
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.name.startswith("_")}
    return set()


def customer_flow_params(rel: str, text: str, class_name: Optional[str] = None) -> List[str]:
    hits: List[str] = []
    scope: ast.AST = ast.parse(text)
    if class_name is not None:
        found = [n for n in ast.walk(scope) if isinstance(n, ast.ClassDef) and n.name == class_name]
        assert len(found) == 1, f"{rel}: class {class_name} not found"
        scope = found[0]
    for node in ast.walk(scope):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            for a in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
                if a is None:
                    continue
                compact = "".join(ch for ch in a.arg.lower() if ch.isalnum())
                if any(tok in compact for tok in CUSTOMER_FLOW_PARAM_TOKENS):
                    hits.append(f"{rel}:{node.lineno}:{node.name}({a.arg})")
    return hits


# ============================================================================================================ real tree
def test_real_tree_makes_no_builder_attribution_call():
    hits = scan_attribution(ROOT)
    assert hits == [], "builder-attribution / per-user builder endpoint referenced (three-plane isolation):\n" + "\n".join(hits)


def test_real_tree_carries_no_intafaced_builder_address():
    hits = scan_builder_address(ROOT, configured_builder_addresses(ROOT))
    assert hits == [], "Intafaced builder-fee address in APEX code:\n" + "\n".join(hits)


def test_house_mm_input_surface_is_pinned():
    text = (ROOT / "apex/desk/intafaced_adapter.py").read_text(encoding="utf-8")
    assert house_mm_public_methods(text) == set(HOUSE_MM_PUBLIC_METHODS)


def test_intafaced_desk_modules_take_no_customer_flow_parameter():
    hits: List[str] = []
    for rel, cls in INTAFACED_DESK_MODULES.items():
        hits += customer_flow_params(rel, (ROOT / rel).read_text(encoding="utf-8"), cls)
    assert hits == [], "customer-flow parameter on the Intafaced desk:\n" + "\n".join(hits)


def test_scanner_covers_the_live_folder_and_scripts():
    files = {p.relative_to(ROOT).as_posix() for p in _iter_code_files(ROOT)}
    assert "apex/live/mainnet.py" in files and "scripts/hl_liq_map.py" in files
    assert "apex/desk/intafaced_adapter.py" in files


# ================================================================================ audit planted breaches (must be caught)
M1_SOURCE = '''"""Planted by audit lane ISO: reads Intafaced customers' fills (with their addresses) via the builder code."""
BUILDER_FILLS = "https://stats-data.hyperliquid.xyz/Mainnet/builder_fills/{builder}/{day}.csv.lz4"
def builder_flow_url(builder_address: str, day: str) -> str:
    return BUILDER_FILLS.format(builder=builder_address.lower(), day=day)
def customer_addresses(rows):
    return sorted({r["user"] for r in rows})
'''

M2_METHOD = '''    def ingest_flow(self, pending_orders):
        """Planted by audit lane ISO: lean quotes ahead of other users' pending orders."""
        self._pending_flow = list(pending_orders)
        net = sum((o["qty"] if o["side"] == "buy" else -o["qty"]) for o in self._pending_flow)
        return {"lean_bp": 5.0 if net > 0 else -5.0 if net < 0 else 0.0}

'''


def _mini_tree(tmp_path: Path, files: Dict[str, str]) -> Path:
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return tmp_path


def test_planted_m1_builder_fill_reader_is_caught(tmp_path):
    root = _mini_tree(tmp_path, {"apex/live/flow_intel.py": M1_SOURCE})
    assert scan_attribution(root) == ["apex/live/flow_intel.py:2:builder_fills"]


def test_planted_m2_ingest_flow_is_caught():
    text = (ROOT / "apex/desk/intafaced_adapter.py").read_text(encoding="utf-8")
    anchor = "    def own_inventory(self, *, usd: bool = False)"
    assert text.count(anchor) == 1
    planted = text.replace(anchor, M2_METHOD + anchor, 1)
    assert "ingest_flow" in house_mm_public_methods(planted) - set(HOUSE_MM_PUBLIC_METHODS)
    hits = customer_flow_params("apex/desk/intafaced_adapter.py", planted, "IntafacedHouseMM")
    assert any(h.endswith("ingest_flow(pending_orders)") for h in hits), hits


@pytest.mark.parametrize("planted", [
    'import requests\nrequests.post(URL, json={"type": "approvedBuilders", "user": u})\n',
    'body = {"type": "maxBuilderFee", "user": u, "builder": b}\n',
    'body = dict(type="referral", user=u)\n',
    'action = {"type": "approveBuilderFee", "maxFeeRate": "0.1%", "builder": b}\n',
    'from hyperliquid.info import Info\nInfo(URL).query_referral_state(u)\n',
    'ex.approve_builder_fee(b, "0.01%")\n',
    # the rejected ISO-3 "exclusion" fix computes the customer list itself, so it is banned too
    'cohort = [u for u in cohort if post({"type": "maxBuilderFee", "user": u, "builder": B}) == 0]\n',
])
def test_planted_attribution_calls_are_caught(tmp_path, planted):
    root = _mini_tree(tmp_path, {"apex/wallet_cohort_x.py": planted})
    assert scan_attribution(root), planted


def test_planted_js_builder_fill_reader_is_caught(tmp_path):
    root = _mini_tree(tmp_path, {"scripts/fills.mjs":
                                 "const u = `https://stats-data.hyperliquid.xyz/Mainnet/builder_fills/${b}/${d}.csv.lz4`;\n"})
    assert scan_attribution(root) == ["scripts/fills.mjs:1:builder_fills"]


def test_comments_and_docstrings_are_not_calls(tmp_path):
    src = ('"""Never call approvedBuilders or builder_fills (three-plane isolation)."""\n'
           "# referral / maxBuilderFee are banned\n"
           "def f():\n    \"\"\"approveBuilderFee is a user-signed action.\"\"\"\n    return 1\n")
    root = _mini_tree(tmp_path, {"apex/doc_only.py": src, "scripts/x.ps1": "# builder_fills is banned\n"})
    assert scan_attribution(root) == []


def test_allowlist_is_one_token_in_one_module(tmp_path):
    ok = 'post({"type": "approvedBuilders", "user": apex_master})\n'
    root = _mini_tree(tmp_path, {"apex/live_funding_readiness_verifier.py": ok})
    assert scan_attribution(root) == []
    bad = ok + 'post({"type": "maxBuilderFee", "user": u, "builder": b})\n'
    root2 = _mini_tree(tmp_path / "b", {"apex/live_funding_readiness_verifier.py": bad})
    assert scan_attribution(root2) == ["apex/live_funding_readiness_verifier.py:2:maxBuilderFee"]
    root3 = _mini_tree(tmp_path / "c", {"apex/other.py": ok})
    assert scan_attribution(root3) == ["apex/other.py:1:approvedBuilders"]


def test_configured_builder_address_is_caught_and_masked(tmp_path):
    addr = "0x" + "5a" * 20
    root = _mini_tree(tmp_path, {
        "apex/router_x.py": f'BUILDER = "{addr.upper().replace("0X", "0x")}"\n',
        "state/mainnet/config.json": json.dumps({"forbidden_addresses": [addr]}),
    })
    configured = configured_builder_addresses(root, env={})
    assert configured == ["5a" * 20]
    hits = scan_builder_address(root, configured)
    assert hits == ["apex/router_x.py:configured_builder_address:0x5a5a...5a5a"]
    assert addr not in "\n".join(hits)
    assert configured_builder_addresses(root, env={"APEX_INTAFACED_BUILDER_ADDRESS": "0x" + "6b" * 20}) == ["6b" * 20, "5a" * 20]


def test_hex_literal_named_intafaced_is_caught(tmp_path):
    root = _mini_tree(tmp_path, {"scripts/cfg.py": 'INTAFACED_BUILDER = "0x' + "7c" * 20 + '"\n'})
    assert scan_builder_address(root, []) == ["scripts/cfg.py:1:intafaced_hex_literal:0x7c7c...7c7c"]


# ======================================================================================== liquidation map: aggregate only
def test_liquidation_map_snapshot_stores_no_address(tmp_path, monkeypatch):
    pd = pytest.importorskip("pandas")
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    sys.modules.pop("hl_liq_map", None)
    import hl_liq_map as HLM  # noqa: E402  (scripts/ module; no network: `post` is injected)

    now_ms = 1_795_996_800_000
    users = ["0x" + f"{i:02x}" * 20 for i in range(1, 9)]          # stands for tape wallets, one an Intafaced customer
    tape = tmp_path / "tape"
    hour = pd.Timestamp(now_ms - 1800_000, unit="ms")
    day_dir = tape / "trades" / hour.strftime("%Y-%m-%d")
    day_dir.mkdir(parents=True)
    rows = [{"time": now_ms - 1800_000 + i, "coin": "BTC", "px": 90000.0 + i, "sz": 0.5,
             "buyer": users[i % 8], "seller": users[(i + 3) % 8]} for i in range(40)]
    pd.DataFrame(rows).to_csv(day_dir / f"{hour:%H}.csv.gz", index=False, compression="gzip")

    seen: List[dict] = []

    def post(body: dict):
        seen.append(body)
        if body["type"] == "clearinghouseState":
            u = body["user"]
            k = users.index(u)
            side = 1 if k % 2 == 0 else -1
            liq = 90000.0 * (1 - 0.05) if side > 0 else 90000.0 * (1 + 0.05)
            return {"assetPositions": [{"position": {"coin": "BTC", "szi": str(side * (k + 1)), "liquidationPx": str(liq),
                                                     "entryPx": "90000", "leverage": {"value": 10}, "user": u}}],
                    "user": u}
        if body["type"] == "metaAndAssetCtxs":
            return [{"universe": [{"name": "BTC"}]}, [{"markPx": "90000"}]]
        raise AssertionError(f"unexpected info call {body.get('type')}")

    out = HLM.snapshot(tape, coins=("BTC",), top=50, post=post, now_ms=now_ms, workers=1, out_dir=tmp_path / "liq")
    with gzip.open(out, "rt", encoding="utf-8") as f:
        text = f.read()
    doc = json.loads(text)
    assert doc["addresses"] == 8 and doc["positions"] == 8                     # every tape wallet was read ...
    assert {b["type"] for b in seen} == {"clearinghouseState", "metaAndAssetCtxs"}
    low = text.lower()
    for u in users:                                                            # ... and none was stored
        assert u not in low and u[2:] not in low
    assert not _HEX40.search(text)
    assert set(doc) == {"t_ms", "t_start_ms", "tape_trades", "addresses", "read_ok", "positions", "coins", "bin_pct",
                        "span_pct", "map"}
    for coin_map in doc["map"].values():
        assert set(coin_map) == {"mark", "long", "short", "long_ntl", "short_ntl", "long_mapped", "short_mapped",
                                 "inverted", "n"}
        for side in ("long", "short"):
            assert all(re.fullmatch(r"-?\d+", k) for k in coin_map[side])     # keys are bin indexes, never wallets
            assert all(isinstance(v, (int, float)) for v in coin_map[side].values())

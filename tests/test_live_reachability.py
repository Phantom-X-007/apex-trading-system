"""Mechanical AST proof of the Lab vs. Live execution boundary.

Derives live reachability directly from the Python import graph starting at the
real exchange execution entry points (`apex/live/mainnet.py` and
`apex/live/stack_testnet.py`) rather than trusting agent-authored prose tags.

Fails immediately when:
  1. Any offline research strategy (`apex/strategies/*`), options module
     (`apex/options/*`), or offline OMS twin silently enters the live import graph.
  2. Any unreachable module declares top-level `LIVE_ORDER_CAPABLE = True`.
  3. Any live-reachable module claims top-level `LIVE_ORDER_CAPABLE = False`
     or `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`.
"""
from __future__ import annotations

import ast
from pathlib import Path
from typing import Dict, Iterable, Optional, Set, Tuple

ROOT = Path(__file__).resolve().parents[1]

LIVE_ENTRY_POINTS: Tuple[str, ...] = (
    "apex/live/mainnet.py",
    "apex/live/stack_testnet.py",
)

CORE_LIVE_MODULES: Tuple[str, ...] = (
    "apex/live/mainnet.py",
    "apex/live/stack_testnet.py",
    "apex/live/stack_exec.py",
    "apex/live/hl_core_exec.py",
    "apex/live/order_gate.py",
    "apex/live/inflight.py",
    "apex/live/reconcile.py",
    "apex/live/exch_stops.py",
    "apex/live/dynamic.py",
    "apex/live/restart_on_boot.py",
    "apex/ratelimit.py",
    "apex/risk_guardrails.py",
    "apex/fsutil.py",
)

OFFLINE_ONLY_PREFIXES: Tuple[str, ...] = (
    "apex/strategies/",
    "apex/options/",
)

OFFLINE_OMS_TWINS: frozenset[str] = frozenset({
    "apex/ops_reconcile.py",
    "apex/desk/external_settlement_reconciler.py",
    "apex/desk/ws_order_lifecycle_mirror.py",
    "apex/desk/priority_ratelimit_governor.py",
    "apex/desk/cex_adapters.py",
    "apex/desk/intafaced_adapter.py",
    "apex/desk/venue_spine.py",
})


def _resolve_module(root: Path, mod_name: str) -> Optional[str]:
    parts = [p for p in mod_name.split(".") if p]
    if not parts or parts[0] != "apex":
        return None
    py_path = root.joinpath(*parts).with_suffix(".py")
    if py_path.is_file():
        return py_path.relative_to(root).as_posix()
    pkg_init = root.joinpath(*parts, "__init__.py")
    if pkg_init.is_file():
        return pkg_init.relative_to(root).as_posix()
    return None


def _parse_source(root: Path, rel_path: str, overrides: Optional[Dict[str, str]] = None) -> Optional[ast.Module]:
    if overrides and rel_path in overrides:
        src = overrides[rel_path]
    else:
        p = root / rel_path
        if not p.is_file():
            return None
        src = p.read_text(encoding="utf-8", errors="replace")
    return ast.parse(src, filename=rel_path)


def _direct_apex_imports(root: Path, rel_path: str, overrides: Optional[Dict[str, str]] = None) -> Set[str]:
    tree = _parse_source(root, rel_path, overrides=overrides)
    if tree is None:
        return set()
    out: Set[str] = set()
    pkg = rel_path[:-3].split("/")[:-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("apex"):
                    resolved = _resolve_module(root, alias.name)
                    if resolved:
                        out.add(resolved)
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                base = pkg[: max(0, len(pkg) - node.level + 1)]
                mod = ".".join(base + ([node.module] if node.module else []))
            else:
                mod = node.module or ""
            if mod.startswith("apex"):
                resolved = _resolve_module(root, mod)
                if resolved:
                    out.add(resolved)
                for alias in node.names:
                    sub = _resolve_module(root, f"{mod}.{alias.name}")
                    if sub:
                        out.add(sub)
    return out


def compute_live_reachable(
    root: Path = ROOT,
    entries: Iterable[str] = LIVE_ENTRY_POINTS,
    overrides: Optional[Dict[str, str]] = None,
) -> Set[str]:
    seen: Set[str] = set()
    queue = list(entries)
    while queue:
        cur = queue.pop()
        if cur in seen:
            continue
        seen.add(cur)
        for nxt in _direct_apex_imports(root, cur, overrides=overrides):
            if nxt not in seen:
                queue.append(nxt)
    return seen


def _top_level_flags(tree: ast.Module) -> Tuple[Optional[bool], Optional[str]]:
    live_cap: Optional[bool] = None
    exec_mode: Optional[str] = None
    for stmt in tree.body:
        names = []
        val = None
        if isinstance(stmt, ast.Assign):
            names = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
            val = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            names = [stmt.target.id]
            val = stmt.value
        for name in names:
            low = name.lower()
            if low == "live_order_capable" and isinstance(val, ast.Constant) and isinstance(val.value, bool):
                live_cap = val.value
            elif low == "execution_mode" and isinstance(val, ast.Constant) and isinstance(val.value, str):
                exec_mode = val.value
    return live_cap, exec_mode


def audit_live_lab_boundary(
    root: Path = ROOT,
    overrides: Optional[Dict[str, str]] = None,
) -> list[str]:
    reachable = compute_live_reachable(root, overrides=overrides)
    violations: list[str] = []

    for mod in sorted(reachable):
        if mod.startswith(OFFLINE_ONLY_PREFIXES) or mod in OFFLINE_OMS_TWINS:
            violations.append(f"OFFLINE_LEAK_INTO_LIVE: {mod} is reachable from {list(LIVE_ENTRY_POINTS)}")

    all_apex = sorted(p.relative_to(root).as_posix() for p in (root / "apex").rglob("*.py"))
    for rel in all_apex:
        tree = _parse_source(root, rel, overrides=overrides)
        if tree is None:
            continue
        live_cap, exec_mode = _top_level_flags(tree)
        if live_cap is True and rel not in reachable:
            violations.append(
                f"FALSE_LIVE_CLAIM: {rel} sets LIVE_ORDER_CAPABLE=True but is NOT reachable from live entry points"
            )
        if rel in reachable and (live_cap is False or exec_mode == "PAPER_SHADOW_ONLY"):
            violations.append(
                f"MISLABELED_LIVE_MODULE: {rel} is live-reachable but claims PAPER_SHADOW_ONLY / LIVE_ORDER_CAPABLE=False"
            )

    return violations


def test_core_live_modules_are_reachable_from_live_entry_points():
    reachable = compute_live_reachable(ROOT)
    missing = [m for m in CORE_LIVE_MODULES if m not in reachable]
    assert missing == [], f"Expected live-path core modules to be reachable: {missing}"


def test_repo_live_lab_boundary_has_zero_violations():
    violations = audit_live_lab_boundary(ROOT)
    assert violations == [], "Live/Lab boundary violations:\n" + "\n".join(violations)


def test_mutation_catches_unreachable_module_claiming_live():
    # Pick any real offline strategy file on disk
    strat_files = sorted((ROOT / "apex" / "strategies").glob("*.py"))
    assert strat_files, "Expected offline strategy modules under apex/strategies/"
    target = strat_files[0].relative_to(ROOT).as_posix()
    violations = audit_live_lab_boundary(ROOT, overrides={target: "LIVE_ORDER_CAPABLE = True\n"})
    assert any(v.startswith(f"FALSE_LIVE_CLAIM: {target}") for v in violations), violations


def test_mutation_catches_live_module_claiming_paper_or_importing_offline():
    # 1. Live-reachable module falsely claiming PAPER_SHADOW_ONLY
    v1 = audit_live_lab_boundary(
        ROOT,
        overrides={"apex/live/order_gate.py": 'EXECUTION_MODE = "PAPER_SHADOW_ONLY"\nLIVE_ORDER_CAPABLE = False\n'},
    )
    assert any(v.startswith("MISLABELED_LIVE_MODULE: apex/live/order_gate.py") for v in v1), v1

    # 2. Live-reachable module importing an offline OMS twin
    v2 = audit_live_lab_boundary(
        ROOT,
        overrides={"apex/live/order_gate.py": "import apex.ops_reconcile\n"},
    )
    assert any(v.startswith("OFFLINE_LEAK_INTO_LIVE: apex/ops_reconcile.py") for v in v2), v2

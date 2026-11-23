"""Lockstep enforcement for firm-wide trial count (`apex/trials.py:REGISTRY_TRIALS`).

Prevents DSR deflation drift: no module under `apex/` (other than `apex/trials.py` itself)
may hardcode a module-level integer literal for `*TRIALS*` (e.g. `FIRM_REGISTRY_TRIALS = 320`
or `DEFAULT_FIRM_TRIALS = 320`). Every consumer MUST import `REGISTRY_TRIALS` from `apex.trials`.
"""
from __future__ import annotations

import ast
from pathlib import Path

from apex.trials import REGISTRY_TRIALS

REPO_ROOT = Path(__file__).resolve().parents[1]
APEX_DIR = REPO_ROOT / "apex"


def _is_trial_constant_name(name: str) -> bool:
    u = name.upper()
    return (
        "TRIALS" in u
        and u == name
        and not u.startswith("_")
        and u not in {"MIN_TRIALS", "MAX_TRIALS", "DEFAULT_MIN_TRIALS"}
    )


def _is_hardcoded_int_literal(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int)
        and not isinstance(node.value, bool)
        and node.value >= 50
    )


def test_no_hardcoded_firm_trial_count_literals_outside_trials_py() -> None:
    violations: list[str] = []
    for path in sorted(APEX_DIR.rglob("*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel == "apex/trials.py":
            continue
        src = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src, filename=rel)
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and _is_trial_constant_name(tgt.id):
                        if _is_hardcoded_int_literal(node.value):
                            violations.append(f"{rel}:{node.lineno}: {tgt.id} = {node.value.value}")
            elif isinstance(node, ast.AnnAssign):
                if isinstance(node.target, ast.Name) and _is_trial_constant_name(node.target.id):
                    if node.value is not None and _is_hardcoded_int_literal(node.value):
                        violations.append(f"{rel}:{node.lineno}: {node.target.id} = {node.value.value}")

    assert violations == [], (
        "Hardcoded firm trial-count literal(s) found outside apex/trials.py — "
        "import `REGISTRY_TRIALS` from `apex.trials` instead:\n  " + "\n  ".join(violations)
    )


def test_key_consumers_resolve_live_registry_trials() -> None:
    from apex.fund import benchmark_certifier as bc
    from apex.fund import omni_market_unified_stack as om
    from apex.fund import auto_graduation_pipeline as agp
    from apex.strategies import regime_meta_allocator as rma

    assert bc.DEFAULT_FIRM_TRIALS == REGISTRY_TRIALS
    assert om.FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS
    assert agp.FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS
    assert rma.DEFAULT_FIRM_TRIALS == REGISTRY_TRIALS

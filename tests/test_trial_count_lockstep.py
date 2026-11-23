"""Lockstep enforcement for firm-wide trial count (`apex/trials.py:REGISTRY_TRIALS`).

Prevents DSR deflation drift: no module under `apex/` (other than `apex/trials.py` itself)
may hardcode an integer or float literal >= 50 for `*TRIALS*` (e.g. `FIRM_REGISTRY_TRIALS = 320`,
`_FIRM_TRIALS = 320`, `DEFAULT_FIRM_TRIALS = 320.0`, class attributes, or conditional assignments).
Every consumer MUST import `REGISTRY_TRIALS` from `apex.trials`.
"""
from __future__ import annotations

import ast
from pathlib import Path

from apex.trials import REGISTRY_TRIALS

REPO_ROOT = Path(__file__).resolve().parents[1]
APEX_DIR = REPO_ROOT / "apex"

_ALLOWED_TRIAL_NAMES = frozenset({"MIN_TRIALS", "MAX_TRIALS", "DEFAULT_MIN_TRIALS"})


def _is_trial_constant_name(name: str) -> bool:
    core = name.lstrip("_")
    if not core:
        return False
    u = core.upper()
    return "TRIALS" in u and u == core and u not in _ALLOWED_TRIAL_NAMES


def _is_hardcoded_numeric_literal(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        val = node.value
        if isinstance(val, bool):
            return False
        if isinstance(val, (int, float)) and float(val) >= 50.0:
            return True
    return False


def scan_source_for_hardcoded_trials(src: str, filename: str = "<memory>") -> list[str]:
    """AST-walk all scopes (module, class, conditional, function) for hardcoded *TRIALS* literals."""
    tree = ast.parse(src, filename=filename)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            if _is_hardcoded_numeric_literal(node.value):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and _is_trial_constant_name(tgt.id):
                        violations.append(f"{filename}:{node.lineno}: {tgt.id} = {node.value.value}")
                    elif isinstance(tgt, ast.Attribute) and _is_trial_constant_name(tgt.attr):
                        violations.append(f"{filename}:{node.lineno}: {tgt.attr} = {node.value.value}")
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None and _is_hardcoded_numeric_literal(node.value):
                tgt = node.target
                if isinstance(tgt, ast.Name) and _is_trial_constant_name(tgt.id):
                    violations.append(f"{filename}:{node.lineno}: {tgt.id} = {node.value.value}")
                elif isinstance(tgt, ast.Attribute) and _is_trial_constant_name(tgt.attr):
                    violations.append(f"{filename}:{node.lineno}: {tgt.attr} = {node.value.value}")
    return violations


def test_no_hardcoded_firm_trial_count_literals_outside_trials_py() -> None:
    violations: list[str] = []
    for path in sorted(APEX_DIR.rglob("*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel == "apex/trials.py":
            continue
        src = path.read_text(encoding="utf-8", errors="replace")
        violations.extend(scan_source_for_hardcoded_trials(src, filename=rel))

    assert violations == [], (
        "Hardcoded firm trial-count literal(s) found outside apex/trials.py — "
        "import `REGISTRY_TRIALS` from `apex.trials` instead:\n  " + "\n  ".join(violations)
    )


def test_scanner_catches_private_class_conditional_and_float_literals() -> None:
    samples = [
        "FIRM_TRIALS = 320\n",
        "FIRM_TRIALS: int = 320\n",
        "_FIRM_TRIALS = 320\n",
        "FIRM_TRIALS = 320.0\n",
        "class Cfg:\n    REGISTRY_TRIALS = 320\n",
        "if True:\n    DEFAULT_FIRM_TRIALS = 320\n",
    ]
    for sample in samples:
        hits = scan_source_for_hardcoded_trials(sample)
        assert hits, f"Scanner failed to catch hardcoded literal in:\n{sample}"

    # Importing REGISTRY_TRIALS or setting MIN_TRIALS = 50 must pass cleanly
    assert scan_source_for_hardcoded_trials("from apex.trials import REGISTRY_TRIALS\nFIRM_TRIALS = REGISTRY_TRIALS\n") == []
    assert scan_source_for_hardcoded_trials("MIN_TRIALS = 50\n") == []


def test_key_consumers_resolve_live_registry_trials() -> None:
    from apex.fund import benchmark_certifier as bc
    from apex.fund import market_regime_specialist_matrix as msm
    from apex.fund import omni_market_unified_stack as om
    from apex.fund import auto_graduation_pipeline as agp
    from apex.strategies import regime_meta_allocator as rma

    assert bc.DEFAULT_FIRM_TRIALS == REGISTRY_TRIALS
    assert msm.FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS
    assert om.FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS
    assert agp.FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS
    assert rma.DEFAULT_FIRM_TRIALS == REGISTRY_TRIALS

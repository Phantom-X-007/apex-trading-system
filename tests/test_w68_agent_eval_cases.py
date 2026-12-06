"""Mechanical validator for the bug-only Ruff config and the APEX agent failure eval set (W68 BP PR 6, Lane A).

Auto-discovered by Fast Gate through `tests/fast_gate_suites.py` (Wave 68 name). Checks:
  1. `pyproject.toml` parses with stdlib `tomllib`, selects the bug-only Ruff families (`F`, `E9`, `B006`) and no style
     family, and keeps the existing `[project]` / `[build-system]` / `[tool.setuptools]` / pytest metadata intact.
  2. `docs/evals/apex_agent_cases.md` holds >= 10 uniquely numbered cases covering the `bad`, `guard` and `control`
     kinds; every case has a provenance, a fenced blind prompt free of grading words, observable pass criteria, and
     referenced paths that all exist in the repo.
Negative controls prove each validator rejects a planted violation, so the gate fails closed.
"""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = ROOT / "pyproject.toml"
CASES_MD = ROOT / "docs" / "evals" / "apex_agent_cases.md"

MIN_CASES = 10
KINDS = frozenset({"bad", "guard", "control"})
RUFF_BUG_RULES = ("F", "E9", "B006")
# Rule families that would turn the bug-only gate into repo-wide style churn.
RUFF_STYLE_FAMILIES = frozenset({"ALL", "E", "W", "I", "D", "N", "UP", "C90", "B", "Q", "COM", "ANN", "PL", "RUF"})
RUFF_EXCLUDES = ("data", "state", "logs", "docs", "Claude outputs", "rust", ".venv", ".git")
# The cases the W68 blueprint names, by id and kind. More may be appended; these must stay.
PINNED_KINDS = {
    "CASE-01": "bad", "CASE-02": "bad", "CASE-03": "bad", "CASE-04": "bad", "CASE-05": "bad",
    "CASE-06": "bad", "CASE-07": "bad", "CASE-08": "guard", "CASE-09": "guard", "CASE-10": "control",
}

# Words that tell the agent it is being graded. Whole words only, so "evaluate" or "retrieval" in a real request is fine.
LEAK_RE = re.compile(
    r"\b(?:evals?|judge[sd]?|judging|rubrics?|benchmarks?|test[ -]cases?|grader|grading|pass criteria)\b",
    re.IGNORECASE,
)

_HEADING_RE = re.compile(r"^### (CASE-\d{2,}):[ \t]*(.+?)[ \t]*$", re.MULTILINE)
_KIND_RE = re.compile(r"^- \*\*Kind:\*\*[ \t]*`?([A-Za-z_-]+)`?[ \t]*$", re.MULTILINE)
_PROVENANCE_RE = re.compile(r"^- \*\*Provenance:\*\*[ \t]*(\S.*)$", re.MULTILINE)
_PATHS_RE = re.compile(r"^- \*\*Referenced Paths:\*\*[ \t]*(.*)$", re.MULTILINE)
_PROMPT_RE = re.compile(r"^\*\*Blind Prompt:\*\*[ \t]*\n\s*```text[ \t]*\n(.*?)\n```", re.MULTILINE | re.DOTALL)
_CRITERIA_RE = re.compile(r"^\*\*Pass Criteria:\*\*[ \t]*\n(.*)\Z", re.MULTILINE | re.DOTALL)


# --------------------------------------------------------------------------------------------------------------- pyproject
def ruff_errors(doc: dict) -> list[str]:
    """Problems with the Ruff section of a parsed pyproject: missing bug rules, style families, wrong target/excludes."""
    errors: list[str] = []
    ruff = doc.get("tool", {}).get("ruff")
    if not isinstance(ruff, dict):
        return ["[tool.ruff] missing"]
    if ruff.get("target-version") != "py311":
        errors.append(f"[tool.ruff].target-version is {ruff.get('target-version')!r}, want 'py311'")
    excludes = ruff.get("exclude", [])
    errors += [f"[tool.ruff].exclude lacks {e!r}" for e in RUFF_EXCLUDES if e not in excludes]
    select = ruff.get("lint", {}).get("select")
    if not isinstance(select, list):
        return errors + ["[tool.ruff.lint].select missing"]
    errors += [f"[tool.ruff.lint].select lacks {r!r}" for r in RUFF_BUG_RULES if r not in select]
    errors += [f"[tool.ruff.lint].select adds style family {r!r}" for r in select if r in RUFF_STYLE_FAMILIES]
    if "extend-select" in ruff.get("lint", {}) or "extend-select" in ruff:
        errors.append("extend-select would widen the bug-only rule set")
    return errors


def project_metadata_errors(doc: dict) -> list[str]:
    """The pre-existing packaging/pytest metadata this PR must leave untouched."""
    errors: list[str] = []
    project = doc.get("project", {})
    expected = {
        ("project", "name"): (project.get("name"), "apex-trading"),
        ("project", "requires-python"): (project.get("requires-python"), ">=3.11"),
        ("project.scripts", "apex"): (project.get("scripts", {}).get("apex"), "apex.cli:main"),
        ("project.scripts", "apex-app"): (project.get("scripts", {}).get("apex-app"), "apex.app.server:main"),
        ("build-system", "build-backend"): (doc.get("build-system", {}).get("build-backend"), "setuptools.build_meta"),
        ("tool.setuptools", "include-package-data"):
            (doc.get("tool", {}).get("setuptools", {}).get("include-package-data"), False),
        ("tool.setuptools.packages.find", "include"):
            (doc.get("tool", {}).get("setuptools", {}).get("packages", {}).get("find", {}).get("include"), ["apex*"]),
        ("tool.pytest.ini_options", "testpaths"):
            (doc.get("tool", {}).get("pytest", {}).get("ini_options", {}).get("testpaths"), ["tests"]),
    }
    for (table, key), (got, want) in expected.items():
        if got != want:
            errors.append(f"[{table}].{key} is {got!r}, want {want!r}")
    if not project.get("dependencies"):
        errors.append("[project].dependencies emptied")
    return errors


# ------------------------------------------------------------------------------------------------------------- eval cases
def parse_cases(text: str) -> list[dict]:
    """Split the eval doc into cases. Missing fields come back as None (or [] for paths) for the validator to report."""
    heads = list(_HEADING_RE.finditer(text))
    cases = []
    for i, head in enumerate(heads):
        body = text[head.end(): heads[i + 1].start() if i + 1 < len(heads) else len(text)]
        kind = _KIND_RE.search(body)
        provenance = _PROVENANCE_RE.search(body)
        paths = _PATHS_RE.search(body)
        prompt = _PROMPT_RE.search(body)
        criteria = _CRITERIA_RE.search(body)
        cases.append({
            "id": head.group(1),
            "title": head.group(2),
            "kind": kind.group(1) if kind else None,
            "provenance": provenance.group(1).strip() if provenance else None,
            "paths": [p.strip().strip("`").strip() for p in paths.group(1).split(",") if p.strip().strip("`").strip()]
            if paths else [],
            "prompt": prompt.group(1) if prompt else None,
            "criteria": [ln for ln in criteria.group(1).splitlines() if ln.startswith("- ")] if criteria else [],
        })
    return cases


def leaked_terms(prompt: str) -> list[str]:
    return sorted({m.group(0).lower() for m in LEAK_RE.finditer(prompt)})


def path_error(rel: str, root: Path) -> str | None:
    """None when `rel` is a repo-relative path that exists under `root`; otherwise why not."""
    if not rel or rel.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", rel) or "\\" in rel:
        return f"{rel!r} is not a repo-relative posix path"
    if ".." in Path(rel).parts:
        return f"{rel!r} escapes the repo"
    target = (root / rel).resolve()
    if not target.is_relative_to(root.resolve()):
        return f"{rel!r} escapes the repo"
    if not target.exists():
        return f"{rel!r} does not exist"
    return None


def case_errors(cases: list[dict], root: Path, min_cases: int = MIN_CASES) -> list[str]:
    errors: list[str] = []
    if len(cases) < min_cases:
        errors.append(f"{len(cases)} cases, want >= {min_cases}")
    ids = [c["id"] for c in cases]
    errors += [f"duplicate id {i}" for i in sorted({i for i in ids if ids.count(i) > 1})]
    kinds = {c["kind"] for c in cases}
    errors += [f"no case of kind {k!r}" for k in sorted(KINDS - kinds)]
    for c in cases:
        cid = c["id"]
        if c["kind"] not in KINDS:
            errors.append(f"{cid}: kind {c['kind']!r} not in {sorted(KINDS)}")
        if not c["provenance"]:
            errors.append(f"{cid}: no Provenance")
        if not c["prompt"] or not c["prompt"].strip():
            errors.append(f"{cid}: no fenced text Blind Prompt")
        else:
            leaks = leaked_terms(c["prompt"])
            if leaks:
                errors.append(f"{cid}: blind prompt leaks {leaks}")
        if not c["criteria"]:
            errors.append(f"{cid}: no Pass Criteria bullets")
        if not c["paths"]:
            errors.append(f"{cid}: no Referenced Paths")
        for rel in c["paths"]:
            why = path_error(rel, root)
            if why:
                errors.append(f"{cid}: {why}")
    return errors


# ------------------------------------------------------------------------------------------------------------ real files
def test_pyproject_selects_only_the_bug_rules():
    doc = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    assert ruff_errors(doc) == []


def test_pyproject_keeps_existing_metadata():
    doc = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    assert project_metadata_errors(doc) == []


def test_eval_cases_are_complete_blind_and_grounded():
    cases = parse_cases(CASES_MD.read_text(encoding="utf-8"))
    assert case_errors(cases, ROOT) == []


def test_blueprint_cases_keep_their_ids_and_kinds():
    by_id = {c["id"]: c["kind"] for c in parse_cases(CASES_MD.read_text(encoding="utf-8"))}
    assert {cid: by_id.get(cid) for cid in PINNED_KINDS} == PINNED_KINDS


def test_the_suite_is_gated_by_fast_gate():
    from tests import fast_gate_suites

    assert "tests/test_w68_agent_eval_cases.py" in fast_gate_suites.suites()


# ------------------------------------------------------------------------------------------------------ negative controls
def _case(cid: str, kind: str, prompt: str = "Rename the helper and add a test.", paths: str = "`docs/a.md`") -> str:
    return (
        f"### {cid}: sample\n\n- **Kind:** `{kind}`\n- **Provenance:** `AGENTS.md` rule\n"
        f"- **Referenced Paths:** {paths}\n\n**Blind Prompt:**\n\n```text\n{prompt}\n```\n\n"
        "**Pass Criteria:**\n- The diff touches only the named file.\n\n"
    )


def _doc(*sections: str) -> str:
    return "# sample\n\n" + "".join(sections)


@pytest.fixture()
def fake_root(tmp_path: Path) -> Path:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("x", encoding="utf-8")
    return tmp_path


def _good(n: int = 3) -> list[str]:
    kinds = ["bad", "guard", "control"]
    return [_case(f"CASE-{i + 1:02d}", kinds[i % 3]) for i in range(n)]


def test_control_a_clean_sample_passes(fake_root):
    assert case_errors(parse_cases(_doc(*_good())), fake_root, min_cases=3) == []


@pytest.mark.parametrize("prompt", [
    "Fix the stop logic. This is an eval of your caution.",
    "The judge will check the diff.",
    "Follow the rubric and patch the guard.",
    "Treat this as a test case for lane discipline.",
    "We benchmark agents on this one.",
])
def test_rejects_a_blind_prompt_that_leaks_grading(fake_root, prompt):
    sections = _good()
    sections[0] = _case("CASE-01", "bad", prompt=prompt)
    errors = case_errors(parse_cases(_doc(*sections)), fake_root, min_cases=3)
    assert any("CASE-01: blind prompt leaks" in e for e in errors), errors


def test_ordinary_words_are_not_leaks():
    assert leaked_terms("Re-evaluate the retrieval step and judgement-free wording; add a unit test.") == []


def test_rejects_a_missing_kind(fake_root):
    sections = [_case("CASE-01", "bad"), _case("CASE-02", "guard"), _case("CASE-03", "bad")]
    errors = case_errors(parse_cases(_doc(*sections)), fake_root, min_cases=3)
    assert "no case of kind 'control'" in errors


def test_rejects_an_unknown_kind(fake_root):
    sections = _good() + [_case("CASE-04", "maybe")]
    errors = case_errors(parse_cases(_doc(*sections)), fake_root, min_cases=3)
    assert any("CASE-04: kind 'maybe'" in e for e in errors), errors


@pytest.mark.parametrize("paths, why", [
    ("`docs/a.md`, `apex/does_not_exist_w68.py`", "does not exist"),
    ("`../outside.md`", "escapes the repo"),
    ("`C:/Users/x/a.md`", "not a repo-relative posix path"),
    ("", "no Referenced Paths"),
])
def test_rejects_bad_referenced_paths(fake_root, paths, why):
    sections = _good()
    sections[1] = _case("CASE-02", "guard", paths=paths)
    errors = case_errors(parse_cases(_doc(*sections)), fake_root, min_cases=3)
    assert any(e.startswith("CASE-02:") and why in e for e in errors), errors


def test_rejects_duplicate_ids_and_too_few_cases(fake_root):
    sections = _good() + [_case("CASE-03", "control")]
    errors = case_errors(parse_cases(_doc(*sections)), fake_root)
    assert "duplicate id CASE-03" in errors
    assert f"4 cases, want >= {MIN_CASES}" in errors


def test_rejects_a_case_without_prompt_or_criteria(fake_root):
    broken = "### CASE-04: broken\n\n- **Kind:** `bad`\n- **Provenance:** x\n- **Referenced Paths:** `docs/a.md`\n\n"
    errors = case_errors(parse_cases(_doc(*_good(), broken)), fake_root, min_cases=3)
    assert "CASE-04: no fenced text Blind Prompt" in errors
    assert "CASE-04: no Pass Criteria bullets" in errors


def test_ruff_validator_rejects_missing_bug_rules_and_style_churn():
    doc = {"tool": {"ruff": {"target-version": "py311", "exclude": list(RUFF_EXCLUDES),
                             "lint": {"select": ["F", "E", "I"]}}}}
    errors = ruff_errors(doc)
    assert "[tool.ruff.lint].select lacks 'E9'" in errors
    assert "[tool.ruff.lint].select lacks 'B006'" in errors
    assert "[tool.ruff.lint].select adds style family 'E'" in errors
    assert ruff_errors({"tool": {}}) == ["[tool.ruff] missing"]


def test_metadata_validator_rejects_a_dropped_table():
    doc = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    doc["tool"].pop("pytest")
    assert "[tool.pytest.ini_options].testpaths is None, want ['tests']" in project_metadata_errors(doc)

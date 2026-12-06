"""Contract tests for scripts/verify.ps1, the local mirror of the CI Fast Gate.

Static checks run on every OS (Linux CI included): the -Suite ValidateSet, the -Suite gate checks and their parity with the
fast-gate job of .github/workflows/tests.yml (bot dirs, node suite dirs, doctor verdict allowlist), the new parameters, and no
POSIX `&&` / `||` command chains (Windows PowerShell 5.1 has neither). When a PowerShell is on PATH the script is also parsed with
the PowerShell AST parser (zero parse errors), and on Windows two cheap behaviours are run.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "verify.ps1"
WORKFLOW = ROOT / ".github" / "workflows" / "tests.yml"


def _text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def _code_lines() -> list[str]:
    """Non-comment lines: `<# ... #>` blocks and whole-line `#` comments removed."""
    text = re.sub(r"<#.*?#>", "", _text(), flags=re.S)
    return [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]


def _ps_array(name: str) -> list[str]:
    """The string items of a top-level `$Name = @( ... )` array in verify.ps1."""
    m = re.search(r"^\$" + re.escape(name) + r"\s*=\s*@\((.*?)\)", _text(), flags=re.S | re.M)
    assert m, f"verify.ps1 must define ${name} = @(...)"
    return re.findall(r'"([^"]+)"', m.group(1))


def _fast_gate_text() -> str:
    text = WORKFLOW.read_text(encoding="utf-8")
    return text[text.index("  fast-gate:"):text.index("  full-suite:")]


def _workflow_bot_dirs() -> list[str]:
    m = re.search(r"for bot in (.*?); do", _fast_gate_text(), flags=re.S)
    assert m, "tests.yml node step must loop `for bot in ...; do`"
    return m.group(1).replace("\\", " ").split()


def _workflow_doctor_allowlist() -> set[str]:
    m = re.search(r"case \"\$verdict\" in\s*\n\s*([A-Z_|]+)\)", _fast_gate_text())
    assert m, "tests.yml doctor step must keep its `case \"$verdict\" in` allowlist"
    return set(m.group(1).split("|"))


def _powershell() -> str | None:
    return shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")


# ---------------------------------------------------------------------------------------------------------- static contract


def test_suite_validateset_keeps_legacy_and_adds_gate_and_changed():
    m = re.search(r"\[ValidateSet\(([^)]*)\)\]\s*\[string\]\$Suite", _text())
    assert m, "-Suite must keep a ValidateSet"
    values = re.findall(r'"([^"]+)"', m.group(1))
    assert {"ui", "live", "all", "custom", "gate", "changed"} <= set(values)
    assert re.search(r"\[string\]\$Suite\s*=\s*\"ui\"", _text()), "default suite stays ui (backwards compatible)"


def test_parameters_are_backwards_compatible_and_new_ones_exist():
    text = _text()
    for switch in ("SkipNodeCheck", "SkipSecurityAudit", "FailFast", "RunRuff"):
        assert re.search(r"\[switch\]\$" + switch + r"\b", text), switch
    assert re.search(r"\[string\[\]\]\$Tests\s*=\s*@\(\)", text)
    assert re.search(r"\[string\]\$BaseRef\s*=\s*\"origin/feat/agent-desk\"", text)
    # -Tests without -Suite still means custom.
    assert 'ContainsKey("Suite")' in text and '$Suite = "custom"' in text


def test_strict_mode_and_no_posix_command_chains():
    text = _text()
    assert "Set-StrictMode -Version Latest" in text
    offenders = [ln.strip() for ln in _code_lines() if "&&" in ln or "||" in ln]
    assert offenders == [], f"Windows PowerShell 5.1 has no && / || operators: {offenders}"


def test_script_is_ascii_so_powershell_51_reads_it_without_a_bom():
    data = SCRIPT.read_bytes()
    assert all(b < 128 for b in data), "non-ASCII byte in verify.ps1 (PS 5.1 reads BOM-less files as ANSI)"


def test_gate_references_every_fast_gate_check():
    text = _text()
    required = [
        "scripts/check_lane_guard.py", "--working-tree",                       # (a) Two-Lane guard
        "apex.security_audit", '"--root", "."',                                # (b) security audit
        "mev_bot/verify_launch_lock.mjs",                                       # (c) launch-kit lock
        "node_modules\\ethers\\lib.esm\\index.js", "APEX_ETHERS_MODULE",        # (d) ethers for keepers_evm
        "*.test.mjs", '"--test"',
        "apex.full_app_readiness_doctor", '"--json", "--skip-audit"', "overall_verdict",   # (e) doctor
        '"--check"', "apex/app/static/sw.js", "apex/app/static/v2/",            # (f) JS syntax
        "tests/fast_gate_suites.py",                                            # (g) Wave 58+ discovery
        "ruff",                                                                 # (h) opt-in ruff
    ]
    missing = [r for r in required if r not in text]
    assert missing == [], missing
    for step in ("(a)", "(b)", "(c)", "(d)", "(e)", "(f)", "(g)", "(h)"):
        assert f'"{step} ' in text, f"gate step {step} missing"


def test_gate_bot_dirs_match_the_workflow_exactly():
    assert _ps_array("FastGateBotDirs") == _workflow_bot_dirs()
    assert len(_ps_array("FastGateBotDirs")) == 10


def test_gate_node_suite_dirs_match_the_workflow():
    dirs = _ps_array("FastGateNodeSuiteDirs")
    assert dirs == ["tests/node", "deploy/test"]
    gate = _fast_gate_text()
    for d in dirs:
        assert f"{d}/*.test.mjs" in gate


def test_gate_required_pytest_suites():
    assert _ps_array("GateRequiredPytest") == [
        "tests/test_lane_guard.py", "tests/test_live_reachability.py", "tests/test_fast_gate_coverage.py",
    ]
    assert _ps_array("ChangedAlwaysPytest") == ["tests/test_lane_guard.py", "tests/test_live_reachability.py"]
    for t in _ps_array("GateRequiredPytest"):
        assert (ROOT / t).is_file(), t


def test_doctor_verdict_allowlist_matches_workflow_and_fails_closed():
    allow = _ps_array("DoctorAllowedVerdicts")
    assert set(allow) == {"READY_DISARMED", "ATTENTION_NEEDED"} == _workflow_doctor_allowlist()
    assert "READY_ARMED" not in allow and "BLOCKED" not in allow
    text = _text()
    assert "$DoctorAllowedVerdicts -ccontains $verdict" in text      # case-sensitive membership
    assert "JSON unparseable (fail closed)" in text


def test_fail_closed_paths_exist():
    text = _text()
    for phrase in (
        "no *.test.mjs suites in",                    # empty bot / node suite dir
        "suites (fail closed)",                       # fast_gate_suites.py empty or non-zero
        "ruff not installed (fail closed)",
        "no tests pinned in the tests.yml fast-gate job (fail closed)",
        "missing test files (fail closed)",
        "step returned no status (fail closed)",
        "does not resolve",                           # unknown -BaseRef
    ):
        assert phrase in text, phrase


def test_changed_suite_collects_branch_working_tree_and_untracked_files():
    text = _text()
    assert '($BaseRef + "...HEAD")' in text
    assert '@("diff", "--name-only", "--no-renames", "-z", "HEAD")' in text
    assert '@("ls-files", "--others", "--exclude-standard", "-z")' in text
    assert "no direct matching test file" in text
    assert '"tests/test_" + $stem + ".py"' in text


def test_workflow_pinned_tests_parser_finds_the_fast_gate_lists():
    """verify.ps1 reads tests/test_*.py lines from the fast-gate job; the same regex must find the pinned suites."""
    pinned = re.findall(r"^\s+(tests/test_[A-Za-z0-9_]+\.py)\s*\\?\s*$", _fast_gate_text(), flags=re.M)
    assert "tests/test_lane_guard.py" in pinned and "tests/test_fast_gate_coverage.py" in pinned
    assert len(pinned) > 50


# ---------------------------------------------------------------------------------------------------------- PowerShell


@pytest.mark.skipif(_powershell() is None, reason="no PowerShell on PATH")
def test_powershell_ast_parses_with_zero_errors():
    ps = _powershell()
    cmd = (
        "$t = $null; $e = $null; "
        "[void][System.Management.Automation.Language.Parser]::ParseFile($env:VERIFY_PS1, [ref]$t, [ref]$e); "
        "foreach ($x in $e) { Write-Output ('ERR ' + $x.ToString()) }; Write-Output ('COUNT ' + @($e).Count)"
    )
    env = dict(os.environ, VERIFY_PS1=str(SCRIPT))
    res = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", cmd], capture_output=True, text=True,
                         env=env, timeout=120)
    assert res.returncode == 0, res.stderr
    assert "COUNT 0" in res.stdout, res.stdout


def _windows_powershell() -> str | None:
    if os.name != "nt":
        return None
    return shutil.which("powershell.exe")


@pytest.mark.skipif(_windows_powershell() is None, reason="Windows PowerShell 5.1 only")
def test_unknown_suite_is_rejected():
    res = subprocess.run([_windows_powershell(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT),
                          "-Suite", "bogus"], capture_output=True, text=True, cwd=ROOT, timeout=120)
    assert res.returncode != 0


@pytest.mark.skipif(_windows_powershell() is None, reason="Windows PowerShell 5.1 only")
def test_custom_suite_without_tests_exits_2():
    res = subprocess.run([_windows_powershell(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT),
                          "-Suite", "custom", "-SkipNodeCheck", "-SkipSecurityAudit"],
                         capture_output=True, text=True, cwd=ROOT, timeout=120)
    assert res.returncode == 2, res.stdout + res.stderr

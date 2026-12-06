#!/usr/bin/env python3
"""CI Lock #3 (Waves 17-46) executable local gate runner. Pure Lane A, read-only, zero live paths.

Why this exists. The GitHub token on the owner's PC lacks the `workflow` scope, so the CI Lock #3 step
cannot be pushed into `.github/workflows/tests.yml` yet (see `docs/pending/CI_LOCK_3_WORKFLOW_PATCH.md`).
Until the owner runs `gh auth refresh -s workflow` and a dedicated Lane B PR lands, this runner gives every
agent and the owner the same single command that the Fast Gate step will later run, so a Wave 17-46 break
is caught locally and the pin list lives in exactly one place. (Wave 46-C extended the pack to the Wave 44-46 suites and the
pinned MJS list to the Wave 44-A hot-path gates and runners plus deploy/tomorrow_golive_launch.mjs; the file name, the step ids
and the tier ids are unchanged so the pending workflow patch still applies.)

What it runs (each is a step id usable with `--only` / `--skip`):

  compile          python -W error::SyntaxWarning -m compileall -q apex scripts tests
  js_syntax        node --check on apex/app/static/sw.js and every apex/app/static/v2/*.js
  mjs_syntax       node --check on every tracked .mjs (outside mev_bot/ and node_modules/), and the pinned
                   Wave 41-C / 42-C hot-path modules, the Wave 44-A gates + runners and the Wave 46-A
                   deploy/tomorrow_golive_launch.mjs must exist
  security_audit   python -m apex.security_audit --root .   (must be 7/7 PASS, 0 violations)
  lane_guard       scripts/check_lane_guard.py --base BASE --head HEAD   (only when --base is supplied)
  node_soak        node deploy/soak_all_bots.mjs --run-tests --json   (468/468 + 37/37 + 28/28 minimums)
  pytest_pack      the curated Wave 17-46 Core Regression Pack, PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
  worktree_unchanged   `git status` is identical before and after (the runner itself mutates nothing)

Modes: `--quick-static` (compile + JS + MJS + audit [+ lane guard]; no pytest, no soak), `--fast` (pack limited
to anchors and Waves 35-46), `--include-playwright` (also run the headless-browser tests; skipped by default so
the result matches CI, where no browser is installed), `--list-suites` (print the resolved pack and exit),
`--json` (one machine-readable document on stdout, no host paths).

Crash resilience. The pack runs in batches of `--batch-size` suites (default 10), one pytest process each, because a
long single process on the owner's PC has died with a native access violation (exit code 3221225477) in numpy code
on a test that passes alone. A batch whose pytest process dies that way (any exit code outside pytest's own 0-5) is
re-run up to `--crash-retries` times (default 1); every retry is listed under `crash_events` with the test that was
running, so a flaky machine is visible and never silently green. A real test failure (exit 1) is never retried, and a
crash that repeats fails the gate. CI uses `--batch-size 0` (one process, with xdist).

Safety. Nothing here signs, sends, arms or reads a key. `APEX_DEPLOY_ARMED` and `APEX_MEV_LIVE_ARMED` are
forced to `0` in every child process, `PYTHONMALLOC` is removed from child environments (CPython 3.13 must not
run with `PYTHONMALLOC=malloc`), bytecode goes to a throw-away directory, and the pytest cache provider is off.
No module under `apex.live` is imported: children are started as separate processes.

Exit codes: 0 every executed step passed; 1 a step failed (or a pinned suite is missing); 2 bad usage.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

SCHEMA = "apex.ci_lock3_gate.v1"
GATE_NAME = "CI Lock #3 (Waves 17-46)"
PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False

REPO_ROOT = Path(__file__).resolve().parents[1]

# ---------------------------------------------------------------------------------------------------------
# Step ids
# ---------------------------------------------------------------------------------------------------------
STEP_COMPILE = "compile"
STEP_JS = "js_syntax"
STEP_MJS = "mjs_syntax"
STEP_AUDIT = "security_audit"
STEP_LANE = "lane_guard"
STEP_SOAK = "node_soak"
STEP_PYTEST = "pytest_pack"
STEP_CLEAN = "worktree_unchanged"
ALL_STEPS: Tuple[str, ...] = (
    STEP_COMPILE, STEP_JS, STEP_MJS, STEP_AUDIT, STEP_LANE, STEP_SOAK, STEP_PYTEST, STEP_CLEAN,
)
QUICK_STATIC_STEPS: Tuple[str, ...] = (STEP_COMPILE, STEP_JS, STEP_MJS, STEP_AUDIT, STEP_LANE, STEP_CLEAN)

PASS, FAIL, SKIPPED, ERROR = "PASS", "FAIL", "SKIPPED", "ERROR"

# ---------------------------------------------------------------------------------------------------------
# Pinned inputs (the single source of truth for what CI Lock #3 covers)
# ---------------------------------------------------------------------------------------------------------
COMPILE_DIRS: Tuple[str, ...] = ("apex", "scripts", "tests")
SW_JS = "apex/app/static/sw.js"
V2_JS_DIR = "apex/app/static/v2"
MJS_EXCLUDED_DIRS = frozenset({"node_modules", ".git", ".venv", "venv", "mev_bot", "__pycache__"})

# Wave 41-C (six Node hot-path modules + multi-region orchestrator) and Wave 42-C (runner wiring + soak harness).
WAVE_41C_42C_MJS: Tuple[str, ...] = (
    "sol_jito_bot/alt_shredstream_adapter.mjs",
    "sui_mev_bot/gas_coin_pool_n16.mjs",
    "hypercore_evm_arb/corewriter_async_buffer.mjs",
    "keepers_evm/flashblocks_timeboost_router.mjs",
    "meme_jito_bot/h1_h2_wash_bundler_shield.mjs",
    "deploy/multiregion_vps_orchestrator.mjs",
    "sol_jito_bot/sol_jito_runner.mjs",
    "meme_jito_bot/meme_jito_runner.mjs",
    "meme_jito_bot/meme_shadow_telemetry.mjs",
    "keepers_evm/keeper_runner.mjs",
    "hypercore_evm_arb/hypercore_arb_runner.mjs",
    "sui_mev_bot/sui_keeper.mjs",
    "deploy/fleet_supervisor.mjs",
    "deploy/soak_all_bots.mjs",
)
# Wave 44-A (the remaining 5 bots' next-gen hot-path gates and their wired runners) and Wave 46-A (the tomorrow go-live launcher).
WAVE_44A_46A_MJS: Tuple[str, ...] = (
    "evm_hidden_edges_bot/revm_multibuilder_gate.mjs",
    "univ4_fluid_bot/hook_safety_and_oev_gate.mjs",
    "oracle_rebase_bot/pendle_pyth_latency_gate.mjs",
    "pga_gas_optimizer/flashblocks_timeboost_calibrator.mjs",
    "stablecoin_depeg_bot/redemption_par_arb_gate.mjs",
    "evm_hidden_edges_bot/hidden_edges_runner.mjs",
    "univ4_fluid_bot/univ4_fluid_runner.mjs",
    "oracle_rebase_bot/oracle_rebase_runner.mjs",
    "pga_gas_optimizer/pga_runner.mjs",
    "stablecoin_depeg_bot/depeg_runner.mjs",
    "deploy/tomorrow_golive_launch.mjs",
)
PINNED_MJS: Tuple[str, ...] = WAVE_41C_42C_MJS + WAVE_44A_46A_MJS

SOAK_SCRIPT = "deploy/soak_all_bots.mjs"
SOAK_MIN_TESTS = 468        # per-bot `node --test` cases (all must pass)
SOAK_MIN_NEXTGEN = 37       # Wave 41-C hot-path module checks
SOAK_MIN_RUNNER_WIRING = 28  # Wave 42-C runner wiring checks
# Bots whose own suites carry optional, environment-dependent cross-checks that `node --test` reports as skipped, never
# failed: keepers_evm's ethers cross-checks (W58/W65, skipped when ethers is not installed) and the W62 key-file symlink
# rules of keepers_evm, sol_jito_bot and sui_mev_bot (skipped where creating a symlink needs privileges). A skip in any
# other bot, a cancelled test or a todo still fails the soak.
SOAK_OPTIONAL_SKIP_BOTS = frozenset({"keepers_evm", "sol_jito_bot", "sui_mev_bot"})

AUDIT_EXPECTED_PASS = 7

# Pack tiers. `anchor` suites must exist (a missing one is a gate failure, never a silent drop).
TIER_ANCHOR = "anchor"
TIER_ENGINE = "engine"
TIER_W17_34 = "wave17_34"
TIER_W35_43 = "wave35_43"
ALL_TIERS: Tuple[str, ...] = (TIER_ANCHOR, TIER_ENGINE, TIER_W17_34, TIER_W35_43)
FAST_TIERS: Tuple[str, ...] = (TIER_ANCHOR, TIER_W35_43)

ANCHOR_SUITES: Tuple[str, ...] = (
    "tests/test_live_reachability.py",
    "tests/test_lane_guard.py",
    "tests/test_trial_count_lockstep.py",
    "tests/test_server_viewer_hardening.py",
    "tests/test_fast_gate_coverage.py",
)
ANCHOR_GLOBS: Tuple[str, ...] = ("tests/test_alpha_genesis*.py",)

# Engines behind the H3 / H4 / TWAP-Follow / Depeg-With-Redemption memos and specs.
ENGINE_SUITES: Tuple[str, ...] = (
    "tests/test_mm_quoting_engine.py",
    "tests/test_intafaced_mm_engine.py",
    "tests/test_intafaced_adapter.py",
    "tests/test_detective_funding_and_flow.py",
    "tests/test_real_mm_and_speed_holes.py",
)

W17_34_GLOBS: Tuple[str, ...] = (
    "tests/test_ops_bugfixes_wave21.py",
    "tests/test_wave2[0-9]*.py",
    "tests/test_wave3[0-4]*.py",
)
# The tier id stays "wave35_43" (the workflow patch and earlier reports name it); since Wave 46-C it also covers Waves 44-46.
W35_43_GLOBS: Tuple[str, ...] = (
    "tests/test_wave3[5-9]*.py",
    "tests/test_wave4[0-3]*.py",
    "tests/test_wave4[4-6]*.py",
)

PLAYWRIGHT_DESELECT = "not playwright"

_ARMING_ENV = {"APEX_DEPLOY_ARMED": "0", "APEX_MEV_LIVE_ARMED": "0"}
_ENV_REMOVE = ("PYTHONMALLOC",)


# ---------------------------------------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------------------------------------
@dataclass
class StepResult:
    id: str
    title: str
    status: str
    duration_s: float = 0.0
    detail: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "duration_s": round(self.duration_s, 3),
            "detail": self.detail,
        }


def scrub(text: str, root: Path) -> str:
    """Remove the checkout path and any Windows user path so output is safe to paste or archive."""
    out = text
    for variant in {str(root), root.as_posix(), str(root).replace("\\", "\\\\")}:
        if variant:
            out = out.replace(variant, "<repo>")
    out = re.sub(r"[A-Za-z]:[\\/]+Users[\\/]+[^\\/\s'\"]+", "<home>", out)
    out = re.sub(r"/(?:home|Users)/[^/\s'\"]+", "<home>", out)
    return out


def tail_lines(text: str, root: Path, count: int = 25) -> List[str]:
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    return [scrub(ln, root)[:300] for ln in lines[-count:]]


def child_env(*, plugin_autoload: bool, extra: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    env = dict(os.environ)
    for name in _ENV_REMOVE:
        env.pop(name, None)
    env.update(_ARMING_ENV)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    if not plugin_autoload:
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    if extra:
        env.update(extra)
    return env


def run_cmd(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout_s: float,
) -> Tuple[int, str, str, bool]:
    """Run a child process without a shell. Returns (returncode, stdout, stderr, timed_out)."""
    try:
        proc = subprocess.run(
            list(argv),
            cwd=str(cwd),
            env=dict(env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            shell=False,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or "", False
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
        err = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", "replace")
        return 124, out, err, True
    except OSError as exc:
        return 127, "", f"{type(exc).__name__}: {exc}", False


def git_status_snapshot(root: Path) -> Optional[frozenset]:
    git = shutil.which("git")
    if git is None:
        return None
    code, out, _err, _timeout = run_cmd(
        [git, "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd=root, env=os.environ, timeout_s=120,
    )
    if code != 0:
        return None
    return frozenset(entry for entry in out.split("\0") if entry)


# ---------------------------------------------------------------------------------------------------------
# Suite resolution
# ---------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Suite:
    path: str
    tier: str
    exists: bool
    playwright_tests: bool

    def as_dict(self) -> Dict[str, Any]:
        return {"path": self.path, "tier": self.tier, "exists": self.exists, "playwright_tests": self.playwright_tests}


def _glob_sorted(root: Path, pattern: str) -> List[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.glob(pattern) if p.is_file())


def _has_playwright_tests(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return re.search(r"^def test_playwright\w*\(", text, re.MULTILINE) is not None


def resolve_suites(root: Path) -> Tuple[List[Suite], List[str]]:
    """Return (suites, missing_pinned). Pinned names that are not on disk are reported, never dropped."""
    suites: List[Suite] = []
    seen = set()
    missing: List[str] = []

    def add(rel: str, tier: str) -> None:
        if rel in seen:
            return
        seen.add(rel)
        path = root / rel
        exists = path.is_file()
        suites.append(Suite(rel, tier, exists, exists and _has_playwright_tests(path)))

    for rel in ANCHOR_SUITES:
        add(rel, TIER_ANCHOR)
        if not (root / rel).is_file():
            missing.append(rel)
    for pattern in ANCHOR_GLOBS:
        found = _glob_sorted(root, pattern)
        if not found:
            missing.append(pattern)
        for rel in found:
            add(rel, TIER_ANCHOR)
    for rel in ENGINE_SUITES:
        add(rel, TIER_ENGINE)
        if not (root / rel).is_file():
            missing.append(rel)
    for tier, patterns in ((TIER_W17_34, W17_34_GLOBS), (TIER_W35_43, W35_43_GLOBS)):
        for pattern in patterns:
            for rel in _glob_sorted(root, pattern):
                add(rel, tier)
    return suites, sorted(set(missing))


def select_suites(suites: Sequence[Suite], tiers: Sequence[str]) -> List[Suite]:
    return [s for s in suites if s.tier in tiers and s.exists]


# ---------------------------------------------------------------------------------------------------------
# JS / MJS discovery
# ---------------------------------------------------------------------------------------------------------
def discover_js(root: Path) -> List[str]:
    files: List[str] = []
    if (root / SW_JS).is_file():
        files.append(SW_JS)
    v2 = root / V2_JS_DIR
    if v2.is_dir():
        files.extend(sorted(p.relative_to(root).as_posix() for p in v2.glob("*.js") if p.is_file()))
    return files


def discover_mjs(root: Path) -> List[str]:
    found: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in MJS_EXCLUDED_DIRS)
        for name in filenames:
            if name.endswith(".mjs"):
                found.append((Path(dirpath) / name).relative_to(root).as_posix())
    return sorted(found)


# ---------------------------------------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------------------------------------
@dataclass
class Options:
    root: Path
    base: Optional[str]
    head: str
    expect_verdict: Optional[str]
    fast: bool
    include_playwright: bool
    plugin_autoload: bool
    pytest_args: Tuple[str, ...]
    pytest_timeout_s: float
    step_timeout_s: float
    jobs: int
    batch_size: int = 10      # suites per pytest process; 0 = one process for the whole pack (CI with xdist)
    crash_retries: int = 1    # extra attempts for a batch whose pytest process died natively


def _need_node() -> Optional[str]:
    return shutil.which("node")


def step_compile(opt: Options) -> StepResult:
    started = time.monotonic()
    title = "python -W error::SyntaxWarning -m compileall -q apex scripts tests"
    dirs = [d for d in COMPILE_DIRS if (opt.root / d).is_dir()]
    cache_dir = tempfile.mkdtemp(prefix="apx3_")  # short on purpose: Windows MAX_PATH applies to .pyc names
    try:
        argv = [sys.executable, "-B", "-X", f"pycache_prefix={cache_dir}", "-W", "error::SyntaxWarning",
                "-m", "compileall", "-q", *dirs]
        code, out, err, timed_out = run_cmd(
            argv, cwd=opt.root, env=child_env(plugin_autoload=True), timeout_s=opt.step_timeout_s,
        )
    finally:
        shutil.rmtree(cache_dir, ignore_errors=True)
    status = PASS if code == 0 and not timed_out else FAIL
    detail: Dict[str, Any] = {"dirs": dirs, "returncode": code, "timed_out": timed_out}
    if status != PASS:
        detail["tail"] = tail_lines(out + "\n" + err, opt.root)
    return StepResult(STEP_COMPILE, title, status, time.monotonic() - started, detail)


def _node_check_many(opt: Options, node: str, files: Sequence[str]) -> Tuple[int, List[Dict[str, Any]]]:
    def one(rel: str) -> Dict[str, Any]:
        code, out, err, timed_out = run_cmd(
            [node, "--check", rel], cwd=opt.root, env=child_env(plugin_autoload=True), timeout_s=60,
        )
        row: Dict[str, Any] = {"file": rel, "ok": code == 0 and not timed_out}
        if not row["ok"]:
            row["tail"] = tail_lines(out + "\n" + err, opt.root, 6)
        return row

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, opt.jobs)) as pool:
        rows = list(pool.map(one, files))
    failures = [r for r in rows if not r["ok"]]
    return len(rows), failures


def step_js(opt: Options) -> StepResult:
    started = time.monotonic()
    title = f"node --check {SW_JS} + {V2_JS_DIR}/*.js"
    node = _need_node()
    files = discover_js(opt.root)
    if node is None:
        return StepResult(STEP_JS, title, ERROR, time.monotonic() - started, {"reason": "TOOL_NOT_FOUND: node"})
    if not files:
        return StepResult(STEP_JS, title, FAIL, time.monotonic() - started, {"reason": "NO_JAVASCRIPT_FILES_MATCHED"})
    checked, failures = _node_check_many(opt, node, files)
    detail: Dict[str, Any] = {"checked": checked, "failed": len(failures)}
    if failures:
        detail["failures"] = failures
    return StepResult(STEP_JS, title, PASS if not failures else FAIL, time.monotonic() - started, detail)


def step_mjs(opt: Options) -> StepResult:
    started = time.monotonic()
    title = "node --check every tracked .mjs (Wave 41-C / 42-C / 44-A / 46-A pinned)"
    node = _need_node()
    if node is None:
        return StepResult(STEP_MJS, title, ERROR, time.monotonic() - started, {"reason": "TOOL_NOT_FOUND: node"})
    files = discover_mjs(opt.root)
    present = set(files)
    pinned_missing = [rel for rel in PINNED_MJS if rel not in present]
    checked, failures = _node_check_many(opt, node, files) if files else (0, [])
    detail: Dict[str, Any] = {
        "checked": checked,
        "failed": len(failures),
        "pinned_wave41c_42c": len(WAVE_41C_42C_MJS),
        "pinned_wave44a_46a": len(WAVE_44A_46A_MJS),
        "pinned_missing": pinned_missing,
    }
    if failures:
        detail["failures"] = failures
    status = PASS if (files and not failures and not pinned_missing) else FAIL
    return StepResult(STEP_MJS, title, status, time.monotonic() - started, detail)


_AUDIT_LINE = re.compile(r"^\s*\[(PASS|FAIL)\]\s+(\w+):\s+scanned=(\d+)\s+violations=(\d+)", re.MULTILINE)


def parse_audit(output: str) -> Dict[str, Any]:
    rows = [(m.group(2), m.group(1), int(m.group(4))) for m in _AUDIT_LINE.finditer(output)]
    return {
        "checks": len(rows),
        "passed": sum(1 for _n, verdict, _v in rows if verdict == "PASS"),
        "violations": sum(v for _n, _verdict, v in rows),
        "failed_checks": [n for n, verdict, _v in rows if verdict != "PASS"],
    }


def step_audit(opt: Options) -> StepResult:
    started = time.monotonic()
    title = "python -m apex.security_audit --root .  (7/7 PASS, 0 violations)"
    code, out, err, timed_out = run_cmd(
        [sys.executable, "-B", "-u", "-m", "apex.security_audit", "--root", "."],
        cwd=opt.root, env=child_env(plugin_autoload=True), timeout_s=opt.step_timeout_s,
    )
    parsed = parse_audit(out)
    ok = (
        code == 0 and not timed_out
        and parsed["checks"] == AUDIT_EXPECTED_PASS
        and parsed["passed"] == AUDIT_EXPECTED_PASS
        and parsed["violations"] == 0
    )
    detail: Dict[str, Any] = {**parsed, "expected_pass": AUDIT_EXPECTED_PASS, "returncode": code}
    if not ok:
        detail["tail"] = tail_lines(out + "\n" + err, opt.root)
    return StepResult(STEP_AUDIT, title, PASS if ok else FAIL, time.monotonic() - started, detail)


def step_lane(opt: Options) -> StepResult:
    started = time.monotonic()
    title = "scripts/check_lane_guard.py --base <base> --head <head>"
    if not opt.base:
        return StepResult(STEP_LANE, title, SKIPPED, 0.0, {"reason": "no --base supplied"})
    code, out, err, timed_out = run_cmd(
        [sys.executable, "-B", "scripts/check_lane_guard.py", "--base", opt.base, "--head", opt.head, "--json"],
        cwd=opt.root, env=child_env(plugin_autoload=True), timeout_s=opt.step_timeout_s,
    )
    verdict, reason, lane_b = None, None, None
    try:
        doc = json.loads(out)
        verdict, reason = doc.get("verdict"), doc.get("reason")
        lane_b = len(doc.get("lane_b_files") or [])
    except ValueError:
        doc = None
    ok = code == 0 and not timed_out and doc is not None and bool(doc.get("ok"))
    if ok and opt.expect_verdict and verdict != opt.expect_verdict:
        ok = False
    detail: Dict[str, Any] = {"verdict": verdict, "lane_b_files": lane_b, "returncode": code}
    if opt.expect_verdict:
        detail["expected_verdict"] = opt.expect_verdict
    if reason and not ok:
        detail["reason"] = scrub(str(reason), opt.root)[:300]
    if doc is None:
        detail["tail"] = tail_lines(out + "\n" + err, opt.root)
    return StepResult(STEP_LANE, title, PASS if ok else FAIL, time.monotonic() - started, detail)


def soak_skips(doc: Mapping[str, Any]) -> Tuple[int, bool]:
    """(skipped node tests, whether every skip is an allowed optional one) from the soak harness's per-bot `tests` blocks.

    The harness summary counts passes and the total but not skips, so a legitimate optional skip made pass < total. A skip is
    allowed only in SOAK_OPTIONAL_SKIP_BOTS, and a cancelled or todo test is never allowed."""
    skipped, allowed = 0, True
    for bot in doc.get("bots") or []:
        t = bot.get("tests") if isinstance(bot, Mapping) else None
        if not isinstance(t, Mapping):
            continue
        n = int(t.get("skipped", 0) or 0)
        skipped += n
        if (n and bot.get("id") not in SOAK_OPTIONAL_SKIP_BOTS) or int(t.get("cancelled", 0) or 0) or int(t.get("todo", 0) or 0):
            allowed = False
    return skipped, allowed


def evaluate_soak(doc: Mapping[str, Any]) -> Tuple[bool, Dict[str, Any]]:
    """Pure check of the soak harness JSON against the pinned minimums (exposed for tests)."""
    summary = doc.get("summary") or {}
    nextgen = doc.get("nextgen_hotpath") or {}
    runners = doc.get("runner_hotpath_wiring") or {}
    tests_total = int(summary.get("tests_total", 0) or 0)
    tests_pass = int(summary.get("tests_pass", 0) or 0)
    tests_fail = int(summary.get("tests_fail", 0) or 0)
    tests_skipped, skips_allowed = soak_skips(doc)
    ng_total = int(nextgen.get("checks_total", 0) or 0)
    ng_pass = int(nextgen.get("checks_pass", 0) or 0)
    rw_total = int(runners.get("checks_total", 0) or 0)
    rw_pass = int(runners.get("checks_pass", 0) or 0)
    ok = (
        doc.get("verdict") == "PASS"
        and tests_fail == 0 and tests_pass + tests_skipped == tests_total and skips_allowed and tests_total >= SOAK_MIN_TESTS
        and ng_pass == ng_total and ng_total >= SOAK_MIN_NEXTGEN and bool(nextgen.get("ok"))
        and rw_pass == rw_total and rw_total >= SOAK_MIN_RUNNER_WIRING and bool(runners.get("ok"))
    )
    detail = {
        "verdict": doc.get("verdict"),
        "node_tests": f"{tests_pass}/{tests_total}",
        "node_tests_skipped": tests_skipped,
        "nextgen_hotpath_checks": f"{ng_pass}/{ng_total}",
        "runner_wiring_checks": f"{rw_pass}/{rw_total}",
        "expected_minimums": f"{SOAK_MIN_TESTS}/{SOAK_MIN_TESTS} + {SOAK_MIN_NEXTGEN}/{SOAK_MIN_NEXTGEN} + "
                             f"{SOAK_MIN_RUNNER_WIRING}/{SOAK_MIN_RUNNER_WIRING}",
    }
    return ok, detail


def step_soak(opt: Options) -> StepResult:
    started = time.monotonic()
    title = f"node {SOAK_SCRIPT} --run-tests --json  (468/468 + 37/37 + 28/28)"
    node = _need_node()
    if node is None:
        return StepResult(STEP_SOAK, title, ERROR, 0.0, {"reason": "TOOL_NOT_FOUND: node"})
    if not (opt.root / SOAK_SCRIPT).is_file():
        return StepResult(STEP_SOAK, title, FAIL, 0.0, {"reason": f"MISSING: {SOAK_SCRIPT}"})
    code, out, err, timed_out = run_cmd(
        [node, SOAK_SCRIPT, "--run-tests", "--json"],
        cwd=opt.root, env=child_env(plugin_autoload=True), timeout_s=opt.step_timeout_s,
    )
    try:
        doc = json.loads(out)
    except ValueError:
        doc = None
    if doc is None:
        return StepResult(STEP_SOAK, title, FAIL, time.monotonic() - started,
                          {"reason": "SOAK_OUTPUT_NOT_JSON", "returncode": code, "tail": tail_lines(out + "\n" + err, opt.root)})
    ok, detail = evaluate_soak(doc)
    detail["returncode"] = code
    ok = ok and code == 0 and not timed_out
    return StepResult(STEP_SOAK, title, PASS if ok else FAIL, time.monotonic() - started, detail)


_PYTEST_COUNTS = re.compile(r"(\d+)\s+(passed|failed|skipped|deselected|errors?|xfailed|xpassed|warnings?)")


def parse_pytest_summary(output: str) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    last = ""
    for line in output.splitlines():
        if re.search(r"\b\d+\s+(passed|failed|error|errors)\b", line) and " in " in line:
            last = line
    for number, word in _PYTEST_COUNTS.findall(last):
        key = "errors" if word.startswith("error") else ("warnings" if word.startswith("warning") else word)
        counts[key] = counts.get(key, 0) + int(number)
    return counts


def build_pytest_argv(opt: Options, suite_paths: Sequence[str]) -> List[str]:
    argv = [sys.executable, "-B", "-u", "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    if not opt.include_playwright:
        argv += ["-k", PLAYWRIGHT_DESELECT]
    argv += list(opt.pytest_args)
    argv += list(suite_paths)
    return argv


# pytest's own exit codes: 0 ok, 1 test failures, 2 interrupted, 3 internal error, 4 usage error, 5 nothing collected.
# Anything else (a Windows access violation such as 3221225477, or a negative POSIX signal) means the interpreter
# itself died, which says nothing about the tests.
PYTEST_EXIT_CODES = frozenset(range(0, 6))
_TEST_FRAME = re.compile(r'tests[\\/](test_\w+\.py)", line (\d+) in (\w+)')


def is_native_crash(returncode: int, timed_out: bool) -> bool:
    return not timed_out and returncode not in PYTEST_EXIT_CODES and returncode != 127


def chunk(items: Sequence[str], size: int) -> List[List[str]]:
    if size <= 0 or size >= len(items):
        return [list(items)]
    return [list(items[i:i + size]) for i in range(0, len(items), size)]


def find_crash_site(output: str) -> Optional[Dict[str, Any]]:
    """The innermost test frame in a faulthandler dump, so a crash report names the test that was running."""
    found = _TEST_FRAME.findall(output)
    if not found:
        return None
    file_name, line, func = found[0]
    return {"file": f"tests/{file_name}", "line": int(line), "test": func}


def step_pytest(opt: Options) -> StepResult:
    started = time.monotonic()
    title = "Wave 17-46 Core Regression Pack (PYTEST_DISABLE_PLUGIN_AUTOLOAD=1)"
    suites, missing = resolve_suites(opt.root)
    tiers = FAST_TIERS if opt.fast else ALL_TIERS
    chosen = select_suites(suites, tiers)
    if missing:
        return StepResult(STEP_PYTEST, title, FAIL, time.monotonic() - started,
                          {"reason": "PINNED_SUITE_MISSING", "missing": missing})
    if not chosen:
        return StepResult(STEP_PYTEST, title, FAIL, time.monotonic() - started, {"reason": "NO_SUITES_RESOLVED"})
    paths = [s.path for s in chosen]
    batches = chunk(paths, opt.batch_size)
    totals: Dict[str, int] = {}
    crash_events: List[Dict[str, Any]] = []
    failing_tails: List[str] = []
    all_ok = True
    last_code = 0
    any_timeout = False
    for index, batch in enumerate(batches, 1):
        argv = build_pytest_argv(opt, batch)
        attempt = 0
        while True:
            code, out, err, timed_out = run_cmd(
                argv, cwd=opt.root, env=child_env(plugin_autoload=opt.plugin_autoload), timeout_s=opt.pytest_timeout_s,
            )
            if is_native_crash(code, timed_out):
                event: Dict[str, Any] = {"batch": index, "attempt": attempt + 1, "returncode": code,
                                         "site": find_crash_site(out + "\n" + err)}
                if attempt < opt.crash_retries:
                    event["action"] = "RETRY"
                    crash_events.append(event)
                    attempt += 1
                    continue
                event["action"] = "FAIL"
                crash_events.append(event)
            break
        counts = parse_pytest_summary(out)
        for key, value in counts.items():
            totals[key] = totals.get(key, 0) + value
        batch_ok = (code == 0 and not timed_out and counts.get("failed", 0) == 0 and counts.get("errors", 0) == 0)
        any_timeout = any_timeout or timed_out
        if not batch_ok:
            all_ok = False
            last_code = code
            failing_tails.extend(tail_lines(out + "\n" + err, opt.root, 25))
    ok = all_ok and totals.get("passed", 0) > 0
    detail: Dict[str, Any] = {
        "mode": "fast" if opt.fast else "full",
        "tiers": list(tiers),
        "suites": len(paths),
        "batches": len(batches),
        "playwright_included": opt.include_playwright,
        "plugin_autoload_disabled": not opt.plugin_autoload,
        "counts": totals,
        "returncode": last_code,
        "timed_out": any_timeout,
        "native_crash_retries": sum(1 for e in crash_events if e["action"] == "RETRY"),
    }
    if crash_events:
        detail["crash_events"] = crash_events
    if not ok:
        detail["tail"] = failing_tails[-40:]
    return StepResult(STEP_PYTEST, title, PASS if ok else FAIL, time.monotonic() - started, detail)


STEP_FUNCS = {
    STEP_COMPILE: step_compile,
    STEP_JS: step_js,
    STEP_MJS: step_mjs,
    STEP_AUDIT: step_audit,
    STEP_LANE: step_lane,
    STEP_SOAK: step_soak,
    STEP_PYTEST: step_pytest,
}


# ---------------------------------------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------------------------------------
def select_steps(*, quick_static: bool, only: Sequence[str], skip: Sequence[str]) -> List[str]:
    steps = list(QUICK_STATIC_STEPS if quick_static else ALL_STEPS)
    if only:
        steps = [s for s in ALL_STEPS if s in set(only)]
    return [s for s in steps if s not in set(skip)]


def run_gate(opt: Options, steps: Sequence[str], *, progress: bool = False) -> Dict[str, Any]:
    before = git_status_snapshot(opt.root)
    results: List[StepResult] = []
    for step_id in steps:
        if step_id == STEP_CLEAN:
            continue
        if progress:
            print(f"[run ] {step_id}", file=sys.stderr, flush=True)
        results.append(STEP_FUNCS[step_id](opt))
        if progress:
            last = results[-1]
            print(f"[{last.status:<4}] {step_id} ({last.duration_s:.1f}s)", file=sys.stderr, flush=True)
    if STEP_CLEAN in steps:
        started = time.monotonic()
        title = "git status unchanged before vs after (runner mutates nothing)"
        after = git_status_snapshot(opt.root)
        if before is None or after is None:
            results.append(StepResult(STEP_CLEAN, title, SKIPPED, 0.0, {"reason": "git status unavailable"}))
        else:
            added = sorted(scrub(e, opt.root) for e in (after - before))
            removed = sorted(scrub(e, opt.root) for e in (before - after))
            ok = not added and not removed
            detail: Dict[str, Any] = {"entries_before": len(before), "entries_after": len(after)}
            if not ok:
                detail["added"], detail["removed"] = added[:20], removed[:20]
            results.append(StepResult(STEP_CLEAN, title, PASS if ok else FAIL, time.monotonic() - started, detail))
    executed = [r for r in results if r.status != SKIPPED]
    ok = bool(executed) and all(r.status == PASS for r in executed)
    return {
        "schema": SCHEMA,
        "gate": GATE_NAME,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "mode": {
            "fast": opt.fast,
            "include_playwright": opt.include_playwright,
            "lane_guard_base_supplied": bool(opt.base),
        },
        "steps": [r.as_dict() for r in results],
        "summary": {
            "executed": len(executed),
            "passed": sum(1 for r in executed if r.status == PASS),
            "failed": sum(1 for r in executed if r.status in (FAIL, ERROR)),
            "skipped": sum(1 for r in results if r.status == SKIPPED),
        },
        "ok": ok,
    }


def suites_document(root: Path) -> Dict[str, Any]:
    suites, missing = resolve_suites(root)
    existing = [s for s in suites if s.exists]
    tier_counts = {tier: sum(1 for s in existing if s.tier == tier) for tier in ALL_TIERS}
    return {
        "schema": SCHEMA,
        "gate": GATE_NAME,
        "count": len(existing),
        "tier_counts": tier_counts,
        "fast_count": len(select_suites(suites, FAST_TIERS)),
        "playwright_files": sorted(s.path for s in existing if s.playwright_tests),
        "suites": [s.as_dict() for s in existing],
        "missing": missing,
    }


def render_text(report: Mapping[str, Any]) -> str:
    lines = [f"{report['gate']} gate (PAPER_SHADOW_ONLY={report['paper_shadow_only']}, "
             f"LIVE_ORDER_CAPABLE={report['live_order_capable']})"]
    for step in report["steps"]:
        lines.append(f"  [{step['status']:<7}] {step['id']:<19} {step['duration_s']:>8.1f}s  {step['title']}")
        detail = step.get("detail") or {}
        headline = {k: v for k, v in detail.items() if k in ("checked", "failed", "node_tests", "nextgen_hotpath_checks",
                                                            "runner_wiring_checks", "counts", "suites", "verdict",
                                                            "passed", "violations", "reason", "missing", "batches",
                                                            "native_crash_retries")}
        if headline:
            lines.append(f"              {json.dumps(headline, sort_keys=True)}")
        for row in (detail.get("tail") or [])[-8:]:
            lines.append(f"              | {row}")
    s = report["summary"]
    lines.append(f"  executed={s['executed']} passed={s['passed']} failed={s['failed']} skipped={s['skipped']}")
    lines.append(f"CI LOCK #3 GATE: {'PASS' if report['ok'] else 'FAIL'}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python scripts/run_ci_lock3_wave17_43_gate.py",
        description=__doc__.split("\n\n")[0] if __doc__ else GATE_NAME,
    )
    ap.add_argument("--root", default=str(REPO_ROOT), help="Repository root (default: this checkout)")
    ap.add_argument("--base", default=None, help="Base git ref/SHA; enables the lane_guard step")
    ap.add_argument("--head", default="HEAD", help="Head git ref/SHA for the lane guard (default HEAD)")
    ap.add_argument("--expect-verdict", default=None, help="Require this lane guard verdict, e.g. PASS_LANE_A")
    ap.add_argument("--quick-static", action="store_true",
                    help="Static checks only: compile, JS, MJS, security audit [+ lane guard]; no soak, no pytest")
    ap.add_argument("--fast", action="store_true", help="Pytest pack limited to anchors + Waves 35-46")
    ap.add_argument("--include-playwright", action="store_true", help="Also run the headless-browser tests")
    ap.add_argument("--list-suites", action="store_true", help="Print the resolved pytest pack and exit")
    ap.add_argument("--only", default="", help=f"Comma list of step ids to run ({', '.join(ALL_STEPS)})")
    ap.add_argument("--skip", default="", help="Comma list of step ids to skip")
    ap.add_argument("--plugin-autoload", action="store_true",
                    help="Do not set PYTEST_DISABLE_PLUGIN_AUTOLOAD (needed for pytest-xdist in CI)")
    ap.add_argument("--pytest-args", default="", help="Extra pytest arguments, e.g. --pytest-args='-n auto --dist loadscope'")
    ap.add_argument("--pytest-timeout-s", type=float, default=3600.0, help="Timeout per pytest process")
    ap.add_argument("--batch-size", type=int, default=10,
                    help="Suites per pytest process (default 10; 0 = a single process, used in CI with xdist)")
    ap.add_argument("--crash-retries", type=int, default=1,
                    help="Re-run a batch up to N times when pytest itself dies natively (access violation, signal); "
                         "every retry is recorded in the output")
    ap.add_argument("--step-timeout-s", type=float, default=900.0)
    ap.add_argument("--jobs", type=int, default=4, help="Parallel `node --check` workers")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit one JSON document on stdout")
    return ap


def _split_ids(raw: str) -> List[str]:
    return [p.strip() for p in raw.split(",") if p.strip()]


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    if not root.is_dir():
        print("error: --root is not a directory", file=sys.stderr)
        return 2

    if args.list_suites:
        doc = suites_document(root)
        if args.as_json:
            print(json.dumps(doc, indent=2, sort_keys=True))
        else:
            print(f"{GATE_NAME} pack: {doc['count']} suites (fast={doc['fast_count']}) tiers={doc['tier_counts']}")
            for row in doc["suites"]:
                flag = " [playwright]" if row["playwright_tests"] else ""
                print(f"  {row['tier']:<10} {row['path']}{flag}")
            for name in doc["missing"]:
                print(f"  MISSING    {name}")
        return 1 if doc["missing"] else 0

    only, skip = _split_ids(args.only), _split_ids(args.skip)
    unknown = [s for s in (*only, *skip) if s not in ALL_STEPS]
    if unknown:
        print(f"error: unknown step id(s): {', '.join(unknown)}", file=sys.stderr)
        return 2
    if args.quick_static and args.fast:
        print("error: --quick-static and --fast are separate modes", file=sys.stderr)
        return 2
    try:
        pytest_args = tuple(shlex.split(args.pytest_args))
    except ValueError as exc:
        print(f"error: --pytest-args: {exc}", file=sys.stderr)
        return 2

    opt = Options(
        root=root, base=args.base, head=args.head, expect_verdict=args.expect_verdict, fast=args.fast,
        include_playwright=args.include_playwright, plugin_autoload=args.plugin_autoload,
        pytest_args=pytest_args, pytest_timeout_s=args.pytest_timeout_s, step_timeout_s=args.step_timeout_s,
        jobs=args.jobs, batch_size=args.batch_size, crash_retries=max(0, args.crash_retries),
    )
    steps = select_steps(quick_static=args.quick_static, only=only, skip=skip)
    report = run_gate(opt, steps, progress=True)
    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render_text(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

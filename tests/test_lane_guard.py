"""Unit tests for the mechanical Two-Lane CI path guard (`scripts/check_lane_guard.py`)."""
from __future__ import annotations

import ast
import json
import posixpath
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import check_lane_guard as LG

ROOT = Path(__file__).resolve().parents[1]
CODEOWNERS = ROOT / ".github" / "CODEOWNERS"


def test_pure_lane_a_passes_without_lane_b_label():
    res = LG.evaluate_paths(
        [
            "apex/app/static/v2/app.js",
            "apex/app/version.py",
            "apex/fund/live_edge_scanner.py",
            "tests/test_app_v2.py",
            "docs/AGENT_HANDOFF.md",
        ],
        pr_labels=[],
        require_lane_b_label=True,
    )
    assert res["ok"] is True
    assert res["verdict"] == "PASS_LANE_A"
    assert res["lane_b_files"] == []


def test_pure_lane_b_requires_label_when_enforced():
    files = ["apex/live/mainnet.py", "tests/test_mainnet.py", "docs/AGENT_HANDOFF.md"]
    no_label = LG.evaluate_paths(files, pr_labels=[], require_lane_b_label=True)
    assert no_label["ok"] is False
    assert no_label["verdict"] == "FAIL_MISSING_LANE_B_LABEL"

    with_label = LG.evaluate_paths(files, pr_labels=["lane-b"], require_lane_b_label=True)
    assert with_label["ok"] is True
    assert with_label["verdict"] == "PASS_LANE_B"
    assert with_label["lane_b_files"] == ["apex/live/mainnet.py"]


def test_pr125_and_pr127_mixed_patterns_are_blocked():
    # PR #125 pattern: mainnet cap change mixed with Wave 20 lab + UI
    pr125 = LG.evaluate_paths(
        ["apex/live/mainnet.py", "apex/app/static/v2/app.js", "apex/fund/grand_main_live_shadow.py"],
        pr_labels=["lane-b"],
        require_lane_b_label=True,
    )
    assert pr125["ok"] is False
    assert pr125["verdict"] == "FAIL_MIXED_A+B"

    # PR #127 pattern: server RBAC + workflow mixed with v19 UI
    pr127 = LG.evaluate_paths(
        ["apex/app/server.py", ".github/workflows/tests.yml", "apex/app/static/v2/frontier_viz.js"],
        pr_labels=["lane-b"],
        require_lane_b_label=True,
    )
    assert pr127["ok"] is False
    assert pr127["verdict"] == "FAIL_MIXED_A+B"


def test_protected_assets_and_guard_itself_are_lane_b():
    for protected in (
        "mev_bot/launch_lock.json",
        "contracts/ApexAtomicFlashExecutor.sol",
        ".github/CODEOWNERS",
        ".github/workflows/tests.yml",
        "apex/app/server.py",
        "apex/security_audit.py",
        "apex/live/oms_switches.py",
        "apex/trials.py",
        "docs/HL_EDGE.md",
        "tests/test_evidence_laneD.py",
        "scripts/check_lane_guard.py",
    ):
        assert LG.is_lane_b(protected), f"{protected} must be classified Lane B"

    # UI version split stays cleanly in Lane A
    assert LG.is_lane_b("apex/app/version.py") is False
    assert LG.is_lane_a_code("apex/app/version.py") is True


def test_cli_json_exit_codes():
    ok_proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "check_lane_guard.py"),
            "--files",
            "apex/app/static/v2/app.js",
            "--require-lane-b-label",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_proc.returncode == 0
    assert json.loads(ok_proc.stdout)["verdict"] == "PASS_LANE_A"

    fail_proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "check_lane_guard.py"),
            "--files",
            "apex/live/mainnet.py",
            "apex/app/static/v2/app.js",
            "--pr-labels",
            "lane-b",
            "--require-lane-b-label",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert fail_proc.returncode == 1
    assert json.loads(fail_proc.stdout)["verdict"] == "FAIL_MIXED_A+B"


def test_whole_live_folder_github_folder_controls_and_runners_are_lane_b():
    for path in (
        "apex/live/fast_watch.py",
        "apex/live/twin_exec.py",
        "apex/live/testnet_check.py",
        "apex/live/brand_new_runner.py",
        ".github/actions/x/action.yml",
        ".github/dependabot.yml",
        "apex/app/controls.py",
        "scripts/fund_tick.py",
        "scripts/keepalive.ps1",
        "scripts/install_all_tasks.ps1",
        "apex/research_jobs.py",
        "apex/carry_exec/engine.py",
        "apex/carry_exec/hl_perp.py",
        "apex/execution/brokers.py",
        "apex/singleton.py",
        "apex/core_bridge.py",
        "rust/apex-core/src/hl.rs",
    ):
        assert LG.is_lane_b(path), f"{path} must be classified Lane B"
    # Decision pinned: licensing.py only computes descriptive can_control metadata for client_sdk/ddq exports;
    # no request-authorization path (apex/app/server.py) consumes it, so it stays Lane A.
    assert LG.is_lane_a_code("apex/app/licensing.py")



def test_version_guard_compact_and_lock_are_lane_b_and_need_label():
    # version_guard gates the mainnet signer's ccxt; requirements.lock pins that ccxt; compact rewrites recorded tape.
    for path in ("apex/version_guard.py", "apex/compact.py", "requirements.lock"):
        assert path in LG.LANE_B_EXACT, path
        assert LG.is_lane_b(path) and not LG.is_neutral(path) and not LG.is_lane_a_code(path), path
        res = LG.evaluate_paths([path], pr_labels=[], require_lane_b_label=True)
        assert res["verdict"] == "FAIL_MISSING_LANE_B_LABEL", (path, res)
        ok = LG.evaluate_paths([path], pr_labels=["lane-b"], require_lane_b_label=True)
        assert ok["verdict"] == "PASS_LANE_B", (path, ok)
    # Bundling any of them with Lane A code is a mixed PR.
    mixed = LG.evaluate_paths(["requirements.lock", "apex/strategies/x.py"], pr_labels=["lane-b"], require_lane_b_label=True)
    assert mixed["verdict"] == "FAIL_MIXED_A+B", mixed

def test_gate_tests_are_lane_b_not_neutral():
    for gate in (
        "tests/test_lane_guard.py",
        "tests/test_live_reachability.py",
        "tests/test_runner_names.py",
        "tests/test_evidence_laneD.py",
    ):
        assert LG.is_lane_b(gate) and not LG.is_neutral(gate), gate
    # An unlabeled PR that only edits the reachability test cannot pass as "shared tests".
    res = LG.evaluate_paths(["tests/test_live_reachability.py"], pr_labels=[], require_lane_b_label=True)
    assert res["verdict"] == "FAIL_MISSING_LANE_B_LABEL"
    # Ordinary tests stay neutral.
    assert LG.is_neutral("tests/test_mainnet.py")


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True, encoding="utf-8")


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_rename_and_non_ascii_paths_cannot_hide_lane_b(tmp_path: Path):
    repo = tmp_path / "repo"
    (repo / "apex" / "live").mkdir(parents=True)
    (repo / "apex" / "live" / "order_gate.py").write_text("GATE = 1\n", encoding="utf-8")
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    _git(repo.parent, "init", "-q", str(repo))
    for k, v in (("user.email", "t@example.invalid"), ("user.name", "t"), ("commit.gpgsign", "false"),
                 ("diff.renames", "copies"), ("core.quotePath", "true")):   # worst-case config for the guard
        _git(repo, "config", k, v)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()

    _git(repo, "mv", "apex/live/order_gate.py", "apex/live/order_gate_v2.py")
    _git(repo, "commit", "-q", "-m", "rename")
    renamed = LG.evaluate_paths(LG._git_changed_files(repo, base, "HEAD"), require_lane_b_label=True)
    assert renamed["verdict"] == "FAIL_MISSING_LANE_B_LABEL", renamed
    assert "apex/live/order_gate.py" in renamed["lane_b_files"]       # old path reported, not only the new one

    rc = LG.main(["--root", str(repo), "--base", base, "--head", "HEAD", "--require-lane-b-label", "--pr-labels", ""])
    assert rc == 1

    # Renaming a Lane B file OUT of a protected folder is still Lane B (the delete side).
    (repo / "apex" / "lab").mkdir()
    _git(repo, "mv", "apex/live/order_gate_v2.py", "apex/lab/order_gate.py")
    _git(repo, "commit", "-q", "-m", "move out")
    moved = LG.evaluate_paths(LG._git_changed_files(repo, base, "HEAD"), require_lane_b_label=True)
    assert "apex/live/order_gate.py" in moved["lane_b_files"] and not moved["ok"], moved

    # git C-quotes non-ASCII names in --name-only output; -z keeps them raw so prefixes still match.
    wf = repo / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "déploy.yml").write_text("on: push\n", encoding="utf-8")
    _git(repo, "add", "-A")
    working = LG.evaluate_paths(LG._git_working_tree_files(repo), require_lane_b_label=True)
    assert any(p.startswith(".github/workflows/") for p in working["lane_b_files"]), working


def _split_codeowners_line(line: str) -> list[str]:
    """Split a CODEOWNERS rule on unescaped whitespace, preserving `\\ ` inside patterns."""
    tokens: list[str] = []
    cur: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "\\" and i + 1 < n and line[i + 1] == " ":
            cur.append("\\ ")
            i += 2
        elif ch.isspace():
            if cur:
                tokens.append("".join(cur))
                cur = []
            i += 1
        else:
            cur.append(ch)
            i += 1
    if cur:
        tokens.append("".join(cur))
    return tokens


def _codeowners_rules() -> list[tuple[str, list[str]]]:
    rules = []
    for raw in CODEOWNERS.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            pattern, *owners = _split_codeowners_line(line)
            rules.append((pattern.replace(r"\ ", " "), owners))
    return rules


def _codeowners_last_match(rules, path: str):
    """Last matching rule wins (GitHub semantics) for anchored literal patterns: `/dir/` or `/file`."""
    hit = None
    for pattern, owners in rules:
        lit = pattern.lstrip("/")
        if (pattern.endswith("/") and path.startswith(lit)) or path == lit or path.startswith(lit + "/"):
            hit = (pattern, owners)
    return hit


def test_codeowners_covers_every_lane_b_path():
    rules = _codeowners_rules()
    assert rules, "CODEOWNERS has no rules"
    for pattern, owners in rules:
        # Keep the coverage proof exact: only anchored literal paths, each with an owner.
        assert pattern.startswith("/") and not any(c in pattern for c in "*?[!\\"), f"unsupported CODEOWNERS pattern {pattern}"
        assert owners and all(o.startswith("@") for o in owners), f"CODEOWNERS rule without owner: {pattern}"
    probes = sorted(LG.LANE_B_EXACT) + [prefix + "codeowners_probe/new_file.py" for prefix in LG.LANE_B_PREFIXES]
    uncovered = [p for p in probes if not _codeowners_last_match(rules, p)]
    assert uncovered == [], f"Lane B paths not covered by .github/CODEOWNERS: {uncovered}"
    assert _codeowners_last_match(rules, "APEX Mainnet.bat") is not None
    assert _codeowners_last_match(rules, "deploy/systemd/apex-mev-fleet.service") is not None


def test_codeowners_and_lane_b_are_the_same_path_set():
    """W62 J-5: parity both ways. An owner-review rule on a path the lane guard calls Lane A (or the reverse) is drift: either the
    path is money-path and belongs in LANE_B_EXACT / LANE_B_PREFIXES, or it is offline research and leaves CODEOWNERS."""
    patterns = [pattern.lstrip("/") for pattern, _ in _codeowners_rules()]
    assert len(patterns) == len(set(patterns)), f"duplicate CODEOWNERS rules: {sorted(p for p in patterns if patterns.count(p) > 1)}"
    owned_dirs = {p for p in patterns if p.endswith("/")}
    owned_files = set(patterns) - owned_dirs
    assert owned_dirs == set(LG.LANE_B_PREFIXES), (
        f"CODEOWNERS folders not Lane B: {sorted(owned_dirs - set(LG.LANE_B_PREFIXES))}; "
        f"Lane B folders without a CODEOWNERS rule: {sorted(set(LG.LANE_B_PREFIXES) - owned_dirs)}")
    # Exact Lane B files inside a Lane B folder (the 11 apex/live/ core files) are owned through that folder's rule.
    exact = {p for p in LG.LANE_B_EXACT if not p.startswith(LG.LANE_B_PREFIXES)}
    assert owned_files == exact, (
        f"CODEOWNERS files not Lane B: {sorted(owned_files - exact)}; "
        f"Lane B files without their own CODEOWNERS rule: {sorted(exact - owned_files)}")
    assert not [p for p in owned_files if p.startswith(LG.LANE_B_PREFIXES)], "file rule shadowed by a Lane B folder rule"


def test_w62_offline_paper_modules_left_codeowners_and_stay_lane_a():
    # PAPER_SHADOW_ONLY / LIVE_ORDER_CAPABLE=False and outside the live import graph (tests/test_live_reachability.py);
    # licensing.py keeps its viewer can_control hard lock under the CRITICAL security_audit check instead.
    for path in (
        "apex/app/licensing.py",
        "apex/fund/multi_venue_router.py",
        "apex/fund/master_all_stacks_executor.py",
        "apex/fund/live_edge_paper_trader.py",
        "apex/fund/max_profit_live_blueprint.py",
        "apex/fund/cross_venue_funding_arb_engine.py",
        "apex/fund/onchain_mev_scanner.py",
        "apex/fund/hyperlend_liquidation_indexer.py",
        "apex/fund/solana_jito_bubloo_extractor.py",
        "apex/fund/bubblemap_cluster_alpha.py",
    ):
        assert LG.is_lane_a_code(path), path
        assert _codeowners_last_match(_codeowners_rules(), path) is None, path


def test_w57_promoted_deploy_risk_and_conftest_paths_are_lane_b():
    promoted = (
        "apex/desk/risk.py",
        "deploy/mainnet_start.py",
        "deploy/compose.yml",
        "deploy/Dockerfile",
        ".dockerignore",
        "deploy/caddy_apex_terminal.Caddyfile",
        "APEX Mainnet.bat",
        "deploy/systemd/apex-mev-fleet.service",
        "tests/conftest.py",
    )
    for path in promoted:
        assert LG.is_lane_b(path) is True, path
        assert LG.is_neutral(path) is False, path
        assert LG.is_lane_a_code(path) is False, path

        no_label = LG.evaluate_paths([path], pr_labels=[], require_lane_b_label=True)
        assert no_label["ok"] is False and no_label["verdict"] == "FAIL_MISSING_LANE_B_LABEL", (path, no_label)

        with_label = LG.evaluate_paths([path], pr_labels=["lane-b"], require_lane_b_label=True)
        assert with_label["ok"] is True and with_label["verdict"] == "PASS_LANE_B", (path, with_label)

        mixed = LG.evaluate_paths([path, "apex/app/static/v2/app.js"], pr_labels=["lane-b"], require_lane_b_label=True)
        assert mixed["ok"] is False and mixed["verdict"] == "FAIL_MIXED_A+B", (path, mixed)

    # The non-signing dry-run soak harness stays Lane A (deploy/fleet_supervisor.mjs moved to Lane B in W58 PR-B6,
    # see the W58 test below); ordinary test modules stay neutral.
    assert LG.is_lane_b("deploy/soak_all_bots.mjs") is False
    assert LG.is_neutral("deploy/soak_all_bots.mjs") is False
    assert LG.is_lane_a_code("deploy/soak_all_bots.mjs") is True

    assert LG.is_lane_b("tests/test_mainnet.py") is False
    assert LG.is_neutral("tests/test_mainnet.py") is True
    assert LG.is_lane_a_code("tests/test_mainnet.py") is False


W58_FLEET_SUPERVISOR = "deploy/fleet_supervisor.mjs"
# deploy/ modules loaded inside the live-signing processes (the JS import-graph test below proves the list is complete).
W58_LIVE_DEPLOY_MODULES = (
    "deploy/multichain_route_cache_engine.mjs",   # top-level import of 5 Stage 1 runners
    "deploy/multiregion_vps_orchestrator.mjs",    # dynamic import() of the fleet supervisor
)
# Wave 58 Stage 1 live-signing bot folder -> the runner the fleet supervisor launches from it.
W58_STAGE1_BOT_RUNNERS = {
    "sui_mev_bot/": "sui_mev_bot/sui_keeper.mjs",
    "keepers_evm/": "keepers_evm/keeper_runner.mjs",
    "evm_hidden_edges_bot/": "evm_hidden_edges_bot/hidden_edges_runner.mjs",
    "univ4_fluid_bot/": "univ4_fluid_bot/univ4_fluid_runner.mjs",
    "oracle_rebase_bot/": "oracle_rebase_bot/oracle_rebase_runner.mjs",
    "stablecoin_depeg_bot/": "stablecoin_depeg_bot/depeg_runner.mjs",
    "sol_jito_bot/": "sol_jito_bot/sol_jito_runner.mjs",
    "meme_jito_bot/": "meme_jito_bot/meme_jito_runner.mjs",
}


def test_w58_promoted_stage1_live_bot_folders_and_supervisor_are_lane_b():
    # Promoted before PR-B7..B9 put real keypair/EOA/V3/Jito signers into these folders.
    for path in (W58_FLEET_SUPERVISOR, *W58_LIVE_DEPLOY_MODULES):
        assert path in LG.LANE_B_EXACT, path
    for folder in W58_STAGE1_BOT_RUNNERS:
        assert folder in LG.LANE_B_PREFIXES, folder

    rules = _codeowners_rules()
    probes = {path: "/" + path for path in (W58_FLEET_SUPERVISOR, *W58_LIVE_DEPLOY_MODULES)}
    probes.update({runner: "/" + folder for folder, runner in W58_STAGE1_BOT_RUNNERS.items()})
    for path, own_rule in probes.items():
        assert (ROOT / path).is_file(), f"probe {path} is not a real file"
        assert LG.is_lane_b(path) is True, path
        assert LG.is_neutral(path) is False, path
        assert LG.is_lane_a_code(path) is False, path

        no_label = LG.evaluate_paths([path], pr_labels=[], require_lane_b_label=True)
        assert no_label["ok"] is False and no_label["verdict"] == "FAIL_MISSING_LANE_B_LABEL", (path, no_label)

        with_label = LG.evaluate_paths([path], pr_labels=["lane-b"], require_lane_b_label=True)
        assert with_label["ok"] is True and with_label["verdict"] == "PASS_LANE_B", (path, with_label)

        mixed = LG.evaluate_paths([path, "apex/app/static/v2/app.js"], pr_labels=["lane-b"], require_lane_b_label=True)
        assert mixed["ok"] is False and mixed["verdict"] == "FAIL_MIXED_A+B", (path, mixed)

        hit = _codeowners_last_match(rules, path)
        assert hit is not None, f"{path} not covered by .github/CODEOWNERS"
        assert hit[0] == own_rule, (path, hit)   # mirrored by its own anchored literal rule

    # Each bot's own tests and env template sit inside the folder, so they are Lane B with it.
    for nested in ("sui_mev_bot/test/unit/wave58_sui_fixes.test.mjs", "meme_jito_bot/env.example"):
        assert LG.is_lane_b(nested) and _codeowners_last_match(rules, nested) is not None, nested

    # The read-only scanner and the fee-advisory bot do not sign, so they stay Lane A.
    for lane_a in ("hypercore_evm_arb/hypercore_arb_runner.mjs", "pga_gas_optimizer/pga_runner.mjs"):
        assert LG.is_lane_b(lane_a) is False, lane_a
        assert LG.is_lane_a_code(lane_a) is True, lane_a
        res = LG.evaluate_paths([lane_a], pr_labels=[], require_lane_b_label=True)
        assert res["ok"] is True and res["verdict"] == "PASS_LANE_A", (lane_a, res)


_JS_EXTS = (".mjs", ".js", ".cjs")
# Relative module specifiers in `import ... from`, `export ... from`, `import "x"`, `import("x")` and `require("x")`
# (with or without an extension), plus every quoted relative .mjs/.js/.cjs path, which also covers computed loaders
# such as NATIVE_ADDON_SPECIFIERS -> import(new URL(spec, import.meta.url).href). Comments are scanned too (fail-closed).
_JS_IMPORT_SPEC = re.compile(r"""(?:\bfrom|\bimport|\brequire)\s*\(?\s*(['"`])(\.\.?/[^'"`]+)\1""")
_JS_REL_JS_PATH = re.compile(r"""(['"`])(\.\.?/[^'"`\s]+?\.(?:mjs|cjs|js))\1""")


def _is_js_test_or_vendor(rel: str) -> bool:
    *dirs, name = rel.split("/")
    return any(d in ("test", "tests", "__tests__", "node_modules") for d in dirs) or ".test." in name or ".spec." in name


def _js_relative_refs(src: str, rel: str) -> set[str]:
    specs = {m.group(2) for rx in (_JS_IMPORT_SPEC, _JS_REL_JS_PATH) for m in rx.finditer(src)}
    return {posixpath.normpath(posixpath.join(posixpath.dirname(rel), spec)) for spec in specs}


def _w58_live_js_import_graph() -> tuple[set[str], set[tuple[str, str]]]:
    """Transitive relative-import closure of the supervisor and every non-test file in the 8 Stage 1 folders."""
    roots = {W58_FLEET_SUPERVISOR}
    for folder in W58_STAGE1_BOT_RUNNERS:
        for p in (ROOT / folder).rglob("*"):
            rel = p.relative_to(ROOT).as_posix()
            if p.is_file() and p.suffix in _JS_EXTS and not _is_js_test_or_vendor(rel):
                roots.add(rel)
    seen, edges, queue = set(roots), set(), sorted(roots)
    while queue:
        src = queue.pop()
        for tgt in _js_relative_refs((ROOT / src).read_text(encoding="utf-8", errors="replace"), src):
            edges.add((src, tgt))
            if tgt not in seen and tgt.endswith(_JS_EXTS) and (ROOT / tgt).is_file():
                seen.add(tgt)
                queue.append(tgt)
    return seen, edges


def test_js_relative_ref_scanner_sees_every_import_form():
    src = (
        'import { a } from "../deploy/x.mjs";\n'
        "export * from './y.js';\n"
        'import "./side_effect.mjs";\n'
        'const m = await import("../deploy/dyn.mjs");\n'
        "const t = await import(`./tpl.mjs`);\n"
        'const c = require("../lib/cjs_dep");\n'
        'export const NATIVE_ADDON_SPECIFIERS = Object.freeze(["../rust/apex-napi/index.mjs"]);\n'
        'const stateDir = new URL("../state/paper/bot/", import.meta.url);\n'   # a data path, not a module
    )
    assert _js_relative_refs(src, "bot/runner.mjs") == {
        "deploy/x.mjs", "bot/y.js", "bot/side_effect.mjs", "deploy/dyn.mjs", "bot/tpl.mjs", "lib/cjs_dep",
        "rust/apex-napi/index.mjs",
    }
    assert _is_js_test_or_vendor("sui_mev_bot/test/unit/a.test.mjs") and _is_js_test_or_vendor("x/node_modules/p/i.js")
    assert not _is_js_test_or_vendor("sui_mev_bot/sui_keeper.mjs")


def test_w58_live_signing_js_import_graph_stays_inside_lane_b():
    # The supervisor and the Stage 1 runners run in live-signing Node processes: every module they load, directly or
    # transitively, must be Lane B, or a Lane A PR could change code that runs next to the signers.
    reachable, edges = _w58_live_js_import_graph()
    leaks = sorted((src, tgt) for src, tgt in edges if not LG.is_lane_b(tgt))
    assert leaks == [], f"live-signing JS loads non-Lane-B modules: {leaks}"
    assert all(LG.is_lane_b(p) for p in reachable)
    # The scan must see the imports that motivated it, or it proves nothing.
    for runner in ("sui_mev_bot/sui_keeper.mjs", "keepers_evm/keeper_runner.mjs", "univ4_fluid_bot/univ4_fluid_runner.mjs",
                   "oracle_rebase_bot/oracle_rebase_runner.mjs", "stablecoin_depeg_bot/depeg_runner.mjs"):
        assert (runner, "deploy/multichain_route_cache_engine.mjs") in edges, runner         # static import
    assert (W58_FLEET_SUPERVISOR, "deploy/multiregion_vps_orchestrator.mjs") in edges          # dynamic import()
    assert set(W58_LIVE_DEPLOY_MODULES) <= reachable
    assert "rust/apex-napi/index.mjs" in reachable                                            # computed native loader


def _resolve_apex_module_path(mod_name: str) -> str | None:
    parts = [p for p in mod_name.split(".") if p]
    if not parts or parts[0] != "apex":
        return None
    py_path = ROOT.joinpath(*parts).with_suffix(".py")
    if py_path.is_file():
        return py_path.relative_to(ROOT).as_posix()
    pkg_init = ROOT.joinpath(*parts, "__init__.py")
    if pkg_init.is_file():
        return pkg_init.relative_to(ROOT).as_posix()
    return None


def _direct_apex_imports(rel_path: str) -> set[str]:
    tree = ast.parse((ROOT / rel_path).read_text(encoding="utf-8"), filename=rel_path)
    pkg = rel_path[:-3].split("/")[:-1]
    found: set[str] = set()

    def add(mod_name: str) -> None:
        resolved = _resolve_apex_module_path(mod_name)
        if resolved is not None:
            found.add(resolved)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("apex"):
                    add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                base = pkg[: max(0, len(pkg) - node.level + 1)]
                mod = ".".join(base + ([node.module] if node.module else []))
            else:
                mod = node.module or ""
            if mod.startswith("apex"):
                add(mod)
                for alias in node.names:
                    add(f"{mod}.{alias.name}")
    return found


def test_live_core_desk_and_risk_imports_are_all_lane_b():
    """ci-hygiene-01: direct apex/desk/*.py (excl. __init__.py) and apex/risk*.py imports from live core must be Lane B."""
    sources = (
        "apex/live/hl_core_exec.py",
        "apex/live/mainnet.py",
        "apex/desk/execution.py",
    )
    checked: set[str] = set()
    for src in sources:
        for mod in sorted(_direct_apex_imports(src)):
            is_desk_mod = mod.startswith("apex/desk/") and mod != "apex/desk/__init__.py"
            is_risk_mod = mod.startswith("apex/risk") and mod.endswith(".py")
            if is_desk_mod or is_risk_mod:
                checked.add(mod)
                assert LG.is_lane_b(mod), f"{src} directly imports {mod}, which must be Lane B"
    assert {"apex/desk/execution.py", "apex/desk/risk.py", "apex/risk_guardrails.py"} <= checked

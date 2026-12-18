"""CI & local Two-Lane path guard for APEX.

Mechanically enforces the boundary between:
  - Lane B (Live Money, Risk, Auth/RBAC, Sealed MEV Kit, Protected Registry & CI)
  - Lane A (Creative Lab, Offline Research, Scanners, Simulators & UI)

Rules:
  1. A PR may NOT mix Lane B files with Lane A production code (`FAIL_MIXED_A+B`).
     Shared/neutral paths (`tests/`, `docs/`, `AGENTS.md`, `CLAUDE.md`, `.gitignore`)
     are permitted alongside either lane (except protected `docs/HL_EDGE.md` and the
     gate tests listed in `LANE_B_EXACT`, which are strictly Lane B).
  2. In CI (`--require-lane-b-label`), any PR touching Lane B files MUST carry the
     `lane-b` GitHub label so live/security/CI paths are never modified silently.

Diffs are read with `--no-renames -z`: a rename is reported as delete-old + add-new
(so moving a Lane B file away from its protected path is still Lane B), and paths are
NUL-separated so git never C-quotes a non-ASCII name past the prefix checks.
Every Lane B path must also be covered by `.github/CODEOWNERS` (tests/test_lane_guard.py).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Iterable, Sequence

LANE_B_EXACT: frozenset[str] = frozenset({
    # 16 live money, execution, risk, durable I/O & ledger files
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
    "apex/desk/execution.py",
    "apex/desk/risk.py",               # imported directly by hl_core_exec.py, mainnet.py & desk/execution.py
    "apex/ratelimit.py",
    "apex/risk_guardrails.py",
    "apex/fsutil.py",
    "apex/fund/ledger.py",
    "apex/fund/ledger_verify.py",
    # Live runner registry, switches, security, auth & protected research gates
    "apex/live/oms_switches.py",
    "apex/execution/brokers.py",       # CCXT/MT5 order & protective stop execution
    "apex/singleton.py",               # OS process locks for mainnet/testnet/keepalive loops
    "apex/core_bridge.py",             # FFI bridge to rust/apex-core rounding & order kernels
    "apex/version_guard.py",           # refuses to sign with an untested ccxt (mainnet signer)
    "apex/compact.py",                 # rewrites recorded tape/outcome data in place
    "requirements.lock",               # pinned dependency supply chain (moves with TESTED_CCXT)
    "apex/runner_names.py",
    "apex/app/server.py",
    "apex/app/controls.py",            # arms mainnet, sets cap_usd, writes HALT/FLATTEN
    "apex/security_audit.py",
    "apex/trials.py",
    "docs/HL_EDGE.md",
    # Protected active runners & launchers (AGENTS.md)
    "scripts/fund_tick.py",
    "scripts/keepalive.ps1",
    "scripts/install_all_tasks.ps1",
    "scripts/verify.ps1",              # local Fast Gate launcher; scanned by Rule 6 in tests/test_live_reachability.py
    "apex/research_jobs.py",
    # Production/mainnet deployment artifacts & desktop launcher
    "deploy/mainnet_start.py",
    "deploy/compose.yml",
    "deploy/Dockerfile",
    ".dockerignore",
    "deploy/caddy_apex_terminal.Caddyfile",
    "APEX Mainnet.bat",
    "deploy/fleet_supervisor.mjs",     # armed gas-floor watchdog & GLOBAL_HALT supervisor for live MEV fleet
    "deploy/test/fleet_supervisor.test.mjs",  # Fast Gate asserts the production systemd supervisor contract
    "deploy/multichain_route_cache_engine.mjs",  # top-level import of 5 Stage 1 live-signing runners
    "deploy/multiregion_vps_orchestrator.mjs",   # dynamic import() of deploy/fleet_supervisor.mjs
    # The lane guard, global pytest hooks, and the tests that ARE the gates cannot be weakened in a Lane A PR
    "scripts/check_lane_guard.py",
    "tests/conftest.py",
    "tests/test_lane_guard.py",
    "tests/test_live_reachability.py",
    "tests/test_runner_names.py",
    "tests/test_evidence_laneD.py",
})

LANE_B_PREFIXES: tuple[str, ...] = (
    "apex/live/",      # whole folder: fast_watch, twin_exec, testnet_check, ... drive testnet/paper order flow
    "apex/carry_exec/",  # cross-venue Binance/HL carry executor & margin defense
    "rust/",           # compiled Rust HL rounding oracle & order-size kernels
    ".github/",        # workflows, actions, CODEOWNERS, dependabot, ...
    "mev_bot/",
    "contracts/",
    "deploy/systemd/", # production systemd service/timer units
    # Wave 58 Stage 1 live-signing bot folders (real keypair/EOA/V3/Jito signers land in PR-B7..B9).
    # hypercore_evm_arb/ and pga_gas_optimizer/ stay Lane A: read-only scanner / fee advisory, non-signing.
    "sui_mev_bot/",
    "keepers_evm/",
    "evm_hidden_edges_bot/",
    "univ4_fluid_bot/",
    "oracle_rebase_bot/",
    "stablecoin_depeg_bot/",
    "sol_jito_bot/",
    "meme_jito_bot/",
)

NEUTRAL_PREFIXES: tuple[str, ...] = (
    "tests/",
    "docs/",
)

NEUTRAL_EXACT: frozenset[str] = frozenset({
    "AGENTS.md",
    "CLAUDE.md",
    "HANDOFF.md",
    ".gitignore",
    ".gitattributes",
})


def normalize_path(path: str) -> str:
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def is_lane_b(path: str) -> bool:
    p = normalize_path(path)
    return p in LANE_B_EXACT or p.startswith(LANE_B_PREFIXES)


def is_neutral(path: str) -> bool:
    p = normalize_path(path)
    if is_lane_b(p):
        return False
    return p in NEUTRAL_EXACT or p.startswith(NEUTRAL_PREFIXES)


def is_lane_a_code(path: str) -> bool:
    p = normalize_path(path)
    return bool(p) and not is_lane_b(p) and not is_neutral(p)


def evaluate_paths(
    paths: Iterable[str],
    *,
    pr_labels: Iterable[str] = (),
    require_lane_b_label: bool = False,
) -> dict:
    clean = sorted({normalize_path(p) for p in paths if normalize_path(p)})
    lane_b = [p for p in clean if is_lane_b(p)]
    lane_a = [p for p in clean if is_lane_a_code(p)]
    neutral = [p for p in clean if is_neutral(p)]
    labels = {lbl.strip().lower() for lbl in pr_labels if lbl.strip()}

    if not clean:
        ok, code, reason = True, "PASS_EMPTY", "No changed files."
    elif lane_b and lane_a:
        ok = False
        code = "FAIL_MIXED_A+B"
        reason = (
            f"PR mixes {len(lane_b)} Lane B protected file(s) with {len(lane_a)} Lane A file(s). "
            "Split live/security/CI/MEV changes into a dedicated small Lane B PR labeled `lane-b`."
        )
    elif lane_b:
        if require_lane_b_label and "lane-b" not in labels:
            ok = False
            code = "FAIL_MISSING_LANE_B_LABEL"
            reason = (
                f"PR modifies {len(lane_b)} Lane B protected file(s) without the required `lane-b` PR label."
            )
        else:
            ok = True
            code = "PASS_LANE_B"
            reason = f"Pure Lane B PR ({len(lane_b)} Lane B, {len(neutral)} shared test/doc files)."
    else:
        ok = True
        code = "PASS_LANE_A"
        reason = f"Pure Lane A PR ({len(lane_a)} Lane A, {len(neutral)} shared test/doc files; 0 Lane B)."

    return {
        "ok": ok,
        "verdict": code,
        "reason": reason,
        "lane_b_files": lane_b,
        "lane_a_files": lane_a,
        "neutral_files": neutral,
        "labels": sorted(labels),
    }


def _git_z(root: Path, cmd: str, *args: str) -> list[str]:
    """Run `git <cmd> -z ...` (NUL-separated, never C-quoted) and return the non-empty paths."""
    out = subprocess.check_output(
        ["git", "-C", str(root), cmd, "-z", *args],
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return [p for p in out.split("\0") if p.strip()]


def _git_changed_files(root: Path, base: str, head: str) -> list[str]:
    return _git_z(root, "diff", "--name-only", "--no-renames", f"{base}...{head}")


def _git_working_tree_files(root: Path) -> list[str]:
    tracked = _git_z(root, "diff", "--name-only", "--no-renames", "HEAD")
    untracked = _git_z(root, "ls-files", "--others", "--exclude-standard")
    return [*tracked, *untracked]


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="APEX Two-Lane PR path guard")
    ap.add_argument("--root", default=".", help="Repository root directory")
    ap.add_argument("--base", help="Base git ref/SHA for three-dot PR diff")
    ap.add_argument("--head", default="HEAD", help="Head git ref/SHA for PR diff")
    ap.add_argument("--working-tree", action="store_true", help="Check local uncommitted working tree")
    ap.add_argument("--files", nargs="*", help="Explicit file list to evaluate")
    ap.add_argument("--pr-labels", default=None, help="Comma-separated PR labels (defaults to $PR_LABELS)")
    ap.add_argument(
        "--require-lane-b-label",
        action="store_true",
        help="Require `lane-b` label whenever any Lane B file is touched",
    )
    ap.add_argument("--json", action="store_true", help="Emit JSON result")
    args = ap.parse_args(argv)

    root = Path(args.root).resolve()
    if args.files is not None:
        paths = list(args.files)
    elif args.working_tree:
        paths = _git_working_tree_files(root)
    elif args.base:
        paths = _git_changed_files(root, args.base, args.head)
    else:
        ap.error("Provide one of --base <ref>, --working-tree, or --files <path...>")

    raw_labels = args.pr_labels if args.pr_labels is not None else os.environ.get("PR_LABELS", "")
    labels = [x.strip() for x in raw_labels.split(",") if x.strip()]
    res = evaluate_paths(paths, pr_labels=labels, require_lane_b_label=args.require_lane_b_label)

    if args.json:
        print(json.dumps(res, indent=2))
    else:
        status = "PASS" if res["ok"] else "FAIL"
        print(f"[LANE_GUARD {status}] {res['verdict']}: {res['reason']}")
        if res["lane_b_files"]:
            print("  Lane B files:", ", ".join(res["lane_b_files"][:20]))
        if not res["ok"] and res["lane_a_files"]:
            print("  Lane A files:", ", ".join(res["lane_a_files"][:20]))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

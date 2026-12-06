"""Read-only delivery outcome metrics for the APEX repo (W68 Blueprint PR 5, Pure Lane A).

Four outcome metrics, computed only from live git metadata and files in the working tree (no hand-kept logs):

  (a) throughput   commits and PRs landed in the rolling window, split lane_b vs lane_a_or_other by the subject tag. A subject is
                   lane_b when it carries the `lane-b` label form (hyphenated, any case); prose such as "zero Lane B files" does not
                   count. `lane_a_tagged` (a "Lane A" / "lane-a" tag) is reported as a sub-count of lane_a_or_other.
  (b) rework       commits whose subject is a revert (`Revert "..."` / `revert:` at the start; a mid-subject "revert detection" is a
                   feature, not rework), a flake fix (`flake` / `flaky`), a `follow-up`, a `review P<n>` fix or a `post-merge` fix,
                   and their share of all non-merge commits in the window (null when the window holds no commits).
  (c) sprawl       non-root git worktrees (`git worktree list --porcelain`, prunable entries counted apart), local branches and
                   local branches already merged into --base by ancestry (squash merges are not ancestors, so this is a floor).
  (d) backlog      list items under `## Open PRs & Owner Decisions` in docs/AGENT_HANDOFF.md and files in docs/pending/.

Honesty rule: anything that cannot be read is reported as null with status "unknown" and a reason, never as 0. A non-git root makes
(a)-(c) unknown; a shallow clone whose boundary falls inside the window makes (a)-(b) unknown (history is cut short).

Read-only: every git call runs `git --no-optional-locks` (no index refresh, no lock files), never fetches and never writes.
Usage: python scripts/delivery_metrics.py [--root DIR] [--days 14] [--base origin/feat/agent-desk] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

SCHEMA = "apex.delivery_metrics.v1"
ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DAYS = 14
DEFAULT_BASE = "origin/feat/agent-desk"
HANDOFF_REL = "docs/AGENT_HANDOFF.md"
PENDING_REL = "docs/pending"
DECISIONS_HEADING = "## Open PRs & Owner Decisions"
GIT_TIMEOUT_S = 60

LANE_B_TAG = re.compile(r"\blane-b\b", re.IGNORECASE)
LANE_A_TAG = re.compile(r"\blane[- ]a\b", re.IGNORECASE)
PR_SQUASH = re.compile(r"\(#(\d+)\)\s*$")
PR_MERGE = re.compile(r"^Merge pull request #(\d+)\b")
REWORK_PATTERNS: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("revert", re.compile(r"^\s*revert\b", re.IGNORECASE)),
    ("flake", re.compile(r"\bflak(?:e|es|y|iness)\b", re.IGNORECASE)),
    ("follow_up", re.compile(r"\bfollow[- ]?ups?\b", re.IGNORECASE)),
    ("review_p", re.compile(r"\breview\s+P\d", re.IGNORECASE)),
    ("post_merge", re.compile(r"\bpost-merge\b", re.IGNORECASE)),
)
LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\S")

UNKNOWN = "unknown"


class GitUnavailable(RuntimeError):
    """git is missing, the root is not a work tree, or a read failed: the metric is unknown, never zero."""


# ================================================================================================ git (read-only)
def git(root: Path, *args: str) -> str:
    """Run one read-only git command in root and return stdout. Raises GitUnavailable on any failure."""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        proc = subprocess.run(["git", "--no-optional-locks", "-C", str(root), *args], capture_output=True, timeout=GIT_TIMEOUT_S,
                              env=env, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        raise GitUnavailable(f"git {args[0] if args else ''}: {type(e).__name__}") from None
    if proc.returncode != 0:
        msg = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise GitUnavailable(f"git {args[0] if args else ''} exit {proc.returncode}: {msg[0] if msg else ''}")
    return proc.stdout.decode("utf-8", "replace")


def git_toplevel(root: Path) -> Path:
    if git(root, "rev-parse", "--is-inside-work-tree").strip() != "true":
        raise GitUnavailable("not inside a git work tree")
    return Path(git(root, "rev-parse", "--show-toplevel").strip())


def shallow_boundary_times(root: Path) -> List[int]:
    """Commit times (unix s) of the shallow-clone boundary commits; empty for a complete clone."""
    if git(root, "rev-parse", "--is-shallow-repository").strip() != "true":
        return []
    path = Path(git(root, "rev-parse", "--git-path", "shallow").strip())
    if not path.is_absolute():
        path = root / path
    try:
        shas = [s for s in path.read_text(encoding="ascii").split() if s]
    except OSError as e:
        raise GitUnavailable(f"shallow clone, boundary list unreadable: {type(e).__name__}") from None
    if not shas:
        raise GitUnavailable("shallow clone with an empty boundary list")
    out = git(root, "show", "-s", "--format=%ct", *shas)
    return [int(x) for x in out.split()]


# ================================================================================================ classification (pure)
def classify_lane(subject: str) -> str:
    """'lane_b' when the subject carries the hyphenated lane-b tag, else 'lane_a_or_other'."""
    return "lane_b" if LANE_B_TAG.search(subject) else "lane_a_or_other"


def is_lane_a_tagged(subject: str) -> bool:
    return classify_lane(subject) == "lane_a_or_other" and bool(LANE_A_TAG.search(subject))


def rework_kinds(subject: str) -> List[str]:
    """The rework families a subject matches (empty: not rework)."""
    return [name for name, rx in REWORK_PATTERNS if rx.search(subject)]


def pr_number(subject: str) -> Optional[int]:
    """The PR a commit landed, from a squash subject `... (#123)` or a `Merge pull request #123` merge."""
    m = PR_MERGE.match(subject) or PR_SQUASH.search(subject)
    return int(m.group(1)) if m else None


def rework_ratio(rework: int, total: int) -> Optional[float]:
    """rework / total rounded to 4 places; None (unknown) for an empty window instead of a fake 0."""
    if total < 0 or rework < 0 or rework > total:
        raise ValueError(f"bad counts rework={rework} total={total}")
    return None if total == 0 else round(rework / total, 4)


def summarize_commits(commits: Iterable[Tuple[str, int]]) -> Dict[str, Any]:
    """Throughput and rework from (subject, parent_count) pairs. Merge commits count only as PR landings."""
    by_lane = {"lane_b": 0, "lane_a_or_other": 0}
    prs: Dict[str, set] = {"lane_b": set(), "lane_a_or_other": set()}
    lane_a_tagged = 0
    rework: Dict[str, int] = {name: 0 for name, _ in REWORK_PATTERNS}
    rework_total = 0
    rework_samples: List[str] = []
    total = 0
    for subject, parents in commits:
        lane = classify_lane(subject)
        num = pr_number(subject)
        if num is not None:
            prs[lane].add(num)
        if parents > 1:
            continue
        total += 1
        by_lane[lane] += 1
        lane_a_tagged += is_lane_a_tagged(subject)
        kinds = rework_kinds(subject)
        if kinds:
            rework_total += 1
            for k in kinds:
                rework[k] += 1
            if len(rework_samples) < 10:
                rework_samples.append(subject[:160])
    # A PR number seen under both lanes (squash + merge subject) is counted once, under lane_b.
    prs["lane_a_or_other"] -= prs["lane_b"]
    return {
        "throughput": {"status": "ok", "commits_total": total, "commits": dict(by_lane), "lane_a_tagged_commits": lane_a_tagged,
                       "prs_landed_total": len(prs["lane_b"]) + len(prs["lane_a_or_other"]),
                       "prs_landed": {k: len(v) for k, v in prs.items()}},
        "rework": {"status": "ok", "rework_commits": rework_total, "commits_total": total,
                   "rework_ratio": rework_ratio(rework_total, total), "by_kind": rework, "samples": rework_samples},
    }


def count_decision_items(handoff_text: str, heading: str = DECISIONS_HEADING) -> Optional[int]:
    """List items (bullets and numbered steps, nested included) under the heading, up to the next `## `. None: heading absent."""
    lines = handoff_text.splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.strip().startswith(heading)), None)
    if start is None:
        return None
    n = 0
    for ln in lines[start + 1:]:
        if ln.startswith("## ") or ln.startswith("# "):
            break
        n += bool(LIST_ITEM.match(ln))
    return n


def parse_worktrees(porcelain: str) -> Dict[str, int]:
    """Counts from `git worktree list --porcelain`: the first record is the main worktree, the rest are linked."""
    records = [r for r in re.split(r"\n\s*\n", porcelain.strip()) if r.strip()]
    linked = records[1:]
    prunable = sum(1 for r in linked if any(ln.startswith("prunable") for ln in r.splitlines()))
    return {"worktrees_total": len(records), "non_root_worktrees": len(linked), "prunable_worktrees": prunable}


# ================================================================================================ metrics
def _unknown(reason: str, **extra: Any) -> Dict[str, Any]:
    return {"status": UNKNOWN, "reason": reason, **extra}


def commit_metrics(root: Path, since_s: int) -> Dict[str, Any]:
    try:
        for t in shallow_boundary_times(root):
            if t >= since_s:
                reason = "shallow clone: history is cut inside the window"
                return {"throughput": _unknown(reason, commits_total=None, prs_landed_total=None),
                        "rework": _unknown(reason, rework_commits=None, rework_ratio=None)}
        out = git(root, "log", f"--max-age={since_s}", "--format=%P%x1f%s%x1e", "HEAD")
    except GitUnavailable as e:
        return {"throughput": _unknown(str(e), commits_total=None, prs_landed_total=None),
                "rework": _unknown(str(e), rework_commits=None, rework_ratio=None)}
    pairs = []
    for rec in out.split("\x1e"):
        rec = rec.strip("\n")
        if not rec:
            continue
        parents, _, subject = rec.partition("\x1f")
        pairs.append((subject, len(parents.split())))
    return summarize_commits(pairs)


def sprawl_metrics(root: Path, base: str) -> Dict[str, Any]:
    try:
        wt = parse_worktrees(git(root, "worktree", "list", "--porcelain"))
        branches = [b for b in git(root, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines() if b.strip()]
    except GitUnavailable as e:
        return _unknown(str(e), non_root_worktrees=None, local_branches=None, merged_branches=None)
    out: Dict[str, Any] = {"status": "ok", **wt, "local_branches": len(branches), "base": base}
    try:
        git(root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
        merged = [b for b in git(root, "for-each-ref", f"--merged={base}", "--format=%(refname:short)", "refs/heads").splitlines()
                  if b.strip()]
        out["merged_branches"] = len(merged)
    except GitUnavailable:
        out["merged_branches"] = None
        out["merged_branches_status"] = UNKNOWN
        out["merged_branches_reason"] = f"base ref {base!r} not found"
    return out


def backlog_metrics(root: Path) -> Dict[str, Any]:
    out: Dict[str, Any] = {"status": "ok"}
    handoff = root / HANDOFF_REL
    try:
        items = count_decision_items(handoff.read_text(encoding="utf-8"))
        out["open_decision_items"] = items
        if items is None:
            out["status"] = UNKNOWN
            out["reason"] = f"heading {DECISIONS_HEADING!r} not found in {HANDOFF_REL}"
    except OSError as e:
        out.update(status=UNKNOWN, reason=f"{HANDOFF_REL} unreadable: {type(e).__name__}", open_decision_items=None)
    pending = root / PENDING_REL
    if pending.is_dir():
        out["pending_specs"] = sum(1 for p in pending.rglob("*") if p.is_file() and not p.name.startswith("."))
    else:
        out["pending_specs"] = None
        out["pending_status"] = UNKNOWN
        out["pending_reason"] = f"{PENDING_REL}/ not found"
        out["status"] = UNKNOWN
    return out


def compute(root: Path = ROOT, days: int = DEFAULT_DAYS, base: str = DEFAULT_BASE, now_s: Optional[int] = None) -> Dict[str, Any]:
    """The full report (schema apex.delivery_metrics.v1). Read-only."""
    if days <= 0:
        raise ValueError("days must be positive")
    root = Path(root).resolve()
    now = int(time.time()) if now_s is None else int(now_s)
    since = now - days * 86400
    report: Dict[str, Any] = {
        "schema": SCHEMA, "root": str(root), "window_days": days,
        "window_start_utc": datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generated_at_utc": datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git": {"status": "ok"},
    }
    try:
        top = git_toplevel(root)
        report["git"].update(toplevel=str(top), head=git(root, "rev-parse", "HEAD").strip(),
                             branch=git(root, "rev-parse", "--abbrev-ref", "HEAD").strip())
    except GitUnavailable as e:
        report["git"] = _unknown(str(e))
        reason = f"git metadata unavailable: {e}"
        report["throughput"] = _unknown(reason, commits_total=None, prs_landed_total=None)
        report["rework"] = _unknown(reason, rework_commits=None, rework_ratio=None)
        report["sprawl"] = _unknown(reason, non_root_worktrees=None, local_branches=None, merged_branches=None)
    else:
        report.update(commit_metrics(root, since))
        report["sprawl"] = sprawl_metrics(root, base)
    report["backlog"] = backlog_metrics(root)
    return report


# ================================================================================================ CLI
def _fmt(v: Any) -> str:
    return UNKNOWN if v is None else str(v)


def format_text(r: Dict[str, Any]) -> str:
    t, w, s, b = r["throughput"], r["rework"], r["sprawl"], r["backlog"]
    lines = [f"APEX delivery metrics ({r['window_days']} d from {r['window_start_utc']}, head {_fmt(r['git'].get('head'))[:12]})"]
    if t["status"] == "ok":
        lines.append(f"  throughput  commits {t['commits_total']} (lane_b {t['commits']['lane_b']}, lane_a_or_other "
                     f"{t['commits']['lane_a_or_other']}); PRs {t['prs_landed_total']} (lane_b {t['prs_landed']['lane_b']}, "
                     f"lane_a_or_other {t['prs_landed']['lane_a_or_other']})")
    else:
        lines.append(f"  throughput  unknown ({t['reason']})")
    if w["status"] == "ok":
        lines.append(f"  rework      {w['rework_commits']}/{w['commits_total']} ratio {_fmt(w['rework_ratio'])} {w['by_kind']}")
    else:
        lines.append(f"  rework      unknown ({w['reason']})")
    if s["status"] == "ok":
        lines.append(f"  sprawl      worktrees {s['non_root_worktrees']} non-root ({s['prunable_worktrees']} prunable); branches "
                     f"{s['local_branches']} local, {_fmt(s['merged_branches'])} merged into {s['base']}")
    else:
        lines.append(f"  sprawl      unknown ({s['reason']})")
    lines.append(f"  backlog     open decision items {_fmt(b.get('open_decision_items'))}; pending specs {_fmt(b.get('pending_specs'))}")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only APEX delivery outcome metrics from git and repo state.")
    ap.add_argument("--root", type=Path, default=ROOT, help="repository root (default: this repo)")
    ap.add_argument("--days", type=int, default=DEFAULT_DAYS, help=f"rolling window in days (default {DEFAULT_DAYS})")
    ap.add_argument("--base", default=DEFAULT_BASE, help=f"base ref for merged-branch counts (default {DEFAULT_BASE})")
    ap.add_argument("--json", action="store_true", help="print the report as JSON")
    a = ap.parse_args(argv)
    if a.days <= 0:
        ap.error("--days must be positive")
    report = compute(a.root, a.days, a.base)
    print(json.dumps(report, indent=2, sort_keys=True) if a.json else format_text(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())

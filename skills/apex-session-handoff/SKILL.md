---
name: apex-session-handoff
description: Portable session startup, isolated worktree discipline, verification, docs-only Drive mirror, and handoff checklist for APEX across Claude Code, ChatGPT Codex, and Gemini.
---

# APEX Session Startup & Handoff Skill

## 1. Session Start
1. Read `AGENTS.md`, `docs/GROUND_TRUTH.md` (sections 0 and 6), and the latest entries at the end of `docs/AGENT_HANDOFF.md`.
2. Inspect `git status -sb` and `git worktree list`. Never edit the live trading checkout (`C:\Users\User\apex-trading-system`) directly while background loops or `fund_tick.py` run; create an isolated `git worktree` on a dedicated branch.
3. Recall active project context from shared memory if connected. Never store or retrieve keys, tokens, or account secrets in memory.

## 2. During Work
- Keep one writer per file; coordinate against active `t3/*` or peer branches before editing shared files.
- Live-affecting execution/risk changes ship OFF by default with failing-then-passing offline tests.
- Never submit/cancel real orders, move funds, arm mainnet, restart active trading loops, or read secret files (`state/app/token*`, `state/app/viewers.json`, `state/app/remote.json`, `state/*/run.ps1`, `*.key`, `.env*`) without explicit scoped owner authorization.
- For new strategies: write math spec + failure modes first, separate pure signal logic from I/O, prove lookahead shuffling invariance, propose new trials in `docs/pending/<name>.md` BEFORE touching real data (NEVER edit owner-protected `docs/HL_EDGE.md` or `apex/trials.py` without explicit owner approval), and enforce single-use `HoldoutGuard`.

## 3. Session Close
1. Run local verification before pushing (`python -B scripts/check_lane_guard.py --working-tree`, `python -B -m apex.security_audit --root .`, and targeted offline pytest suites; on Windows pass `-p no:cacheprovider --basetemp=<tempdir>`).
2. Keep `docs/AGENT_HANDOFF.md` concise (`<= 16 KiB` and `<= 125` lines, checked by `tests/test_w68_agent_context_budget.py`): update current state/open approvals in place and archive completed wave entries verbatim into `docs/archive/` with SHA-256 rather than letting the active file bloat.
3. If Google Drive for desktop is installed, run the docs-only mirror (`scripts/mirror_brain_to_drive.ps1 -Dest <drive-folder> -Apply`) — NEVER mirror code, `.git`, `state/`, `data/`, or secrets.
4. Commit cleanly and open/update a PR targeting `feat/agent-desk`.

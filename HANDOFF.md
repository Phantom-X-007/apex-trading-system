# APEX Session Handoff Bus

The canonical, append/prepend-audited session handoff log for all agents (Claude, ChatGPT/Codex, Gemini) lives at:

- **`docs/AGENT_HANDOFF.md`**

Rules (see `AGENTS.md` and `docs/MULTI_PROVIDER_SETUP.md`):
1. Read `AGENTS.md`, `docs/GROUND_TRUTH.md`, and the newest entries of `docs/AGENT_HANDOFF.md` before starting any task.
2. Never edit or delete prior agent entries. Record your completed work, exact test commands/results, owned files, open items, and pending owner approvals in `docs/AGENT_HANDOFF.md`.
3. Never write tokens, API keys, wallet private keys, or full private logs into handoff files or Drive mirrors.

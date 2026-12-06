# Astra workflow configuration (2026-11-12 trial — CLOSED 2026-12-06)

> **Status (2026-12-06): Trial closed & superseded.** `configs/codex-astra.toml` and `.codex/config.toml` now target `gpt-6.2-astra` with `model_reasoning_effort = "high"` for coding and cross-vendor review. Active operating rules live in [`AGENTS.md`](../AGENTS.md). Kept below for historical provenance only.

The owner requested all ten prompting improvements and continuity from Claude on 2026-11-12. `AGENTS.md` is the shared operating policy; `CLAUDE.md` points Claude to it. The project Codex configuration uses `configs/codex-astra.toml` as its reviewable source, installed as `.codex/config.toml`.

| Change | Implementation |
|---|---|
| Ownership | Maintain requested functionality while preserving registered strategy/risk contracts; limit cleanup to task scope. |
| Finish the work | Define acceptance checks, implement, verify and fix relevant regressions; name genuine blockers. |
| Effort and output | Astra, medium effort, low verbosity as a trial for new sessions. |
| Delegation cost | Single agent by default; bounded, authorized delegation with observed usage when available. |
| Stale rules | Narrow skill selection and file reads; identify conflicting requirements instead of silently stopping. |
| Approval boundaries | Authorize local preparation and isolated tests; retain explicit operational boundaries. |
| Specific approvals | Record action, target and limits; reuse existing authorization within scope. |
| Proportionate checks | Relevant behavior tests and required checks; avoid repetitive checks without new evidence. |
| Conversation continuity | Append requirements, use supported compaction, keep a factual handoff. |
| Visible progress | Request automatic reasoning summaries, keep their display enabled, and provide explicit progress updates. |

## Activation and limits

Use a fresh Codex session in this trusted project to load the configuration. CLI/session overrides may take precedence. Confirm the client shows Astra and medium effort. These files cannot change the already-running model's effort or managed permissions. The command-line Codex executable was not on PATH during setup, so client activation must be confirmed in the installed app.

No custom Responses API agent client was changed. The application's analyst provider configuration is a separate workload and is not migrated by this setup. Claude chat history is not automatically imported; the handoff carries operational facts between agents. Global skill files outside the repository are also unchanged.

## Evaluate the trial

For matched tasks, compare high and medium effort on independent copies of the same starting revision. Keep acceptance checks and other settings fixed. Record revision/diff, effective model/effort, pass/fail result, elapsed time, exposed input/output/reasoning and child usage, and actual billed cost if available. Mark unavailable metrics unknown. Do not infer a cost saving from shorter replies or a passing test run. If quality regresses, restore high effort and retain the useful instruction changes independently.

The initial changes are installed together at the owner's request, so this setup alone does not isolate the effect of any individual tip. Further experiments should change one variable at a time.

## References checked during setup

- [Astra prompting guidance](https://developers.openai.com/api/docs/guides/latest-model/gpt-6-astra.md#prompting-best-practices)
- [Skills and instruction maintenance](https://developers.openai.com/blog/rethinking-skills-and-prompts-for-gpt-6-astra)
- [Project configuration precedence](https://learn.chatgpt.com/docs/config-file/config-basic)
- [Codex configuration keys](https://learn.chatgpt.com/docs/config-file/config-reference)

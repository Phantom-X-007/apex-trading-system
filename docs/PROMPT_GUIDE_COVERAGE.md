# Prompt guide coverage (2026-11-12 — Historical Archive)

> **Status (2026-12-06): Superseded.** The 2026-11-12 medium-effort trial is closed; active defaults live in [`AGENTS.md`](../AGENTS.md) and [`configs/codex-astra.toml`](../configs/codex-astra.toml) (`gpt-6.2-astra`, `high` effort). Kept for provenance only.

Read directly from [Agent-Architects/breakdowns](https://github.com/Agent-Architects/breakdowns/blob/main/fable-5-2-prompting/README.md)
on 2026-11-12, GitHub blob `663a4287fd112c58cfea96b06fae2fe82793a503`.
The directory contains one README. These are adaptations of its guidance;
Anthropic-specific settings and reported measurements are not Astra guarantees.

| Source tip | Project implementation |
|---|---|
| 1. Ownership | AGENTS opening scope: maintain broader work, keep small patches bounded, review the diff. |
| 2. Finish | AGENTS completion: implement and verify, recover routine failures, report access boundaries. |
| 3. Effort | `.codex/config.toml`: medium-effort trial and low verbosity; compare high/medium on matched tasks. |
| 4. Delegation | AGENTS cost test, child model check, bounded inputs/output, harness tool-description guidance, quota-failure handoff. |
| 5. Never-rules | AGENTS targeted skill audit and explicit safe retries; establish write success before retrying. |
| 6. Approvals | AGENTS enumerates routine local work and operational approval boundaries. |
| 7. Specific approval | AGENTS records action/target/limits and reuses authorization within scope. |
| 8. Token counters | AGENTS omits prompt countdowns while retaining real spending controls; no inferred OpenAI benchmark result. |
| 9. History | AGENTS append requirements, preserve opaque state, use supported compaction; fresh sessions for system/tool experiments. |
| 10. Silent agent | AGENTS client-rendering diagnosis; Codex requests automatic summaries with their display enabled. Claude display headers do not apply. |

The source also asks for measured experiments: completion correctness, diff,
elapsed time and token usage. `docs/AGENT_WORKFLOW.md` defines the matched-task
comparison. This session has no exposed child-token billing, so no measured
token/cost savings are claimed. Repository instructions cannot alter this running
conversation's model/effort or managed tool definitions; client changes need a
fresh session and may be overridden by session settings.

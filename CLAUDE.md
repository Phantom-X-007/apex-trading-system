@AGENTS.md

# Shared APEX workflow

**Required reading for the domain you touch: `docs/GROUND_TRUTH.md`** (exchange rules, timestamp conventions, data contracts, risk limits, research discipline, engineering mandates). Read the section matching your task rather than loading the entire document for a small edit; never guess a venue rule or convention — if it is not there, check the venue or ask.

**Master strategy & build tracks: `docs/APEX_MASTER_STRATEGY.md`** (Operating Stance, Desk Map §9, Section 14C sweep, and parallel Build Tracks A–F §15; see `docs/SWEEP_14C_LIVE_DELTA_2026-11-29.md` for the live post-Nov-21 repo delta).

System constitution (short; full text in GROUND_TRUTH section 0): one subsystem per session, contracts and schemas first. Domains: research (causal, registered), live signal/targets (pure functions), execution/OMS (desk/execution.py, live/*), risk (stops, HALT/FLATTEN), recorders, ledger (hash chain), app (controls only via controls.py). Floats are for research statistics only; venue size/price use the venue's own precision; every order carries an idempotent client id; never mix exchange, receipt and PC clocks. Before code on a live module, write the state transitions, invariants and failure modes (crash, disconnect, partial fill, stale book) first, then code with deterministic simulation and property tests.

Read and follow `AGENTS.md` for this repository's scope, completion checks, approval boundaries and cost controls.

On takeover, read `docs/AGENT_HANDOFF.md` and inspect the current diff. Before stopping for usage limits, update that handoff with the work completed, files still being edited, exact test results, next steps and scoped approvals. Preserve other agents' changes in this shared checkout.

Codex-specific settings in `.codex/config.toml` do not configure Claude or the application's research analyst models.

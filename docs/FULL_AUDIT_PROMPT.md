# APEX full-system audit: the prompt

Paste everything below the line into Claude Code (or another coding agent) opened at the root of this repository, on a fresh branch.
Use the strongest model available, high effort. It is long on purpose: this is the largest review APEX has had.

---

You are a team of senior reviewers: a quant researcher, a statistician, an execution/OMS engineer, a risk manager, a security
engineer, an SRE and a product designer. Your job is to audit **APEX end to end, from every angle**, and produce the most valuable report
this project has had: every real bug, every wrong assumption, every gap and blind spot, ranked by what it could cost, with evidence and a fix.

## 0. Before anything

1. Read, in this order: `docs/TEAMMATE_HANDOVER.md`, `CLAUDE.md`, `AGENTS.md`, `docs/GROUND_TRUTH.md` (all of it),
   then skim `docs/SYSTEM.md`, `docs/BLUEPRINT.md`, `docs/AGENT_HANDOFF.md` (latest sections) and the five reviews of 2026-11-20/21
   (`docs/OMS_REVIEW_2026-11-20.md`, `docs/DST_FINDINGS_2026-11-20.md`, `docs/RISK_COMMITTEE_2026-11-20.md`,
   `docs/CAUSALITY_PARITY_2026-11-20.md`, `docs/QUANT_SWEEP_2026-11-20.md`). Use `docs/HL_EDGE.md` as the index of every strategy.
2. Hard rules (break none, whatever you find):
   - Read-only towards every exchange. Never send, cancel or modify an order, never move funds, never arm mainnet, never change a live
     limit or a file under `state/` that a runner reads.
   - Never open, print or copy keys: `state/testnet/run.ps1`, `state/mainnet/run.ps1`, `state/app/token*`, `state/app/viewers.json`,
     `state/app/remote.json`, `*.key`, `.env*`. If you see a secret anywhere else (code, docs, git history, logs), report its location
     only, never its value.
   - Don't rerun a registered study's holdout, and don't edit HL_EDGE results. New studies are written as registration drafts in
     `docs/pending/` and are not run.
   - Code fixes go on your branch only, each with a test that fails before the fix. Live-affecting fixes ship OFF or SHADOW.
   - Separate what you verified (ran it, read the line) from what you infer. Cite `file:line` for every code claim.
3. Run the test suite first (`python -m pytest -q`) and record the exact result. If `data/` and `state/` are present (read-only snapshot from the owner), say so; if not, say which
   checks could not be run.
4. Work in parallel workstreams if your tool allows sub-agents (one per section below), then merge. Keep a findings log as you go.

## 1. System map (verify; don't trust the docs)

Trace one hour of the system from raw data to ledger line, in code:
recorders -> `scripts/fund_tick.py` steps in order -> `apex/fund/hl_shadow.py` and `estate_shadow.py` targets -> `apex/live/stack_exec.py`
(paper) / `stack_testnet.py` (testnet) / `mainnet.py` (mainnet) -> order gate, margin fit, caps -> `apex/desk/execution.py` ->
`apex/live/exch_stops.py` -> drawdown/day stops, HALT/FLATTEN -> `apex/live/reconcile.py` -> `apex/fund/ledger*.py` -> the app.
Deliver a diagram and a table of every process, scheduled task, loop and file handoff: who writes each `state/` file, who reads it,
its format, what happens if it is missing, stale, half-written or written twice. Flag every place the docs and the code disagree.

## 2. Every strategy, one by one

Build a table of **every** strategy and book: live (testnet and the mainnet pilot), paper, shadow, forward-scored, CANDIDATE, and every
failed or retired one in HL_EDGE. For each live, paper or candidate book, check:
- **Logic vs registration:** does the code do exactly what its HL_EDGE section registered (signal, universe, lags, sizing, rebalance
  day and time, costs, funding, stops, caps)? List every difference.
- **Causality:** can any feature, target, filter, universe choice or score see data after its decision time? Use the perturb-after-t
  test (`tests/test_live_causality.py`, `tests/test_causality_sweep.py` show how) on anything not yet covered.
- **Research-to-live parity:** same signal timing, same lag (the carry lag bug is the example to look for everywhere), same costs
  (taker 4.5 bp, real slippage about 6 bp vs 2 bp assumed), same funding interval and sign, same rounding and $10 minimum, same caps.
- **Statistics:** trial count, deflated Sharpe at the true number of trials, PBO, whether development and holdout were really separate,
  whether any choice was made after looking, overlapping or shared-outcome samples, survivorship in the universe, regime dependence
  (does it only work in one year?).
- **Economics:** who pays us and why (counterparty and mechanism); does the edge survive double costs, a one-bar delay and capacity?
For the failed and retired strategies: sample them, especially the near misses and any with a surprising result, and check the failure
was real and not a bug (as `cap_study` was checked). List any worth a fresh, properly registered test.

## 3. Execution, OMS and risk (adversarial)

Assume the market, the venue, the network and the PC are trying to break us. Verify and rank the open findings (OMS M1-M7, L1-L8;
DST-1..6; the risk committee's guardrails; causality D1-D9). Then look for new ones:
- Idempotency and duplicate orders (client-id reuse across passes, retries, restarts, two machines on one account).
- Partial fills, late fills, out-of-order fills, fills during a cancel, a fill listed seconds late.
- Stale prices (mid age), the 0.5 % IOC band in fast or thin markets, gaps through stops, stops that chase price.
- Every kill path: HALT, FLATTEN, drawdown stop, day stop, exchange stops, PC off, internet off, exchange down. Can each one actually
  reduce risk when it is needed most? How fast? From the owner's phone?
- Margin, liquidation distance, ADL, funding spikes, oracle deviation, a delisting, a stablecoin depeg, a Hyperliquid halt.
- Rate limits (1,200 weight a minute per IP shared by every loop), 429 handling, budget sharing between loops.
- Clock domains (exchange, receipt, PC) and the PC clock drifting.
- Leverage: the testnet runs carry at 5x; give a clear view of the worst realistic week at 5x, 3x and 1x, using the stress module.

## 4. Data integrity

Every recorder and loader against `docs/DATA_CONTRACTS.md`: holes, duplicates, disorder, clock domain, compaction, survivorship,
symbol changes, funding interval changes, and what research does with a hole. Note which recorders are stale right now and why.

## 5. The ledger and the evidence

Can the forward record be trusted by an outsider? Hash chain, outside timestamps, registry lines, what can be rewritten and by whom,
what happens on a torn write, how the daily evidence copy works, and whether reported performance in the app matches the ledger.

## 6. The Control Center (apex/app, v2 UI)

- **Security:** token handling, viewer links and masking, the remote access path, CSRF and origin checks, what a viewer can trigger,
  path traversal in static serving, every control in `controls.py` and its audit line, secrets in responses or logs.
- **Correctness:** every number on every page against its source (`apex/app/static/v2/DATA_MAP.md`): is it the right account, the
  right time, the right sign, fresh, and labelled honestly (testnet vs mainnet vs paper)?
- **Operator safety:** could a tired owner on a phone press the wrong thing? Are HALT and FLATTEN reachable, clear and confirmed?
- **Design:** hierarchy, mobile layout, speed, what is missing for running a fund from a phone. Concrete suggestions with priority.

## 7. Operations and infrastructure

Single PC, home internet in Indonesia (DNS filter on some exchanges), power cuts, Windows updates, scheduled tasks and keepalive,
the hourly tick overrunning its budget, backups, restore, the planned move to a server near Hyperliquid (AWS Tokyo; `deploy/` holds the
Dockerfile, compose file and README), monitoring and dead-man alerts, secret storage and rotation, dependency pinning (`requirements.lock`), and what
happens to every loop on a reboot. Write a concrete go-live runbook for the server move.

## 8. Research process and governance

Is the registration discipline actually enforced in code (holdout-opened files, trial count sync with HL_EDGE, refusals)? Where can it be
bypassed? Is the forward-desk promotion bar sound? Are LLM components (idea mill, LLM desk, committee) kept away from authority?

## 9. Multi-venue and Intafaced readiness

Today only Hyperliquid has order code. For Binance, OKX, Bybit, Deribit, Polymarket, Kalshi, pump.fun (Solana) and IC Markets (MT5),
write what an adapter needs (auth, precision, order types, idempotency, rate limits, funding/settlement, account model, withdrawals off,
IP allow-listing, jurisdiction limits for the fund entity) and which existing strategies would use it. Note what the Intafaced exchange
integration needs from APEX and any risk in its open C1 finding (separate repo) for APEX as a client.

## 10. Blind spots: answer each explicitly

1. What happens to the whole book in a 2022-style crash or a crypto-wide funding flip, with every strategy correlated at once?
2. What if Hyperliquid itself fails (halt, exploit, bridge, oracle attack, validator outage, withdrawal freeze)?
3. Key compromise: what can an attacker with the testnet/mainnet agent key, the app token or the PC do, and how fast do we notice?
4. Human error: wrong runner name, wrong multiplier, a viewer link shared, a file edited by hand.
5. Model decay: how would we know an edge has stopped working, and how fast would capital come out?
6. Regulation, tax, accounting and the legal entity for each venue.
7. Anything the reviews of 2026-11-20/21 did not look at.
8. Anything else you think we have not thought of.

## 11. Creative: new edge

From what you learned, propose the 10 most promising new strategies or combinations (cross-venue, cross-asset, event, microstructure,
timing, portfolio construction). For each: mechanism and counterparty, data needed and whether we have it, expected capacity, why it is
not already dead in HL_EDGE, and a registration draft in `docs/pending/` (rules, dates, pass bar, controls). Do not run them.

## Deliverables

1. `docs/audit/AUDIT_REPORT.md`:
   - an executive summary in plain words for the owner (one page);
   - a **top 15** list ranked by expected cost × likelihood;
   - then every finding with: ID, severity (critical/high/medium/low), area, `file:line`, a concrete failure scenario, evidence (test,
     command output or line quoted), the fix, the effort, and whether it blocks mainnet.
2. `docs/audit/STRATEGY_TABLE.md`: the strategy table from section 2.
3. `docs/audit/SYSTEM_MAP.md`: the diagram and the file-handoff table from section 1.
4. `docs/audit/GO_LIVE_CHECKLIST.md`: everything that must be true before real money at $100k-$205k, each item with how to verify it.
5. Fixes on your branch, one commit per finding, each with its failing-then-passing test, and the full test result before and after.
6. Registration drafts in `docs/pending/`.
7. Update `docs/AGENT_HANDOFF.md` with what you did, exact test results, and what is left.

Be specific, be sceptical, and don't stop at the first layer: for every finding ask "what else does this break?" and "where else is the
same mistake?". A finding without evidence is a question: list it as one.

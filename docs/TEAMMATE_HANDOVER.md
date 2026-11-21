# APEX: handover for a new team member (2026-11-21)

Read this first, then `CLAUDE.md`, `AGENTS.md` and `docs/GROUND_TRUTH.md`. The audit brief to run is `docs/FULL_AUDIT_PROMPT.md`.

## 1. What APEX is

APEX is the owner's trading system: research, signals, order execution, risk, a hash-chained forward ledger, and a Control Center app.
It runs on one Windows PC in Bali today. It trades Hyperliquid perps (paper, and a testnet account with demo money). Mainnet (real
money) is built but **not armed**. It is planned as the treasury and hedge-fund engine for Intafaced, and later as a multi-venue system
(Binance, OKX, Bybit, Deribit, Polymarket, pump.fun, IC Markets).

- Repo: `github.com/Phantom-X-007/apex-trading-system`, branch `feat/agent-desk`.
- Language: Python 3.13 (Windows). There is also a Rust crate (`rust/apex-core`, PyO3) and optional NautilusTrader and QuantLib.
- Not in git (by design): `data/` (about 13 GB of market data), `state/` (about 1 GB: books, ledger, runner state, operator
  files), `reports/`, `logs/`, `models/`. Without them the tests still run (they use fixtures), but no study can be rerun on real data.
  Ask the owner for a read-only snapshot if you need it. **Never ask for, copy or commit anything under `state/testnet/run.ps1`,
  `state/mainnet/run.ps1`, `state/app/token*`, `state/app/viewers.json`, `state/app/remote.json` or any `*.key` file: those hold keys.**

## 2. How it fits together

```
Public market data (Hyperliquid tape and candles, Binance history, funding, notices, wallets, vaults, outcome markets)
  -> recorders (apex/hl_recorder.py, fullrate.py, venue_recorder.py, wallet_book.py, ...)      [public data only, no keys]
  -> research studies (apex/*.py), each registered in docs/HL_EDGE.md BEFORE it runs, holdouts opened once
  -> live signals and targets (apex/fund/hl_shadow.py, estate_shadow.py -> state/fund/*_targets.json)   [pure functions]
  -> runners (apex/live/stack_exec.py paper; stack_testnet.py testnet; mainnet.py mainnet, not armed)
       -> order gate, margin fit, per-coin and gross caps (apex/live/order_gate.py, stack_exec.py)
       -> execution (apex/desk/execution.py: IOC limits, idempotent client ids, in-flight records)
       -> exchange-side stops (apex/live/exch_stops.py), drawdown and day stops, HALT / FLATTEN
       -> reconcile on start (apex/live/reconcile.py, report only)
  -> forward ledger (apex/fund/ledger*.py: hash chain, outside timestamps)
  -> Control Center (apex/app/*, v2 UI at /v2, controls only via apex/app/controls.py, audit log)
Hourly orchestration: scripts/fund_tick.py (Windows scheduled task). Keepalive: scripts/keepalive.ps1 every 15 min.
Research queue: apex/research_jobs.py, run from the app; queue file state/app/research_queue.txt.
```

Key documents:

| Doc | What it holds |
|---|---|
| `docs/GROUND_TRUTH.md` | Venue rules, clock domains, data contracts, risk limits, research discipline, engineering mandates. Ground truth for everything. |
| `docs/HL_EDGE.md` | The research record: every registered study (sections 1-132), its rules, pass bar and result. Trial count is 302 (`apex/trials.py`). |
| `docs/SYSTEM.md`, `docs/BLUEPRINT.md`, `docs/MASTER_PLAN.md` | Architecture and the lessons so far. |
| `docs/RUNBOOK.md`, `docs/CONTROL_CENTER.md` | How the owner operates it. |
| `docs/AGENT_HANDOFF.md` | Running log of agent work. |
| `docs/OMS_REVIEW_2026-11-20.md`, `docs/DST_FINDINGS_2026-11-20.md`, `docs/RISK_COMMITTEE_2026-11-20.md`, `docs/CAUSALITY_PARITY_2026-11-20.md`, `docs/QUANT_SWEEP_2026-11-20.md` | The five reviews from 2026-11-20/21 and their open findings. |
| `docs/DATA_CONTRACTS.md` | Every recorder's contract (`python -m apex.data_contracts` checks them). |
| `docs/RUST_CORE.md`, `docs/NAUTILUS_TRIAL.md` | The Rust core and the NautilusTrader/QuantLib trial. |
| `docs/pending/*.md` | Registrations and wiring notes waiting to be merged. |

## 3. Where things stand (2026-11-21, 02:40 UTC)

**Trading**
- Testnet runner `stack_core`: carry at 5x with a drawdown throttle, bayes_band at 0.25, no hedge. About $192k demo equity, down about
  $8k since the 2026-11-18 reset.
- Mainnet pilot (`stack_core`, carry 3x, gross cap 2.0, 5 % a coin, 10 % drawdown and 3 % day stops, exchange stops sized by weight):
  built, **not armed**. Only the owner can arm it.
- **Why it is held:** `cap_study` (HL_EDGE 119) showed the carry leg *as it trades live* (Monday rebalance on a Binance funding signal
  seen one day late) had development Sharpe about 0 on 2024-02..2025-11, and lost money at 3x. A separate investigation found no bug.
  The registered carry record used the same-day signal, which live cannot see. `carry_timing` (HL_EDGE 132: seven weekday tranches) is
  the registered fix; its development build check gave Sharpe 0.66 against -1.02 for Monday (not evidence). Its holdout opens once,
  queued now.
- Capacity (HL_EDGE, 2026-11-21): costs stay under the backtests' 3.36 bp assumption up to $250k (16 days of order-book tape). The owner's
  target deployment is $100k-$205k.

**Engineering state**
- Last full PC test run: 3,727 passed, 2 failed (both test-only, fixed since). A new full run is in progress.
- Reviews done on 2026-11-20/21: order handling, deterministic simulation (200 seeds x 48 h, no unsafe order), causality and parity,
  repo-wide causality sweep, hostile risk committee, security review. Their open findings are below.
- New: Control Center 2.0 (`/v2`), Rust core (30-700x on research kernels), NautilusTrader trial (stages A-C, C off), QuantLib pricing.

**Open findings you should know (each is detailed in its review doc)**
- OMS: M1 no age check on the mid an order is priced from; M2 margin ceiling checked before the order's own margin; M3 one 429 fails a
  mainnet pass including a flatten; M4 no orders-per-minute cap; M5 the turnover hold blocks due exits; M6 `owned.json` grows without
  bound; M7 rounding under $10 counts as a failed order. Fixes are drafted in `docs/pending/oms_fixes.md`.
- Simulation: DST-1 late-listed fills make `save_owned` refuse the pass's own fills (44 of 100 testnet seeds); DST-4 a second pass in
  the same hour re-sends the first pass's client ids; DST-5 a power cut tears a journal line and the pilot is held to limits-only for
  days. (DST-2, -3, -6 lesser.)
- Risk committee: the exchange stop is re-placed as price moves, so it does not cap a slow loss while the PC runs; a gap past the stop's
  limit fills nothing; the kill switch can fail in thin markets (exits fill only within 0.5 % of mid); the funding stop is too loose
  for 5x; squeezes overshoot the day stop because it checks hourly.
- Causality/parity: one future-bar leak and one crash fixed; open: live carry exposure is 2-3.3x the evidence it cites; the order gate
  blocks carry legs over 40 % of equity at 5x, making the book directional; the owner-quoted mix overstates the fade and bayes_band.
- Sweep: the forward-desk t >= 3.9 bar has a far higher false-candidate rate than assumed; `outcome_taker` t-stats are inflated by
  shared outcomes.
- Other: `vol_premium` prices a no-vol day as a full loss (fix drafted); Nautilus cancel-all would cancel the runners' own orders on a
  shared account (never use it); reconcile holds/auto-fixes are report-only pending the owner; Intafaced exchange audit C1 (orders can
  reach matching without a ledger hold) is in a separate repo.

**Operations problems right now**
- The PC's DNS cannot resolve Bybit/OKX (Indonesia's filter), and Hyperliquid reads time out often; the hourly `fund_tick` overruns its
  42-minute budget, so its last step (`fwd_desk`: wallet, vault and gate recorders) has not run since 2026-11-20 ~09:25 UTC.
- The idea-generator model account is out of credit; its key should be rotated.
- Everything runs on one home PC (power, internet, single point of failure). A move to a server near Hyperliquid (AWS Tokyo) is planned; `deploy/` (Dockerfile, compose, README, mainnet start) is the start of it.

## 4. Rules that are not negotiable

1. Never send, cancel or modify a real order, move funds, enable mainnet or change a live risk limit. That is the owner's act alone.
2. Never read, print, copy or commit keys or the files listed in section 1.
3. Research: register in HL_EDGE before running; never pick a parameter after looking; holdouts open once and the opening is recorded;
   the trial count only goes up. Don't edit a past result.
4. Live-affecting changes ship OFF or in SHADOW, with a test that fails on the old code, and need the owner's go before they are switched on.
5. Don't degrade the running stack. Stricter safety is fine; say what you did.
6. Report failures plainly, including pre-existing ones.

## 5. Running things

- Tests: `python -m pytest -q` (about 40 min on the PC, offline fixtures).
- The app: `python -m apex.app` then open `http://127.0.0.1:8765/v2` (it needs `state/` to show anything real).
- A study: `python -m apex.<study> run` (needs `data/`). Check its HL_EDGE section first.
- Contact: the owner (Haki). Commit as yourself on a branch and open a PR; don't push to `feat/agent-desk` directly.

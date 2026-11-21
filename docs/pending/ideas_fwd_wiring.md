## Wiring for the audit's forward paper records (`apex/fund/paper_ideas.py`, `apex/fund/pilot_twin.py`)

These are for the main agent. Only you may edit `scripts/fund_tick.py`, `apex/research_jobs.py`, HL_EDGE.md and trials.py.

What they are:
- Three paper records: `pilot_twin`, `carry_sameday` and `carry_glide_late`.
- Each is OFF until its switch file exists: `state/fund/paper_ideas/ENABLED_<name>`.
- They place no order and read no key.
- They write only these:
  - `state/fund/paper_ideas/*`;
  - pilot_twin's own runner folder, `state/hl_core_exec/pilot_twin`;
  - the shared caches every paper runner already refreshes: `state/hl_core_exec/margin_modes.json` and `usdc_rates.json`.
- They do not write hl_shadow's caches, hl_core_targets.json, or anything under `state/mainnet`. The last is read only.

### 1. fund_tick step

Insert it immediately after `isolated("shocks", shocks)` and before `hl_health`. It must stay before `llm_desk` and `fwd_desk`, and
`fwd_desk` stays last, which tests/test_venue_recorder.py checks. It also comes after the hour's `venue_funding` read, `estate` (its
bayes_band sleeve) and `hl_books` (hl_core_targets.json).

```python
PAPER_IDEAS_LIMIT_S = 10 * 60      # next to the other *_LIMIT_S constants at the top

        def paper_ideas():                                             # audit 2026-11-21: forward paper records, each OFF until state/fund/paper_ideas/ENABLED_<name>
            return run_child("paper_ideas", "import json; from apex.fund import paper_ideas; print(json.dumps(paper_ideas.tick(), default=str))", PAPER_IDEAS_LIMIT_S)
        isolated("paper_ideas", paper_ideas)                           # paper only: no orders, no keys; pilot_twin is the pilot's book on a paper venue
```

- It is its own process with a 10-minute limit, so a hang costs only this step.
- Not measured, estimated:
  - pilot_twin's pass is one `stack_exec.run` on a paper venue. That means two `allMids` reads, up to 20 s of settled-funding reads,
    and a 20 s or 40 s confirm pause on a trip.
  - The carry books read about 3 x 200 cached parquet files, plus one `meta` read.
- With every switch off, `tick()` returns `{"status": "off"}` at once and writes nothing.

### 2. Switching each one on

The owner or the main agent decides when; none is switched on by this branch.

```
python -m apex.fund.paper_ideas enable pilot_twin
python -m apex.fund.paper_ideas enable carry_glide_late
python -m apex.fund.paper_ideas enable carry_sameday
python -m apex.fund.paper_ideas show          # one status line each
```

- The switch time is written into the file. The first pass writes `<name>_start.json` once. The first scored day is the next UTC day.
- `carry_sameday` reports COLLECTING until 7 days of Binance predictions are recorded. The recorder change starts recording at the first
  `venue_funding` step after this branch is merged. It then enters at the next Monday close.
- To switch one off, delete its ENABLED file. Its record and start file stay, and switching it on again continues them.

### 3. Research queue: carry_sameday phase A's settled rates

Phase A compares predictions with Binance's settled rates in `data/funding_raw`. Nothing refreshes that folder automatically. Queue
`python -m apex.cap_switch download` once a month, after the 1st, or the gate stays WAITING. This is the existing job, run as it is.

### 4. App and scoreboard

- **Scoreboard.** Done here, as a data-only change in `apex/hl_scoreboard.py`:
  - three `BOOKS` rows with file `../paper_ideas/<name>`, so `row()` reads `state/fund/paper_ideas/<name>_daily.parquet`;
  - one `RUNNERS` row, `("pilot_twin", "../paper_ideas/pilot_twin")`.

  The verdict column shows `?` for them, because `verdicts()` reads only `hl_shadow/summary.json`.
- **App.** No edit is needed for pilot_twin. `app/data.runner_names()` lists every folder in `state/hl_core_exec`, so pilot_twin
  appears among the runners once switched on. It cannot be chosen as a testnet runner, since that list is `runner_names.STACK_RUNNERS`.
- **For the guide agent, optional.** The returns and by-day pages glob only `hl_shadow` and `statarb_shadow`:
  `apex/app/portfolio.py:105` and `apex/app/trading.py:3212`. Adding `D.STATE / "fund" / "paper_ideas"` to those folder tuples would
  show all seven daily files, the comparators included. The status lines are `paper_ideas.status_lines()`.

### 5. Registrations

The forward-rules sections at the end of these drafts fix the start rule, the read and decision dates and the bars:
- `docs/pending/audit_pilot_twin.md`: a record, no trial;
- `docs/pending/audit_carry_sameday.md`: one cluster, one trial;
- `docs/pending/audit_carry_glide_late.md`: one cluster, one trial.

Merging the two carry books raises the trial count by 2.

### Unverified

- The `predictedFundings` shape behind the new `bin_*` and `bybit_*` columns was taken from the repo's test fixture, not from a live
  reply. The first real run's `_runs/` line, `xv`, shows how many coins carried a Binance entry and any unknown shapes.
- An existing fault, left unchanged: a `null` HlPerp entry would raise AttributeError and fail the whole Hyperliquid read. The code
  before this branch did the same.

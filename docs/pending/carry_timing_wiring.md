## Wiring for `carry_timing` (owned by the main agent: apex/research_jobs.py, apex/trials.py, docs/HL_EDGE.md)

`apex/carry_timing.py` is research only and is not wired anywhere. It writes three things:
- stdout;
- `reports/carry_timing.json`, rewritten on every run;
- when the holdout is opened, one line in `reports/carry_timing_holdout_opened.txt` (written before the holdout is read) and
  `reports/carry_timing_holdout.json`.

It places no order, reads no key and writes no file that a book, a runner or the mainnet loop reads.

Merge `docs/pending/carry_timing.md` into HL_EDGE.md as a new section; the section and cluster numbers are yours to assign. Then raise the trial
count by 1, to 302 if nothing else lands first. `REGISTRY_TRIALS` is read when the study runs, so the deflated Sharpe uses whatever count is in
`apex/trials.py` on that day.

### 1. Research queue (`apex/research_jobs.py`, `RESEARCH`)

```python
    "carry_timing": (["-m", "apex.carry_timing", "run"], ["--open-holdout"]),        # HL_EDGE <n>, cluster <n>: live carry as seven 1/7 weekday tranches vs Monday; "carry_timing holdout carry_timing" opens cap_study's holdout dates once
```

Queue lines:
- `carry_timing`: the development report. It is labelled NOT EVIDENCE and is a build check only.
- Then `carry_timing holdout carry_timing`.

`command()` builds `... run --open-holdout carry_timing` from these, and the module accepts that form or `--open-holdout` alone. It refuses to open
the holdout in two cases, and in both it records nothing and reads nothing of the holdout:
- the build check failed: the Monday 1x sleeve does not reproduce the investigation's development Sharpe 0.01 within 0.03;
- the opened file already names `carry_timing`.

The holdout reads cap_study's locked dates for the carry leg, so queue it only once the owner and you are content to use those dates for this
question. The registration explains why that is acceptable.

Run time has not been measured. A development run is 23 daily replays of 649 days: Monday, seven, seven at double cost and 20 control draws, through
`cap_study.simulate` without bayes_band. A holdout run adds 23 more of 973 days. cap_study's seven replays took minutes, so expect well under the
3-hour `TIMEOUT_S`. If not, add `"carry_timing": 4 * 3600` to `LONG`.

### 2. The forward paper record (registration, part 2): NOT built here, because it needs `apex/fund/hl_shadow.py`

This is live-adjacent code, so it is yours to add or to leave. It is paper only: it writes its own parquet and a summary key, and nothing reads them
to trade.

Add it to `hl_shadow.run` after `sc = save_daily(state / "carry_daily.parquet", sc)`, inside a `try/except` like the other paper additions so it can
never stop hl_core's record or targets:

```python
CARRY_TIMING_START = pd.Timestamp("<the first UTC day after you switch it on>")   # registration: days before it are not counted

    try:
        w7 = carry_weights(d["signal"], d["P"], d["V"], days=tuple(range(7)))       # seven 1/7 tranches, the live signal and floor
        r7 = carry_score(w7, d["P"], d["V"], d["F"], start=CARRY_TIMING_START)["net"]
        r7 = save_daily(state / "carry_timing_seven_daily.parquet", r7.to_frame("net"))["net"]
        r1 = sc["net"][sc["net"].index >= CARRY_TIMING_START]                         # the Monday sleeve: binance_carry's own forward record
        j = pd.concat({"seven": r7, "monday": r1}, axis=1).dropna()
        sr = lambda r: float(r.mean() / r.std(ddof=1) * math.sqrt(365)) if len(r) > 1 and r.std(ddof=1) > 0 else 0.0
        out["carry_timing"] = {"start": str(CARRY_TIMING_START.date()), "days": int(len(j)), "seven": verdict_carry(j["seven"]),
                               "seven_sharpe": round(sr(j["seven"]), 3), "monday_sharpe": round(sr(j["monday"]), 3),
                               "decides_at_weeks": 52, "read_at_weeks": 26}
    except Exception as e:
        out["carry_timing_error"] = f"{type(e).__name__}: {str(e)[:200]}"
```

The verdict at 52 weeks: `out["carry_timing"]["seven"]["verdict"] == "CANDIDATE"` and `seven_sharpe > monday_sharpe`. Even then the result is only a
proposal to the owner. Moving the live carry off Monday changes `hl_core_targets.json`, the testnet `stack_core` and the pilot, so it needs his
explicit go and ships OFF behind a flag.

Test to add with it: on a synthetic `refresh_carry` output, the carry_timing parquet starts on `CARRY_TIMING_START`, and a failure inside the block
leaves `hl_core_targets.json` and `carry_daily.parquet` exactly as without it.

### 3. Nothing else

No fund_tick step, no scoreboard book, no app page. cap_study's change (optional `days` / `w` on `carry_book` and `prepare`, defaulting to the
Monday book) leaves its runs unchanged, and `tests/test_cap_study.py` passes as before.

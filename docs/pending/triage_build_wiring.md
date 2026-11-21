# Wiring for the two triage BUILD studies (for the main agent)

Written 2026-11-21 with `apex/futures_delist.py` and `apex/shock_cross.py`. Registrations: `docs/pending/triage_futures_delist_unwind.md`
and `docs/pending/triage_shock_cross_section.md` (each with its build notes). Both are research only: no order, no live file, no change
to any book. Neither module touches `apex/research_jobs.py`, `scripts/fund_tick.py`, `apex/trials.py` or `docs/HL_EDGE.md`.

## The two RESEARCH entries (`apex/research_jobs.py`)

Add to `RESEARCH`, beside `dispersion_rev`. The cluster numbers are the main agent's to assign when the drafts are merged (`HL_EDGE <n>`):

```python
    "futures_delist": (["-m", "apex.futures_delist", "run"], ["--open-holdout"]),    # HL_EDGE <n>, cluster <n>: short into Binance's compulsory close of a USD-M perp; "futures_delist holdout futures_delist" opens 2025-01..2026-09 once
    "shock_cross": (["-m", "apex.shock_cross", "run"], ["--open-holdout"]),          # HL_EDGE <n>, cluster <n>: after a -2.5 % BTC hour, long the alts that held, short those that broke, 12 h; "shock_cross holdout shock_cross" opens 2024..y2026 once
```

`command()` already passes the reading name after `--open-holdout`; both modules accept it (`--open-holdout futures_delist`,
`--open-holdout shock_cross`), as `dispersion_rev` does.

## Optional entries the runs need first (data and counts; none reads a return)

```python
    "futures_delist_fetch": (["-m", "apex.futures_delist", "fetch"], None),         # data for futures_delist: catalogs 161 and 49, the notice bodies, hourly archive months (network)
    "futures_delist_count": (["-m", "apex.futures_delist", "count"], None),         # events by period and the premise checks, reads no return
    "shock_cross_count": (["-m", "apex.shock_cross", "count"], None),               # shock hours by period and median universe, reads no return
```

and in `LONG`: `"futures_delist_fetch": 8 * 3600` (since 2026-11-21 it also downloads one fundingRate file per symbol-month the bars need,
into `data/futures_delist/funding`) (control 1 draws 100 coins per event; every coin-month is a separate archive file,
cached, so a stopped fetch resumes).

## Order on the PC

1. `futures_delist`: needs `data/notices/notices.parquet` (`python -m apex.data.notices`, already on the PC for C204), `data/universe`,
   and `data/funding_raw` (`python -m apex.cap_switch download`, already on the PC for C282). Queue `futures_delist_fetch`, then
   `futures_delist_count` (read `reports/futures_delist_count.txt`: the parsed sample, the left-out titles and the premise checks), then
   `futures_delist`.
2. `shock_cross`: needs `data/lab/test`, `data/lab/build`, `data/lab/y2026`, `data/hourly/hours/BTCUSDT.parquet`, `data/universe`,
   `data/funding_raw`, and for 2020-23 funding `data/funding_early` / `data/funding` (what `bayes_v2.funding` reads; on the PC since
   cluster 231). Its first run downloads one archive month per lab folder for the label check (network, cached in
   `data/shock_cross/archive`). Queue `shock_cross_count`, then `shock_cross`.

## What each run can refuse with, before any return is read

- `futures_delist`: catalog 161 holds no registered title; registered titles found only in catalog 49; more than half the notices
  without a parsable delisting time; more than half the eligible events without archive bars; notice bodies not on disk; more than 2 %
  of legs without any funding record; fewer than 20 development events ("too few", no trial result).
- `shock_cross`: data/lab's bars do not match the archive's open-labelled klines (or the archive could not be read); legs that need the
  `bayes_v2.funding` fallback (amendment 2026-11-21, `data/funding_early` and `data/funding`) while its units check against
  data/funding_raw and data/universe fails; more than 2 % of legs without any funding record; fewer than 30 development events ("too few").

A refusal writes `reports/<name>.json` with the reason in `status`; the holdout is never recorded as opened by a refusal.

## Trial count

Each draft adds one trial when merged (`apex/trials.py` `REGISTRY_TRIALS` is 308 at this writing). Both studies read the constant at
run time for their deflated Sharpe.

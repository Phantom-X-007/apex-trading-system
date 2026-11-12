# Daily evidence report

Run from the repository root:

```text
python -m apex.daily_report
python -m apex.daily_report --day 2026-11-12
```

Writes `reports/daily_<day>.md` and prints the same Markdown. No scheduler,
runner, order, configuration or research state is changed. Sources are local;
the report never runs a scorer, collector, ledger writer or gap calculation.
Missing or broken sources are isolated and marked `unavailable`.

The date is UTC. Today's activity window ends at generation time; an older
date ends at the following midnight. Rolling activity covers the preceding
24 hours. Status functions and runner lifetime returns use current snapshots,
even with `--day`; this is not a historical reconstruction.

Runner lines come from `hl_scoreboard.runner_lines`, without scored-book
comparison columns. Testnet daily balance change uses the last mark at/before
UTC midnight and the latest mark in the day; both timestamps are visible.
`testnet_gap.journal_return` supplies transfer-adjusted returns. A stale midnight
baseline is not interpolated. Ledger verification is offline. Saved gap output
shows its original measurement window; absent output is not refreshed.

Research shows checkpoint progress, never running t statistics or book returns.
Desk-family progress uses the least mature cell and shows the range when cells
differ. Book days come from `desk_books.summary`; ORB uses scored sessions.
House rule: verdicts only at days 28/56/112/182 at t 3.9 with registered gates.

Recorder timestamps are filesystem last writes. Hour gaps measure presence of
closed-hour files, not completeness of markets or rows. Non-hourly archives
cannot establish gap counts. Compaction/copying can change write timestamps.
Tick health inspects the last 24 headers before the window end, flags failure
markers without printing private stderr, and infers duration lower bounds from
step timestamps. No completion marker means no exact duration or success claim.
Child error counts use write times; forecast counts use forecast-hour filenames.
Gate tickets count checks, not orders sent or filled.

Disk growth is change in whole-volume used bytes since the previous dated report,
not repository-only growth. The first report has no baseline. The baseline is
embedded in the Markdown; no separate state file is written. Concurrent writers
can advance sources during a report, so this is not an atomic system snapshot.

Verification: `python -m pytest -q tests/test_daily_report.py`.

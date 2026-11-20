## Research jobs for `outcome_basis`, `delist_peers` and `funding_exits` (apex/research_jobs.py, owned by the main agent)

All three are research only: they read files already on the PC, write only under `reports/`, place no order and change no live path. Nothing is OFF or in shadow because nothing here touches a book. Registrations: `docs/pending/outcome_basis.md`, `docs/pending/rule_events.md`, `docs/pending/funding_exits.md`.

Add to `RESEARCH`:

```python
    "outcome_basis": (["-m", "apex.outcome_basis", "run"], ["--open-holdout"]),      # pending outcome_basis.md (cluster 285 provisional)
    "delist_peers": (["-m", "apex.rule_events", "run"], ["--open-holdout"]),         # pending rule_events.md (cluster 286 provisional)
    "delist_peers_count": (["-m", "apex.rule_events", "count"], None),               # event days by period only, reads no return
    "funding_exits": (["-m", "apex.cross_venue", "exits"], ["--open-holdout"]),      # pending funding_exits.md (cluster 287 provisional)
```

No `LONG` entry is needed. Each finishes inside the 3-hour default: about 15 s a venue pair for the exits' loops, minutes for the outcome snapshots, and one load of `data/universe` for `delist_peers`.

Queue lines (`state/app/research_queue.txt`), all accepted by `command()` as it stands, with no special case:

| Line | Runs | When |
|---|---|---|
| `outcome_basis` | development | Any time. It prints counts only, and freezes nothing, until development has 60 settled positions over 15 groups. |
| `outcome_basis holdout outcome_basis` | the locked third, once | After development passed and the record has gone 169 h past the frozen end. It refuses otherwise. |
| `delist_peers_count` | counts | Optional. Freezes the split from counts. |
| `delist_peers` | development | Needs `data/notices/notices.parquet`, `data/events/sectors.json` and `data/universe`. |
| `delist_peers holdout delist_peers` | the locked third, once | After development passed. |
| `funding_exits` | development, all three rules | After `cap_switch_download` (Binance's settlement record) and `venues_bybit` (270's data). Without the record, Binance's daily sums are spread on its 8-hour clock. |
| `funding_exits holdout cover_rt` (or `flip3`, `time14`) | one rule's holdout, once | Only after that rule passed development and cluster 270's `funding_gap` passed and opened its own (`cross_venue holdout funding_gap`). It refuses otherwise. |

Data the PC must already have:
- `data/hl/outcomes` is written by the running `hl_outcomes` recorder.
- `data/notices` comes from `python -m apex.data.notices`, which clusters 204 and 207 used.
- `data/events/sectors.json` comes from `apex.hl_supply.download_data`, which cluster 165 used.
- `data/universe` and `data/venues/bybit` come from the `venues_bybit` job.
- `data/funding_raw` comes from the `cap_switch_download` job.

If `data/notices` is older than wanted, run `python -m apex.data.notices` before the first `delist_peers` or `delist_peers_count`. After that the split is frozen, and refreshing the notices does not change the study.

Trial count after merging: +1 (outcome_basis), +2 (delist_peers, sign chosen on development), +3 (funding_exits) = +6. That is 281 to 287 if nothing else is merged first. The cluster numbers 285 to 287 are provisional.

Files written: `reports/outcome_basis.json`, `reports/outcome_basis_split.json`, `reports/outcome_basis_holdout_opened.txt`; `reports/rule_events.json`, `reports/rule_events_split.json`, `reports/rule_events_holdout_opened.txt`; `reports/funding_exits.json`, `reports/funding_exits_holdouts_opened.txt`.

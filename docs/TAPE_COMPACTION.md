# Closed-day tape compaction

`apex.compact` supports existing gzip recompression (`--format tape`), outcome
JSONL-to-xz (`--format jsonl`), and hourly tape parquet (`--format parquet`).
The recorder still writes gzip CSV. No research or execution policies change.

Section 66 of HL_EDGE records the previous gzip/xz operation and retained
originals. The old version of this document incorrectly said the recorder did
not share the lock and no compaction had occurred. Source now uses the shared
OS `writer_lock` for closed-day appends. Older processes may retain older code.
This tool does not restart processes.

## Reader contract

`apex.tape_io.read_hour(root, kind, day, hour)` returns the original pandas CSV
frame. `read_path` retains caller options; `hour_paths` lists one logical hour
across mixed layouts; `hour_signature` includes parquet and any CSV tail.

Parquet stores original CSV field text with zstd level 19, using dictionaries
for trades. Reading reconstructs tokens for the same pandas parser. This
preserves float bits, missing-value inference, mixed columns, leading-zero and
unsigned IDs, row order and index. It costs read time compared with storing
parsed numeric arrays. Use this helper, not `pd.read_parquet`, for these files.
PyArrow is already in the project's `ops` dependency extra.

Replays have no age bound. The unchanged recorder may create a new CSV beside
a parquet hour; the helper combines base and tail without deduplication. Metadata
stores the original file identity and content-prefix digest. An original still
present during interrupted publication remains authoritative; a recreated CSV
is a tail even when its content exactly repeats the original. Retained backups
prevent reuse of the original file identity. Keep interrupted transactions on
the original filesystem: copying a half-published pair elsewhere loses identity.

## Preparation and publication

```powershell
python -m apex.compact --root data/hl/tape --format parquet --summary
```

Dry run actually compresses and verifies temporary copies. Current days, days
closed less than two days ago, recently modified files, symlinks and unknown
hour names are excluded. The two-day minimum cannot be lowered by CLI options.

The entire batch is prepared before publication. `_verify_parquet` records
SHA-256 digests for each reader's tape-input contract, covering dtype/index/order,
low_memory variants and column projections, plus ops_audit's lexical DictReader
result. Actual reader outputs are compared on mixed-layout test fixtures. These
per-hour input checks are not full strategy or saved-state replays. Any validation
error prevents batch publication.

Publication holds the shared writer lock, repeats size/mtime/inode checks,
atomically publishes parquet, then moves the source to
`<backup>/parquet/<kind>/<day>/<HH>.csv.gz`. This separate generation preserves
section 66's existing backups. An interruption before the move leaves the source
usable. A changed source or failed move stops further publication. Windows
refuses the move while an unlocked writer has the source open; a detected change
during the move restores it. Files that grow remain CSV. Existing parquet-plus-CSV
pairs are left alone rather than recompacting a tail or interrupted transaction.

Only after all checks pass and a specific migration is approved:

```powershell
python -m apex.compact --root data/hl/tape --format parquet --apply --backup data/hl/_before_compact/tape --summary
```

Apply requires backup outside the tape root, on the same drive. No original is
deleted. `reclaimed_bytes` is the active tape reduction, not newly free disk:
retaining backups initially consumes the parquet size in additional space.
`freeable_bytes` is the originals' size. Backup deletion is the owner's decision.

## Execution cache correction and measurements

The earlier ownership exception is resolved in source: execution audit now uses
`hour_signature`, and the missing-to-parquet cache regression is an ordinary
passing test with no xfail marker. This corrects the earlier 0% cached versus
100% fresh coverage discrepancy. It does not authorize migration or restarts.

The November 13 completion check finished 288 hourly dry runs: 72 hours each of
book, trades, BBO and context across November 6, 8 and 9. Each successful row has
per-reader input digests. `reports/tape_parquet_summary_20261113.json` records the
aggregate, with no missing hours and no parquet files in the active tape root.

Parquet size relative to gzip was 41.0% for book, 52.2% for trades, 94.3% for BBO
and 69.7% for context. The measured read times were respectively 3.14x, 1.61x,
1.27x and 3.52x the CSV times. These are samples from multiple runs, not a
controlled latency benchmark or full strategy replay. Storage savings therefore
come with a measured read-time cost in this implementation. Retained originals
also mean conversion initially uses additional disk space.

Long-lived processes importing old readers require a separately authorized
reload before using converted history. No parquet migration or process restart
was performed by this completion check.

## Draft HL_EDGE entry: Codex tape parquet

Operations only; nothing scored changes. Added mixed CSV/parquet reads and
closed-day preparation with per-reader input digests, shared-lock publication
and retained originals. Open-day writer format is unchanged. Measurements and
verification are recorded in `docs/COMPLETION_CHECK_2026-11-13.md`. The execution
cache correction is complete; applying a migration remains a separate decision.

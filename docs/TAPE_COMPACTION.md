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

Only after all checks, including the exception below, pass:

```powershell
python -m apex.compact --root data/hl/tape --format parquet --apply --backup data/hl/_before_compact/tape --summary
```

Apply requires backup outside the tape root, on the same drive. No original is
deleted. `reclaimed_bytes` is the active tape reduction, not newly free disk:
retaining backups initially consumes the parquet size in additional space.
`freeable_bytes` is the originals' size. Backup deletion is the owner's decision.

## Required ownership exception

Permitted tape data reads now use the helper. The remaining CSV literal in
`apex/live/execution_audit.py` is its cache signature; data reads already delegate
to `tape_lab._read`. An offline reproduction shows a missing-to-parquet transition
reuses a cached missing result: cached coverage 0%, fresh coverage 100%. Ordinary
CSV-to-parquet conversion and a later CSV tail invalidate correctly.

The regression in `tests/test_tape_io.py` is explicitly strict xfail; running it
with `--runxfail` reproduces the failure. **This is a failed acceptance check,
not permission to apply.** The task excludes `apex/live/*`; authorization for this
specific change is pending:

```diff
 from ..tape_lab import _read
+from ..tape_io import hour_signature
@@
-                p = Path(tape) / kind / f"{h:%Y-%m-%d}" / f"{h:%H}.csv.gz"
-                try:
-                    st = p.stat()
-                    signature.append([st.st_mtime_ns, st.st_size])
-                except FileNotFoundError:
-                    signature.append(None)
+                signature.append(hour_signature(tape, kind, f"{h:%Y-%m-%d}", f"{h:%H}"))
```

After authorization, apply this change, remove the xfail marker, rerun the
regression/full suite and repeat the batch dry run before applying. Long-lived
processes importing old readers require a separately authorized reload before
using converted history; no restarts are authorized by this task.

## Draft HL_EDGE entry: Codex tape parquet

Operations only; nothing scored changes. Added mixed CSV/parquet reads and
closed-day preparation with per-reader input digests, shared-lock publication
and retained originals. Open-day writer format is unchanged. Measurements and
final verification results follow below when complete. No migration proceeds
while the excluded execution-audit cache regression remains unresolved.

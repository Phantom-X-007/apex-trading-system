# Closed-day tape compaction

The recorder appends gzip members every flush. `apex.compact` recompresses each
closed-day hourly file into one gzip stream at the same path. Existing pandas,
gzip and tape-lab readers continue to read the same decompressed CSV bytes.

Inspect first (no file writes):

```powershell
python -m apex.compact --root data/hl/tape
```

Apply after confirming selected old days have no writers:

```powershell
python -m apex.compact --root data/hl/tape --apply
```

Apply validates the source through gzip CRC checks, streams the new file to a
sibling temporary file, checks its decompressed SHA-256 and byte count, and
publishes with atomic replacement only when smaller. A failed preparation leaves
the original intact. Each result includes sizes and a digest; errors make the
CLI exit nonzero. Reruns leave already compact files unchanged. Dry-run validates
sources but does not claim estimated savings without recompressing them.

Current/future UTC days, days closed less than an hour ago, recently modified
files, symlinks and unknown names are excluded. A compactor lock prevents two
compactors; source stat checks detect changes during preparation. The recorder
does not share this lock: a late append between the final check and replacement
cannot be excluded. Use apply only on quiescent closed days. A leftover lock
after a killed process requires confirming the process stopped before removing it.

Tests use synthetic concatenated gzip members, including CSV lines split between
members. They cover byte identity, existing-reader compatibility, repeat runs,
CRC/truncation failures, publication interruption, source mutation, active-day
exclusion and competing compactors. No operational tape was recompressed during
this development, so actual disk savings have not been measured.

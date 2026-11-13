# Lines removed from state/ledger

## 2026-11-13, seq 114 at 01:07:04Z (sha256 d62d7b9c4dd3454e187e871a1769f224b75e954ad3d8260344dff1cf9a2c5bd5)

Claude ran `python -m apex.fund.ledger` by hand, taking it for the read-only board, while the hourly tick ran the ledger step.
Both wrote seq 114 on top of line 113 (01:07:04 by hand, 01:07:16 by the tick). The tick stamped last, so the outside
time-stamps for seq 114 cover the tick's line. The hand-made line was removed the same hour and is kept here byte for byte;
the record goes 113 -> the tick's 114 as if the manual run had not happened. Equity in the removed line: full_stack_b 9906.41,
hl_core 10083.04 (the tick's: 9906.95, 10083.77). Fix: the ledger now takes a writer lock and the bare command no longer writes.

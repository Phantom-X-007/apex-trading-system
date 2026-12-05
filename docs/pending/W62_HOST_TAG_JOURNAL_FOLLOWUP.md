# W62 A-9 follow-up: journal writers that must stamp the host id

Status: IN REVIEW (W63, Lane B, one small PR per writer, owner review). Nothing here is armed or wired: the writers stamp, no
reader is wired into a running loop yet.

| #   | writer                                                     | stamps                                 | where           | PR                      |
|-----|------------------------------------------------------------|----------------------------------------|-----------------|-------------------------|
| 0   | shared writer helper `apex/live/host_stamp.py`             | -                                      | `stamp()`       | #618 (with 1)           |
| 1   | carry_exec journal (`apex/carry_exec/executor.py`)         | every row (`Journal.append`)           | row top level   | #618                    |
| 2   | HL universal router / DualGateRail / CEX multi-venue rail  | every entry (`HashChainJournal.append`) | `body`         | #619 (stacked on #618)  |
| 3-5 | mt5 / prediction / deribit rail kernel                     | every record (`_RailBase._try_append`) | `data`          | #621 (stacked on #618)  |
| 6   | Stage 5 / 6 executors (`apex/live/stage5_7_live_executors.py`) | every EXEC5_/EXEC6_ row (`_journal`) | `data`          | this PR (W63 review P2) |

`host_stamp.stamp()` is `{"host": exch_stops.host_id(), "boot_id": <this boot>}`; a shared or empty host id (`SHARED_HOST_IDS`,
pinned equal to `mainnet.SHARED_HOST_IDS` and the readers') stamps nothing, exactly as the readers count such a stamp as none, so
those rows stay unstamped and not owned by default. `stamp()` never raises (a row that cannot be stamped is written unstamped,
never refused, so a reduction is never blocked) but is never quiet: it first records a structured alert
(`host_stamp.record_fault`: ERROR log `ALERT HOST_STAMP_FAILED {json}` and `host_stamp.FAULTS`). A writer that must not write an
unstamped row calls `stamp_checked()`, which raises `HostStampError`: Stage 5 / 6 refuse an opening whose plan row cannot be stamped
(`HOST_STAMP_FAILED`) and write every other row unstamped with `host_stamp_fault`. `host_stamp` is a leaf (stdlib only; its
`host_id()` is test-pinned equal to `exch_stops.host_id`). New rows carry the stamp inside the hashed record; old rows are read and verified
unchanged, and files mixing old and new rows verify and replay. Ids journaled before a writer stamped stay unowned without the
reviewed `legacy_unstamped_owned=True` opt-in (see below).

## Why

`apex/live/w60_wiring_providers.py` (W62 A-9) now reads the machine that wrote each journal row when it decides which recorded
client ids `CloidOwnership.known_ids` may claim (`host_owned_ids`, used by `jsonl_ids`, `record_ids`, `router_journal_ids`).
A row stamped with another host, or an unstamped row in a journal where any row names another host, is NOT owned, so the fleet
reconciler's boot pass halts the rail with `FOREIGN_ORDER` instead of cancelling a sibling machine's resting order after `state/`
was copied between machines.

Strict default (W62 A-9 review follow-up): an UNSTAMPED row is NOT owned unless the caller opts in with
`legacy_unstamped_owned=True` (on `host_owned_ids`, `jsonl_ids`, `record_ids` and `router_journal_ids`). Nothing calls the readers
in production yet and no writer stamps a host yet, so a whole `state/` folder copied before any stamping started (the original A-9
scenario) now fails toward `FOREIGN_ORDER`: the rail halts and nothing is cancelled. Until a writer below stamps its rows, its
journal's ids are therefore not claimable for cancel unless the wiring opts in, and an opt-in is only safe for ids that carry their
own host tag (mainnet `order_cloid`, `exch_stops` v2 stops: refused across machines since #519 by `CloidOwnership` itself). Even
with the opt-in, an unstamped row is not owned once any row of the journal names another host.

Reader hardening in the same follow-up: `jsonl_ids` raises on an undecodable line that is not the LAST non-empty line (a corrupt
middle line could be the only row naming another host; `owns` then raises and nothing is cancelled); a torn last line is still
skipped. `jsonl_ids` and `router_journal_ids` cache their result per file signature `(st_size, st_mtime_ns, st_ino)`, reader
parameters and resolved host, so a boot reconcile asking `owns` per order does not re-read / re-verify a large journal each time;
an append, rewrite or replace re-reads, and a failed read or verification is never cached. `record_ids` takes records, not a file,
and is not cached (the caller's `records()` call owns that cost).

## Reader contract (what each writer adds)

| field     | value                                                                                    | required |
|-----------|------------------------------------------------------------------------------------------|----------|
| `host`    | `apex.live.exch_stops.host_id()` at write time (APEX_HOST_ID, else the hostname)          | yes      |
| `boot_id` | an id of the current OS boot (Linux `/proc/sys/kernel/random/boot_id`; Windows: the boot time from `psutil.boot_time()` as a string) | optional |

The reader looks for both at the row's top level, then in its `body` (hl_universal_router envelope), then in its `data`
(mt5 / prediction / deribit records). Stamp every row the writer makes (not only the send rows): rows without an id are still
evidence of which machines wrote the journal. A boot id recorded under two hosts makes that boot's rows not owned.

## Writers to change (each a one-line additive field; readers already ignore unknown keys)

1. **carry_exec journal** - `apex/carry_exec/executor.py`, `Executor._execute`, the `{"k": "intent"}` row:
   `rec.update(k="intent", wall=self.wall_ms())` -> `rec.update(k="intent", wall=self.wall_ms(), host=<host_id()>)`.
   Better: stamp in `Executor._journal` so `baseline` / `clip` / `outcome` / `clip_end` rows carry it too.
   `engine.Intent.from_json` reads named keys only, so replay is unaffected. Wiring:
   `known_ids=lambda: P.jsonl_ids(journal, "cloid", kind="intent", host=H)`.
2. **HL universal router / DualGateRail ledger** (also the CEX multi-venue rail, which subclasses it) -
   `apex/live/hl_universal_router.py`: the `order` dict appended as `"submit"` in `DualGateRail` (`self.journal.append("submit",
   order)`) and the `"stop_submit"` body passed to `self._note`. Add `"host": <host_id()>` to both bodies (best: in
   `HashChainJournal.append` for every body). The chain hashes the body, so the field is covered by the hash. Wiring:
   `known_ids=lambda: P.router_journal_ids(journal_path, host=H)`.
3. **MT5 gold/FX rail** - `apex/live/mt5_gold_fx_exec.py`, `_try_append`: `self.journal.append(event, cloid, self._now_ms(),
   {**data, "host": <host_id()>})`.
4. **Prediction-markets rail** - `apex/live/prediction_markets_exec.py`, `_try_append`: same one-line change.
5. **Deribit options rail** - `apex/live/deribit_options_exec.py`, `_try_append`: same one-line change.
   For 3-5 the wiring is `known_ids=lambda: P.record_ids(rail.journal.records(), events={"INTENT"}, host=H)`; `records()` verifies
   the chain and raises on a cut or tampered journal, so `owns` raises and nothing is cancelled.

Not needed: mainnet `SENT` (`apex/live/inflight.py` open lines) - its ids carry the host tag already.

Wiring a writer's reader BEFORE that writer stamps would claim nothing (strict default); after it stamps, a journal that still
holds pre-stamp rows needs those ids either recorded again under the stamp or an explicit, reviewed `legacy_unstamped_owned=True`.

## Tests each writer PR should add

- the row it writes carries `host == exch_stops.host_id()` (monkeypatched `APEX_HOST_ID`);
- a journal written under `APEX_HOST_ID=machine-A`, read with `host="machine-B"`, gives no owned ids;
- replay / restart of the writer reads its own stamped journal exactly as before.

# W62 A-9 follow-up: journal writers that must stamp the host id

Status: PROPOSAL (Lane B, one small PR per writer, owner review). Nothing here is armed or wired.

## Why

`apex/live/w60_wiring_providers.py` (W62 A-9) now reads the machine that wrote each journal row when it decides which recorded
client ids `CloidOwnership.known_ids` may claim (`host_owned_ids`, used by `jsonl_ids`, `record_ids`, `router_journal_ids`).
A row stamped with another host, or an unstamped row in a journal where any row names another host, is NOT owned, so the fleet
reconciler's boot pass halts the rail with `FOREIGN_ORDER` instead of cancelling a sibling machine's resting order after `state/`
was copied between machines.

Until a writer stamps its rows, its journal stays unstamped, and an unstamped journal keeps today's (machine-agnostic) behaviour:
a whole `state/` folder copied before any stamping started is still indistinguishable from this machine's own history. Ids that
carry a host tag (mainnet `order_cloid`, `exch_stops` v2 stops) are already refused across machines since #519 and need no change.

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

## Tests each writer PR should add

- the row it writes carries `host == exch_stops.host_id()` (monkeypatched `APEX_HOST_ID`);
- a journal written under `APEX_HOST_ID=machine-A`, read with `host="machine-B"`, gives no owned ids;
- replay / restart of the writer reads its own stamped journal exactly as before.

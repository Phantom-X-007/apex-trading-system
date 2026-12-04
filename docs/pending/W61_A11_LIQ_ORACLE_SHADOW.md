# W61 A11: Track C ranked gaps 1-3 built (O4 alert writer, O2 adapter, O1 shadow log)

- **Date:** 2026-12-04. **Lane:** pure Lane A. No Lane B, protected, `apex/app/static/*`, `apex/app/server.py` or
  `docs/AGENT_HANDOFF.md` file touched. Follows `docs/pending/W61_LIQ_ORACLE_RATE_GAP_AUDIT.md` "Next Lane A gaps" 1-3.
- All three are read-only, paper/shadow (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`), network OFF by
  default with injectable fetchers, exact Decimal, sealed outputs.

## 1. O4 manipulation alert writer: `apex/liq_desk/o4_alert_writer.py`

Writes the file `apex/live/order_gate.py` already reads (`now_ms` int + `o4_vetoed_tokens` list; extra keys finite).
`now_ms` = the oldest receipt time of the inputs that decided the snapshot, so the gate's 30 s limit bounds data age.

| Reason | Rule (defaults; `O4WriterConfig`) |
|---|---|
| THIN (precondition) | min(bid, ask) HL book notional within 2 % of mid < $250k (registered O4 figure). Truncated 20-level books are re-read with `nSigFigs` 3, then 2. |
| THIN_BOOK_ORACLE_PUMP | THIN and max over the last 60 min of abs(oracle_now / oracle_then - 1) >= 50 % (registered pump figure; absolute so dumps count) |
| THIN_BOOK_ORACLE_DIVERGENCE | THIN and abs(mark - oracle) / oracle >= 2 % |
| THIN_BOOK_SUDDEN_OI_OR_VOLUME | THIN and (OI up >= 50 % or rolling-24 h volume up >= 25 % within 60 min) |
| ORACLE_DIVERGENCE_HARD | abs(mark - oracle) / oracle >= 5 %, any book; screened on every listed perp |
| SINGLE_ACCOUNT_LOW_CAP_OI_CONCENTRATION | registered detector ii, only with measured `concentration` inputs (never zero-filled) |
| DATA_MISSING_FAIL_CLOSED | a watched coin with missing, stale (> 10 s) or invalid ctx/book |

The thresholds outside the registered O4 figures (2 %, 5 %, 50 % OI, 25 % volume, 60 min) are defence settings declared
here, not fitted; calibrate on the shadow log (`data/recorders/o4_manipulation_alerts.jsonl`) before arming.

**Owner switch (the arming act; nothing here arms it):**
1. Run shadow first: `python -m apex.liq_desk.o4_alert_writer --allow-network --loop --coins <runner universe>` and
   read `state/paper/o4_manipulation_alert.json` for a few days.
2. To arm: set `APEX_O4_ALERT_WRITER_ARM=WRITE_LIVE_O4_ALERT` and run with `--arm-live --live-path <file>`; then set the
   runner's `APEX_MANIPULATION_ALERT_PATH` to the same file (Lane B B4 in `W61_LIQ_LANE_B_GAPS.md`, testnet first).
3. Consequence: the gate fails closed. If the writer stops, or a poll is incomplete (the live file is then not
   rewritten), the file goes stale after 30 s and every OPENING order is blocked (`APEX_MANIPULATION_ALERT_INVALID`);
   reductions still pass. Keep the writer under the keepalive while any runner has the path set.
4. `--coins` must be the runner's coin universe: an unwatched coin is only screened for the 5 % hard divergence.

Live smoke 2026-12-04 (public HL info, temp folder): the full-precision 20-level book stopped inside 2 % on all 10
watched coins (HYPE showed $22k), hence the aggregation re-read; after it, no watched coin was thin and one unwatched perp
was flagged at a 6.4 % mark/oracle gap. Poll took about 3.7 s.

## 2. O2 adapter: `apex/liq_desk/o2_liq_map_adapter.py`

`state/liq_map/*.json.gz` -> one aggregated `PublicLeveragedPosition` per 0.25 % bin -> `build_hl_liquidation_map`,
`evaluate_front_run_magnet`, `evaluate_ride_chain`. Market context from the recorded tape (causal: nothing after the
snapshot), or live HL reads within 30 s of a fresh snapshot. Rows: `data/recorders/o2_liq_map_engine.jsonl`; latest
`state/paper/o2_liq_map_engine.json`. Merged registration proposal: `docs/pending/liq_cascade_o2_merged_registration.md`.
Schedule wanted: `python -m apex.liq_desk.o2_liq_map_adapter` hourly after `scripts/hl_liq_map.py snapshot` (:45).

## 3. O1 realized-liquidation shadow log: `apex/liq_desk/o1_liquidation_shadow_log.py`

Aave V3 Ethereum `LiquidationCall` logs -> health factor at the end of the 5 blocks before -> when it became
liquidatable -> would our transaction have landed in an earlier block, the same block (priority race), or too late ->
gross and net bonus at end-of-block oracle prices. Latency: head lag and RPC round trip MEASURED each run (bounds,
labelled); detect time and builder cutoff ASSUMED (labelled); `--latency-overrides` takes Lane B's measured figures
(`MEASURED_EXTERNAL`). Rows `data/recorders/o1_liquidation_shadow.jsonl`, cursor and daily/week summary in `state/paper/`.

Measured constraints (2026-12-04): the public node throttles back-to-back `eth_getLogs` (403; now paced 3 s) and serves
`eth_call` state only for recent blocks (403 on blocks about 375 back), so the log must run continuously
(`--allow-network --loop --interval-s 300`); older events are logged `UNDETERMINED_STATE_UNAVAILABLE`, never guessed.
The pool address and event topic were confirmed on chain (100+ real liquidations decoded in ~1,500 blocks).

## App endpoints wanted (server.py is Lane B; owner-gated like the other desks)

- `GET /api/desk/o4_alert` -> `state/paper/o4_manipulation_alert.json` (`o4_vetoed_tokens`, per-coin `reasons`,
  `writer_mode`, age) + `..._status.json`. Viewer-safe as is (no addresses).
- `GET /api/desk/o2_liq_map_engine` -> `state/paper/o2_liq_map_engine.json` per-coin nearest dense clusters and
  magnet/ride-chain actions (viewers: drop `market_context.provenance`).
- `GET /api/desk/o1_liquidation_shadow` -> `state/paper/o1_liquidation_shadow_daily.json` (`days`, `week`); rows
  carry tx hashes and hashed tags only.

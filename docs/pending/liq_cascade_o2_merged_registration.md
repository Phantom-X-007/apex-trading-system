# Proposed merged registration: Hyperliquid liquidation map (O2) — one cluster instead of two

- **Status:** proposal for the code owner. Not in `docs/HL_EDGE.md`; `apex/trials.py` unchanged (`REGISTRY_TRIALS = 320`).
  Written 2026-12-04 (W61 A11) before any O2 trading result on real data was computed. The adapter's smoke run on the 16
  stored snapshots (below) only checked that the pipeline runs; it computed no forward return.
- **Replaces, if accepted:** the O2 parts of `docs/pending/liq_cascade_o2_o4.md` (O2a, O2b) and H4 of
  `docs/pending/inefficiency_liquidation_cascades.md` (Study 2). Those two files describe the same idea (public HL
  liquidation prices as levels price is drawn to and accelerates through) with different maps, bins, horizons and
  pass bars. Registering both would count one idea twice and let either be cherry-picked.
- **Left where they are:** Study 2's H1-H3 (already run, holdout opened; its own 36-variant cluster, to be merged as
  written) and O4 (`liq_cascade_o2_o4.md` section 3: the self-defence rule is a risk rule, not a trial; the two O4
  counter-trades stay their own +1 trial there).

## Cluster `o2-liq-map-2026-12-04`

**One map, one data path.** Snapshots: `scripts/hl_liq_map.py snapshot` (top 2,000 tape addresses by 24 h notional,
public `clearinghouseState`, positions summed in 0.25 %-of-mark bins to +-15 %, addresses not kept), hourly at :40.
Engine input: `apex/liq_desk/o2_liq_map_adapter.py` (one aggregated position per bin at the bin centre; market context
from the recorded tape, causal). Nothing else may build the map for this cluster.

**Pinned adapter parameters** (the two drafts left these open):
- momentum lookback 15 min (`MOMENTUM_LOOKBACK_MS = 900_000`), on the tape `ctx` mark series only;
- OI = tape `ctx` `oi` (coins) at the latest row within 120 s before the snapshot x the snapshot mark;
- volume = tape trades in the hour before the snapshot; depth = tape book within 1 % of mid, latest snapshot within 30 s;
- engine defaults of `cascade_and_radar.O2CascadeConfig` (50 bp buckets, 8 % range, dense = $250k and 1.5 % of OI and
  1.5x the 1 % depth; magnet 0.2-3 %; min momentum 0.3 %; stop 1.5x distance; costs 4.5 bp taker + 4 bp slippage a side).
- Known bias, stated now: the recorder's book keeps 20 levels and on 2026-11-26/27 never reached 1 % (all 140 smoke rows
  `depth_truncated`), so depth is a lower bound and the depth-ratio test passes too easily. Fix before the forward window
  starts: record the book with HL aggregation (as `o4_alert_writer` does) or drop the depth condition. The owner picks one
  in the merge; the choice is part of this registration.

**Trials (+2):**
1. **O2a `front_run_magnet`**: as `liq_cascade_o2_o4.md` 2.4, on the map above.
2. **O2b `ride_chain`**: as `liq_cascade_o2_o4.md` 2.5. Needs a "cluster fired" input the snapshots do not carry; until a
   fired-cluster detector on the tape is registered it emits nothing and is reported as not run, not as failed.

**H4 becomes this cluster's map-level diagnostic, not a trial:** `scripts/hl_liq_map.py evaluate` (map level vs mirrored
and random-empty-bin levels; reached and accelerated >= 0.5 % within 10 min; 24 h horizon). Reported beside O2a/O2b. It
earns nothing alone; if the map level does not beat both nulls, O2a/O2b results are read as noise whatever they show.

**Control (both trials):** matched-distance random levels (`evaluate_o2_random_level_control`), same coins and times,
same entry timing, target distance, stop and costs.

**Pass bar:** `liq_cascade_o2_o4.md` 2.7 unchanged (net Sharpe > 0.75; excess over control > 0 with t >= 2.0; hit rate
above control; positive at 2x cost and one-snapshot delay; MDD < 25 %; >= 100 trades; DSR > 0.90 at the firm count).
**Forward only:** no in-sample period exists (the map is a forward recorder); the first 30 days of snapshots after the
merge are development, the next 30 the holdout, opened once through `apex/validation/holdout.open_once`.

**Trial count effect if merged as proposed:** +2 (O2a, O2b) instead of +3 (O2a, O2b, O4) plus Study 2's H4 counted
inside its 36. With Study 2 (36) and the O4 counter-trade (+1) merged from their own files: 320 + 36 + 2 + 1 = 359.

## Smoke run (pipeline only, 2026-12-04)

`python -m apex.liq_desk.o2_liq_map_adapter --snaps <main>/state/liq_map --tape <main>/data/hl/tape` (output to a temp
folder): 16 snapshots x 10 coins = 160 rows; 140 OK, 20 `NO_MARKET_CONTEXT:momentum_reference_missing` (the tape had no
ctx row 15 min before those snapshots: fail closed, not filled); 15 rows had a dense cluster; every O2a/O2b decision was
FLAT. No return was computed.

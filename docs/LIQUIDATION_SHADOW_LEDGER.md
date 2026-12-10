# Liquidation shadow ledger (scans v2, opportunities and outcomes v1)

The APEX v2 **Risk → Liquidation engine** tab polls the owner-only GET
`/api/live/liquidation_shadow`. The tab and adapter ship in Lane A. The route
ships in Lane B. Both changes are needed for the feed.

## Run beside a capture

Run from the app checkout with one adapter process per output directory.
Use the producer's current capture directory for `gpt-shadow`. The app reads
its own checkout's ignored `state/paper/liq_shadow` directory.

~~~powershell
python -m scripts.liquidation_shadow_adapter --capture-dir <gpt-shadow-directory> --interval 5
~~~

Omit `--capture-dir` to ingest local paper state only. Omit `--interval 5` for
one import. `--paper-state` points to a different read-only paper input directory.
`--out` lets you verify an import in a temporary directory.

The adapter reads Aave and Compound discovery blocks from the EVM keeper
status, the Morpho Blue scanner block from the hidden-edges status, and the
Kamino feed block from the Solana Jito status. It also reads
`svr_shadow/triggers.jsonl` and `atlas_svr_shadow.jsonl` plus their first rotations.
The GPT capture can supply these auction logs, `aave-discovery.jsonl`,
`compound-discovery.jsonl`, `kamino-discovery.jsonl`, `morpho-1.jsonl`,
`morpho-8453.jsonl`, `svr-evaluation.jsonl`, and one-level nested `scans.jsonl`.
Its `base-paged/verified-scan.json` is a dated Aave/Base spot check.
The adapter imports explicit refusal codes where logged. Auction hints and
positions sized without a completed simulation appear as screening activity.

Put verified `opportunities.jsonl` and `outcomes.jsonl` in the capture directory
to import them. The observed GPT capture emits scan and auction activity.
Its market census and candidate sizing fields lack matched executions or
simulated net after costs, so the adapter leaves P&L and capture rate empty
until the producer supplies those records.

## Record contract

Each file is UTF-8 JSONL with one newline-terminated object per record.
Every object requires the fields in the first table. Optional fields are
omitted when unavailable. The validator in `apex/app/liquidation_shadow_data.py`
rejects unknown fields.

| Field | Type and meaning |
| --- | --- |
| `v` | Integer schema version: `1` or `2` in `scans.jsonl`, `1` in the other files |
| `id` | Stable ID unique within the file, 1–96 ASCII alphanumeric, hyphen or underscore characters |
| `at_ms` | Integer Unix UTC milliseconds at observation, simulation, or outcome recording |
| `bot` | `aave`, `morpho`, `compound`, `kamino`, `svr`, or `atlas` |
| `chain` | String chain ID, one of `1`, `8453`, `42161` as supported by the bot, or `solana` for Kamino. `unknown` is for chainless Atlas refusals. |

### `scans.jsonl`

At least one measurement or refusal is required for a scan. An observed hint
or auction may have only its event and identity.

| Field | Type and meaning |
| --- | --- |
| `event` | `scan`, `hint`, `auction`, or `refusal` |
| `block` | Unsigned integer string containing the pinned block or slot |
| `scanned`, `unreadable`, `liquidatable`, `providers` | Nonnegative integer counts. Scanned is measured work for the cycle, which may count multiple markets for one borrower. |
| `agreement` | Boolean, present when the source proves agreement or disagreement |
| `latency_ms` | Nonnegative decimal string. Hint rows use observed decode latency. |
| `refusals` | Up to 32 uppercase codes, each up to 64 characters |

#### Scan schema v2: auction and hint detail

A `v: 2` row with `event` `hint` or `auction` may add these optional fields.
Every other row, and every `v: 1` row, is rejected if it carries one. The
adapter writes `v: 2` only when the source supplies at least one of them and
omits a field the source does not log. Hint and auction IDs are seeded from the
source identity, so an upgraded import replaces its v1 row instead of
duplicating it.

| Field | Type and meaning |
| --- | --- |
| `feed`, `pair` | Source feed slug and pair, for example `link-usd-shared-svr` and `LINK/USD` (SVR hints) |
| `aggregator` | EVM address of the Chainlink aggregator named in the hint or auction |
| `dapp_control` | EVM address of the Atlas DAppControl contract (`control`) |
| `source_id` | Atlas `auctionId` or SVR `hintHash` |
| `deadline_block` | Unsigned integer string, the Atlas auction expiry block (`deadline`), never the observed block |
| `target_block`, `max_target_block` | Unsigned integer strings from the SVR `blockTarget` |
| `receipt_lag_ms` | Integer receipt time minus the report time (`reportTimestamp` or `observationsTimestamp`, Unix seconds) |
| `parsed` | Boolean parse status. Atlas rows are imported only when the listener logged `ok: true`. |

For a hint, `block` is the hint's `stateBlock` and `latency_ms` is the decode time.

### `opportunities.jsonl`

Record only a would-take decision backed by a shadow simulation. Assign a
stable ID to the same hypothetical trade across repeated scans and imports.
Select one route and one bid assumption per opportunity for P&L. Provide the
remaining fields wherever the simulation records them.

| Field | Type and meaning |
| --- | --- |
| `net_usd` | Required signed decimal string for simulated net after all modeled costs and the chosen bid |
| `gross_usd`, `gas_usd`, `bid_usd` | Exact decimal strings for expected gross, modeled gas and bid assumption |
| `borrower` | EVM address or Solana public key. The API masks it. |
| `debt`, `collateral` | Asset symbol or address |
| `repay`, `repay_unit` | Exact amount string and denomination, `token` or `raw` base units of debt |
| `block`, `gas_units` | Unsigned integer strings |
| `simulation_agreement` | True when corroborated. Failed agreement belongs in the refusal feed. |

### `outcomes.jsonl`

Write either a matched trade outcome or a completed coverage window.

- A matched outcome requires `opportunity_id` and `verdict` of `would_win`,
  `would_lose` or `observed`. Use `observed` when the chain proves who liquidated
  but the counterfactual is unresolved. Optional fields are `liquidator`
  (masked in the API) and `block` (integer string).
- A coverage window requires integer `window_start_ms`, `window_end_ms`,
  `actual` and `detected`. Both counts refer to the same completed on-chain
  window and bot/chain scope. Deduplicate real liquidation events and count
  only detections preceding the matched liquidation.

The reader projects up to 512 KiB and 1,500 valid distinct records per file.
It skips incomplete final lines, counts invalid complete rows in the tail,
and reports read errors without leaking paths. The would-take list shows up
to 60 rows. The screening feed (`screening_groups`) groups the retained scans
newest-first before its 60-entry limit: consecutive auctions or hints from one
bot collapse into one entry across chains, and consecutive scans or identical
refusals collapse per bot and chain. Each entry carries its count, newest and
oldest times and its 12 newest rows. Each bot also keeps its 24 newest entries,
so a burst cannot hide the lender scans from the per-bot filter.
`screening_totals` counts scans, auctions and hints in the retained window, the
would-take records, and the latest measured `scanned` and `liquidatable` per
lender (Aave, Morpho, Compound, Kamino) and chain. A count no row measured is
`null`, never zero. Cumulative P&L uses exact decimal USD arithmetic over the
retained opportunities. It describes modeled results, including trades with
unresolved outcomes. The adapter atomically replaces its bounded files and
deduplicates repeated inputs by ID. Source files remain read-only.

The explainer's 9 December fleet snapshot, route simulation figures and
10 September–8 December market census come from the supplied liquidation
engine presentation. These dated measurements never enter the live ledger.

## Fleet health and status codes

The live section opens with a fleet health board: one row per bot and chain,
derived only from retained `scans.jsonl` rows (`fleet_health` in
`apex/app/liquidation_shadow_data.py`).

- **Red:** no heartbeat in the window, the newest heartbeat older than 5× the
  bot-chain's median interval (floor 3 min for scanners, 30 min for the hint and
  auction feeds), the newest scan carries an `error` code (for example a quorum
  refusal), or the recent scans checked 0 borrowers.
- **Amber:** borrowers were checked but a `warn` code shows coverage is
  incomplete (for example `DISCOVERY_BEHIND`), an earlier scan in the recent
  window was refused, or only one provider answered.
- **Green:** borrowers checked, providers agreed, only `info` codes.

Coverage and codes are read across the last 3 intervals (at least 2 min), so two
scanners writing one bot-chain cannot flip the state on every refresh. The
provider note shows only when provider refusals are the most common red cause.

Every code maps to a plain sentence, severity, category, likely cause and fix in
`apex/app/liquidation_status_codes.py`. A code not in that table renders as
"Unrecognised status CODE" and is counted in the board's diagnostics line.
`tests/test_liquidation_fleet_health.py` greps the bot sources and fails on any
emitted code missing from the table.

# /api/shocks wiring (for the app agent)

Read-only endpoint over `state/shocks/<date>.jsonl`, written hourly by `scripts/fund_tick.py` (step `shocks`, `apex/shocks.py`). Nothing trades on it.

## The call

    from apex import shocks
    events = shocks.recent()          # last 48 h by detected_at, newest first; [] when there are none

`recent(now=None, hours=48, out=Path("state/shocks"))`. It reads only the day files that can hold the window and skips a half-written last line.

## Response of GET /api/shocks

    {
      "as_of": "2026-11-20T10:20:00Z",       // server UTC now
      "window_hours": 48,
      "count": 2,
      "events": [ <event>, ... ]             // newest detected_at first; ties by id, descending
    }

Empty: `{"as_of": ..., "window_hours": 48, "count": 0, "events": []}`. Never an error for "no file yet".

## One event (exact keys, as written; none are omitted)

    {
      "id": "3f2a9c...",                      // 16 hex chars, stable: use as the list key
      "type": "skilled_wallet_exit",          // see types below
      "coin": "SOL",                          // Hyperliquid name; builder markets as "xyz:NVDA"
      "size": 550000.0,                       // number, meaning given by size_unit
      "size_unit": "usd",                     // usd | bp_per_hour | bp | notice | switches | flags | prob
      "source": "state/wallet_book/snaps/2026-11-20/09.parquet",
      "detected_at": "2026-11-20T10:20:00Z",  // when the scan saw it (the sort key)
      "event_time": "2026-11-20T10:00:00Z",   // when the data says it happened
      "detail": { ... },                      // type-specific, below; show as key: value, do not rely on it
      "links": {
        "sector":     ["AVAX", "NEAR"],       // same CoinGecko sector, coins the system sees; at most 25
        "books":      ["AVAX"],               // held together by >= 3 book wallets/vaults; at most 25
        "oracle_dex": ["io:NVDA", "xyz:AMD"]  // same builder dex or same underlying on another dex; at most 25
      },
      "linked": ["AVAX", "NEAR"]              // sorted union of the three lists; may be []
    }

All timestamps are UTC ISO-8601 strings ending in `Z`, whole seconds. `links` always has the three keys, each a list (possibly empty).

## Types, size_unit and detail keys

| type | size_unit | detail keys |
|---|---|---|
| skilled_wallet_exit | usd (dollars cut) | holders_exiting, side (long/short), from_hour, to_hour |
| vault_exit | usd | holders_exiting, side, from_hour, to_hour |
| funding_spike | bp_per_hour | rate_per_hour (signed fraction), side (longs_pay/shorts_pay), x_normal |
| oracle_gap | bp | oracle_above_mark (bool), rows |
| liquidation_cluster | usd | kind: "at_risk" (positions, within) or "realized_day" (day, x_median_day) |
| delisting_notice | notice (always 1) | title, perp |
| monitoring_tag | notice (always 1) | title, perp |
| gate_closed | switches | closed (list of deposit_all / withdraw_all), venue |
| exchange_flag | flags | flags (list), venue, market |
| outcome_jump | prob (0 to 1 points) | outcome (id), from, to |

Display hint: format `usd` with thousands separators, `bp*` as `12.3 bp`, `prob` as percentage points.

## Notes

- Add a type filter query param only if wanted: `?type=funding_spike` is a plain filter on `type`; not built here.
- Files are append-only and each event appears once; no pagination needed (tens of events a day at most).
- The `source` path is relative to the repo root; show it as text only.

## Wiring for autopsy_new ideas 6 to 10 (owned by the main agent: apex/research_jobs.py)

Research jobs only. No fund_tick step, no runner, no app page, nothing live. Each module writes `reports/<name>_<time>.json` and
places no order. Registrations: docs/pending/rebalance_clock.md, statarb_band.md, lockup_short.md, vol_band_matched.md, crowd_gate.md
(one trial cluster each, five in all; the main agent assigns the numbers and raises the trial count).

### Add to `RESEARCH` in `apex/research_jobs.py`

```python
    "rebalance_clock": (["-m", "apex.rebalance_clock", "run"], ["--open-holdout"]),      # autopsy_new idea 6: cluster 241's hours as an order timer; holdout 2026
    "statarb_band": (["-m", "apex.statarb_band", "run"], ["--open-holdout"]),            # idea 7: cluster 87's glide with cluster 190's band; holdout 2025-01 to 2026-09
    "lockup_short": (["-m", "apex.lockup_short", "run"], ["--open-holdout"]),            # idea 8: xyz IPO lockup expiries; forward reading at 10 closed events
    "lockup_short_count": (["-m", "apex.lockup_short", "count"], None),                  # idea 8: events by period from dates only, reads no price
    "vol_band_matched": (["-m", "apex.vol_band_matched", "run"], ["--open-holdout"]),    # idea 9: 249's scaler at matched risk; forward reading at 26 weeks (from 2027-05-22)
    "crowd_gate_download": (["-m", "apex.crowd_gate", "download"], None),                # idea 10 data: cluster 39's wallets' fills (network, appends)
    "crowd_gate": (["-m", "apex.crowd_gate", "run"], ["--open-holdout"]),                # idea 10: large wallets' net position gates bayes_band's BTC/ETH legs; forward at 12 weeks (from 2027-02-13)
```

`research_jobs.command` already builds `NAME holdout READING` as the base, `--open-holdout` and the reading; each module accepts its own
name as the reading (`rebalance_clock holdout rebalance_clock`, and so on) and refuses the holdout unless its development passed.

Optional, in `LONG`: `"crowd_gate_download": 4 * 3600` (373 wallets, 3 s a page from T0 on the first call; later calls fetch only new fills
and take minutes).

### Queue lines

1. `rebalance_clock`, `statarb_band`, `vol_band_matched`: development now. Queue `NAME holdout NAME` only after that run's report says
   PASSES DEVELOPMENT. `vol_band_matched holdout vol_band_matched` refuses before 26 forward weeks are final (2027-05-22) and reads nothing.
2. `lockup_short`: first fill `docs/lockup_short_events.csv` from the prospectuses (it ships empty, see lockup_short.md), commit it, and
   only then queue `lockup_short_count` and `lockup_short`. The first development reading with any event freezes those events.
3. `crowd_gate_download` first (it freezes the wallet list), then `crowd_gate` once a download has run after 2026-11-21 (development needs
   the fills final through 2026-11-20). Queue `crowd_gate_download` weekly after that, so few wallets overflow the venue's 10,000 fills
   between downloads, and `crowd_gate holdout crowd_gate` at or after 2027-02-13 if development passed.

### Data each idea needs on the PC

| Idea | Files |
|---|---|
| `rebalance_clock` | `data/lab/build`, `data/lab/test`, `data/lab/y2026` (1-hour Binance bars); `data/funding_early/<COIN>.parquet` and `data/funding/binance_<COIN>USDT*.parquet` (what `bayes_v2.funding` reads) |
| `statarb_band` | `data/universe/*.parquet` (`broad.load_universe`: close, qvol, funding); `data/hl/quant/s_scores.parquet` (hl_pool's cache; built if absent) |
| `lockup_short` | `data/hl/xyz/universe.json` and each market's `d1` and `funding` files (`hl_xyz.load`, kept fresh by the existing xyz download); `docs/lockup_short_events.csv` (to be filled) |
| `vol_band_matched` | development: `data/lab/build`, `data/lab/test`, `data/lab/fresh2020`, `data/lab/y2026`, the Binance funding files above; forward: `data/live_estate/<COIN>_1h.parquet` and `<COIN>_funding.parquet` for the 20 lab coins, `data/live_hl/<COIN>_funding.parquet`, and `state/fund/estate/bayes_band_daily.parquet` (compared, not required) |
| `crowd_gate` | `data/hl/wallets.jsonl` (cluster 39's list); network to `api.hyperliquid.xyz/info` for `download`; then `data/hl/crowd_fills/`; `data/live_estate/BTC_1h.parquet`, `ETH_1h.parquet` and their `_funding.parquet`; `data/live_hl/BTC_funding.parquet`, `ETH_funding.parquet` |

### Tests to run on the PC after merging

```
timeout 900 python -m pytest -q -p no:cacheprovider tests/test_rebalance_clock.py tests/test_statarb_band.py tests/test_lockup_short.py tests/test_vol_band_matched.py tests/test_crowd_gate.py tests/test_hour_season.py tests/test_bayes_band_audit.py tests/test_hl_pool.py tests/test_hl_quant.py tests/test_broad.py tests/test_hl_edge.py tests/test_hl_more.py tests/test_hl_multi.py tests/test_hl_turnover.py tests/test_hl_xyz.py tests/test_hl_events.py tests/test_vol_band.py tests/test_estate_shadow.py
```

# gold_sar parity interface (for a cross-check with `research/stopgrid`)

`apex/gold_sar` was built apart from the stop-grid project on purpose. The owner wanted two independent implementations that can later check each other. This page
states the seams another engine needs to plug into, so a parity test is a few lines of code.

## 1. Ticks in

`apex.gold_sar.ticks.Ticks`: four arrays of equal length, in time order, plus the tick size.

| Field | Type | Meaning |
|---|---|---|
| `t` | int64 | exchange (or broker server converted to UTC) time, ms |
| `bid`, `ask` | float64 | the quote after this update |
| `n1s` | float64 | quote updates (aggTrades for Binance) in the 1 s up to and including this one; used by the slippage model only |
| `tick` | float | the venue's price grid |

The cached form is a folder of `t.npy`, `bid.npy`, `ask.npy`, `n1s.npy` plus `meta.json`, so any engine can memory-map it (`Ticks.save` / `Ticks.load`).
Sources: Binance aggTrades rebuilt by the trade-sign bounce (`ticks.quotes_from_trades`); MT5 broker ticks (`study.build`: server clock to UTC by the
measured rule, out-of-session ticks dropped); HL recorded bbo (`ticks.load_hl_bbo`). Compaction (`ticks.compact`) is proven not to change trades when the
modify throttle is off (`tests/test_gold_sar.py::test_compaction_leaves_trades_unchanged`). For a parity test, feed both engines the same uncompacted
arrays.

## 2. Fill rule (`apex.gold_sar.fills`)

`fill_price(side, bid, ask, n_updates, tick, a, n0, cap, extra_ticks, extra_half, is_stop)`:
- `side` +1 buys at the ask, -1 sells at the bid, of the tick the fill happens on;
- plus adverse `tick * min(cap, a * max(0, n_updates - n0))`, plus `extra_ticks` on stop fills, plus `extra_half * spread / 2`;
- `FillModel.parity(tick)` sets every extra term to zero. That is the Strategy Tester's rule.

Trigger rule (in `engine.run_kernel`): a sell stop or a long's SL triggers when `bid <= level`; a buy stop or a short's SL when `ask >= level`. Only
orders placed on an earlier tick are live. With `fill_latency_ms = L > 0`, a trigger at time t fills on the first tick with time >= t + L, and nothing
else happens in between.

## 3. Cost rule (`apex.gold_sar.costs.VenueCost`)

Fee per fill = `fee_mult * (per_unit_side * qty + taker_bp * 1e-4 * price * qty)`. Swaps are charged after the run (`costs.swap_cost`), per 17:00 New York
rollover held, triple on the symbol's own day. Fees never feed back into the state machine except through the optional daily caps.

## 4. Output to compare

`engine.run(..., log_events=True).events`: one row per order event, `t, code, side, px, lvl, bid, ask, event`. The comparison is on fills.
`mt5io.parity_compare(a, b)` compares two such logs: fills on the same tick form a set of (tick time, in/out, deal side, price). The EA's
`GoldSAR_events.csv` has the same shape (`time_msc` on the server clock), so the same comparator checks the EA, the simulator and a third engine.

## 5. What a cross-check should hold fixed

The parameter vector (`SARParams.vector`) and these defaults:
- `double_fill = netting` (exchanges) or `hedging` (MT5);
- `rearm_after_stopout = true`;
- `max_mods_per_sec = 2` per order;
- `rev_sl = init_stop`;
- order levels rounded to the tick.

Run on one week of ticks with `FillModel.parity` and `VENUES["gross"]`. The engines should agree on every fill. Then compare with the registered
slippage model and fees.

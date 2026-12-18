# Edge scaling, 2026-12-09: the top three forward edges pushed an order of magnitude, with the cost of each push measured

Lane A research, `PAPER_SHADOW_ONLY`. Tools: `apex/edge_scaling.py` (measurements on recorded books), `apex/edge_sleeves.py`
(the pushed sleeves as pure causal functions), tests `tests/test_edge_scaling.py`, `tests/test_edge_sleeves.py`. Inputs:
`PROFIT_CENSUS_2026-12-09.md` in this folder. Nothing here places an order, changes a runner, a target file, a limit, or
`docs/HL_EDGE.md` / `apex/trials.py`. Forward trials that would test the pushes are proposed in
`docs/pending/profit_census_edge_scaling.md`, not run.

**Proof commands** (copy `state/ledger` first: the writer appends hourly; the tools only read):

```
python -m apex.edge_scaling capacity --ledger <copy of state/ledger> --until 2026-12-09T00:00:00Z --bands 0.003,0.005,0.01,0.02,0.04 --json edge_capacity.json
python -m apex.edge_scaling hedge-entry --tape C:/Users/User/apex-trading-system/data/hl/tape --json hedge_entry.json      # ~5 min, reads 542 hours
python apex/carry_sameday_and_glide_study.py --run-local-data --root <PC checkout> --only s1                              # the same-day lever (registered study, seen dates)
```

Outputs as run (sha256 of the files as committed, LF): `edge_capacity_2026-12-09.json`
`ebe023b2c7fd345049c8c1853675b7a614fb62ae4ec4a31111073196dedcb97d`, `hedge_entry_2026-12-09.json`
`a4a7b14e8cc4c73932bd822b5820e8b855fa3b8b82ad6e70e355e491629a5756`. The ledger copy verified
(chain and every number) before use: `edge_scaling.read_entries` refuses a ledger with any problem.

## The rule used to judge a push

At a fixed drawdown budget a book's expected return scales with Sharpe squared, so dollars a day scale with
**capital x Sharpe^2** (`apex/edge_scaling.py` math spec 4). A 10x in net dollars a day at the same or lower drawdown therefore
needs Sharpe x3.16, or 10x the capital at the same Sharpe and the same percentage drawdown (only if the edge has the
capacity), or a product of the two. Leverage at the same capital is not a push: it raises the drawdown with the dollars.
Each factor below carries its evidence status.

## The three edges (from the census; one regime, none distinguishable from zero)

| # | Edge | Where it shows up | Forward evidence (to 2026-12-08) |
|---|---|---|---|
| 1 | **Carry long/short in perps** (rank by Binance funding, trade on HL) | ledger `pilot_core`, `hl_core`, `full_stack_b` crypto-perp legs; hl_shadow `carry`, `pm_core_*`; runners | beta ~0, alpha t 1.9-2.9; WLFI made $501 of full_stack_b's $503 perp profit, $287 of pilot_core's $368 |
| 2 | **HYPE spot/perp hedge** (long spot `@107`, short perp: funding plus basis) | ledger `hl_core` (+$109), `full_stack_b` (+$253); hl_shadow `hype_carry` | crash basis plus funding; tiny as a standalone (+0.29 % in 26 days) |
| 3 | **Trend** (bayes_band, ts_trend, chassis) | estate, hl_shadow | +$684 to +$1,770 on $10k, all BTC beta (beta -0.17 to -0.47, alpha <= 0) |

## Edge 1: carry perps. Lever: capital, measured on the recorded order books

Replay of each ledger book from a larger starting equity with the same targets, walking the 20-level L2 book recorded at
each fill's hour and a linear book past it (`capacity`). At the registered $10,000 it reproduces the ledger to the dollar.

| Book | Equity | Net $ (30 d) | Net $/day | x vs $10k | Walked cost, bp of traded | Past recorded depth | Sharpe | Max DD | Status |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| pilot_core | $10,000 | +370 | +22.2 | 1.0 | 6.1 | 0.0 % | 4.02 | 3.37 % | MEASURED |
| pilot_core | $100,000 | +3,673 | +220.0 | **9.9** | 7.4 | **0.0 %** | 3.99 | **3.37 %** | **MEASURED** |
| pilot_core | $1,000,000 | +35,371 | +2,118.5 | 95.6 | 13.8 | 14.1 % | 3.84 | 3.42 % | extrapolated |
| pilot_core | $10,000,000 | +229,389 | +13,739.2 | 619.8 | 72.4 | 71.4 % | 2.45 | 3.86 % | extrapolated |
| hl_core | $10,000 | +369 | +12.0 | 1.0 | 5.9 | 0.0 % | 5.63 | 1.13 % | MEASURED |
| hl_core | $100,000 | +3,653 | +118.5 | **9.9** | 7.4 | 6.7 % (HYPE leg only) | 5.57 | **1.13 %** | 93 % measured |
| hl_core | $1,000,000 | +34,314 | +1,113.1 | 93.0 | 17.3 | 25.6 % | 5.21 | 1.13 % | extrapolated |
| hl_core | $10,000,000 | +135,443 | +4,393.5 | 367.3 | 111.3 | 59.2 % | 1.60 | 1.94 % | extrapolated |
| full_stack_b | $10,000 | +761 | +24.7 | 1.0 | 5.6 | 0.0 % | 3.61 | 2.76 % | MEASURED |
| full_stack_b | $100,000 | +7,480 | +242.6 | **9.8** | 6.8 | 5.4 % (HYPE leg only) | 3.56 | **2.76 %** | 95 % measured |
| full_stack_b | $1,000,000 | +66,808 | +2,167.1 | 87.8 | 14.4 | 24.3 % | 3.24 | 2.75 % | extrapolated |
| full_stack_b | $10,000,000 | -75,429 | -2,446.8 | -99.2 | 87.6 | 53.1 % | -0.17 | 7.59 % | breaks |

- **Before / after:** the mainnet pilot's own book (`pilot_core`) makes **+$22.2 a day on $10,000 and +$220.0 a day on $100,000
  (x9.9) with the same 3.37 % max drawdown**, every fill inside the depth APEX recorded at that hour. Verified on the forward
  record, for this window.
- **Where it stops:** at $100,000 the only fills past recorded depth are the HYPE perp hedge (hl_core $14k of $39k, full_stack_b
  $47k of $126k). At $1,000,000 the HYPE hedge and the small alts (GRAM, AERO, LIT, XMR, CHIP) run past 20 levels; walked cost
  rises to 13.8-17.3 bp. At $10,000,000 full_stack_b loses money (87.6 bp a fill) and hl_core's Sharpe falls from 5.6 to 1.6.
  **Honest ceiling: about $1M a book on today's universe; measured to $100k.**
- **What size does not fix:** the dollars scale, the evidence does not. The perp profit is one short (WLFI), the window is one
  crash, and no carry book is distinguishable from zero. Ten times the capital is ten times the dollars at risk on the same
  t-statistic.
- **The other lever, Sharpe: the same-day signal.** Registered study 137, Study 1 (`docs/pending/carry_sameday_phase_a_and_seven_tranche.md`,
  run 2026-11-29): the live form trades on a one-day-late Binance signal; on the registered 50-coin panel (2024-02-01..2026-09-30,
  **seen dates, not evidence**) the same-day 1x sleeve's Sharpe is 1.39 against the live 0.68, and the lag alone costs 218 bp a year
  (NW t 2.82, the only component with t > 2). At a fixed drawdown that is **x4.2** in dollars a day (1.39^2 / 0.68^2). Its
  forward test (`carry_sameday`) is **blocked**: 6 of 7 days of Binance predictions recorded, phase-A coverage 0.64, because the
  recorder only runs while the PC is on.
- **Levers that are not levers (measured, so nobody tries them again):** the no-trade band. Replaying the same targets with
  bands 0.003 to 0.04: full_stack_b's cost falls from $49.5 to $32.0 over 30 days (turnover 104x to 71x a year) while its net
  swings from +$761 to -$79 on tracking alone; hl_core and pilot_core move by under $1.5 of cost. Maker execution was already
  measured and failed (HL_EDGE 145, 149: mean saving -0.19 and -0.37 bp, adverse selection).

## Edge 2: the HYPE hedge. Lever: slice the entry, measured on 542 recorded hours of both books

The hedge is built once and held, so its size is limited by one entry's cost. `hedge-entry` walks the recorded `@107` asks
(buy spot) and `HYPE` bids (sell perp) at the first snapshot of each slice hour, slices one hour apart, fees (7 + 4.5 bp)
included; 542 hours from 2026-11-05 to 2026-12-09; the book is assumed to refill between slices.

| Hedge size | 1 slice (median / p90) | 6 slices | 24 slices | Past recorded depth (1 / 24 slices) |
|---:|---:|---:|---:|---:|
| $100,000 | 18.0 / 23.0 bp | 14.2 / 15.6 bp | **12.9** / 13.6 bp | 2.3 % / 0.0 % |
| $1,000,000 | 55.1 / 99.0 bp | 21.0 / 28.3 bp | **15.6** / 17.7 bp | 86.0 % / 1.7 % |
| $5,000,000 | 226.9 / 445.5 bp | 51.4 / 85.6 bp | **22.5** / 31.3 bp | 97.2 % / 34.4 % |

- **Before / after:** a $1M hedge entered at once costs 55 bp (p90 99 bp) and is mostly extrapolation past the book; in 24
  hourly slices it costs **15.6 bp with 98 % of it inside recorded depth**. That moves the hedge's capacity from about $100k
  (one shot inside depth) to about $1M measured and about $5M extrapolated, at the same drawdown (the hedge's risk is basis,
  not size).
- **Payback:** a round trip at $1M is about 31 bp. At HL's floor funding (0.00125 %/h = 10.95 %/yr paid to shorts while the
  premium sits in its band, GROUND_TRUTH 1.1) that is about 10 days of carry; funding below the floor or negative stretches
  it (the forward window paid less than the floor).
- **The sleeve:** `apex/edge_sleeves.sliced_entry` (24 equal children an hour apart, both legs per child, deterministic
  client ids, a reduction sent at once).
- **Blockers, not verdicts:** (1) hl_shadow refuses HYPE as non-canonical spot, so every HYPE-dependent paper book is frozen
  since 2026-11-30; (2) on mainnet a plain account cannot use spot HYPE as perp margin: it needs the unified account (GROUND_TRUTH 1.1).

## Edge 3: trend. Lever: use it as the crash leg of the carry core, not as an alpha

- Forward: bayes_band +$1,216, chassis_* +$1,770, ts_trend +$684 on $10k, all explained by being short BTC in a 41 % fall
  (alpha after beta -2 to -19 bp a day). bayes_band's own history: development 1.14, **2025 -0.53**, and no causal gate cures 2025
  (Study 3 of the same registration).
- Forward correlation with carry: bayes_band vs the hl_shadow carry book -0.41, vs ledger hl_core -0.05 (15 common days: a
  measurement, not evidence). History: cluster 151's slow carry and slow trend sleeves correlated -0.13 and their blend failed
  development (Sharpe 0.22, 2022-24).
- **The push is a forward-only trial, not a claim:** `apex/edge_sleeves.equal_risk_weights` (inverse 30-day vol, weights for day t
  from returns through t-1, prefix-hash lookahead proof and shuffled-future test in `tests/test_edge_sleeves.py`), registered as
  FT-3. **Honest ceiling: no trend alpha has been shown on any window APEX has not already seen; its value, if any, is drawdown in
  crashes.**

## The 10x ladder

| Edge | Factor | Multiple on net $/day at the same drawdown | Evidence |
|---|---|---:|---|
| 1 carry | capital $10k to $100k (pilot_core, recorded depth) | x9.9 | **verified**, forward record, this window |
| 1 carry | capital $100k to $1M | x9.6 more | **not verified** (14-26 % of notional extrapolated past recorded depth) |
| 1 carry | same-day signal (Sharpe 0.68 to 1.39) | x4.2 | **not verified forward** (seen dates; forward test blocked by the recorder) |
| 1 carry | product at $100k with the same-day signal | x41 | not verified (product of the two above) |
| 2 HYPE hedge | 24-slice entry: capacity $100k to $1M at 15.6 bp | x10 capital at the same drawdown | **verified** cost (recorded books); the yield is not (funding varies) |
| 3 trend | equal-risk crash leg | none claimed | not verified |

**Honest summary.** The only 10x that is measured is capital: the carry books absorb ten times their paper size on the books
APEX recorded, with the same percentage drawdown. That is real capacity, not real edge: the edge underneath is one crash, one
coin, and t < 3. The biggest Sharpe lever (the same-day signal, x4.2) needs an always-on recorder before it can even start its
forward test.

## Claims and their status

| # | Claim | Status |
|---|---|---|
| E1 | `capacity` at the registered $10,000 reproduces the ledger's numbers (+$761, +$369, +$370 to 2026-12-09 00:00) | **verified** (same output as `ledger_verify`; `tests/test_edge_scaling.py` pins the copied step to `ledger_verify.step`) |
| E2 | pilot_core x9.9 net $/day at $100k with the same 3.37 % drawdown, all fills inside recorded depth | **verified** (forward record, this window) |
| E3 | $1M and $10M figures | **not verified** (extrapolation past 20 recorded levels; no permanent impact, no venue refusal modelled) |
| E4 | WLFI concentration | **verified** |
| E5 | 24-slice hedge entry: $1M at 15.6 bp vs 55.1 bp one-shot | **verified** on recorded books; the refill-between-slices assumption is **not verified** |
| E6 | Same-day signal x4.2 | **not verified** (seen dates; numbers quoted from the registered study's recorded run, not re-run here) |
| E7 | No-trade band is not a lever | **verified** (`--bands`) |
| E8 | Trend has no alpha after beta forward | **verified** (this window); its long-run alpha: **could not check** on unseen dates (all seen) |

## Owner decisions (decision-ready)

1. **Unfreeze the books (P0, no money).** HYPE, Hyperliquid's native token, is refused as "non-canonical wrapped spot" by the
   W53 rule (`CANONICAL_SPOT_ONLY` in the protected `apex/live/oms_switches.py`; filter in Lane B `apex/risk_guardrails.py`), so
   37 hl_shadow books and every stack runner's targets have been frozen since 2026-11-30, and the 5x `stack_core` paper book held its stale
   book into the crash and tripped (-13.9 % from peak). Ask: approve treating HL's native HYPE as canonical (or letting hl_shadow's
   paper scoring skip the canonical rule). Lane B change, owner's call.
2. **Always-on recorder (no money):** the Tokyo server approved in principle on 2026-11-28, or a PC that stays on. It unblocks
   `carry_sameday` (the x4.2 lever), the tape lab, desk books and fresh flow.
3. **Paper capital tiers (no money):** add `pilot_core_100k` and `pilot_core_1m` to the forward ledger by a registry line (same
   targets, equity $100,000 and $1,000,000) so capacity is measured forward on the walked books, and a sliced HYPE hedge book.
   Specs: FT-1 and FT-2 in `docs/pending/profit_census_edge_scaling.md`. Main agent's action.
4. **Real capital: not recommended yet.** If the owner arms the pilot anyway, the numbers for $100,000: this window's record
   +$220/day, max drawdown 3.37 % ($3,370), worst day -3.18 % ($3,180, which would have tripped the mainnet 3 % day stop), with
   t = 0.96 and most of the profit from one coin. The bar the evidence has not met: a registered verdict (pilot_core: 26 weeks,
   Sharpe > 0.5, drawdown < 10 %, no day under -3 %; it has already FAILED the worst-day rule).
